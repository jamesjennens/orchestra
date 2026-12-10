"""Disposable HTTP contract tests for the authenticated office service.

Every test starts a real ``ThreadingHTTPServer`` on loopback with a synthetic
superuser and a temp-file store; nothing touches live coordination data. Coverage
follows section 11 of ``docs/HTTP_TRANSPORT_DESIGN.md``: unauthenticated access,
cross-project reads/writes, role escalation, final-owner/superuser safeguards,
CSRF/cookie behaviour, stale cursors, replay, conflicting idempotency keys,
pagination, bounded requests, clean JSON errors and a full worker coordination
flow over HTTP only.
"""
import http.client
import json
import os
import secrets
import shutil
import sys
import threading
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import http_auth
from http_auth import Service, Store
from http_service import MAX_BODY_BYTES, InProcessBackend, create_server, service_identity

TMP_ROOT = Path(os.environ.get('ORCHESTRA_TEST_TMP', str(ROOT / '.runtime' / 'test-tmp')))
ADMIN = 'root-admin'
ADMIN_PASSWORD = 'correct-horse-battery-staple'
COMMIT = 'a' * 40
BASE = 'b' * 40
BUNDLE = 'c' * 64


def unique_dir(prefix):
    """Create a uniquely named directory with default ACLs (see test_http_auth)."""
    TMP_ROOT.mkdir(parents=True, exist_ok=True)
    while True:
        candidate = TMP_ROOT / (prefix + secrets.token_hex(6))
        try:
            candidate.mkdir()
            return candidate
        except FileExistsError:
            continue


class Response:
    def __init__(self, status, header_list, body):
        self.status = status
        self.header_list = header_list
        self.headers = {}
        for key, value in header_list:
            self.headers.setdefault(key.lower(), value)
        self.body = body
        try:
            self.data = json.loads(body) if body else None
        except ValueError:
            self.data = None

    def set_cookies(self):
        return [value for key, value in self.header_list if key.lower() == 'set-cookie']


class ServerHarness(unittest.TestCase):
    max_body = MAX_BODY_BYTES

    def setUp(self):
        self.tmp_path = unique_dir('svc-')
        self.addCleanup(shutil.rmtree, self.tmp_path, ignore_errors=True)
        self.store = Store(self.tmp_path / 'state.json')
        self.admin_user = Service.bootstrap_superuser(self.store, ADMIN, ADMIN_PASSWORD)
        self.service = Service(self.store)
        self.backend = InProcessBackend(self.service)
        self.httpd = create_server(self.service, self.backend, host='127.0.0.1', port=0,
                                   max_body=self.max_body)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self._stop_server)

    def _stop_server(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=5)

    # -- transport -------------------------------------------------------------
    def request(self, method, path, body=None, token=None, cookie=None, csrf=None,
                key=None, headers=None, content_type='application/json'):
        client = http.client.HTTPConnection('127.0.0.1', self.port, timeout=15)
        request_headers = {}
        if body is not None:
            request_headers['Content-Type'] = content_type
        if token:
            request_headers['Authorization'] = 'Bearer ' + token
        if cookie:
            request_headers['Cookie'] = cookie
        if csrf:
            request_headers['X-CSRF-Token'] = csrf
        if key:
            request_headers['Idempotency-Key'] = key
        request_headers.update(headers or {})
        if body is None:
            payload = None
        elif isinstance(body, (bytes, str)):
            payload = body
        else:
            payload = json.dumps(body)
        try:
            client.request(method, path, body=payload, headers=request_headers)
            response = client.getresponse()
            status = response.status
            header_list = response.getheaders()
            data = response.read()
        finally:
            client.close()
        return Response(status, header_list, data)

    # -- fixtures --------------------------------------------------------------
    def login(self, username, password):
        response = self.request('POST', '/v1/sessions',
                                {'username': username, 'password': password})
        self.assertEqual(201, response.status, response.data)
        return (response.data['session']['token'], response.data['session']['csrf_token'],
                response.data['user'])

    def admin_token(self):
        return self.login(ADMIN, ADMIN_PASSWORD)[0]

    def create_account(self, admin, username, password):
        response = self.request('POST', '/v1/accounts', {'username': username}, token=admin)
        self.assertEqual(201, response.status, response.data)
        user_id = response.data['id']
        response = self.request('POST', '/v1/accounts/%s/password' % user_id,
                                {'new_password': password}, token=admin)
        self.assertEqual(200, response.status, response.data)
        return user_id

    def create_project(self, token, name):
        response = self.request('POST', '/v1/projects', {'name': name}, token=token)
        self.assertEqual(201, response.status, response.data)
        return response.data['id']

    def create_task(self, token, project, title, key=None):
        return self.request('POST', '/v1/projects/%s/tasks' % project, {'title': title},
                            token=token, key=key)


class HttpContractCase(ServerHarness):
    # -- baseline --------------------------------------------------------------
    def test_healthz_is_anonymous_and_no_store(self):
        response = self.request('GET', '/healthz')
        self.assertEqual(200, response.status)
        # The mark only this service says (kittrial-5bb.168 item 8): a probe can tell it from
        # another server answering 200 on the port.
        self.assertEqual({'status': 'ok', **service_identity()}, response.data)
        self.assertEqual('orchestra-office', response.data['service'])
        self.assertTrue(response.data['version'])
        self.assertTrue(response.data['build_id'])
        self.assertEqual('no-store', response.headers.get('cache-control'))
        self.assertEqual('nosniff', response.headers.get('x-content-type-options'))
        self.assertTrue(response.headers.get('x-request-id'))

    def test_unauthenticated_is_rejected_with_clean_json(self):
        response = self.request('GET', '/v1/projects')
        self.assertEqual(401, response.status)
        self.assertEqual('unauthenticated', response.data['error']['code'])
        self.assertEqual(response.data['request_id'], response.headers.get('x-request-id'))

    def test_unknown_route_and_method_are_404(self):
        self.assertEqual(404, self.request('GET', '/v1/nope').status)
        self.assertEqual(404, self.request('DELETE', '/v1/projects').status)

    def test_login_failure_is_uniform(self):
        self.create_account(self.admin_token(), 'alex', 'alex-password-1')
        missing = self.request('POST', '/v1/sessions',
                               {'username': 'nobody', 'password': 'whatever-password'})
        wrong = self.request('POST', '/v1/sessions',
                             {'username': 'alex', 'password': 'whatever-password'})
        self.assertEqual(401, missing.status)
        self.assertEqual(401, wrong.status)
        self.assertEqual(missing.data['error'], wrong.data['error'])

    def test_cookie_session_requires_csrf_and_sets_safe_cookie(self):
        self.create_account(self.admin_token(), 'alex', 'alex-password-1')
        response = self.request('POST', '/v1/sessions',
                                {'username': 'alex', 'password': 'alex-password-1'})
        cookies = response.set_cookies()
        self.assertEqual(1, len(cookies), cookies)
        self.assertIn('HttpOnly', cookies[0])
        self.assertIn('SameSite=Strict', cookies[0])
        cookie = cookies[0].split(';')[0]
        csrf = response.data['session']['csrf_token']
        self.assertEqual(200, self.request('GET', '/v1/projects', cookie=cookie).status)
        denied = self.request('POST', '/v1/projects', {'name': 'Alpha'}, cookie=cookie)
        self.assertEqual(403, denied.status)
        allowed = self.request('POST', '/v1/projects', {'name': 'Alpha'}, cookie=cookie,
                               csrf=csrf)
        self.assertEqual(201, allowed.status, allowed.data)

    def test_request_id_propagation_and_replacement(self):
        supplied = self.request('GET', '/healthz', headers={'X-Request-Id': 'req_client_01'})
        self.assertEqual('req_client_01', supplied.headers.get('x-request-id'))
        generated = self.request('GET', '/healthz',
                                 headers={'X-Request-Id': 'bad id with spaces'})
        self.assertTrue(generated.headers.get('x-request-id').startswith('req_'))

    # -- isolation and authority ----------------------------------------------
    def test_project_isolation_hides_other_projects(self):
        admin = self.admin_token()
        self.create_account(admin, 'alex', 'alex-password-1')
        self.create_account(admin, 'blair', 'blair-password-1')
        alex = self.login('alex', 'alex-password-1')[0]
        blair = self.login('blair', 'blair-password-1')[0]
        project = self.create_project(alex, 'Alpha')
        self.assertEqual(200, self.request('GET', '/v1/projects/%s' % project, token=alex).status)
        self.assertEqual(404, self.request('GET', '/v1/projects/%s' % project,
                                           token=blair).status)
        self.assertEqual(404, self.request('GET', '/v1/projects/%s/tasks' % project,
                                           token=blair).status)
        self.assertEqual([], self.request('GET', '/v1/projects', token=blair).data['items'])

    def test_actor_spoofing_is_rejected(self):
        alex_id = self.create_account(self.admin_token(), 'alex', 'alex-password-1')
        alex = self.login('alex', 'alex-password-1')[0]
        project = self.create_project(alex, 'Alpha')
        task = self.create_task(alex, project, 'first task').data
        spoofed = self.request('POST', '/v1/projects/%s/tasks/%s/claim' % (project, task['id']),
                               {'actor': 'someone-else'}, token=alex)
        self.assertEqual(403, spoofed.status)
        claimed = self.request('POST', '/v1/projects/%s/tasks/%s/claim' % (project, task['id']),
                               {'actor': alex_id}, token=alex)
        self.assertEqual(200, claimed.status, claimed.data)
        self.assertEqual(alex_id, claimed.data['assignee'])

    def test_credential_scope_namespace_and_revocation(self):
        admin = self.admin_token()
        self.create_account(admin, 'alex', 'alex-password-1')
        alex = self.login('alex', 'alex-password-1')[0]
        alpha = self.create_project(alex, 'Alpha')
        beta = self.create_project(alex, 'Beta')
        task = self.create_task(alex, alpha, 'first task').data
        issued = self.request('POST', '/v1/projects/%s/worker-credentials' % alpha,
                              {'label': 'worker', 'actor': 'worker'}, token=alex)
        self.assertEqual(201, issued.status, issued.data)
        secret = issued.data['credential']['secret']
        self.assertEqual(1, self.request('GET', '/v1/projects/%s/tasks' % alpha,
                                         token=secret).data['total'])
        self.assertEqual(404, self.request('GET', '/v1/projects/%s/tasks' % beta,
                                           token=secret).status)
        denied = self.request('POST', '/v1/projects/%s/tasks/%s/claim' % (alpha, task['id']),
                              {'actor': 'other/run-1'}, token=secret)
        self.assertEqual(403, denied.status)
        claimed = self.request('POST', '/v1/projects/%s/tasks/%s/claim' % (alpha, task['id']),
                               {'actor': 'worker/run-1'}, token=secret)
        self.assertEqual(200, claimed.status, claimed.data)
        revoked = self.request('POST', '/v1/projects/%s/worker-credentials/%s/revoke'
                               % (alpha, issued.data['credential']['id']), token=alex)
        self.assertEqual(204, revoked.status, revoked.body)
        self.assertEqual(401, self.request('GET', '/v1/projects/%s/tasks' % alpha,
                                           token=secret).status)

    def test_a_session_answers_the_password_rule(self):
        # kittrial-5bb.363 / kittrial-5bb.547: the pages read the installation's minimum from the
        # same answer they already fetch, on sign-in and on the authenticated session read.
        token, _, user = self.login(ADMIN, ADMIN_PASSWORD)
        self.assertEqual(5, user['password_min_length'])       # the default since kittrial-5bb.547
        who = self.request('GET', '/v1/sessions/current', token=token)
        self.assertEqual(200, who.status)
        self.assertEqual(5, who.data['user']['password_min_length'])
        created = self.request('POST', '/v1/accounts', {'username': 'alex'}, token=token)
        self.assertEqual(201, created.status, created.data)
        uid = created.data['id']
        refused = self.request('POST', '/v1/accounts/%s/password' % uid,
                               {'new_password': 'abcd'}, token=token)
        self.assertEqual(422, refused.status)
        self.assertEqual('Password must be 5-1024 characters', refused.data['error']['message'])
        accepted = self.request('POST', '/v1/accounts/%s/password' % uid,
                                {'new_password': 'abcde'}, token=token)
        self.assertEqual(200, accepted.status, accepted.data)
        reset = self.request('POST', '/v1/accounts/%s/reset' % uid, token=token)
        self.assertEqual(201, reset.status, reset.data)
        short_redeem = self.request('POST', '/v1/accounts/%s/reset/redeem' % uid,
                                    {'reset_value': reset.data['reset_value'], 'new_password': 'abcd'})
        self.assertEqual(422, short_redeem.status)
        self.assertEqual('Password must be 5-1024 characters', short_redeem.data['error']['message'])
        ok_redeem = self.request('POST', '/v1/accounts/%s/reset/redeem' % uid,
                                 {'reset_value': reset.data['reset_value'], 'new_password': 'fghij'})
        self.assertEqual(200, ok_redeem.status, ok_redeem.data)
        reset = self.request('POST', '/v1/accounts/%s/reset' % uid, token=token)
        self.assertEqual(201, reset.status, reset.data)
        body_redeem = self.request('POST', '/v1/accounts/reset/redeem',
                                   {'identifier': 'ALEX', 'reset_value': reset.data['reset_value'],
                                    'new_password': 'body-route-password'})
        self.assertEqual(200, body_redeem.status, body_redeem.data)
        self.assertEqual(uid, body_redeem.data['id'])
        self.login('alex', 'body-route-password')

    def test_expired_session_and_logout(self):
        self.create_account(self.admin_token(), 'alex', 'alex-password-1')
        token, _, _ = self.login('alex', 'alex-password-1')
        self.assertEqual(200, self.request('GET', '/v1/projects', token=token).status)
        for session in self.store.state['sessions'].values():
            session['idle_expires'] = 0
        self.store.save()
        self.assertEqual(401, self.request('GET', '/v1/projects', token=token).status)

    def test_logout_returns_204_without_a_body(self):
        self.create_account(self.admin_token(), 'alex', 'alex-password-1')
        token, _, _ = self.login('alex', 'alex-password-1')
        response = self.request('DELETE', '/v1/sessions/current', token=token)
        self.assertEqual(204, response.status)
        self.assertEqual(b'', response.body)
        self.assertEqual(401, self.request('GET', '/v1/projects', token=token).status)

    def test_final_owner_safeguard_over_http(self):
        admin = self.admin_token()
        self.create_account(admin, 'alex', 'alex-password-1')
        self.create_account(admin, 'blair', 'blair-password-1')
        alex, _, alex_user = self.login('alex', 'alex-password-1')
        _, _, blair_user = self.login('blair', 'blair-password-1')
        project = self.create_project(alex, 'Alpha')
        self.assertEqual(403, self.request('DELETE', '/v1/projects/%s/members/%s'
                                           % (project, alex_user['id']), token=alex).status)
        self.assertEqual(403, self.request('PUT', '/v1/projects/%s/members/%s'
                                           % (project, blair_user['id']), {'role': 'owner'},
                                           token=alex).status)
        # Even a superuser cannot remove the final active owner.
        self.assertEqual(409, self.request('DELETE', '/v1/projects/%s/members/%s'
                                           % (project, alex_user['id']), token=admin).status)

    def test_audit_read_is_owner_only(self):
        admin = self.admin_token()
        self.create_account(admin, 'alex', 'alex-password-1')
        self.create_account(admin, 'blair', 'blair-password-1')
        alex = self.login('alex', 'alex-password-1')[0]
        blair, _, blair_user = self.login('blair', 'blair-password-1')
        project = self.create_project(alex, 'Alpha')
        self.request('PUT', '/v1/projects/%s/members/%s' % (project, blair_user['id']),
                     {'role': 'contributor'}, token=alex)
        self.assertEqual(200, self.request('GET', '/v1/projects/%s/audit' % project,
                                           token=alex).status)
        self.assertEqual(403, self.request('GET', '/v1/projects/%s/audit' % project,
                                           token=blair).status)

    # -- idempotency and uncertainty ------------------------------------------
    def test_idempotent_retry_does_not_duplicate(self):
        self.create_account(self.admin_token(), 'alex', 'alex-password-1')
        alex = self.login('alex', 'alex-password-1')[0]
        project = self.create_project(alex, 'Alpha')
        first = self.create_task(alex, project, 'first task', key='task-key-0001')
        self.assertEqual(201, first.status)
        second = self.create_task(alex, project, 'first task', key='task-key-0001')
        self.assertEqual(201, second.status)
        self.assertEqual(first.data['id'], second.data['id'])
        listing = self.request('GET', '/v1/projects/%s/tasks' % project, token=alex).data
        self.assertEqual(1, listing['total'])

    def test_idempotency_key_conflict_on_different_payload(self):
        self.create_account(self.admin_token(), 'alex', 'alex-password-1')
        alex = self.login('alex', 'alex-password-1')[0]
        project = self.create_project(alex, 'Alpha')
        self.create_task(alex, project, 'first task', key='task-key-0002')
        conflict = self.create_task(alex, project, 'different task', key='task-key-0002')
        self.assertEqual(409, conflict.status)
        self.assertEqual('conflict', conflict.data['error']['code'])

    def test_uncertain_write_reconciles_on_exact_retry(self):
        self.create_account(self.admin_token(), 'alex', 'alex-password-1')
        alex = self.login('alex', 'alex-password-1')[0]
        project = self.create_project(alex, 'Alpha')
        self.backend.fail_next('tasks.create')
        uncertain = self.create_task(alex, project, 'first task', key='task-key-0003')
        self.assertEqual(503, uncertain.status)
        self.assertEqual('uncertain', uncertain.data['error']['code'])
        retry = self.create_task(alex, project, 'first task', key='task-key-0003')
        self.assertEqual(201, retry.status, retry.data)
        listing = self.request('GET', '/v1/projects/%s/tasks' % project, token=alex).data
        self.assertEqual(1, listing['total'])
        self.assertEqual(retry.data['id'], listing['items'][0]['id'])

    def test_one_time_secrets_are_not_replayed(self):
        admin = self.admin_token()
        created = self.create_account(admin, 'alex', 'alex-password-1')
        alex = self.login('alex', 'alex-password-1')[0]
        project = self.create_project(alex, 'Alpha')
        issued = self.request('POST', '/v1/projects/%s/worker-credentials' % project,
                              {'label': 'worker'}, token=alex, key='cred-key-0001')
        self.assertEqual(201, issued.status)
        self.assertTrue(issued.data['credential']['secret'])
        replay = self.request('POST', '/v1/projects/%s/worker-credentials' % project,
                              {'label': 'worker'}, token=alex, key='cred-key-0001')
        self.assertEqual(200, replay.status, replay.data)
        self.assertNotIn('secret', replay.data['credential'])
        self.assertFalse(replay.data['secret_available'])
        self.assertEqual(1, len(self.store.state['credentials']))
        reset = self.request('POST', '/v1/accounts/%s/reset' % created, token=admin,
                             key='reset-key-0001')
        self.assertEqual(201, reset.status)
        self.assertTrue(reset.data['reset_value'])
        reset_replay = self.request('POST', '/v1/accounts/%s/reset' % created, token=admin,
                                    key='reset-key-0001')
        self.assertEqual(200, reset_replay.status)
        self.assertNotIn('reset_value', reset_replay.data)
        self.assertFalse(reset_replay.data['reset_value_available'])
        self.assertEqual(1, len(self.store.state['reset_tokens']))

    # -- bounded requests and clean errors ------------------------------------
    def test_unbounded_and_malformed_requests_are_rejected(self):
        self.create_account(self.admin_token(), 'alex', 'alex-password-1')
        alex = self.login('alex', 'alex-password-1')[0]
        project = self.create_project(alex, 'Alpha')
        bad_json = self.request('POST', '/v1/projects', '{not json', token=alex)
        self.assertEqual(422, bad_json.status)
        self.assertEqual('invalid_payload', bad_json.data['error']['code'])
        wrong_type = self.request('POST', '/v1/projects', 'name=Alpha', token=alex,
                                  content_type='text/plain')
        self.assertEqual(415, wrong_type.status)
        not_object = self.request('POST', '/v1/projects', '[1, 2]', token=alex)
        self.assertEqual(422, not_object.status)
        too_many = self.request('POST', '/v1/projects/%s/tasks' % project,
                                {'title': 'x',
                                 'attachments': [{'name': 'a.txt', 'content_base64': 'eA=='}
                                                 for _ in range(9)]}, token=alex)
        self.assertEqual(413, too_many.status)
        traversal = self.request('POST', '/v1/projects/%s/tasks' % project,
                                 {'title': 'x', 'attachments': [
                                     {'name': '../escape.txt', 'content_base64': 'eA=='}]},
                                 token=alex)
        self.assertEqual(422, traversal.status)
        media = self.request('POST', '/v1/projects/%s/tasks' % project,
                             {'title': 'x', 'attachments': [
                                 {'name': 'a.bin', 'media_type': 'application/octet-stream',
                                  'content_base64': 'eA=='}]}, token=alex)
        self.assertEqual(422, media.status)

    def test_pagination_cursor_round_trip_and_staleness(self):
        admin = self.admin_token()
        self.create_account(admin, 'alex', 'alex-password-1')
        alex = self.login('alex', 'alex-password-1')[0]
        project = self.create_project(alex, 'Alpha')
        for index in range(3):
            self.create_task(alex, project, 'task %d' % index)
        first = self.request('GET', '/v1/projects/%s/tasks?limit=2' % project, token=alex).data
        self.assertEqual(2, len(first['items']))
        self.assertEqual(3, first['total'])
        self.assertTrue(first['next_cursor'])
        second = self.request('GET', '/v1/projects/%s/tasks?limit=2&cursor=%s'
                              % (project, first['next_cursor']), token=alex).data
        self.assertEqual(1, len(second['items']))
        self.assertIsNone(second['next_cursor'])
        stale = self.request('GET', '/v1/projects/%s/tasks?limit=2&cursor=AAAA' % project,
                             token=alex)
        self.assertEqual(409, stale.status)
        # A cursor minted for one principal is not valid for another authorized one.
        foreign = self.request('GET', '/v1/projects/%s/tasks?limit=2&cursor=%s'
                               % (project, first['next_cursor']), token=admin)
        self.assertEqual(409, foreign.status)

    def test_reset_choice_is_superuser_only_and_replay_never_returns_secret(self):
        admin = self.admin_token()
        alex_id = self.create_account(admin, 'alex', 'alex-password-1')
        alex = self.login('alex', 'alex-password-1')[0]
        for target in (alex_id, self.admin_user['id']):
            for choice in (False, True):
                with self.subTest(target=target, choice=choice):
                    refused = self.request(
                        'POST', '/v1/accounts/%s/reset' % target,
                        {'revoke_agent_credentials_on_account_change': choice}, token=alex)
                    self.assertEqual(403, refused.status, refused.data)
                    self.assertNotIn('reset_value', refused.data)
        ordinary_principal = self.service.authenticate(alex)
        for choice in (False, True):
            with self.subTest(service=True, choice=choice):
                with self.assertRaises(http_auth.HttpError) as refused:
                    self.service.issue_reset(
                        ordinary_principal, alex_id,
                        revoke_agent_credentials_on_account_change=choice)
                self.assertEqual(403, refused.exception.status)
        self.assertEqual([], [record for record in self.store.state['reset_tokens'].values()
                              if record['user_id'] == alex_id])

        body = {'revoke_agent_credentials_on_account_change': True}
        issued = self.request('POST', '/v1/accounts/%s/reset' % alex_id, body,
                              token=admin, key='reset-choice-replay')
        self.assertEqual(201, issued.status, issued.data)
        secret = issued.data['reset_value']
        self.assertTrue(secret)
        self.assertIs(issued.data['revoke_agent_credentials_on_account_change'], True)
        record = self.store.state['reset_tokens'][http_auth.token_hash(secret)]
        self.assertIs(record['revoke_agent_credentials_on_account_change'], True)

        replay = self.request('POST', '/v1/accounts/%s/reset' % alex_id, body,
                              token=admin, key='reset-choice-replay')
        self.assertEqual(200, replay.status, replay.data)
        self.assertNotIn('reset_value', replay.data)
        self.assertIs(replay.data['reset_value_available'], False)
        self.assertNotIn(secret, replay.body.decode('utf-8'))
        self.assertIs(replay.data['revoke_agent_credentials_on_account_change'], True)
        self.assertEqual(1, len([item for item in self.store.state['reset_tokens'].values()
                                 if item['user_id'] == alex_id]))
        ordinary_replay = self.request('POST', '/v1/accounts/%s/reset' % alex_id, body,
                                       token=alex, key='reset-choice-replay')
        self.assertEqual(403, ordinary_replay.status, ordinary_replay.data)
        self.assertNotIn(secret, ordinary_replay.body.decode('utf-8'))

    def test_password_and_disable_previews_refresh_final_authority(self):
        admin = self.admin_token()
        alex_id = self.create_account(admin, 'alex', 'alex-password-1')
        alex = self.login('alex', 'alex-password-1')[0]
        password_before = self.store.state['users'][alex_id]['password']
        for current in ('wrong-password', None):
            with self.subTest(current=current):
                body = {'new_password': 'new-password-1', 'preview': True}
                if current is not None:
                    body['current_password'] = current
                refused = self.request('POST', '/v1/accounts/%s/password' % alex_id,
                                       body, token=alex)
                self.assertEqual(403, refused.status, refused.data)
                self.assertEqual('Current password is incorrect', refused.data['error']['message'])
                self.assertEqual(password_before, self.store.state['users'][alex_id]['password'])
        preview = self.request('POST', '/v1/accounts/%s/password' % alex_id,
                               {'current_password': 'alex-password-1',
                                'new_password': 'new-password-1', 'preview': True}, token=alex)
        self.assertEqual(200, preview.status, preview.data)
        self.assertIs(preview.data['preview'], True)
        self.assertEqual([], preview.data['agent_credentials'])
        self.assertEqual(password_before, self.store.state['users'][alex_id]['password'])
        admin_preview = self.request('POST', '/v1/accounts/%s/password' % alex_id,
                                     {'new_password': 'admin-preview-password', 'preview': True},
                                     token=admin)
        self.assertEqual(200, admin_preview.status, admin_preview.data)
        self.assertEqual(password_before, self.store.state['users'][alex_id]['password'])

        password_id = self.create_account(admin, 'password-revoked', 'password-revoked-1')
        password_token = self.login('password-revoked', 'password-revoked-1')[0]
        real_refresh = self.service._refresh_authority

        def revoke_password_session(principal, *args, **kwargs):
            if principal.via == 'session' and principal.user_id == password_id:
                self.service.state['sessions'][principal.session_hash]['revoked'] = True
            return real_refresh(principal, *args, **kwargs)

        with mock.patch.object(self.service, '_refresh_authority', side_effect=revoke_password_session):
            refused = self.request('POST', '/v1/accounts/%s/password' % password_id,
                                   {'current_password': 'password-revoked-1',
                                    'new_password': 'never-set-password', 'preview': True},
                                   token=password_token)
        self.assertEqual(401, refused.status, refused.data)
        self.assertTrue(http_auth.verify_password(
            self.store.state['users'][password_id]['password'], 'password-revoked-1'))

        disable_id = self.create_account(admin, 'disable-revoked', 'disable-revoked-1')
        disable_token = self.login('disable-revoked', 'disable-revoked-1')[0]

        def revoke_disable_session(principal, *args, **kwargs):
            if principal.via == 'session' and principal.user_id == disable_id:
                self.service.state['sessions'][principal.session_hash]['revoked'] = True
            return real_refresh(principal, *args, **kwargs)

        with mock.patch.object(self.service, '_refresh_authority', side_effect=revoke_disable_session):
            refused = self.request('POST', '/v1/accounts/%s/disable' % disable_id,
                                   {'preview': True}, token=disable_token)
        self.assertEqual(401, refused.status, refused.data)
        self.assertFalse(self.store.state['users'][disable_id]['disabled'])
        disable_preview = self.request('POST', '/v1/accounts/%s/disable' % disable_id,
                                       {'preview': True}, token=admin)
        self.assertEqual(200, disable_preview.status, disable_preview.data)
        self.assertFalse(self.store.state['users'][disable_id]['disabled'])

        project = self.create_project(alex, 'Alpha')
        final_owner = self.request('POST', '/v1/accounts/%s/disable' % alex_id,
                                   {'preview': True}, token=admin)
        self.assertEqual(409, final_owner.status, final_owner.data)
        self.assertEqual(project, final_owner.data['error']['detail']['project'])
        self.assertFalse(self.store.state['users'][alex_id]['disabled'])
        superuser = self.request('POST', '/v1/accounts/%s/disable' % self.admin_user['id'],
                                 {'preview': True}, token=admin)
        self.assertEqual(409, superuser.status, superuser.data)
        self.assertFalse(self.store.state['users'][self.admin_user['id']]['disabled'])

    def test_other_user_and_credential_principal_cannot_preview(self):
        admin = self.admin_token()
        alex_id = self.create_account(admin, 'alex', 'alex-password-1')
        self.create_account(admin, 'blair', 'blair-password-1')
        alex = self.login('alex', 'alex-password-1')[0]
        blair = self.login('blair', 'blair-password-1')[0]
        made = self.request('POST', '/v1/agents',
                            {'name': 'Preview authority', 'projects': [], 'scopes': ['read']},
                            token=alex)
        self.assertEqual(201, made.status, made.data)
        credential = made.data['credential']['secret']
        cid = made.data['credential']['id']
        password_before = self.store.state['users'][alex_id]['password']
        password_body = {'current_password': 'alex-password-1',
                         'new_password': 'new-password-1', 'preview': True}
        for label, token, expected in (('other-user', blair, 404),
                                       ('credential', credential, 403)):
            for operation, path, body in (
                    ('password', '/v1/accounts/%s/password' % alex_id, password_body),
                    ('disable', '/v1/accounts/%s/disable' % alex_id, {'preview': True})):
                with self.subTest(principal=label, operation=operation):
                    refused = self.request('POST', path, body, token=token)
                    self.assertEqual(expected, refused.status, refused.data)
                    self.assertNotIn('agent_credentials', refused.data)
                    self.assertEqual(password_before, self.store.state['users'][alex_id]['password'])
                    self.assertFalse(self.store.state['users'][alex_id]['disabled'])
                    self.assertFalse(self.store.state['credentials'][cid]['revoked'])
        own_password = self.request('POST', '/v1/accounts/%s/password' % alex_id,
                                    password_body, token=alex)
        self.assertEqual(200, own_password.status, own_password.data)
        own_disable = self.request('POST', '/v1/accounts/%s/disable' % alex_id,
                                   {'preview': True}, token=alex)
        self.assertEqual(200, own_disable.status, own_disable.data)
        self.assertEqual(password_before, self.store.state['users'][alex_id]['password'])
        self.assertFalse(self.store.state['users'][alex_id]['disabled'])


class SmallBodyCase(ServerHarness):
    max_body = 1024

    def test_configured_body_limit_is_enforced_with_clean_json(self):
        response = self.request('POST', '/v1/sessions',
                                {'username': ADMIN, 'password': 'x' * 4000})
        self.assertEqual(413, response.status)
        self.assertEqual('payload_too_large', response.data['error']['code'])


class FullFlowCase(ServerHarness):
    def test_worker_coordination_flow_over_http_only(self):
        """A fresh user completes the documented walkthrough without SSH or file access."""
        admin = self.admin_token()
        alex_id = self.create_account(admin, 'alex', 'alex-password-1')
        blair_id = self.create_account(admin, 'blair', 'blair-password-1')
        alex = self.login('alex', 'alex-password-1')[0]
        blair = self.login('blair', 'blair-password-1')[0]

        project = self.create_project(alex, 'Alpha')
        self.assertEqual(200, self.request('PUT', '/v1/projects/%s/members/%s'
                                           % (project, blair_id), {'role': 'contributor'},
                                           token=alex).status)
        self.assertEqual('contributor',
                         self.request('GET', '/v1/projects/%s' % project,
                                      token=blair).data['role'])

        task = self.create_task(alex, project, 'office API delivery').data
        issued = self.request('POST', '/v1/projects/%s/worker-credentials' % project,
                              {'label': 'ds-sub', 'actor': 'worker'}, token=alex).data
        secret = issued['credential']['secret']

        claimed = self.request('POST', '/v1/projects/%s/tasks/%s/claim' % (project, task['id']),
                               {'actor': 'worker/run-7'}, token=secret)
        self.assertEqual(200, claimed.status, claimed.data)
        self.assertEqual('worker/run-7', claimed.data['assignee'])

        checkpoint = self.request('POST', '/v1/projects/%s/tasks/%s/checkpoints'
                                  % (project, task['id']),
                                  {'previous': None, 'summary': 'implementation done',
                                   'open_items': []}, token=secret)
        self.assertEqual(201, checkpoint.status, checkpoint.data)

        contribution = self.request('POST', '/v1/projects/%s/tasks/%s/reviews'
                                    % (project, task['id']),
                                    {'operation': 'contribute', 'commit': COMMIT,
                                     'base_commit': BASE, 'bundle_sha256': BUNDLE,
                                     'summary': 'delivered on a branch plus bundle',
                                     'actor': 'worker/run-7'}, token=secret)
        self.assertEqual(201, contribution.status, contribution.data)

        brief = self.request('GET', '/v1/projects/%s/tasks/%s' % (project, task['id']),
                             token=alex).data
        self.assertEqual('awaiting-review', brief['review_state'])
        history = self.request('GET', '/v1/projects/%s/tasks/%s/history'
                               % (project, task['id']), token=blair).data
        self.assertTrue(history['items'])
        self.assertGreaterEqual(history['total'], 4)

        self.assertEqual(201, self.request('POST', '/v1/projects/%s/feedback' % project,
                                           {'text': 'reviewer note'}, token=alex).status)
        self.assertEqual(201, self.request('POST', '/v1/projects/%s/feedback' % project,
                                           {'text': 'worker note'}, token=secret).status)
        self.assertEqual(2, self.request('GET', '/v1/projects/%s/feedback' % project,
                                         token=blair).data['total'])

        approved = self.request('POST', '/v1/projects/%s/tasks/%s/reviews'
                                % (project, task['id']),
                                {'operation': 'approve', 'summary': 'accepted'}, token=alex)
        self.assertEqual(201, approved.status, approved.data)
        self.assertEqual('approved',
                         self.request('GET', '/v1/projects/%s/tasks/%s' % (project, task['id']),
                                      token=blair).data['review_state'])

        # Contributor cannot read audit or issue credentials; the owner can.
        self.assertEqual(403, self.request('GET', '/v1/projects/%s/audit' % project,
                                           token=blair).status)
        self.assertEqual(200, self.request('GET', '/v1/projects/%s/audit' % project,
                                           token=alex).status)
        self.assertEqual(403, self.request('POST', '/v1/projects/%s/worker-credentials'
                                           % project, {'label': 'x'}, token=blair).status)
        # Stable human identity and the credential's run attribution stay distinct.
        self.assertNotEqual(alex_id, blair_id)
        self.assertEqual(alex_id, self.request('GET', '/v1/projects/%s/tasks/%s'
                                               % (project, task['id']),
                                               token=alex).data['created_by'])


class TlsPolicyCase(unittest.TestCase):
    def test_plaintext_non_loopback_listener_is_refused(self):
        tmp = unique_dir('tls-')
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        store = Store(tmp / 'state.json')
        Service.bootstrap_superuser(store, ADMIN, ADMIN_PASSWORD)
        service = Service(store)
        backend = InProcessBackend(service)
        with self.assertRaises(ValueError):
            create_server(service, backend, host='0.0.0.0', port=0)
        server = create_server(service, backend, host='0.0.0.0', port=0,
                               allow_plaintext_non_loopback=True)
        server.server_close()


class RegularRuntimeReadTests(unittest.TestCase):
    def setUp(self):
        self.tmp = unique_dir('regular-runtime-')
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def bounded(self, call):
        import threading
        result = []
        def run():
            try:
                result.append((True, call()))
            except BaseException as error:
                result.append((False, error))
        worker = threading.Thread(target=run, daemon=True)
        worker.start()
        worker.join(3)
        self.assertFalse(worker.is_alive(), 'a runtime FIFO blocked the read')
        self.assertTrue(result)
        if result[0][0]:
            return result[0][1]
        raise result[0][1]

    def test_operator_warning_regular_missing_damaged_and_fifo(self):
        import http_service
        path = self.tmp / 'deployment.private.json'
        path.write_text(json.dumps({'operators': ['usr_0123456789abcdef']}), encoding='utf-8')
        self.assertEqual(len(http_service.operator_allowlist_warnings(self.tmp)), 1)
        real = self.tmp / 'deployment-real.json'
        path.rename(real)
        path.symlink_to(real.name)
        self.assertEqual(len(http_service.operator_allowlist_warnings(self.tmp)), 1)
        path.unlink()
        real.rename(path)
        path.unlink()
        self.assertEqual(http_service.operator_allowlist_warnings(self.tmp), [])
        path.write_text('{not json', encoding='utf-8')
        self.assertEqual(http_service.operator_allowlist_warnings(self.tmp), [])
        import os
        if not hasattr(os, 'mkfifo'):
            self.skipTest('FIFOs unavailable')
        path.unlink()
        os.mkfifo(path)
        self.assertEqual(self.bounded(
            lambda: http_service.operator_allowlist_warnings(self.tmp)), [])

    def test_read_only_state_listings_regular_missing_damaged_and_fifo(self):
        import contextlib
        import http_service
        import io
        import os
        path = self.tmp / 'state.json'
        cases = (('--list-unconfirmed-projects', 'projects'),
                 ('--list-dormant-grants', 'users'))
        for flag, key in cases:
            with self.subTest(flag=flag):
                path.write_text(json.dumps({key: {}}), encoding='utf-8')
                with contextlib.redirect_stdout(io.StringIO()):
                    self.assertEqual(http_service.main(['--state', str(path), flag]), 0)
                real = self.tmp / ('state-real-' + key + '.json')
                path.rename(real)
                path.symlink_to(real.name)
                with contextlib.redirect_stdout(io.StringIO()):
                    self.assertEqual(http_service.main(['--state', str(path), flag]), 0)
                path.unlink()
                real.rename(path)
                path.unlink()
                with self.assertRaises(SystemExit):
                    http_service.main(['--state', str(path), flag])
                path.write_text('{not json', encoding='utf-8')
                with self.assertRaises(ValueError):
                    http_service.main(['--state', str(path), flag])
        if not hasattr(os, 'mkfifo'):
            self.skipTest('FIFOs unavailable')
        path.unlink()
        os.mkfifo(path)
        with self.assertRaises(SystemExit):
            self.bounded(lambda: http_service.main(
                ['--state', str(path), '--list-unconfirmed-projects']))


if __name__ == '__main__':
    unittest.main()
