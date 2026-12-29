"""HTTP-boundary regression tests for the P1 findings on kittrial-5bb.19.

Round 1 (rev2, commit 6fb527a) covered one requested change per class:
``CanonicalEndpointCase``, ``CredentialAuthorityCase``, ``IdempotencyTargetCase``,
``FinalOwnerCase``, ``RevocationRaceCase``/``StoreDurabilityCase`` and
``DeploymentContractCase``.

Round 2 (rev3) adds a class per finding, each with the positive flow and the negative
case:

1. ``CanonicalProtocolCase``      -> real canonical argv/field sets and history paging
2. ``CanonicalLostResultCase``    -> one effect across commit-before-response/restart
3. ``CanonicalRevocationCase``    -> revocation committed first blocks the effect
4. ``LiveMembershipCase``         -> issuer demotion/removal narrows its credentials
5. ``IdempotencyAtomicityCase``   -> atomic reservation and a stable creation namespace
6. ``AttachmentLossCase``         -> evidence is never discarded behind a 201

Round 3 (rev4) adds a class per round-4 request, each with the negative and positive
case:

7. ``RequestAuthorityCase``       -> authority store/lock are launch configuration
8. ``OperationIdentityCase``      -> an operation identity is bound to its principal
9. ``ExceptionUncertaintyCase``   -> an exception after a possible write keeps the
                                     reservation and reports 124
10. ``JournalBoundsCase``         -> capacity fails closed, envelopes are bounded,
                                     only an explicit prune removes an identity
11. ``RealEndpointAuthorityCase`` -> the same boundary through the real ``endpoint.py``
                                     SSH/launch entry point (POSIX only)

Round 4 (rev5) adds a class per round-5 request, including the negative cases:

12. ``PreEffectValidationCase``      -> a refusal raised before the effect's first
                                       native write keeps rc=2 and releases the
                                       identity; one after a write stays 124
13. ``JournalRetentionCase``         -> expired receipts are reclaimed instead of
                                       locking a busy project out; an in-window retry
                                       replays and an expired retry is refused
14. ``SshPrincipalClaimCase``        -> an SSH request cannot assert another
                                       principal for the operation identity
15. ``PreEffectValidationHttpCase``  -> the canonical refusal is a clean HTTP client
                                       error again, not UncertainOutcome (503)
16. ``JournalRetentionHttpCase``     -> a full journal of expired receipts does not
                                       lock out authenticated HTTP writes
17. ``RealEndpointPreEffectCase``    -> the same release through real ``endpoint.py``
                                       (POSIX only)
18. ``JournalOperatorCommandCase``   -> ``admin.py journal`` inspect/reclaim/prune
                                       (POSIX only)

Round 5 (rev6) reworks the journal into one bounded, tombstoned policy and bounds the
HTTP result map, with a class per round-5 request:

19. ``JournalRetentionCase``         -> committed receipts are short-lived; reclaim and
                                       capacity pressure compact to tombstones that
                                       refuse a retry (never re-run); a jumped-forward
                                       clock cannot reclaim a live identity
20. ``JournalBoundsCase``            -> retention is by time only: an in-window receipt
                                       is never evicted by the byte or tombstone budget,
                                       tombstones never block a write, only a genuinely
                                       full live set fails closed, and the admin size
                                       report is accurate
21. ``ResultsBoundCase``             -> results and idempotency receipts live in the
                                       SQLite record store with time-only retention;
                                       ``http.json`` no longer carries them
22. ``JournalBackupCase``            -> the journal is captured by a consistent sqlite
                                       snapshot under the backup lock and restored by
                                       ``restore-new``

Round 6 (revision 12, kittrial-5bb.42) adds the monotone auth-expiry case class:

28. ``AuthExpiryMonotonicClockCase`` -> every auth expiry (session idle and absolute,
                                       worker credentials, reset values) is evaluated on
                                       ``max(now, persisted high_water)``: a forward jump
                                       expires early (fail closed) and a following
                                       backward step never revives an expired item,
                                       while normal expiry is unchanged

Round 7 (revision 13, kittrial-5bb.42 rev2) closes the two review items on that revision:

29. ``AuthExpiryMonotonicClockCase`` (extended) -> an item issued after a corrected
                                       forward jump still expires on its REAL lifetime:
                                       the raw issuance/last-use stamp is a second,
                                       independent expiry, so a pinned monotone floor no
                                       longer stretches a session idle/absolute,
                                       credential or reset lifetime (J = 8 d and 365 d),
                                       and the rev1 backward-step guarantee still holds
30. ``RecordStoreOperatorResetCase`` -> the record store's pinned monotone floor has an
                                       operator reset (``admin.py record-store
                                       --reset-high-water``) that keeps ``jump_credit``

Round 8 (revision 14, kittrial-5bb.45) closes the operator-CLI finding on that revision:

31. ``RecordStoreMissingPathCase`` -> ``admin.py record-store`` refuses a missing state
                                       document or record store instead of fabricating an
                                       empty sidecar and reporting success, creates nothing,
                                       and its inspection path reports the clock state
"""
import argparse
import http.client
import json
import os
import secrets
import shutil
import subprocess
import sys
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import admin
import http_authority
import http_service
from http_auth import (IDEMPOTENCY_TTL_SECONDS, RECORD_STORE_SUFFIX,
                       RESULT_RETENTION_SECONDS, HttpError, RecordStore, Service, Store,
                       now_iso, token_hash)
from http_authority import (AuthorityConfig, JOURNAL_COMMITTED_RETENTION_SECONDS,
                            JOURNAL_MAX_SKEW_SECONDS, JOURNAL_RETENTION_SECONDS,
                            JOURNAL_TOMBSTONE_LIMIT, LEGACY_JOURNAL_FILENAME,
                            MAX_ENVELOPE_BYTES, MAX_JOURNAL_BYTES,
                            JournalFull, NativeRunner, OperationJournal, PreEffectFailure,
                            is_mutating_invocation, journal_path, principal_key, run_guarded)
from http_service import (EndpointBackend, InProcessBackend, UncertainOutcome, build_backend,
                          create_server, result_is_stored, MAX_BODY_BYTES)
from http_client import Client, new_idempotency_key

TMP_ROOT = Path(os.environ.get('ORCHESTRA_TEST_TMP', str(ROOT / '.runtime' / 'test-tmp')))
ADMIN = 'root-admin'
ADMIN_PASSWORD = 'correct-horse-battery-staple'
COMMIT = 'a' * 40
BASE = 'b' * 40
BUNDLE = 'c' * 64
STUB = Path(__file__).resolve().parent / 'canonical_endpoint_stub.py'


def unique_dir(prefix):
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


class Harness(unittest.TestCase):
    trusted_proxies = ()

    def setUp(self):
        self.tmp = unique_dir('rev-')
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.store = Store(self.tmp / 'state.json')
        self.admin_user = Service.bootstrap_superuser(self.store, ADMIN, ADMIN_PASSWORD)
        self.service = Service(self.store)
        self.backend = self.make_backend()
        self._start_server(self.service, self.backend)
        # Stop whichever server is current when the test ends (kittrial-5bb.430): without it every test
        # left a listening socket and its serve_forever thread behind for the rest of the run. Registered
        # after the temporary directory, so it runs before that is removed and after the test's own
        # cleanups. `_stop_server` is idempotent, so a test that stops or restarts the server is unchanged.
        self.addCleanup(self._stop_server)

    def make_backend(self):
        return InProcessBackend(self.service)

    def _start_server(self, service, backend):
        self.httpd = create_server(service, backend, host='127.0.0.1', port=0,
                                   trusted_proxies=self.trusted_proxies,
                                   max_body=MAX_BODY_BYTES)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def _stop_server(self):
        try:
            self.httpd.shutdown()
            self.httpd.server_close()
            self.thread.join(timeout=5)
        except Exception:  # noqa: BLE001 - cleanup must stay idempotent
            pass

    def restart(self, service, backend):
        self._stop_server()
        self.service, self.backend, self.store = service, backend, service.store
        self._start_server(self.service, self.backend)

    def request(self, method, path, body=None, token=None, cookie=None, csrf=None,
                key=None, headers=None, content_type='application/json'):
        # 60 s, not 20 (1024v): on a shared host under another user's load (koopa at 70-110) the real-bd web
        # tests timed out at 20 s and a timed-out test left its draft for the next one on the class runtime.
        client = http.client.HTTPConnection('127.0.0.1', self.port, timeout=getattr(self, 'http_timeout', 60))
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

    def create_project(self, token, name, project_id=None):
        body = {'name': name}
        if project_id:
            body['project_id'] = project_id
        response = self.request('POST', '/v1/projects', body, token=token)
        self.assertEqual(201, response.status, response.data)
        return response.data['id']

    def create_task(self, token, project, title, key=None):
        return self.request('POST', '/v1/projects/%s/tasks' % project, {'title': title},
                            token=token, key=key)

    def issue_credential(self, token, project, **body):
        response = self.request('POST', '/v1/projects/%s/worker-credentials' % project,
                                body or {'label': 'worker'}, token=token)
        self.assertEqual(201, response.status, response.data)
        return response.data['credential']


# ---------------------------------------------------------------- 2. credential-authority
class CredentialAuthorityCase(Harness):
    def test_read_only_credential_never_inherits_issuer_authority(self):
        admin = self.admin_token()
        alex_id = self.create_account(admin, 'alex', 'alex-password-1')
        blair_id = self.create_account(admin, 'blair', 'blair-password-1')
        alex = self.login('alex', 'alex-password-1')[0]
        blair = self.login('blair', 'blair-password-1')[0]
        project = self.create_project(alex, 'Alpha')
        beta = self.create_project(blair, 'Beta')

        # Issued by a superuser, explicitly read-only. It must not gain global
        # administration from the issuer, and must not write anywhere.
        issued = self.issue_credential(admin, project, label='ro', scopes=['read'])
        secret, credential_id = issued['secret'], issued['id']

        denied = [
            ('POST', '/v1/accounts', {'username': 'mallory'}),
            ('GET', '/v1/accounts', None),
            ('POST', '/v1/accounts/%s/password' % alex_id, {'new_password': 'x' * 12}),
            ('POST', '/v1/accounts/%s/reset' % alex_id, None),
            ('POST', '/v1/accounts/%s/disable' % alex_id, None),
            ('POST', '/v1/projects', {'name': 'Gamma'}),
            ('POST', '/v1/projects/%s/archive' % project, None),
            ('PUT', '/v1/projects/%s/members/%s' % (project, blair_id), {'role': 'viewer'}),
            ('DELETE', '/v1/projects/%s/members/%s' % (project, blair_id), None),
            ('POST', '/v1/projects/%s/worker-credentials' % project, {'label': 'x'}),
            ('POST', '/v1/projects/%s/worker-credentials/%s/revoke'
             % (project, credential_id), None),
            ('GET', '/v1/projects/%s/audit' % project, None),
            ('POST', '/v1/projects/%s/tasks' % project, {'title': 'sneaky'}),
            ('POST', '/v1/projects/%s/feedback' % project, {'text': 'sneaky'}),
        ]
        for method, path, body in denied:
            response = self.request(method, path, body, token=secret)
            self.assertEqual(403, response.status, (method, path, response.data))

        # A read-only credential can read its own project, but not learn another one.
        self.assertEqual(200, self.request('GET', '/v1/projects/%s/tasks' % project,
                                           token=secret).status)
        self.assertEqual(404, self.request('GET', '/v1/projects/%s/tasks' % beta,
                                           token=secret).status)
        self.assertEqual(0, self.request('GET', '/v1/projects/%s/tasks' % project,
                                         token=secret).data['total'])

        # Revoking the credential takes immediate effect.
        self.assertEqual(204, self.request('POST', '/v1/projects/%s/worker-credentials/%s/revoke'
                                           % (project, credential_id), token=admin).status)
        self.assertEqual(401, self.request('GET', '/v1/projects/%s/tasks' % project,
                                           token=secret).status)

    def test_project_scoped_credential_cannot_cross_projects(self):
        admin = self.admin_token()
        self.create_account(admin, 'alex', 'alex-password-1')
        self.create_account(admin, 'blair', 'blair-password-1')
        alex = self.login('alex', 'alex-password-1')[0]
        blair = self.login('blair', 'blair-password-1')[0]
        alpha = self.create_project(alex, 'Alpha')
        beta = self.create_project(blair, 'Beta')
        issued = self.issue_credential(alex, alpha, label='writer',
                                       scopes=['tasks', 'checkpoints', 'reviews', 'feedback'])
        secret = issued['secret']
        # A credential scoped to another project must not even learn it exists.
        self.assertEqual(404, self.request('POST', '/v1/projects/%s/tasks' % beta,
                                           {'title': 'x'}, token=secret).status)
        self.assertEqual(404, self.request('GET', '/v1/projects/%s/tasks' % beta,
                                           token=secret).status)
        self.assertEqual(201, self.request('POST', '/v1/projects/%s/tasks' % alpha,
                                           {'title': 'ok'}, token=secret).status)


# ----------------------------------------------------------------- 3. idempotency-target
class IdempotencyTargetCase(Harness):
    def test_same_key_on_two_account_targets_does_not_collide(self):
        admin = self.admin_token()
        alex_id = self.create_account(admin, 'alex', 'alex-password-1')
        blair_id = self.create_account(admin, 'blair', 'blair-password-1')
        first = self.request('POST', '/v1/accounts/%s/disable' % alex_id, None,
                             token=admin, key='disable-key-0001')
        self.assertEqual(200, first.status, first.data)
        second = self.request('POST', '/v1/accounts/%s/disable' % blair_id, None,
                              token=admin, key='disable-key-0001')
        self.assertEqual(200, second.status, second.data)
        self.assertTrue(self.store.state['users'][blair_id]['disabled'])
        # An exact retry of the first target replays without error.
        retry = self.request('POST', '/v1/accounts/%s/disable' % alex_id, None,
                             token=admin, key='disable-key-0001')
        self.assertEqual(200, retry.status, retry.data)

    def test_same_key_on_two_member_targets_does_not_collide(self):
        admin = self.admin_token()
        alex_id = self.create_account(admin, 'alex', 'alex-password-1')
        blair_id = self.create_account(admin, 'blair', 'blair-password-1')
        project = self.create_project(admin, 'Alpha')
        self.assertEqual(200, self.request('PUT', '/v1/projects/%s/members/%s'
                                           % (project, alex_id), {'role': 'viewer'},
                                           token=admin, key='member-key-0001').status)
        self.assertEqual(200, self.request('PUT', '/v1/projects/%s/members/%s'
                                           % (project, blair_id), {'role': 'contributor'},
                                           token=admin, key='member-key-0001').status)
        members = self.store.state['memberships'][project]
        self.assertEqual('viewer', members[alex_id])
        self.assertEqual('contributor', members[blair_id])

    def test_conflicting_body_on_same_target_is_rejected(self):
        admin = self.admin_token()
        self.create_account(admin, 'alex', 'alex-password-1')
        alex = self.login('alex', 'alex-password-1')[0]
        project = self.create_project(alex, 'Alpha')
        self.assertEqual(201, self.create_task(alex, project, 'one',
                                               key='task-key-0009').status)
        conflict = self.create_task(alex, project, 'two', key='task-key-0009')
        self.assertEqual(409, conflict.status)
        self.assertEqual('conflict', conflict.data['error']['code'])


# ---------------------------------------------------------------------- 4. final-owner
class FinalOwnerCase(Harness):
    def test_final_owner_invariant_includes_superuser(self):
        admin = self.admin_token()
        self.create_account(admin, 'alex', 'alex-password-1')
        self.create_account(admin, 'blair', 'blair-password-1')
        alex, _, alex_user = self.login('alex', 'alex-password-1')
        _, _, blair_user = self.login('blair', 'blair-password-1')
        project = self.create_project(alex, 'Alpha')

        demote = self.request('PUT', '/v1/projects/%s/members/%s'
                              % (project, alex_user['id']), {'role': 'viewer'}, token=admin)
        self.assertEqual(409, demote.status, demote.data)
        disable = self.request('POST', '/v1/accounts/%s/disable' % alex_user['id'], None,
                               token=admin)
        self.assertEqual(409, disable.status, disable.data)
        remove = self.request('DELETE', '/v1/projects/%s/members/%s'
                              % (project, alex_user['id']), token=admin)
        self.assertEqual(409, remove.status, remove.data)
        # The project still has exactly one owner.
        self.assertEqual(1, sum(1 for role in self.store.state['memberships'][project].values()
                                if role == 'owner'))

        # Accepted recovery: install a second owner, then demote the first.
        self.assertEqual(200, self.request('PUT', '/v1/projects/%s/members/%s'
                                           % (project, blair_user['id']), {'role': 'owner'},
                                           token=admin).status)
        self.assertEqual(200, self.request('PUT', '/v1/projects/%s/members/%s'
                                           % (project, alex_user['id']), {'role': 'viewer'},
                                           token=admin).status)
        self.assertEqual(1, sum(1 for role in self.store.state['memberships'][project].values()
                                if role == 'owner'))


# ------------------------------------------------------------- 5. revocation-transaction
class PausingBackend(InProcessBackend):
    """Pause a canonical mutation at the call boundary, before any lock is taken."""

    def __init__(self, service):
        super().__init__(service)
        self.entered = threading.Event()
        self.proceed = threading.Event()
        self.pause_route = None

    def invoke(self, route, *args, **kwargs):
        if route == self.pause_route:
            self.entered.set()
            if not self.proceed.wait(timeout=20):
                raise RuntimeError('probe was never resumed')
        return super().invoke(route, *args, **kwargs)


class RevocationRaceCase(Harness):
    def make_backend(self):
        self.pausing = PausingBackend(self.service)
        return self.pausing

    def test_revocation_wins_over_an_in_flight_create(self):
        admin = self.admin_token()
        self.create_account(admin, 'alex', 'alex-password-1')
        alex = self.login('alex', 'alex-password-1')[0]
        project = self.create_project(alex, 'Alpha')
        issued = self.issue_credential(alex, project, label='worker',
                                       scopes=['tasks', 'checkpoints', 'reviews', 'feedback'])
        secret, credential_id = issued['secret'], issued['id']

        self.pausing.pause_route = 'tasks.create'
        self.pausing.entered.clear()
        self.pausing.proceed.clear()
        outcome = {}

        def create():
            outcome['response'] = self.create_task(secret, project, 'raced task',
                                                   key='race-key-0001')

        worker = threading.Thread(target=create)
        worker.start()
        self.assertTrue(self.pausing.entered.wait(timeout=15), 'create never reached the seam')
        # Revocation completes on another request while the create is paused.
        revoked = self.request('POST', '/v1/projects/%s/worker-credentials/%s/revoke'
                               % (project, credential_id), token=alex)
        self.assertEqual(204, revoked.status, revoked.body)
        self.pausing.proceed.set()
        worker.join(timeout=20)
        self.assertFalse(worker.is_alive())
        # The create must not succeed once revocation has committed.
        self.assertEqual(401, outcome['response'].status, outcome['response'].data)
        self.assertEqual(0, self.request('GET', '/v1/projects/%s/tasks' % project,
                                         token=alex).data['total'])

    def test_uncertain_outcome_is_durable_and_reconcilable(self):
        admin = self.admin_token()
        self.create_account(admin, 'alex', 'alex-password-1')
        alex = self.login('alex', 'alex-password-1')[0]
        project = self.create_project(alex, 'Alpha')
        self.backend.fail_next('tasks.create')
        first = self.create_task(alex, project, 'lost response', key='task-key-0010')
        self.assertEqual(503, first.status)
        retry = self.create_task(alex, project, 'lost response', key='task-key-0010')
        self.assertEqual(201, retry.status, retry.data)
        self.assertEqual(1, self.request('GET', '/v1/projects/%s/tasks' % project,
                                         token=alex).data['total'])


class StoreDurabilityCase(unittest.TestCase):
    def test_concurrent_saves_are_atomic_and_leave_no_temp(self):
        tmp = unique_dir('st-')
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        store = Store(tmp / 'state.json')
        Service.bootstrap_superuser(store, ADMIN, ADMIN_PASSWORD)
        errors = []

        def writer(number):
            try:
                for index in range(15):
                    with store.lock:
                        store.state['audit'].append({'writer': number, 'entry': index})
                        store.save()
            except Exception as error:  # noqa: BLE001 - surfaced by the assertion
                errors.append(error)

        threads = [threading.Thread(target=writer, args=(n,)) for n in range(6)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)
        self.assertFalse(errors, errors)
        reloaded = json.loads((tmp / 'state.json').read_text(encoding='utf-8'))
        self.assertGreaterEqual(len(reloaded['audit']), 1)
        self.assertEqual([], list(tmp.glob('*.tmp')))


# ------------------------------------------------------- 6. browser-deployment-contract
class DeploymentContractCase(Harness):
    trusted_proxies = ('127.0.0.1',)

    def test_trusted_proxy_https_sets_secure_cookie(self):
        self.create_account(self.admin_token(), 'alex', 'alex-password-1')
        response = self.request('POST', '/v1/sessions',
                                {'username': 'alex', 'password': 'alex-password-1'},
                                headers={'X-Forwarded-Proto': 'https'})
        self.assertEqual(201, response.status)
        cookies = response.set_cookies()
        self.assertTrue(cookies)
        self.assertIn('Secure', cookies[0])

    def test_owner_only_review_approval(self):
        admin = self.admin_token()
        self.create_account(admin, 'alex', 'alex-password-1')
        self.create_account(admin, 'blair', 'blair-password-1')
        alex = self.login('alex', 'alex-password-1')[0]
        blair, _, blair_user = self.login('blair', 'blair-password-1')
        project = self.create_project(alex, 'Alpha')
        self.assertEqual(200, self.request('PUT', '/v1/projects/%s/members/%s'
                                           % (project, blair_user['id']),
                                           {'role': 'contributor'}, token=alex).status)
        task = self.create_task(alex, project, 'delivery').data
        contribution = self.request('POST', '/v1/projects/%s/tasks/%s/reviews'
                                    % (project, task['id']),
                                    {'operation': 'contribute', 'commit': COMMIT,
                                     'base_commit': BASE, 'bundle_sha256': BUNDLE,
                                     'summary': 'delivered'}, token=blair)
        self.assertEqual(201, contribution.status, contribution.data)
        denied = self.request('POST', '/v1/projects/%s/tasks/%s/reviews'
                              % (project, task['id']),
                              {'operation': 'approve', 'summary': 'lgtm'}, token=blair)
        self.assertEqual(403, denied.status, denied.data)
        allowed = self.request('POST', '/v1/projects/%s/tasks/%s/reviews'
                               % (project, task['id']),
                               {'operation': 'approve', 'summary': 'lgtm'}, token=alex)
        self.assertEqual(201, allowed.status, allowed.data)

    def test_credential_can_never_approve(self):
        admin = self.admin_token()
        self.create_account(admin, 'alex', 'alex-password-1')
        alex = self.login('alex', 'alex-password-1')[0]
        project = self.create_project(alex, 'Alpha')
        task = self.create_task(alex, project, 'delivery').data
        issued = self.issue_credential(alex, project, label='worker',
                                       scopes=['tasks', 'checkpoints', 'reviews', 'feedback'])
        secret = issued['secret']
        self.assertEqual(201, self.request('POST', '/v1/projects/%s/tasks/%s/reviews'
                                           % (project, task['id']),
                                           {'operation': 'contribute', 'commit': COMMIT,
                                            'base_commit': BASE, 'bundle_sha256': BUNDLE,
                                            'summary': 'delivered'}, token=secret).status)
        denied = self.request('POST', '/v1/projects/%s/tasks/%s/reviews'
                              % (project, task['id']),
                              {'operation': 'approve', 'summary': 'lgtm'}, token=secret)
        self.assertEqual(403, denied.status, denied.data)

    def test_canonical_ids_with_hyphens_and_dots_route(self):
        admin = self.admin_token()
        self.create_account(admin, 'alex', 'alex-password-1')
        alex = self.login('alex', 'alex-password-1')[0]
        response = self.request('POST', '/v1/projects',
                                {'name': 'Alpha', 'project_id': 'alpha-5bb.19'}, token=alex)
        self.assertEqual(201, response.status, response.data)
        self.assertEqual(200, self.request('GET', '/v1/projects/alpha-5bb.19',
                                           token=alex).status)
        task = self.create_task(alex, 'alpha-5bb.19', 'named task').data
        self.assertEqual(200, self.request('GET', '/v1/projects/alpha-5bb.19/tasks/%s'
                                           % task['id'], token=alex).status)


class UntrustedProxyCase(Harness):
    trusted_proxies = ('10.9.9.9',)

    def test_forwarded_proto_from_an_untrusted_peer_is_ignored(self):
        self.create_account(self.admin_token(), 'alex', 'alex-password-1')
        response = self.request('POST', '/v1/sessions',
                                {'username': 'alex', 'password': 'alex-password-1'},
                                headers={'X-Forwarded-Proto': 'https'})
        self.assertEqual(201, response.status)
        cookies = response.set_cookies()
        self.assertTrue(cookies)
        self.assertNotIn('Secure', cookies[0])


class PlaintextLoopbackCase(Harness):
    trusted_proxies = ()

    def test_plaintext_loopback_cookie_is_not_marked_secure(self):
        self.create_account(self.admin_token(), 'alex', 'alex-password-1')
        response = self.request('POST', '/v1/sessions',
                                {'username': 'alex', 'password': 'alex-password-1'},
                                headers={'X-Forwarded-Proto': 'https'})
        cookies = response.set_cookies()
        self.assertTrue(cookies)
        self.assertNotIn('Secure', cookies[0])


# ------------------------------------------------------------------ 1. canonical-backend
class RegisteredProjects:
    """Endpoint-backend harnesses make projects the way the endpoint backend requires
    (kittrial-5bb.80): the canonical project is initialized on the host (what
    `admin.py add-project` leaves: projects/NAME/.beads/metadata.json), a superuser
    registers it, and the account that asked is added as an owner. The stub runs in its
    strict project mode, so an unregistered or uninitialized project fails exactly as
    endpoint.py fails it."""

    def setUp(self):
        from unittest.mock import patch
        environment = patch.dict(os.environ, {"STRICT_ENDPOINT_PROJECTS": "1"})
        environment.start()
        self.addCleanup(environment.stop)
        super().setUp()

    def initialize_canonical(self, project_id):
        beads = self.canonical_root / 'projects' / project_id / '.beads'
        beads.mkdir(parents=True, exist_ok=True)
        (beads / 'metadata.json').write_text('{}', encoding='utf-8')

    def create_project(self, token, name, project_id=None):
        import re
        if project_id is None:
            project_id = re.sub(r'[^a-z0-9]', '', name.lower())[:20] or 'project'
            if not project_id[0].isalpha():
                project_id = 'p' + project_id
            base, number = project_id, 1
            while (self.canonical_root / 'projects' / project_id).exists():
                number += 1
                project_id = '%s%d' % (base, number)
        self.initialize_canonical(project_id)
        admin = self.admin_token()
        response = self.request('POST', '/v1/projects', {'project_id': project_id, 'name': name}, token=admin)
        self.assertEqual(201, response.status, response.data)
        if token != admin:
            user = self.request('GET', '/v1/sessions/current', token=token).data['user']['id']
            added = self.request('PUT', '/v1/projects/%s/members/%s' % (project_id, user), {'role': 'owner'},
                                 token=admin)
            self.assertIn(added.status, (200, 201), added.data)
        return response.data['id']


class CanonicalEndpointCase(RegisteredProjects, Harness):
    def make_backend(self):
        self.canonical_root = self.tmp / 'canonical'
        return EndpointBackend(sys.executable, str(STUB), str(self.canonical_root),
                               service=self.service)

    def _setup_project(self):
        admin = self.admin_token()
        self.create_account(admin, 'alex', 'alex-password-1')
        alex = self.login('alex', 'alex-password-1')[0]
        return alex, self.create_project(alex, 'Alpha')

    def test_http_flows_through_the_canonical_process(self):
        alex, project = self._setup_project()
        created = self.create_task(alex, project, 'canonical task', key='canon-key-0001')
        self.assertEqual(201, created.status, created.data)
        task_id = created.data['id']
        self.assertIn('.', task_id)  # canonical ids carry a dot
        listed = self.request('GET', '/v1/projects/%s/tasks' % project, token=alex).data
        self.assertEqual(1, listed['total'])
        self.assertEqual(200, self.request('GET', '/v1/projects/%s/tasks/%s'
                                           % (project, task_id), token=alex).status)
        # The canonical file, not service memory, holds the record.
        canonical = json.loads((self.canonical_root / 'canonical.json').read_text())
        self.assertEqual(1, len(canonical['rows']))

    def test_uncertain_write_reconciles_after_a_restart(self):
        alex, project = self._setup_project()
        self.backend.fail_next('tasks.create')
        first = self.create_task(alex, project, 'canonical task', key='canon-key-0002')
        self.assertEqual(503, first.status)
        # Rebuild the service and backend from disk: the receipt is durable.
        store = Store(self.tmp / 'state.json')
        service = Service(store)
        backend = EndpointBackend(sys.executable, str(STUB), str(self.canonical_root),
                                  service=service)
        self.restart(service, backend)
        retry = self.create_task(alex, project, 'canonical task', key='canon-key-0002')
        self.assertEqual(201, retry.status, retry.data)
        canonical = json.loads((self.canonical_root / 'canonical.json').read_text())
        self.assertEqual(1, len(canonical['rows']))

    def test_feedback_fails_closed_until_the_canonical_stream_exists(self):
        alex, project = self._setup_project()
        response = self.request('POST', '/v1/projects/%s/feedback' % project,
                                {'text': 'note'}, token=alex)
        self.assertEqual(501, response.status, response.data)
        self.assertEqual('not_implemented', response.data['error']['code'])


class BackendSelectionCase(unittest.TestCase):
    def test_build_backend_selects_endpoint_then_inprocess(self):
        tmp = unique_dir('sel-')
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        store = Store(tmp / 'state.json')
        Service.bootstrap_superuser(store, ADMIN, ADMIN_PASSWORD)
        service = Service(store)
        args = argparse.Namespace(backend='endpoint', endpoint_python=sys.executable,
                                  endpoint=str(STUB), root=str(tmp / 'root'),
                                  actor_namespace='http', endpoint_timeout=30)
        self.assertIsInstance(build_backend(service, args), EndpointBackend)
        args.backend = 'inprocess'
        self.assertIsInstance(build_backend(service, args), InProcessBackend)


# ==================================================================== round 3
# The six round-3 P1 findings. Each has a reproduction and a regression assertion
# against the real HTTP surface, including the negative cases.

CONTRIBUTION = {'repository': 'https://example.invalid/repo.git', 'commit': COMMIT,
                'base_commit': BASE, 'summary': 'delivered', 'supersedes': None,
                'delivery': {'kind': 'bundle', 'path': 'koopa:/tmp/x.bundle',
                             'sha256': BUNDLE}}


class EndpointCase(RegisteredProjects, Harness):
    """Base for canonical-binding cases: the strict stub applies the real contract."""

    def make_backend(self):
        self.canonical_root = self.tmp / 'canonical'
        return EndpointBackend(sys.executable, str(STUB), str(self.canonical_root),
                               service=self.service)

    def canonical_rows(self):
        path = self.canonical_root / 'canonical.json'
        if not path.exists():
            return []
        return json.loads(path.read_text(encoding='utf-8'))['rows']

    def setup_project(self):
        admin = self.admin_token()
        self.create_account(admin, 'alex', 'alex-password-1')
        alex = self.login('alex', 'alex-password-1')[0]
        return alex, self.create_project(alex, 'Alpha')

    def contribute(self, token, project, task, previous=None, operation_id=None, key=None):
        body = dict(CONTRIBUTION)
        body.update({'operation': 'contribute', 'schema_version': 1,
                     'operation_id': operation_id or 'op-' + secrets.token_hex(6),
                     'previous': previous})
        return self.request('POST', '/v1/projects/%s/tasks/%s/reviews' % (project, task),
                            body, token=token, key=key)


class Task610DeliveryCase(EndpointCase):
    def setup_project(self):
        result = super().setup_project()
        (self.canonical_root / 'deployment.private.json').write_text(
            json.dumps({'review_workflow_writes': True}), encoding='utf-8')
        return result

    def _task(self, token, project, title):
        task_id = self.create_task(token, project, title).data['id']
        claimed = self.request('POST', '/v1/projects/%s/tasks/%s/claim' % (project, task_id),
                               {}, token=token)
        self.assertEqual(200, claimed.status, claimed.data)
        return task_id

    def _attachment(self, project, task, body):
        import hashlib
        import task_files
        digest = hashlib.sha256(body).hexdigest()
        root = self.canonical_root / project
        task_files.blob_path(root, digest, create=True).write_bytes(body)
        entry = {'schema_version': 1, 'task': task, 'sha256': digest,
                 'name': 'jjbp-xz6b-slice-b.bundle', 'bytes': len(body),
                 'media_type': task_files.OPAQUE, 'direction': 'from-worker', 'note': None,
                 'by': 'alex', 'at': '2026-11-28T00:00:00Z', 'record_comment': 'file-comment',
                 'withdrawn': None}
        task_files._write_entry(root, entry)
        return entry

    def _canonical_attachment_body(self, entry, body, operation_id):
        return {'operation': 'contribute', 'schema_version': 1,
                'operation_id': operation_id, 'previous': None, 'supersedes': None,
                'repository': 'https://example.org/team/repository.git',
                'commit': 'a' * 40, 'base_commit': 'b' * 40,
                'delivery': {'kind': 'bundle', 'attachment': entry['name'],
                             'sha256': entry['sha256'], 'bytes': len(body)},
                'summary': 'Canonical task-file attachment'}

    def test_reconstructed_raw_payload_names_missing_fields_and_canonical_attachment_is_accepted(self):
        alex, project = self.setup_project()
        task_id = self._task(alex, project, 'task 610 reconstructed payload')
        body = b'reconstructed bundle payload'
        entry = self._attachment(project, task_id, body)
        raw = {'operation': 'contribute',
               'repository': 'https://github.com/jamesjennens/office-platform-contract.git',
               'commit': 'b4e6ba03' + 'a' * 32, 'base_commit': '17a0e5a5' + 'b' * 32,
               'delivery': {'kind': 'bundle', 'attachment': entry['name'],
                            'sha256': entry['sha256'], 'bytes': len(body)},
               'summary': 'Synthetic task 610 reproduction'}
        response = self.request('POST', '/v1/projects/%s/tasks/%s/reviews' % (project, task_id),
                                raw, token=alex, key='task610-raw-exact')
        self.assertEqual(422, response.status, response.data)
        self.assertIn('Canonical review payload is missing fields: previous, supersedes',
                      json.dumps(response.data))
        canonical = dict(raw, schema_version=1, previous=None, supersedes=None)
        accepted = self.request('POST', '/v1/projects/%s/tasks/%s/reviews' % (project, task_id),
                                canonical, token=alex, key='task610-canonical-exact')
        self.assertEqual(201, accepted.status, accepted.data)
        row = next(row for row in self.canonical_rows() if row['id'] == task_id)
        stored = json.loads(row['comments'][-1]['text'].split('\n', 1)[1])
        self.assertEqual(canonical['delivery'], stored['delivery'])

    def test_bundle_path_repository_matrix_and_nested_branch_refusal(self):
        alex, project = self.setup_project()
        base = {'operation': 'contribute', 'schema_version': 1, 'previous': None,
                'repository': 'https://example.org/team/repository.git',
                'commit': 'a' * 40, 'base_commit': 'b' * 40, 'supersedes': None,
                'delivery': {'kind': 'bundle', 'path': 'scratch:/tmp/revision.bundle',
                             'sha256': 'c' * 64},
                'summary': 'Synthetic delivery shape check'}
        for name in ('branchless', 'github', 'private', 'bare-name', 'nested-branch', 'no-repository'):
            with self.subTest(name=name):
                body = json.loads(json.dumps(base))
                if name == 'github':
                    body['repository'] = 'https://github.com/jamesjennens/office-platform-contract.git'
                elif name == 'private':
                    body['repository'] = 'ssh://git.private.example/team/repository.git'
                elif name == 'bare-name':
                    body['repository'] = 'office-platform-contract'
                elif name == 'nested-branch':
                    body['delivery']['branch'] = 'worker/task-610'
                elif name == 'no-repository':
                    del body['repository']
                task_id = self._task(alex, project, 'task 610 ' + name)
                response = self.request('POST', '/v1/projects/%s/tasks/%s/reviews' % (project, task_id),
                                        body, token=alex, key='task610-' + name)
                if name in ('branchless', 'github', 'private', 'bare-name'):
                    self.assertEqual(201, response.status, (name, response.data))
                else:
                    self.assertEqual(422, response.status, (name, response.data))
                if name == 'nested-branch':
                    self.assertIn('Invalid bundle delivery fields: unknown field(s): branch',
                                  json.dumps(response.data))
                if name == 'no-repository':
                    self.assertIn('Canonical review payload is missing fields: repository',
                                  json.dumps(response.data))

    def test_attachment_write_is_refused_off_and_accepted_on_by_route(self):
        alex, project = self.setup_project()
        task_id = self._task(alex, project, 'task 610 write gate')
        body = b'gated bundle'
        entry = self._attachment(project, task_id, body)
        payload = self._canonical_attachment_body(entry, body, 'task610-route-gate')
        (self.canonical_root / 'deployment.private.json').write_text(
            json.dumps({'review_workflow_writes': False}), encoding='utf-8')
        route = '/v1/projects/%s/tasks/%s/reviews' % (project, task_id)
        refused = self.request('POST', route, payload, token=alex, key='task610-route-off')
        self.assertEqual(422, refused.status, refused.data)
        self.assertIn('contribute delivery attachment', json.dumps(refused.data))
        row = next(row for row in self.canonical_rows() if row['id'] == task_id)
        self.assertFalse(any('contribution-review-v1' in comment['text'] for comment in row['comments']))
        (self.canonical_root / 'deployment.private.json').write_text(
            json.dumps({'review_workflow_writes': True}), encoding='utf-8')
        accepted = self.request('POST', route, payload, token=alex, key='task610-route-on')
        self.assertEqual(201, accepted.status, accepted.data)

    def test_route_verifies_blob_digest_before_native_write(self):
        import task_files
        alex, project = self.setup_project()
        task_id = self._task(alex, project, 'task 610 route digest verification')
        body = b'abcdef'
        entry = self._attachment(project, task_id, body)
        root = self.canonical_root / project
        task_files.blob_path(root, entry['sha256']).write_bytes(b'Xbcdef')
        payload = self._canonical_attachment_body(entry, body, 'task610-route-tampered')
        response = self.request('POST', '/v1/projects/%s/tasks/%s/reviews' % (project, task_id),
                                payload, token=alex, key='task610-route-tampered')
        self.assertEqual(422, response.status, response.data)
        self.assertIn('Bundle attachment SHA256 does not match the stored task file',
                      json.dumps(response.data))
        row = next(row for row in self.canonical_rows() if row['id'] == task_id)
        self.assertFalse(any('contribution-review-v1' in comment['text'] for comment in row['comments']))


class Task610InProcessDeliveryCase(EndpointCase):
    def make_backend(self):
        self.canonical_root = self.tmp / 'canonical'
        backend = InProcessBackend(self.service)
        backend.files_root = self.tmp / 'in-process-files'
        return backend

    def in_process_body(self, task_id, digest, size):
        return {'operation': 'contribute', 'schema_version': 1, 'previous': None,
                'operation_id': 'task610-in-process-' + task_id,
                'supersedes': None, 'repository': 'example-repository',
                'commit': 'a' * 40, 'base_commit': 'b' * 40,
                'delivery': {'kind': 'bundle', 'attachment': 'revision.bundle',
                             'sha256': digest, 'bytes': size},
                'summary': 'in-process preservation'}

    def test_in_process_delivery_record_preserves_attachment_and_bytes(self):
        import hashlib
        import task_files
        alex, project = self.setup_project()
        task_id = self.create_task(alex, project, 'in-process attachment').data['id']
        claimed = self.request('POST', '/v1/projects/%s/tasks/%s/claim' % (project, task_id),
                               {}, token=alex)
        self.assertEqual(200, claimed.status, claimed.data)
        content = b'in-process bundle bytes'
        digest = hashlib.sha256(content).hexdigest()
        root = self.backend.files_project(project)
        blob = task_files.blob_path(root, digest, create=True)
        blob.write_bytes(content)
        entry = {'schema_version': 1, 'task': task_id, 'sha256': digest,
                 'name': 'revision.bundle', 'bytes': len(content),
                 'media_type': task_files.OPAQUE, 'direction': 'from-worker', 'note': None,
                 'by': 'alex', 'at': '2026-11-28T00:00:00Z', 'record_comment': 'file-comment',
                 'withdrawn': None}
        task_files._write_entry(root, entry)
        body = self.in_process_body(task_id, digest, len(content))
        route = '/v1/projects/%s/tasks/%s/reviews' % (project, task_id)
        response = self.request('POST', route, body, token=alex, key='task610-in-process')
        self.assertEqual(201, response.status, response.data)
        self.assertEqual(body['delivery'], self.backend.task_delivery_record(project, task_id)['delivery'])
        entry['withdrawn'] = {'by': 'alex', 'at': '2026-11-28T01:00:00Z'}
        task_files._write_entry(root, entry)
        blob.unlink()
        retry = self.request('POST', route, body, token=alex, key='task610-in-process-retry')
        self.assertEqual(201, retry.status, retry.data)
        self.assertTrue(retry.data['reconciled'])

    def test_in_process_attachment_must_be_a_live_verified_task_file(self):
        alex, project = self.setup_project()
        task_id = self.create_task(alex, project, 'in-process missing attachment').data['id']
        claimed = self.request('POST', '/v1/projects/%s/tasks/%s/claim' % (project, task_id),
                               {}, token=alex)
        self.assertEqual(200, claimed.status, claimed.data)
        body = self.in_process_body(task_id, 'c' * 64, 6)
        response = self.request('POST', '/v1/projects/%s/tasks/%s/reviews' % (project, task_id),
                                body, token=alex, key='task610-in-process-missing')
        self.assertEqual(422, response.status, response.data)
        self.assertIn('Bundle attachment is not a live task file of this task with the declared SHA256 and bytes',
                      json.dumps(response.data))
        self.assertEqual([], self.backend.state['contributions'][task_id])

    def test_in_process_contribution_keeps_the_idempotency_operation_id_default(self):
        alex, project = self.setup_project()
        task_id = self.create_task(alex, project, 'in-process operation id default').data['id']
        claimed = self.request('POST', '/v1/projects/%s/tasks/%s/claim' % (project, task_id),
                               {}, token=alex)
        self.assertEqual(200, claimed.status, claimed.data)
        body = self.in_process_body(task_id, 'c' * 64, 6)
        del body['operation_id']
        body['delivery'] = {'kind': 'bundle', 'path': 'host:/tmp/revision.bundle',
                            'sha256': 'c' * 64}
        response = self.request('POST', '/v1/projects/%s/tasks/%s/reviews' % (project, task_id),
                                body, token=alex, key='task610-in-process-operation-default')
        self.assertEqual(201, response.status, response.data)
        self.assertTrue(response.data['contribution']['id'])

    def test_in_process_bundle_delivery_uses_the_canonical_shape_rules(self):
        alex, project = self.setup_project()
        cases = [
            ('path-and-attachment', 'give exactly one of path or attachment'),
            ('nested-branch', 'unknown field(s): branch'),
            ('boolean-bytes', 'Invalid bundle bytes: expected a non-negative integer'),
            ('path-and-bytes', 'bytes is allowed only with attachment'),
        ]
        for name, message in cases:
            with self.subTest(name=name):
                task_id = self.create_task(alex, project, 'in-process ' + name).data['id']
                claimed = self.request('POST', '/v1/projects/%s/tasks/%s/claim' % (project, task_id),
                                       {}, token=alex)
                self.assertEqual(200, claimed.status, claimed.data)
                body = self.in_process_body(task_id, 'c' * 64, 6)
                if name == 'path-and-attachment':
                    body['delivery']['path'] = 'host:/tmp/revision.bundle'
                    del body['delivery']['bytes']
                elif name == 'nested-branch':
                    body['delivery']['branch'] = 'worker/task-610'
                elif name == 'boolean-bytes':
                    body['delivery']['bytes'] = True
                else:
                    body['delivery'] = {'kind': 'bundle', 'path': 'host:/tmp/revision.bundle',
                                        'sha256': 'c' * 64, 'bytes': 6}
                response = self.request('POST', '/v1/projects/%s/tasks/%s/reviews' % (project, task_id),
                                        body, token=alex, key='task610-in-process-' + name)
                self.assertEqual(422, response.status, response.data)
                self.assertIn(message, json.dumps(response.data))
                self.assertEqual([], self.backend.state['contributions'][task_id])


class CanonicalProtocolCase(EndpointCase):
    """1. canonical-protocol: argv, exact review fields, and history paging."""

    def test_create_with_description_and_review_and_history_use_the_real_contract(self):
        alex, project = self.setup_project()
        described = self.request('POST', '/v1/projects/%s/tasks' % project,
                                 {'title': 'described', 'description': 'evidence body'},
                                 token=alex)
        self.assertEqual(201, described.status, described.data)
        plain = self.create_task(alex, project, 'plain')
        self.assertEqual(201, plain.status, plain.data)
        task_id = plain.data['id']
        self.assertEqual(200, self.request('POST', '/v1/projects/%s/tasks/%s/claim'
                                           % (project, task_id), {}, token=alex).status)
        review = self.contribute(alex, project, task_id)
        self.assertEqual(201, review.status, review.data)
        self.assertIn('comment_id', review.data)
        # HTTP default page size (50) must not exceed the canonical history limit (20).
        history = self.request('GET', '/v1/projects/%s/tasks/%s/history?limit=50'
                               % (project, task_id), token=alex)
        self.assertEqual(200, history.status, history.data)
        self.assertTrue(history.data['items'])
        self.assertIn('activity_cursor', history.data)

    def test_complete_create_claim_checkpoint_contribute_approve_flow(self):
        alex, project = self.setup_project()
        task_id = self.create_task(alex, project, 'flow task').data['id']
        self.assertEqual(200, self.request('POST', '/v1/projects/%s/tasks/%s/claim'
                                           % (project, task_id), {}, token=alex).status)
        history = self.request('GET', '/v1/projects/%s/tasks/%s/history?limit=5'
                               % (project, task_id), token=alex).data
        checkpoint = self.request(
            'POST', '/v1/projects/%s/tasks/%s/checkpoints' % (project, task_id),
            {'schema_version': 1, 'previous': None,
             'activity_cursor': history['activity_cursor'], 'source_commit': COMMIT,
             'branch': 'contrib/test', 'intent': 'prove the canonical checkpoint',
             'acceptance': 'accepted by the canonical validator',
             'summary': 'checkpoint accepted', 'next_action': 'contribute',
             'open_items': [], 'resolved': []}, token=alex)
        self.assertEqual(201, checkpoint.status, checkpoint.data)
        review = self.contribute(alex, project, task_id)
        self.assertEqual(201, review.status, review.data)
        contribution_id = review.data.get('comment_id') or \
            (review.data.get('contribution') or {}).get('comment_id')
        self.assertTrue(contribution_id, review.data)
        approve = self.request(
            'POST', '/v1/projects/%s/tasks/%s/reviews' % (project, task_id),
            {'operation': 'approve', 'schema_version': 1, 'previous': contribution_id,
             'operation_id': 'op-' + secrets.token_hex(6),
             'contribution': contribution_id, 'summary': 'accepted'}, token=alex)
        self.assertEqual(201, approve.status, approve.data)

    def test_no_raw_file_flag_is_emitted_and_the_body_travels_as_an_attachment(self):
        alex, project = self.setup_project()
        principal = self.service.authenticate(alex)
        action, _, args, attachments = self.backend._command(
            'tasks.create', principal, project, {'title': 't', 'description': 'body'})
        self.assertEqual('bd', action)
        self.assertIn('@attachment:0', args)
        self.assertNotIn('--body-file', args)
        self.assertEqual('--body-file', attachments['0']['flag'])
        self.assertEqual('body', attachments['0']['text'])

    def test_review_body_is_exactly_the_canonical_field_set(self):
        from review_workflow import validate
        alex, project = self.setup_project()
        principal = self.service.authenticate(alex)
        for operation, extra in (('contribute', CONTRIBUTION),
                                 ('approve', {'contribution': 'c' * 20, 'summary': 'ok'})):
            payload = {'task_id': 'task-1', 'operation': operation, 'schema_version': 1,
                       'previous': None, 'operation_id': 'op-' + operation}
            payload.update(extra)
            _, _, args, attachments = self.backend._command(
                'reviews.add', principal, project, payload, 'f' * 64)
            body = json.loads(attachments['0']['text'])
            validate(body, 'task-1')  # raises if the field set or values are wrong
            self.assertEqual('task-1', body['task'])


class HttpNewReviewOperationsCase(EndpointCase):
    """kittrial-5bb.110 item 9: the HTTP review path carries the added operations.

    Before the follow-up, ``EndpointBackend.REVIEW_FIELDS`` knew only the pre-.94
    operations, so ``POST .../reviews`` with withdraw/request-review/resolve-item/
    decline-review was refused as an unknown operation and a request-changes
    ``summary`` was silently dropped. The new states were unreachable over HTTP.
    """

    def canonical_body(self, principal, project, operation, **extra):
        payload = {'task_id': 'task-1', 'operation': operation, 'schema_version': 1,
                   'operation_id': 'op-' + operation, 'previous': None}
        payload.update(extra)
        _, _, args, attachments = self.backend._command(
            'reviews.add', principal, project, payload, 'f' * 64)
        self.assertEqual(['task-1', '@attachment:0'], args)
        return json.loads(attachments['0']['text'])

    def test_every_new_operation_and_additive_field_builds_a_valid_body(self):
        from review_workflow import validate
        alex, project = self.setup_project()
        principal = self.service.authenticate(alex)
        cid, rid = 'c' * 20, 'r' * 20
        cases = [
            ('withdraw', {'contribution': cid, 'reason': 'Re-scoped'}),
            ('request-review', {'contribution': cid, 'reviewer': 'blair@host'}),
            ('resolve-item', {'contribution': cid, 'request': rid, 'item': 'fix',
                              'reason': 'Handled'}),
            ('decline-review', {'contribution': cid, 'request': rid, 'reason': 'Out'}),
        ]
        for operation, extra in cases:
            with self.subTest(operation=operation):
                body = self.canonical_body(principal, project, operation, **extra)
                validate(body, 'task-1')          # raises if the operation/fields are wrong
                self.assertEqual(operation, body['operation'])
        # The additive fields must survive the hop, not only the new operations.
        body = self.canonical_body(principal, project, 'request-changes', contribution=cid,
                                   summary='Why', items=[{'id': 'fix', 'text': 'Fix',
                                                          'severity': 'note'}])
        validate(body, 'task-1')
        self.assertEqual('Why', body['summary'])
        body = self.canonical_body(principal, project, 'request-review', contribution=cid,
                                   reviewer='blair', summary='Please look')
        validate(body, 'task-1')
        self.assertEqual('Please look', body['summary'])
        body = self.canonical_body(principal, project, 'withdraw', contribution=cid,
                                   reason='x', disposition='superseded')
        validate(body, 'task-1')
        self.assertEqual('superseded', body['disposition'])

    def test_withdraw_round_trips_over_http_when_the_switch_is_on(self):
        alex, project = self.setup_project()
        task_id = self.create_task(alex, project, 'withdraw over http').data['id']
        self.assertEqual(200, self.request('POST', '/v1/projects/%s/tasks/%s/claim'
                                           % (project, task_id), {}, token=alex).status)
        review = self.contribute(alex, project, task_id)
        self.assertEqual(201, review.status, review.data)
        contribution_id = review.data.get('comment_id') or \
            (review.data.get('contribution') or {}).get('comment_id')
        # The per-installation switch is deployment configuration the canonical
        # endpoint reads; without it the write is refused before the new state exists.
        (self.canonical_root / 'deployment.private.json').write_text(
            json.dumps({'operators': [], 'review_workflow_writes': True}), encoding='utf-8')
        withdrawn = self.request(
            'POST', '/v1/projects/%s/tasks/%s/reviews' % (project, task_id),
            {'operation': 'withdraw', 'schema_version': 1, 'previous': contribution_id,
             'operation_id': 'op-' + secrets.token_hex(6),
             'contribution': contribution_id, 'reason': 'Re-scoped'}, token=alex)
        self.assertEqual(201, withdrawn.status, withdrawn.data)
        self.assertEqual('withdrawn', withdrawn.data.get('review_state'))

    def test_withdraw_is_refused_over_http_when_the_switch_is_off(self):
        alex, project = self.setup_project()
        task_id = self.create_task(alex, project, 'switch off over http').data['id']
        self.assertEqual(200, self.request('POST', '/v1/projects/%s/tasks/%s/claim'
                                           % (project, task_id), {}, token=alex).status)
        review = self.contribute(alex, project, task_id)
        contribution_id = review.data.get('comment_id') or \
            (review.data.get('contribution') or {}).get('comment_id')
        denied = self.request(
            'POST', '/v1/projects/%s/tasks/%s/reviews' % (project, task_id),
            {'operation': 'withdraw', 'schema_version': 1, 'previous': contribution_id,
             'operation_id': 'op-' + secrets.token_hex(6),
             'contribution': contribution_id, 'reason': 'Re-scoped'}, token=alex)
        self.assertEqual(422, denied.status, denied.data)
        self.assertIn('review_workflow_writes off', json.dumps(denied.data))

    def test_named_review_and_lane_deferral_require_their_switches_over_http(self):
        from http_auth import now_iso

        token, project = self.setup_project()
        task = self.create_task(token, project, 'Staged move fields').data['id']
        path = '/v1/projects/%s/tasks/%s' % (project, task)
        self.assertEqual(200, self.request('POST', path + '/claim', {}, token=token).status)
        contribution = self.contribute(token, project, task)
        self.assertEqual(201, contribution.status, contribution.data)
        cid = contribution.data.get('comment_id') or contribution.data['contribution']['comment_id']
        actor = self.request('GET', path, token=token).data['assignee']
        due = now_iso(time.time() + 300)
        verdict = {'operation': 'request-changes', 'previous': cid, 'operation_id': 'op-named-verdict',
                   'contribution': cid, 'items': [{'id': 'fix', 'text': 'Fix.'}],
                   'next_actor_id': actor, 'due_at': due}
        denied = self.request('POST', path + '/reviews', verdict, token=token)
        self.assertEqual(422, denied.status, denied.data)
        self.assertIn('review_workflow_writes off', json.dumps(denied.data))
        marker = self.canonical_root / 'deployment.private.json'
        marker.write_text(json.dumps({'operators': [], 'review_workflow_writes': True}), encoding='utf-8')
        allowed = self.request('POST', path + '/reviews', verdict, token=token)
        self.assertEqual(201, allowed.status, allowed.data)

        history = self.request('GET', path + '/history', token=token).data
        checkpoint = {'previous': None, 'summary': 'Test checkpoint.', 'intent': 'Keep context.',
                      'acceptance': 'Checks pass.', 'next_action': 'Resume when due.',
                      'activity_cursor': history['activity_cursor'],
                      'lane_state': {'schema_version': 1, 'task': task, 'state': 'working',
                                     'not_before': due, 'defer_reason': 'Build window.'}}
        denied = self.request('POST', path + '/checkpoints', checkpoint, token=token)
        self.assertEqual(422, denied.status, denied.data)
        self.assertIn('lane_state_defer_writes is off', json.dumps(denied.data))
        marker.write_text(json.dumps({'operators': [], 'review_workflow_writes': True,
                                      'lane_state_defer_writes': True}), encoding='utf-8')
        allowed = self.request('POST', path + '/checkpoints', checkpoint, token=token)
        self.assertEqual(201, allowed.status, allowed.data)

    def test_brief_and_queue_expose_the_withdrawn_state(self):
        alex, project = self.setup_project()
        task_id = self.create_task(alex, project, 'withdrawn reads').data['id']
        self.assertEqual(200, self.request('POST', '/v1/projects/%s/tasks/%s/claim'
                                           % (project, task_id), {}, token=alex).status)
        review = self.contribute(alex, project, task_id)
        contribution_id = review.data.get('comment_id') or \
            (review.data.get('contribution') or {}).get('comment_id')
        (self.canonical_root / 'deployment.private.json').write_text(
            json.dumps({'operators': [], 'review_workflow_writes': True}), encoding='utf-8')
        withdrawn = self.request(
            'POST', '/v1/projects/%s/tasks/%s/reviews' % (project, task_id),
            {'operation': 'withdraw', 'schema_version': 1, 'previous': contribution_id,
             'operation_id': 'op-' + secrets.token_hex(6),
             'contribution': contribution_id, 'reason': 'Re-scoped'}, token=alex)
        self.assertEqual(201, withdrawn.status, withdrawn.data)
        # The brief carries the withdrawal record, not just the state string.
        brief = self.request('GET', '/v1/projects/%s/tasks/%s/brief'
                             % (project, task_id), token=alex)
        self.assertEqual(200, brief.status, brief.data)
        self.assertEqual('withdrawn', brief.data['review']['state'])
        self.assertEqual('withdrawn', brief.data['review']['withdrawal']['disposition'])
        self.assertEqual('Re-scoped', brief.data['review']['withdrawal']['reason'])
        # The queue accepts the new state as a filter instead of hiding it.
        queue = self.request('GET', '/v1/projects/%s/queue?state=withdrawn' % project, token=alex)
        self.assertEqual(200, queue.status, queue.data)
        self.assertEqual([task_id], [item['id'] for item in queue.data['items']])


class NamedVerdictRetryCase(unittest.TestCase):
    def test_operation_id_retries_compare_both_named_move_fields(self):
        from types import SimpleNamespace
        from unittest.mock import Mock
        from http_auth import now_iso
        import http_service

        expiry = now_iso(time.time() + 300)
        for operation in ('request-changes', 'approve'):
            with self.subTest(operation=operation):
                backend = http_service.InProcessBackend(SimpleNamespace(state={'canonical': {}}))
                task = {'id': 'task-1', 'version': 2, 'assignee': 'holder'}
                payload = {'task_id': task['id'], 'operation': operation, 'operation_id': 'verdict-1',
                           'contribution': 'contribution-1', 'summary': 'Reviewed.',
                           'next_actor_id': 'holder' if operation == 'request-changes' else 'reviewer',
                           'due_at': expiry}
                stored = dict(payload, kind=operation, actor='reviewer', id='review-1',
                              contribution_id=payload['contribution'])
                if operation == 'request-changes':
                    stored['items'] = payload['items'] = [{'id': 'fix', 'text': 'Fix.'}]
                backend.state['contributions'] = {task['id']: [
                    {'kind': 'contribution', 'id': payload['contribution']}, stored,
                ]}
                backend._task = Mock(return_value=task)
                backend._standards_store = Mock()
                backend._standards_store.return_value.inspect_register_raw.return_value = ('active', None, None)
                principal = SimpleNamespace(actor='reviewer')
                with unittest.mock.patch('review_standards.read_signoff_for_contribution', return_value=None):
                    exact = backend._review_add(principal, 'project', payload)
                    self.assertEqual(stored, exact['review'])
                    for key, other in (('next_actor_id', 'other'), ('due_at', now_iso(time.time() + 600))):
                        without = {name: value for name, value in payload.items() if name != key}
                        for changed in (without, dict(payload, **{key: other})):
                            with self.subTest(field=key), self.assertRaisesRegex(
                                    http_service.HttpError, 'different payload or actor'):
                                backend._review_add(principal, 'project', changed)

    def test_in_process_named_verdict_requires_opt_in_and_reconciles_without_standards(self):
        from types import SimpleNamespace
        from unittest.mock import Mock
        from http_auth import now_iso
        import http_service

        backend = http_service.InProcessBackend(SimpleNamespace(state={'canonical': {}}, _now=time.time))
        task = {'id': 'task-1', 'version': 1, 'assignee': 'holder'}
        contribution = {'kind': 'contribution', 'id': 'contribution-1'}
        backend.state['contributions'] = {task['id']: [contribution]}
        backend._task = Mock(return_value=task)
        backend._event = Mock()
        principal = SimpleNamespace(actor='reviewer')
        verdict = {'task_id': task['id'], 'operation': 'approve', 'operation_id': 'approve-1',
                   'contribution': contribution['id'], 'summary': 'Reviewed.',
                   'due_at': now_iso(time.time() + 300)}
        with self.assertRaisesRegex(http_service.HttpError, 'review_workflow_writes off'):
            backend._review_add(principal, 'project', verdict)
        self.assertEqual([contribution], backend.state['contributions'][task['id']])
        backend.review_workflow_writes = True
        sent = backend._review_add(principal, 'project', verdict)
        backend.review_workflow_writes = False
        retry = backend._review_add(principal, 'project', verdict)
        self.assertEqual(sent['review'], retry['review'])
        with self.assertRaisesRegex(http_service.HttpError, 'different payload or actor'):
            backend._review_add(principal, 'project', dict(verdict, due_at=now_iso(time.time() + 600)))


class HttpClientEveryReviewOperationCase(EndpointCase):
    """kittrial-5bb.110 items 1 and 2 end to end through the kit's own HTTP client.

    Every legacy and new review operation is driven through ``http_client.Client``
    against the running service and the real canonical writer. The pre-fix tip sent
    every optional field as null, so the service forwarded ``"summary": null`` and the
    canonical writer refused a legacy request-changes (and a request-review) with
    "summary: expected text"; a client withdraw sent ``"disposition": null``, which the
    writer accepted and the task then read ``review_state: None``.
    """

    def client(self, token):
        return Client('http://127.0.0.1:%d' % self.port).use_credential(token)

    def members(self):
        alex, project = self.setup_project()
        admin = self.admin_token()
        blair_id = self.create_account(admin, 'blair', 'blair-password-1')
        self.assertEqual(200, self.request('PUT', '/v1/projects/%s/members/%s'
                                           % (project, blair_id), {'role': 'owner'},
                                           token=admin).status)
        blair = self.login('blair', 'blair-password-1')[0]
        # A session acts as its stable user id, which is the label the canonical write
        # records; name the reviewer with it so the named-reviewer rules match.
        return alex, blair, self.service.authenticate(blair).actor, project

    def switch_on(self):
        (self.canonical_root / 'deployment.private.json').write_text(
            json.dumps({'operators': [], 'review_workflow_writes': True}), encoding='utf-8')

    def brief(self, project, task, token):
        response = self.request('GET', '/v1/projects/%s/tasks/%s/brief' % (project, task),
                                token=token)
        self.assertEqual(200, response.status, response.data)
        return response.data

    def test_every_legacy_and_new_operation_through_the_client(self):
        alex, blair, blair_actor, project = self.members()
        task = self.create_task(alex, project, 'client operations').data['id']
        self.assertEqual(200, self.request('POST', '/v1/projects/%s/tasks/%s/claim'
                                           % (project, task), {}, token=alex).status)
        self.switch_on()
        owner, reviewer = self.client(alex), self.client(blair)

        # 1. contribute (legacy). The client sends supersedes/previous as null, which the
        #    canonical operation requires to be PRESENT.
        made = owner.add_review(project, task, 'contribute', commit=COMMIT, base_commit=BASE,
                                repository='https://example.invalid/repo.git',
                                summary='delivered',
                                delivery={'kind': 'bundle', 'path': 'koopa:/tmp/x.bundle',
                                          'sha256': BUNDLE}, key=new_idempotency_key())
        contribution = made.get('comment_id') or \
            (made.get('contribution') or {}).get('comment_id')
        self.assertTrue(contribution, made)
        self.assertEqual('awaiting-review', made.get('review_state'))

        # 2. request-changes (legacy) with NO summary: the client sends no summary key at
        #    all after the fix, and the service no longer forwards a null one.
        asked = reviewer.add_review(project, task, 'request-changes', previous=contribution,
                                    contribution=contribution,
                                    items=[{'id': 'fix-1', 'text': 'Fix the empty page'},
                                           {'id': 'fix-2', 'text': 'Also cover the error'}],
                                    key=new_idempotency_key())
        self.assertEqual('changes-requested', asked.get('review_state'))
        pending = self.brief(project, task, alex)['review']['requests']
        by_item = {entry['id']: entry['request'] for entry in pending}
        self.assertEqual({'fix-1', 'fix-2'}, set(by_item))

        # 3. resolve-item (new) by its requester, disposition unset.
        resolved = reviewer.add_review(project, task, 'resolve-item',
                                       previous=asked['comment_id'],
                                       contribution=contribution,
                                       request=by_item['fix-1'], item='fix-1', reason='Handled',
                                       key=new_idempotency_key())
        self.assertEqual('changes-requested', resolved.get('review_state'))

        # 4. request-review (new) with NO summary.
        asked_review = owner.add_review(project, task, 'request-review',
                                        previous=resolved['comment_id'],
                                        contribution=contribution, reviewer=blair_actor,
                                        key=new_idempotency_key())
        self.assertEqual('changes-requested', asked_review.get('review_state'))
        open_requests = self.brief(project, task, alex)['review']['pending_review_requests']
        self.assertEqual(1, len(open_requests))
        self.assertEqual(blair_actor, open_requests[0]['reviewer'])

        # 5. decline-review (new) by the named reviewer.
        declined = reviewer.add_review(project, task, 'decline-review',
                                       previous=asked_review['comment_id'],
                                       contribution=contribution,
                                       request=open_requests[0]['request'], reason='Out',
                                       key=new_idempotency_key())
        self.assertEqual('changes-requested', declined.get('review_state'))
        self.assertEqual([], self.brief(project, task, alex)['review']['pending_review_requests'])

        # 6. respond (legacy) by the assignee, resolving the remaining item.
        responded = owner.add_review(project, task, 'respond',
                                     previous=declined['comment_id'],
                                     contribution=contribution,
                                     resolutions=[{'request': by_item['fix-2'], 'item': 'fix-2',
                                                   'reason': 'Covered', 'evidence': 'revision 1'}],
                                     key=new_idempotency_key())
        self.assertEqual('awaiting-review', responded.get('review_state'))

        # 7. recommend (legacy, kittrial-5bb.115) by a reviewer who is neither author nor
        #    assignee. It is a record BESIDE the chain, so it takes no `previous`.
        recommended = reviewer.recommend(project, task, contribution, COMMIT,
                                         'approve', 'Checked the render path',
                                         items=[], key=new_idempotency_key())
        self.assertTrue(recommended)
        brief = self.brief(project, task, alex)['review']
        self.assertEqual('approve', brief['recommendation']['verdict'])
        self.assertEqual(responded['comment_id'], brief['latest_id'])

        # 8. approve (legacy).
        approved = owner.add_review(project, task, 'approve',
                                    previous=responded['comment_id'],
                                    contribution=contribution, summary='Accepted',
                                    key=new_idempotency_key())
        self.assertEqual('awaiting-integration', approved.get('review_state'))

        # 9. withdraw (new) with NO disposition. Before the fix the service forwarded
        #    "disposition": null and the task read review_state None.
        withdrawn = owner.add_review(project, task, 'withdraw',
                                     previous=approved['comment_id'],
                                     contribution=contribution, reason='Re-scoped',
                                     key=new_idempotency_key())
        self.assertEqual('withdrawn', withdrawn.get('review_state'))
        self.assertEqual('withdrawn',
                         self.brief(project, task, alex)['review']['withdrawal']['disposition'])

    def test_a_null_optional_field_is_treated_as_absent_not_refused(self):
        alex, project = self.setup_project()
        task = self.create_task(alex, project, 'null optional').data['id']
        self.assertEqual(200, self.request('POST', '/v1/projects/%s/tasks/%s/claim'
                                           % (project, task), {}, token=alex).status)
        made = self.request('POST', '/v1/projects/%s/tasks/%s/reviews' % (project, task),
                            dict(CONTRIBUTION, operation='contribute', schema_version=1,
                                 operation_id='op-null-1', previous=None), token=alex)
        self.assertEqual(201, made.status, made.data)
        contribution = made.data.get('comment_id') or \
            (made.data.get('contribution') or {}).get('comment_id')
        # The exact legacy payload the kit's client used to send: every optional field
        # present and null, summary included.
        body = {'operation': 'request-changes', 'schema_version': 1, 'operation_id': 'op-null-2',
                'previous': contribution, 'contribution': contribution, 'summary': None,
                'items': [{'id': 'fix-1', 'text': 'Fix'}]}
        asked = self.request('POST', '/v1/projects/%s/tasks/%s/reviews' % (project, task),
                             body, token=alex)
        self.assertEqual(201, asked.status, asked.data)
        self.assertEqual('changes-requested', asked.data['review_state'])

    def test_a_null_disposition_over_http_reads_as_withdrawn(self):
        alex, project = self.setup_project()
        task = self.create_task(alex, project, 'null disposition').data['id']
        self.assertEqual(200, self.request('POST', '/v1/projects/%s/tasks/%s/claim'
                                           % (project, task), {}, token=alex).status)
        made = self.request('POST', '/v1/projects/%s/tasks/%s/reviews' % (project, task),
                            dict(CONTRIBUTION, operation='contribute', schema_version=1,
                                 operation_id='op-nd-1', previous=None), token=alex)
        contribution = made.data.get('comment_id') or \
            (made.data.get('contribution') or {}).get('comment_id')
        (self.canonical_root / 'deployment.private.json').write_text(
            json.dumps({'operators': [], 'review_workflow_writes': True}), encoding='utf-8')
        withdrawn = self.request(
            'POST', '/v1/projects/%s/tasks/%s/reviews' % (project, task),
            {'operation': 'withdraw', 'schema_version': 1, 'previous': contribution,
             'operation_id': 'op-nd-2', 'contribution': contribution, 'reason': 'Re-scoped',
             'disposition': None}, token=alex)
        self.assertEqual(201, withdrawn.status, withdrawn.data)
        self.assertEqual('withdrawn', withdrawn.data['review_state'])
        # A second withdraw on the same task is a clean 422, not a TypeError 500.
        second = self.request(
            'POST', '/v1/projects/%s/tasks/%s/reviews' % (project, task),
            {'operation': 'withdraw', 'schema_version': 1, 'previous': withdrawn.data.get('comment_id'),
             'operation_id': 'op-nd-3', 'contribution': contribution, 'reason': 'Again'},
            token=alex)
        self.assertEqual(422, second.status, second.data)


#: The exact review body ``http_client.Client.add_review`` built at cbf6d01 and at
#: b0a4fbd: one fixed union with EVERY optional field present, null when unset. Those
#: clients were released, so the service must keep accepting what they send
#: (kittrial-5bb.110, review 01a10bc4 items 1 and 2). The tip's own client drops nulls,
#: which is why driving only the tip's client missed this.
RELEASED_CLIENT_KEYS = ('schema_version', 'operation', 'operation_id', 'previous', 'actor',
                        'commit', 'base_commit', 'bundle_sha256', 'summary', 'repository',
                        'delivery', 'supersedes', 'follows', 'contribution', 'items',
                        'resolutions')


def released_client_body(operation, **values):
    """One review body exactly as the Client at cbf6d01/b0a4fbd built it."""
    body = {name: None for name in RELEASED_CLIENT_KEYS}
    body['schema_version'] = 1
    body['operation'] = operation
    body.update(values)
    return body


class ReleasedClientBodyCase(EndpointCase):
    """The bodies the RELEASED clients still send, against the real service.

    ``Client.add_review`` at cbf6d01 and at b0a4fbd put one fixed 16-key union in every
    review body, every unset field null. The tip counted a null value as a supplied
    field, so every operation those clients sent answered 422 ("Unsupported review
    payload field(s) for contribute: contribution, items, resolutions, ..."), including
    switch off/on and a raw withdraw carrying ``reviewer: null, items: null``. The fix
    treats a null-valued key as ABSENT for the field-set check and accepts (and ignores)
    ``previous`` on a recommendation.

    These tests drive the EXACT released bodies through the HTTP route, the strict
    canonical stub and the real ``review_workflow``/``review_recommendations`` writers,
    with the review-writes switch OFF and then ON.
    """

    LEGACY = ('contribute', 'request-changes', 'respond', 'approve')
    NEWER = ('recommend', 'withdraw', 'request-review', 'resolve-item', 'decline-review')

    def members(self):
        alex, project = self.setup_project()
        admin = self.admin_token()
        blair_id = self.create_account(admin, 'blair', 'blair-password-1')
        self.assertEqual(200, self.request('PUT', '/v1/projects/%s/members/%s'
                                           % (project, blair_id), {'role': 'owner'},
                                           token=admin).status)
        blair = self.login('blair', 'blair-password-1')[0]
        return alex, blair, self.service.authenticate(blair).actor, project

    def switch(self, enabled):
        (self.canonical_root / 'deployment.private.json').write_text(
            json.dumps({'operators': [], 'review_workflow_writes': enabled}), encoding='utf-8')

    def new_task(self, alex, project, title):
        task = self.create_task(alex, project, title).data['id']
        claimed = self.request('POST', '/v1/projects/%s/tasks/%s/claim' % (project, task), {},
                               token=alex)
        self.assertEqual(200, claimed.status, claimed.data)
        return task

    def post_released(self, project, task, token, operation, **values):
        body = released_client_body(operation, operation_id='rc-' + secrets.token_hex(6),
                                    **values)
        return self.request('POST', '/v1/projects/%s/tasks/%s/reviews' % (project, task),
                            body, token=token)

    def contribution_id(self, response):
        value = (response.data or {}).get('comment_id') or \
            ((response.data or {}).get('contribution') or {}).get('comment_id')
        self.assertTrue(value, response.data)
        return value

    def not_a_field_refusal(self, response):
        """The whole response must never be the unsupported-field-set refusal."""
        text = json.dumps(response.data)
        self.assertNotIn('Unsupported review payload field', text, response.data)
        return text

    def brief(self, project, task, token):
        response = self.request('GET', '/v1/projects/%s/tasks/%s/brief' % (project, task),
                                token=token)
        self.assertEqual(200, response.status, response.data)
        return response.data

    def test_the_four_legacy_released_bodies_work_switch_off_and_on(self):
        """Item 1: every legacy operation the released clients send must answer 201."""
        alex, blair, blair_actor, project = self.members()
        for switch in (False, True):
            with self.subTest(switch=switch):
                self.switch(switch)
                task = self.new_task(alex, project, 'released legacy switch=%s' % switch)
                made = self.post_released(project, task, alex, 'contribute', previous=None,
                                          **dict(CONTRIBUTION))
                self.assertEqual(201, made.status, made.data)
                self.not_a_field_refusal(made)
                contribution = self.contribution_id(made)
                self.assertEqual('awaiting-review', made.data.get('review_state'))

                asked = self.post_released(project, task, blair, 'request-changes',
                                           previous=contribution, contribution=contribution,
                                           items=[{'id': 'fix-1', 'text': 'Fix the empty page'}])
                self.assertEqual(201, asked.status, asked.data)
                self.assertEqual('changes-requested', asked.data.get('review_state'))

                responded = self.post_released(project, task, alex, 'respond',
                                               previous=asked.data['comment_id'],
                                               contribution=contribution,
                                               resolutions=[{'request': asked.data['comment_id'],
                                                              'item': 'fix-1',
                                                              'reason': 'Fixed',
                                                              'evidence': 'revision 1'}])
                self.assertEqual(201, responded.status, responded.data)
                self.assertEqual('awaiting-review', responded.data.get('review_state'))

                approved = self.post_released(project, task, alex, 'approve',
                                              previous=responded.data['comment_id'],
                                              contribution=contribution, summary='Accepted')
                self.assertEqual(201, approved.status, approved.data)
                self.assertEqual('awaiting-integration', approved.data.get('review_state'))

    def test_the_five_newer_released_bodies_switch_off_refuses_by_the_switch_switch_on_writes(self):
        """Item 2: the five newer operations, driven by the released body, off and on."""
        alex, blair, blair_actor, project = self.members()
        for switch in (False, True):
            for operation in self.NEWER:
                with self.subTest(switch=switch, operation=operation):
                    self.switch(switch)
                    task = self.new_task(alex, project,
                                         '%s switch=%s' % (operation, switch))
                    made = self.post_released(project, task, alex, 'contribute', previous=None,
                                              **dict(CONTRIBUTION))
                    self.assertEqual(201, made.status, made.data)
                    contribution = self.contribution_id(made)
                    previous = contribution
                    if operation == 'recommend':
                        # A recommendation is a record BESIDE the chain and is not a
                        # new-shaped write, so the switch does not gate it.
                        token = blair
                        values = dict(contribution=contribution, commit=COMMIT,
                                      verdict='approve', summary='Checked the render path')
                        gated = False
                    elif operation == 'withdraw':
                        token = alex
                        values = dict(previous=previous, contribution=contribution,
                                      reason='Re-scoped')
                        gated = True
                    elif operation == 'request-review':
                        token = alex
                        values = dict(previous=previous, contribution=contribution,
                                      reviewer=blair_actor)
                        gated = True
                    elif operation == 'decline-review':
                        token = blair
                        if switch:
                            opened = self.post_released(project, task, alex, 'request-review',
                                                        previous=previous,
                                                        contribution=contribution,
                                                        reviewer=blair_actor)
                            self.assertEqual(201, opened.status, opened.data)
                            previous = opened.data['comment_id']
                        values = dict(previous=previous, contribution=contribution,
                                      request=previous, reason='Out')
                        gated = True
                    else:  # resolve-item needs one pending blocking item first.
                        asked = self.post_released(project, task, blair, 'request-changes',
                                                   previous=previous, contribution=contribution,
                                                   items=[{'id': 'fix-1', 'text': 'Fix'}])
                        self.assertEqual(201, asked.status, asked.data)
                        previous = asked.data['comment_id']
                        token = blair
                        values = dict(previous=previous, contribution=contribution,
                                      request=previous, item='fix-1', reason='Handled')
                        gated = True
                    response = self.post_released(project, task, token, operation, **values)
                    message = self.not_a_field_refusal(response)
                    if gated and not switch:
                        # Refused because the new shape needs the switch, never because
                        # the released body carried nulls.
                        self.assertEqual(422, response.status, response.data)
                        self.assertIn('review_workflow_writes off', message)
                    else:
                        self.assertEqual(201, response.status, response.data)

    def test_a_released_recommend_carrying_previous_is_accepted_and_ignored(self):
        """The released clients send `previous` for every operation, recommend included."""
        alex, blair, blair_actor, project = self.members()
        task = self.new_task(alex, project, 'released recommend previous')
        made = self.post_released(project, task, alex, 'contribute', previous=None,
                                  **dict(CONTRIBUTION))
        contribution = self.contribution_id(made)
        response = self.post_released(project, task, blair, 'recommend',
                                      previous=contribution, contribution=contribution,
                                      commit=COMMIT, verdict='approve', summary='Fine by me',
                                      items=[])
        self.assertEqual(201, response.status, response.data)
        brief = self.brief(project, task, alex)
        self.assertTrue(brief['review']['recommendation'])
        # It is a record beside the chain: the chain's own pointer did not move.
        self.assertEqual(contribution, brief['review']['latest_id'])

    def test_a_raw_withdraw_carrying_null_reviewer_and_items_is_not_a_field_refusal(self):
        """The reviewer's own reproduction: `reviewer: null, items: null` on a withdraw."""
        alex, blair, blair_actor, project = self.members()
        self.switch(True)
        task = self.new_task(alex, project, 'raw withdraw nulls')
        made = self.post_released(project, task, alex, 'contribute', previous=None,
                                  **dict(CONTRIBUTION))
        contribution = self.contribution_id(made)
        response = self.post_released(project, task, alex, 'withdraw',
                                      previous=contribution, contribution=contribution,
                                      reason='Re-scoped', reviewer=None, items=None)
        self.assertEqual(201, response.status, response.data)
        self.assertEqual('withdrawn', response.data.get('review_state'))

    def test_the_union_under_test_is_the_released_one(self):
        """All 16 keys of the cbf6d01/b0a4fbd body are present; unset ones are null."""
        body = released_client_body('contribute', **dict(CONTRIBUTION))
        self.assertEqual(len(RELEASED_CLIENT_KEYS), 16)
        self.assertEqual(set(body), set(RELEASED_CLIENT_KEYS))
        self.assertEqual(sorted(name for name, value in body.items() if value is None),
                         ['actor', 'bundle_sha256', 'contribution', 'follows', 'items',
                          'operation_id', 'previous', 'resolutions', 'supersedes'])


class HttpSmallRefusalsCase(EndpointCase):
    """kittrial-5bb.110 item 4: the small HTTP refusals.

    The unsupported-operation 422 must not echo the caller's value, an operation sent as
    a list/object must be 422 (not 500), and unknown or misplaced fields must be refused
    instead of dropped with a 201.
    """

    def contribute(self, token, project, task):
        return self.request('POST', '/v1/projects/%s/tasks/%s/reviews' % (project, task),
                            dict(CONTRIBUTION, operation='contribute', schema_version=1,
                                 operation_id='op-' + secrets.token_hex(6), previous=None),
                            token=token)

    def test_an_unsupported_operation_is_a_fixed_sentence_that_does_not_echo_the_value(self):
        alex, project = self.setup_project()
        task = self.create_task(alex, project, 'unsupported operation').data['id']
        long_name = 'x' * 5000
        response = self.request('POST', '/v1/projects/%s/tasks/%s/reviews' % (project, task),
                                {'operation': long_name}, token=alex)
        self.assertEqual(422, response.status, response.data)
        message = response.data['error']['message']
        self.assertNotIn(long_name, message)
        self.assertLess(len(message), 500)
        self.assertIn('unsupported review operation', message.lower())

    def test_an_operation_sent_as_a_list_or_object_is_422_not_500(self):
        alex, project = self.setup_project()
        task = self.create_task(alex, project, 'bad operation type').data['id']
        for bad in (['contribute'], {'name': 'contribute'}):
            with self.subTest(operation=bad):
                response = self.request('POST', '/v1/projects/%s/tasks/%s/reviews'
                                        % (project, task), {'operation': bad}, token=alex)
                self.assertEqual(422, response.status, response.data)

    def test_unknown_and_misplaced_fields_are_refused_not_dropped(self):
        alex, project = self.setup_project()
        task = self.create_task(alex, project, 'misplaced fields').data['id']
        self.assertEqual(200, self.request('POST', '/v1/projects/%s/tasks/%s/claim'
                                           % (project, task), {}, token=alex).status)
        made = self.contribute(alex, project, task)
        self.assertEqual(201, made.status, made.data)
        contribution = made.data.get('comment_id') or \
            (made.data.get('contribution') or {}).get('comment_id')
        base = {'operation': 'request-changes', 'schema_version': 1,
                'operation_id': 'op-fields-1', 'previous': contribution,
                'contribution': contribution, 'items': [{'id': 'fix-1', 'text': 'Fix'}]}
        for extra in ({'bogus': 1}, {'severity': 'blocking'}, {'disposition': 'withdrawn'}):
            with self.subTest(extra=extra):
                response = self.request('POST', '/v1/projects/%s/tasks/%s/reviews'
                                        % (project, task), dict(base, **extra), token=alex)
                self.assertEqual(422, response.status, response.data)
                self.assertIn('Unsupported review payload field', response.data['error']['message'])
        # The documented transport/presentation fields the web page sends stay accepted.
        allowed = dict(base, operation_id='op-fields-ok', contribution_revision=1,
                       contribution_commit=COMMIT)
        response = self.request('POST', '/v1/projects/%s/tasks/%s/reviews' % (project, task),
                                allowed, token=alex)
        self.assertEqual(201, response.status, response.data)

    def test_unknown_fields_with_falsy_values_are_still_refused(self):
        alex, project = self.setup_project()
        task = self.create_task(alex, project, 'falsy unknown fields').data['id']
        self.assertEqual(200, self.request('POST', '/v1/projects/%s/tasks/%s/claim'
                                           % (project, task), {}, token=alex).status)
        made = self.contribute(alex, project, task)
        self.assertEqual(201, made.status, made.data)
        contribution = made.data.get('comment_id') or \
            (made.data.get('contribution') or {}).get('comment_id')
        base = {'operation': 'request-changes', 'schema_version': 1,
                'operation_id': 'op-falsy-fields', 'previous': contribution,
                'contribution': contribution, 'items': [{'id': 'fix-1', 'text': 'Fix'}]}
        for value in ([], '', 0):
            with self.subTest(value=value):
                response = self.request('POST', '/v1/projects/%s/tasks/%s/reviews'
                                        % (project, task), dict(base, bogus=value), token=alex)
                self.assertEqual(422, response.status, response.data)
                self.assertIn('Unsupported review payload field', response.data['error']['message'])

    def test_the_field_refusal_is_bounded_and_does_not_echo_non_identifiers(self):
        """A 300-character name and 400 unknown names must not be echoed (item 4 P3)."""
        alex, project = self.setup_project()
        task = self.create_task(alex, project, 'bounded field refusal').data['id']
        self.assertEqual(200, self.request('POST', '/v1/projects/%s/tasks/%s/claim'
                                           % (project, task), {}, token=alex).status)
        made = self.contribute(alex, project, task)
        contribution = made.data.get('comment_id') or \
            (made.data.get('contribution') or {}).get('comment_id')
        base = {'operation': 'request-changes', 'schema_version': 1,
                'operation_id': 'op-bounded-1', 'previous': contribution,
                'contribution': contribution, 'items': [{'id': 'fix-1', 'text': 'Fix'}]}
        # 400 unknown names: the message names five and counts the rest.
        many = dict(base, **{'x%03d' % index: 1 for index in range(400)})
        response = self.request('POST', '/v1/projects/%s/tasks/%s/reviews' % (project, task),
                                many, token=alex)
        self.assertEqual(422, response.status, response.data)
        message = response.data['error']['message']
        self.assertIn('Unsupported review payload field', message)
        self.assertIn('(+395 more)', message)
        self.assertLess(len(message), 300, message)
        # A single 300-character name is not echoed in full ...
        long_name = 'n' * 300
        response = self.request('POST', '/v1/projects/%s/tasks/%s/reviews' % (project, task),
                                dict(base, **{long_name: 1}), token=alex)
        self.assertEqual(422, response.status, response.data)
        message = response.data['error']['message']
        self.assertNotIn(long_name, message)
        self.assertIn('<non-identifier name>', message)
        # ... and neither is a name built out of control characters or punctuation.
        for bad in ('bad\nname', 'a name with spaces', 'name, other'):
            with self.subTest(name=bad):
                response = self.request('POST', '/v1/projects/%s/tasks/%s/reviews'
                                        % (project, task), dict(base, **{bad: 1}), token=alex)
                self.assertEqual(422, response.status, response.data)
                message = response.data['error']['message']
                self.assertNotIn(bad, message)
                self.assertIn('<non-identifier name>', message)


class HttpFollowsForwardingCase(EndpointCase):
    """http-drops-follows: the optional additive ``follows`` relation survives HTTP.

    kittrial-5bb.19 forwarded only the required canonical field list
    (``REVIEW_FIELDS['contribute']``), so a follow-on over HTTP either failed closed
    ("must explicitly supersede or follow") or was silently recorded as a first
    contribution or a supersede. These pin the optional field at both HTTP seams:
    the service body binding and the client request body.
    """

    def review_body(self, payload):
        _, _, args, attachments = self.backend._command('reviews.add', None, 'pp-1',
                                                       payload, 'f' * 64)
        self.assertEqual(['t-1', '@attachment:0'], args)
        return json.loads(attachments['0']['text'])

    def payload(self, **extra):
        body = {'task_id': 't-1', 'operation': 'contribute', 'schema_version': 1,
                'previous': None, 'operation_id': 'op-http-follows',
                'repository': 'https://example.invalid/repo.git', 'commit': COMMIT,
                'base_commit': BASE, 'supersedes': None,
                'delivery': {'kind': 'bundle', 'path': 'koopa:/tmp/x.bundle',
                             'sha256': BUNDLE},
                'summary': 'delivered'}
        body.update(extra)
        return body

    def test_service_body_carries_follows_and_legacy_bodies_stay_exact(self):
        from review_workflow import validate
        prior = 'prior-contribution-1'
        body = self.review_body(self.payload(follows=prior))
        self.assertEqual(prior, body['follows'])
        validate(body, 't-1')  # raises if the field set or values are wrong
        # A legacy payload without the optional field keeps the exact legacy set.
        legacy = self.review_body(self.payload())
        self.assertNotIn('follows', legacy)
        validate(legacy, 't-1')

    def test_client_sends_follows_in_the_review_body(self):
        from http_client import Client
        sent = {}
        client = Client('http://127.0.0.1:1')
        client.request = lambda method, path, body=None, **kw: (
            sent.update(body), {'ok': True})[1]
        client.add_review('pp-1', 't-1', 'contribute', operation_id='op-client',
                          previous=None, commit=COMMIT, base_commit=BASE,
                          bundle_sha256=BUNDLE, summary='delivered', supersedes=None,
                          follows='prior-contribution-1')
        self.assertEqual('prior-contribution-1', sent['follows'])


class CanonicalLostResultCase(EndpointCase):
    """2. canonical-lost-result: response loss before the local receipt."""

    def test_lost_response_does_not_duplicate_the_canonical_task(self):
        alex, project = self.setup_project()
        backend = self.backend
        original = backend._endpoint

        def lossy(action, project_id, actor, args, attachments=None, **kwargs):
            original(action, project_id, actor, args, attachments, **kwargs)
            raise UncertainOutcome('response lost after the canonical commit')

        backend._endpoint = lossy
        first = self.create_task(alex, project, 'lost response', key='lost-key-0100')
        self.assertEqual(503, first.status, first.data)
        backend._endpoint = original
        # Rebuild Service and EndpointBackend from disk, as after a process restart.
        store = Store(self.tmp / 'state.json')
        service = Service(store)
        self.restart(service, EndpointBackend(sys.executable, str(STUB),
                                              str(self.canonical_root), service=service))
        retry = self.create_task(alex, project, 'lost response', key='lost-key-0100')
        self.assertEqual(201, retry.status, retry.data)
        rows = self.canonical_rows()
        self.assertEqual(1, len(rows))
        # The replayed result is the committed record, not a second creation.
        self.assertEqual(rows[0]['id'], retry.data['id'])


class CanonicalRevocationCase(EndpointCase):
    """3. canonical-revocation: live authority is re-validated inside the effect."""

    def test_revocation_committed_before_the_write_blocks_the_canonical_effect(self):
        admin = self.admin_token()
        self.create_account(admin, 'alex', 'alex-password-1')
        alex = self.login('alex', 'alex-password-1')[0]
        project = self.create_project(alex, 'Alpha')
        issued = self.issue_credential(alex, project, label='worker',
                                       scopes=['tasks', 'checkpoints', 'reviews', 'feedback'])
        secret, credential_id = issued['secret'], issued['id']
        backend = self.backend
        original = backend._run
        state = {'pause': True}
        entered, proceed = threading.Event(), threading.Event()

        def paused(*args, **kwargs):
            if state['pause']:
                entered.set()
                self.assertTrue(proceed.wait(timeout=20), 'probe was never resumed')
            return original(*args, **kwargs)

        backend._run = paused
        outcome = {}

        def create():
            outcome['response'] = self.create_task(secret, project, 'raced task',
                                                   key='race-key-0100')

        worker = threading.Thread(target=create)
        worker.start()
        self.assertTrue(entered.wait(timeout=20), 'create never reached the canonical seam')
        revoked = self.request('POST', '/v1/projects/%s/worker-credentials/%s/revoke'
                               % (project, credential_id), token=alex)
        self.assertEqual(204, revoked.status, revoked.data)
        proceed.set()
        worker.join(timeout=30)
        state['pause'] = False
        self.assertIn(outcome['response'].status, (401, 403), outcome['response'].data)
        self.assertEqual([], self.canonical_rows())

    def test_scope_denial_is_a_clean_403_before_any_canonical_write(self):
        alex, project = self.setup_project()
        issued = self.issue_credential(alex, project, label='cp', scopes=['checkpoints'])
        denied = self.create_task(issued['secret'], project, 'sneaky')
        self.assertEqual(403, denied.status, denied.data)
        self.assertEqual([], self.canonical_rows())


class LiveMembershipCase(Harness):
    """4. live-membership: a credential never outlives its issuer's role."""

    def _project_with_issuer(self):
        admin = self.admin_token()
        alex_id = self.create_account(admin, 'alex', 'alex-password-1')
        blair_id = self.create_account(admin, 'blair', 'blair-password-1')
        alex = self.login('alex', 'alex-password-1')[0]
        project = self.create_project(alex, 'Alpha')
        issued = self.issue_credential(alex, project, label='worker',
                                       scopes=['tasks', 'checkpoints', 'reviews', 'feedback'])
        return admin, alex_id, blair_id, alex, project, issued

    def test_demotion_and_removal_stop_an_issued_credential_immediately(self):
        admin, alex_id, blair_id, alex, project, issued = self._project_with_issuer()
        secret = issued['secret']
        self.assertEqual(201, self.create_task(secret, project, 'while owner').status)
        # A second owner must exist before the first can be demoted or removed.
        self.assertEqual(200, self.request('PUT', '/v1/projects/%s/members/%s'
                                           % (project, blair_id), {'role': 'owner'},
                                           token=admin).status)
        self.assertEqual(200, self.request('PUT', '/v1/projects/%s/members/%s'
                                           % (project, alex_id), {'role': 'viewer'},
                                           token=admin).status)
        denied = self.create_task(secret, project, 'after demotion')
        self.assertEqual(403, denied.status, denied.data)
        # A viewer keeps read, so the credential still reads but never writes.
        self.assertEqual(200, self.request('GET', '/v1/projects/%s/tasks' % project,
                                           token=secret).status)
        self.assertEqual(200, self.request('DELETE', '/v1/projects/%s/members/%s'
                                           % (project, alex_id), token=admin).status)
        self.assertIn(self.request('POST', '/v1/projects/%s/tasks' % project,
                                   {'title': 'after removal'}, token=secret).status, (403, 404))
        self.assertIn(self.request('GET', '/v1/projects/%s/tasks' % project,
                                   token=secret).status, (403, 404))

    def test_credential_of_a_current_member_is_unaffected(self):
        admin, alex_id, blair_id, alex, project, issued = self._project_with_issuer()
        self.assertEqual(201, self.create_task(issued['secret'], project, 'still allowed').status)


class IdempotencyAtomicityCase(Harness):
    """5. idempotency-atomicity: reservation is atomic and creation keys are stable."""

    def test_concurrent_identical_issue_creates_exactly_one_credential(self):
        admin = self.admin_token()
        self.create_account(admin, 'alex', 'alex-password-1')
        alex = self.login('alex', 'alex-password-1')[0]
        project = self.create_project(alex, 'Alpha')
        service = self.service
        original = service.issue_credential
        barrier = threading.Barrier(2)

        def gated(*args, **kwargs):
            try:
                barrier.wait(timeout=3)
            except threading.BrokenBarrierError:
                pass
            return original(*args, **kwargs)

        service.issue_credential = gated
        results = {}
        start = threading.Barrier(3)

        def issue(number):
            start.wait(timeout=5)
            results[number] = self.request(
                'POST', '/v1/projects/%s/worker-credentials' % project, {'label': 'same'},
                token=alex, key='concurrent-key-0100')

        threads = [threading.Thread(target=issue, args=(n,)) for n in (0, 1)]
        for thread in threads:
            thread.start()
        start.wait(timeout=5)
        for thread in threads:
            thread.join(timeout=30)
        service.issue_credential = original
        statuses = sorted(results[n].status for n in results)
        self.assertEqual(1, statuses.count(201), statuses)
        self.assertEqual(1, len(self.store.state['credentials']))

    def test_project_create_same_key_changed_body_conflicts(self):
        admin = self.admin_token()
        first = self.request('POST', '/v1/projects',
                             {'name': 'Created one', 'project_id': 'proj-one'},
                             token=admin, key='project-key-0100')
        self.assertEqual(201, first.status, first.data)
        changed = self.request('POST', '/v1/projects',
                               {'name': 'Created two', 'project_id': 'proj-two'},
                               token=admin, key='project-key-0100')
        self.assertEqual(409, changed.status, changed.data)
        self.assertEqual(1, len(self.store.state['projects']))


class AttachmentLossCase(Harness):
    """6. attachment-loss: never acknowledge a task whose evidence was discarded."""

    ATTACHMENT = {'name': 'note.txt', 'media_type': 'text/plain',
                  'content_base64': 'YXR0YWNobWVudC1wYXlsb2Fk'}

    def test_valid_attachment_is_rejected_and_not_stored(self):
        admin = self.admin_token()
        self.create_account(admin, 'alex', 'alex-password-1')
        alex = self.login('alex', 'alex-password-1')[0]
        project = self.create_project(alex, 'Alpha')
        response = self.request('POST', '/v1/projects/%s/tasks' % project,
                                {'title': 'with evidence',
                                 'attachments': [self.ATTACHMENT]}, token=alex)
        self.assertEqual(501, response.status, response.data)
        self.assertEqual('not_implemented', response.data['error']['code'])
        self.assertEqual(0, self.request('GET', '/v1/projects/%s/tasks' % project,
                                         token=alex).data['total'])


class EndpointAttachmentLossCase(EndpointCase):
    def test_valid_attachment_never_reaches_the_canonical_write(self):
        alex, project = self.setup_project()
        response = self.request('POST', '/v1/projects/%s/tasks' % project,
                                {'title': 'with evidence',
                                 'attachments': [AttachmentLossCase.ATTACHMENT]}, token=alex)
        self.assertEqual(501, response.status, response.data)
        self.assertEqual([], self.canonical_rows())


# ==================================================================== round 4
# The four round-4 review requests against the shared authority/identity boundary.
# Each class has the negative case (what the pre-fix revision did) and the positive
# case (the fixed boundary), so the tests fail on the revision they criticise.

def authority_state(project='p', now=None):
    """A minimal live authority document that grants usr_a and usr_b owner on project."""
    moment = time.time() if now is None else now
    return {
        'schema_version': 1,
        'users': {'usr_a': {'id': 'usr_a', 'disabled': False},
                  'usr_b': {'id': 'usr_b', 'disabled': False}},
        'sessions': {
            'sess_a': {'user_id': 'usr_a', 'revoked': False,
                       'absolute_expires': moment + 3600, 'idle_expires': moment + 3600},
            'sess_b': {'user_id': 'usr_b', 'revoked': False,
                       'absolute_expires': moment + 3600, 'idle_expires': moment + 3600}},
        'credentials': {},
        'projects': {project: {'id': project, 'archived': False}},
        'memberships': {project: {'usr_a': 'owner', 'usr_b': 'owner'}},
    }


def authority_descriptor(user, session, project='p', capability='tasks.write'):
    return {'via': 'session', 'user_id': user, 'session_hash': session, 'project': project,
            'capability': capability, 'now': time.time() + 5}


def ledger(count=None):
    """An effect that records how many times it actually ran."""
    records = []

    def effect(label='ran'):
        records.append(label)
        return {'returncode': 0, 'stdout': label, 'stderr': ''}
    return records, effect


class RequestAuthorityCase(unittest.TestCase):
    """1. endpoint-trusts-request-authority: paths are server configuration."""

    def setUp(self):
        self.tmp = unique_dir('authority4-')
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.server_store = self.tmp / 'server-state.json'
        self.server_store.write_text(json.dumps(authority_state()), encoding='utf-8')
        self.config = AuthorityConfig(str(self.server_store))

    def test_ssh_shaped_authority_cannot_choose_store_or_lock(self):
        # Negative case: at the pre-fix boundary this request made file_lock create the
        # caller's lock path and read the caller's store (a readability oracle).
        caller_lock = self.tmp / 'ssh-caller' / 'nested' / 'x.lock'
        caller_store = self.tmp / 'ssh-canary.json'
        caller_store.write_text('CANARY-NOT-JSON', encoding='utf-8')
        records, effect = ledger()
        request = {'project': 'p', 'actor': 'attacker', 'action': 'bd',
                   'args': ['create', 'x'], 'operation_id': 'op-ssh-authority',
                   'authority': authority_descriptor('usr_a', 'sess_a')}
        request['authority'].update({'store': str(caller_store), 'lock': str(caller_lock)})
        result = run_guarded(request, self.tmp / 'journal.json', effect)
        self.assertEqual(0, result['returncode'], result)
        self.assertEqual(1, len(records))
        self.assertFalse(caller_lock.exists(), 'caller-chosen lock path was created')
        self.assertFalse(caller_lock.parent.exists(), 'caller-chosen directory was created')

    def test_trusted_config_ignores_request_store_and_lock(self):
        caller_lock = self.tmp / 'cfg-caller' / 'nested' / 'x.lock'
        caller_store = self.tmp / 'cfg-canary.json'
        caller_store.write_text('CANARY-NOT-JSON', encoding='utf-8')
        records, effect = ledger()
        request = {'project': 'p', 'actor': 'attacker', 'action': 'bd',
                   'args': ['create', 'x'], 'operation_id': 'op-cfg-authority',
                   'authority': authority_descriptor('usr_a', 'sess_a')}
        request['authority'].update({'store': str(caller_store), 'lock': str(caller_lock)})
        result = run_guarded(request, self.tmp / 'journal.json', effect,
                             authority_config=self.config)
        # The server-side store granted the capability; the hostile paths were ignored.
        self.assertEqual(0, result['returncode'], result)
        self.assertEqual(1, len(records))
        self.assertFalse(caller_lock.exists())
        self.assertTrue((self.server_store.parent / (self.server_store.name + '.lock')).exists())

    def test_configured_mutation_refuses_a_missing_descriptor(self):
        records, effect = ledger()
        request = {'project': 'p', 'actor': 'attacker', 'action': 'bd',
                   'args': ['create', 'x'], 'operation_id': 'op-no-authority'}
        result = run_guarded(request, self.tmp / 'journal.json', effect,
                             authority_config=self.config, require_authority=True)
        self.assertEqual(126, result['returncode'], result)
        self.assertEqual([], records)

    def test_configured_mutation_refuses_an_unauthorized_descriptor(self):
        # A session that is not in the document is denied by the server-side store,
        # never by whatever the request claims.
        records, effect = ledger()
        request = {'project': 'p', 'actor': 'attacker', 'action': 'bd',
                   'args': ['create', 'x'], 'operation_id': 'op-unknown',
                   'authority': authority_descriptor('usr_missing', 'sess_missing')}
        result = run_guarded(request, self.tmp / 'journal.json', effect,
                             authority_config=self.config, require_authority=True)
        self.assertEqual(126, result['returncode'], result)
        self.assertEqual(401, result.get('authority_status'))
        self.assertEqual([], records)


class OperationIdentityCase(unittest.TestCase):
    """2. operation-identity-not-principal-bound."""

    def setUp(self):
        self.tmp = unique_dir('identity4-')
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.server_store = self.tmp / 'server-state.json'
        self.server_store.write_text(json.dumps(authority_state()), encoding='utf-8')
        self.config = AuthorityConfig(str(self.server_store))
        self.journal = self.tmp / 'journal.json'

    def request(self, actor, user, session, operation_id='op-shared'):
        return {'project': 'p', 'actor': actor, 'action': 'bd', 'args': ['create', 'x'],
                'operation_id': operation_id,
                'authority': authority_descriptor(user, session)}

    def test_other_principal_with_the_same_operation_id_conflicts(self):
        records, effect = ledger()
        first = run_guarded(self.request('a', 'usr_a', 'sess_a'), self.journal, effect,
                            authority_config=self.config)
        second = run_guarded(self.request('b', 'usr_b', 'sess_b'), self.journal, effect,
                             authority_config=self.config)
        self.assertEqual(0, first['returncode'], first)
        # The pre-fix boundary replayed worker-a's envelope to worker-b; now it is a
        # clean conflict and worker-b's effect never runs.
        self.assertEqual(2, second['returncode'], second)
        self.assertEqual(1, len(records))
        self.assertEqual('', second.get('stdout', ''))
        self.assertIn('principal', second.get('stderr', ''))

    def test_same_principal_exact_retry_replays_the_committed_envelope(self):
        records, effect = ledger()
        first = run_guarded(self.request('a', 'usr_a', 'sess_a'), self.journal, effect,
                            authority_config=self.config)
        retry = run_guarded(self.request('a', 'usr_a', 'sess_a'), self.journal, effect,
                            authority_config=self.config)
        self.assertEqual(0, first['returncode'], first)
        # The committed envelope, whole, and marked as a stored answer (kittrial-5bb.97).
        self.assertEqual(dict(first, replayed=True), retry)
        self.assertNotIn('replayed', first)
        self.assertEqual(1, len(records))

    def test_replayed_identity_is_bound_to_the_route_body(self):
        records, effect = ledger()
        run_guarded(self.request('a', 'usr_a', 'sess_a'), self.journal, effect,
                    authority_config=self.config)
        changed = self.request('a', 'usr_a', 'sess_a')
        changed['args'] = ['create', 'different']
        conflict = run_guarded(changed, self.journal, effect, authority_config=self.config)
        self.assertEqual(2, conflict['returncode'], conflict)
        self.assertEqual(1, len(records))

    def test_actor_label_is_not_enough_to_replay_another_principal(self):
        # Same actor label, different principal: the stable principal wins.
        records, effect = ledger()
        run_guarded(self.request('shared-label', 'usr_a', 'sess_a'), self.journal, effect,
                    authority_config=self.config)
        conflict = run_guarded(self.request('shared-label', 'usr_b', 'sess_b'), self.journal,
                               effect, authority_config=self.config)
        self.assertEqual(2, conflict['returncode'], conflict)
        self.assertEqual(1, len(records))


class ExceptionUncertaintyCase(unittest.TestCase):
    """3. exception-path-duplicates."""

    def setUp(self):
        self.tmp = unique_dir('exception4-')
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.journal = self.tmp / 'journal.json'

    def test_effect_exception_keeps_the_reservation_and_never_duplicates(self):
        effects = {'n': 0}
        request = {'project': 'p', 'actor': 'a', 'action': 'bd', 'args': ['create', 'x'],
                   'operation_id': 'op-raise'}

        def effect():
            effects['n'] += 1
            if effects['n'] == 1:
                raise RuntimeError('native commit then transport failure')
            return {'returncode': 0, 'stdout': 'second', 'stderr': ''}

        first = run_guarded(request, self.journal, effect)
        retry = run_guarded(request, self.journal, effect)
        # The pre-fix boundary discarded the reservation and re-ran the effect.
        self.assertEqual(124, first['returncode'], first)
        self.assertEqual(124, retry['returncode'], retry)
        self.assertEqual(1, effects['n'])
        self.assertEqual('unknown', OperationJournal(self.journal).lookup('op-raise')['state'])

    def test_a_returncode_failure_keeps_the_reservation(self):
        effects = {'n': 0}
        request = {'project': 'p', 'actor': 'a', 'action': 'bd', 'args': ['create', 'x'],
                   'operation_id': 'op-fail'}

        def effect():
            effects['n'] += 1
            return {'returncode': 1, 'stdout': '', 'stderr': 'native failed after write'}

        first = run_guarded(request, self.journal, effect)
        retry = run_guarded(request, self.journal, effect)
        self.assertEqual(1, first['returncode'])
        self.assertEqual(124, retry['returncode'], retry)
        self.assertEqual(1, effects['n'])

    def test_proven_pre_effect_failure_releases_the_identity(self):
        effects = {'n': 0}
        request = {'project': 'p', 'actor': 'a', 'action': 'bd', 'args': ['create', 'x'],
                   'operation_id': 'op-pre-effect'}

        def effect():
            effects['n'] += 1
            if effects['n'] == 1:
                raise PreEffectFailure('rejected before any write')
            return {'returncode': 0, 'stdout': 'after-release', 'stderr': ''}

        with self.assertRaises(PreEffectFailure):
            run_guarded(request, self.journal, effect)
        # The proven pre-effect failure released the identity before the retry.
        self.assertIsNone(OperationJournal(self.journal).lookup('op-pre-effect'))
        retry = run_guarded(request, self.journal, effect)
        self.assertEqual(0, retry['returncode'], retry)
        self.assertEqual(2, effects['n'])
        self.assertEqual('committed',
                         OperationJournal(self.journal).lookup('op-pre-effect')['state'])

    def test_validation_returncode_two_releases_the_identity(self):
        effects = {'n': 0}
        request = {'project': 'p', 'actor': 'a', 'action': 'bd', 'args': ['create', 'x'],
                   'operation_id': 'op-validation'}

        def effect():
            effects['n'] += 1
            return {'returncode': 2, 'stdout': '', 'stderr': 'rejected'}

        run_guarded(request, self.journal, effect)
        retry = run_guarded(request, self.journal, effect)
        self.assertEqual(2, retry['returncode'], retry)
        self.assertEqual(2, effects['n'])


class JournalBoundsCase(unittest.TestCase):
    """20. Sustained load past the old limits never refuses; tombstones are bounded.

    The store is the indexed SQLite journal (revision 7). Fixtures seed it through
    ``import_document()`` - the same importer the legacy-JSON migration uses - and the
    byte budget is read from ``stats()['bytes']`` (the retained payload the bound
    governs) rather than from a JSON document's file size.
    """

    def setUp(self):
        self.tmp = unique_dir('bounds6-')
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.request = {'project': 'p', 'actor': 'x', 'action': 'bd', 'args': ['create', 'x']}

    def _record(self, state='committed', at=None, envelope=None):
        return {'state': state,
                'request_hash': http_authority.operation_hash(self.request),
                'principal': principal_key(self.request),
                'at': time.time() if at is None else at,
                'envelope': envelope or {'returncode': 0, 'stdout': 'seeded', 'stderr': ''}}

    def _seed(self, path, count, age=0, state='committed', envelope=None):
        moment = time.time() - age
        document = {'schema': 2, 'high_water': time.time(),
                    'entries': {'op-fill-%05d' % index:
                                self._record(state, moment - index, envelope)
                                for index in range(count)},
                    'tombstones': {}}
        OperationJournal(str(path)).import_document(document)
        return document

    def test_sustained_load_past_the_old_entry_limit_is_never_refused(self):
        path = self.tmp / 'sustained.json'
        # Revision 8: the same docstring invariant holds *without* evicting an in-window
        # receipt. The old journal refused every new identity above its 2000-record
        # document cap; here the journal fills to exactly the configured live bound
        # (2000) with 500 new keyed operations and refuses none of them, and not one
        # in-window receipt is turned into a tombstone to make room.
        seeded = 1500
        self._seed(path, seeded)
        records = []

        def effect():
            records.append('ran')
            return {'returncode': 0, 'stdout': 'ran', 'stderr': ''}

        added = 500
        refused = 0
        for index in range(added):
            result = run_guarded(dict(self.request, operation_id='op-new-%05d' % index),
                                 path, effect, journal_options={'limit': 2000})
            if result['returncode'] != 0:
                refused += 1
        self.assertEqual(0, refused)
        self.assertEqual(added, len(records))
        stats = OperationJournal(str(path), limit=2000).stats()
        self.assertEqual(seeded + added, stats['total'])
        # No in-window receipt was compacted by the entry bound: there is nothing to
        # tombstone, because every record is still inside its replay window.
        self.assertEqual(0, stats['tombstones'])
        # Every one of the 2000 in-window identities REPLAYS; none re-executes.
        before = len(records)
        outcomes = {}
        for index in range(seeded):
            retry = run_guarded(dict(self.request, operation_id='op-fill-%05d' % index),
                                path, effect, journal_options={'limit': 2000})
            outcomes[retry['returncode']] = outcomes.get(retry['returncode'], 0) + 1
        self.assertEqual({0: seeded}, outcomes)
        self.assertEqual(before, len(records))

    def test_in_window_receipts_are_never_tombstoned_by_the_byte_budget(self):
        # The reviewer's pinned case (a): a tiny MAX_JOURNAL_BYTES with large envelopes
        # must not cost an in-window receipt. Every exact retry of an identity still
        # inside its committed window REPLAYS (rc=0) and never re-executes, and no
        # in-window committed row is tombstoned.
        path = self.tmp / 'tiny-bytes.json'
        envelope = {'returncode': 0, 'stdout': 'Z' * 61440, 'stderr': ''}
        request = dict(self.request)
        options = {'max_bytes': 4096, 'limit': 100000}
        journal = OperationJournal(str(path), **options)
        for index in range(40):
            key = 'op-%04d' % index
            journal.reserve(key, http_authority.operation_hash(request),
                            principal_key(request))
            journal.complete(key, envelope, http_authority.operation_hash(request),
                             principal_key(request))
        stats = journal.stats()
        # The 2.4 MB of in-window receipts exceed the 4 KiB reported budget: report, do
        # not evict.
        self.assertTrue(stats['over_bytes'])
        self.assertGreater(stats['bytes'], 4096)
        self.assertEqual(0, stats['tombstones'])
        self.assertEqual(40, stats['states']['committed'])
        self.assertTrue(stats['running_totals_match'])
        records, effect = ledger()
        outcomes = {}
        for index in range(40):
            retry = run_guarded(dict(request, operation_id='op-%04d' % index), path, effect,
                                journal_options=options)
            outcomes[retry['returncode']] = outcomes.get(retry['returncode'], 0) + 1
        self.assertEqual({0: 40}, outcomes)
        self.assertEqual([], records)
        for index in range(40):
            self.assertEqual('committed', journal.lookup('op-%04d' % index)['state'])

    def test_byte_budget_past_the_old_document_cap_is_reported_not_evicted(self):
        path = self.tmp / 'bytes.json'
        big = {'returncode': 0, 'stdout': 'Z' * 49152, 'stderr': ''}
        self._seed(path, 200, envelope=big)
        self.assertGreater(OperationJournal(str(path)).stats()['bytes'], MAX_JOURNAL_BYTES)
        records, effect = ledger()
        result = run_guarded(dict(self.request, operation_id='op-after-bytes'), path, effect)
        # The old byte-cap journal either refused this with rc=124 or compacted live
        # receipts; revision 8 accepts the write and reports the size.
        self.assertEqual(0, result['returncode'], result)
        self.assertEqual(['ran'], records)
        stats = OperationJournal(str(path)).stats()
        self.assertGreater(stats['bytes'], MAX_JOURNAL_BYTES)
        self.assertTrue(stats['over_bytes'])
        self.assertFalse(stats['over_limit'])
        # Nothing in window was evicted: no tombstone exists and every seeded identity
        # still replays its recorded envelope.
        self.assertEqual(0, stats['tombstones'])
        before = len(records)
        for index in range(200):
            retry = run_guarded(dict(self.request, operation_id='op-fill-%05d' % index),
                                path, effect)
            self.assertEqual(0, retry['returncode'], retry)
        self.assertEqual(before, len(records))

    def test_byte_pressure_keeps_every_identity_and_never_re_executes(self):
        # The P1 defect: _fit() compacted/dropped in-window identities to get under
        # MAX_JOURNAL_BYTES, so 60 KB envelopes pushed receipts out of both buckets and
        # a retry sweep re-ran them. No identity may be lost now, and no in-window
        # receipt may be tombstoned by the byte budget.
        path = self.tmp / 'pressure.json'
        envelope = {'returncode': 0, 'stdout': 'Z' * 61440, 'stderr': ''}
        request = dict(self.request)
        journal = OperationJournal(str(path))
        # ~160 x 60 KB is far past the 8 MiB reported budget.
        for index in range(160):
            key = 'op-%04d' % index
            journal.reserve(key, http_authority.operation_hash(request),
                            principal_key(request))
            journal.complete(key, envelope, http_authority.operation_hash(request),
                             principal_key(request))
        stats = journal.stats()
        self.assertTrue(stats['over_bytes'])
        self.assertEqual(0, stats['tombstones'])
        self.assertEqual(160, stats['states']['committed'])
        # No identity is in the "no entry and no tombstone" bucket.
        missing = [index for index in range(160)
                   if journal.lookup('op-%04d' % index) is None]
        self.assertEqual([], missing)
        # Every exact retry REPLAYS the recorded envelope; none re-executes.
        records, effect = ledger()
        outcomes = {}
        for index in range(160):
            retry = run_guarded(dict(request, operation_id='op-%04d' % index), path, effect)
            outcomes[retry['returncode']] = outcomes.get(retry['returncode'], 0) + 1
        self.assertEqual([], records)
        self.assertEqual({0: 160}, outcomes)
        # A later write still succeeds: the byte budget never blocks admission.
        later = run_guarded(dict(request, operation_id='op-later'), path, effect,
                            journal_options={'max_bytes': 4096})
        self.assertEqual(0, later['returncode'], later)
        self.assertEqual(1, len(records))
        for index in range(160):
            entry = journal.lookup('op-%04d' % index)
            self.assertEqual('committed', entry['state'])
            retry = run_guarded(dict(request, operation_id='op-%04d' % index), path, effect)
            self.assertEqual(0, retry['returncode'], retry)
        self.assertEqual(1, len(records))

    def test_tombstones_at_their_own_budget_never_block_a_keyed_op(self):
        # The reviewer's pinned case (b): a store whose tombstone set is at (or past) its
        # own budget must never turn a keyed op into rc=124. This is the saturation
        # scenario (30k tombstones + in-window committed receipts) that took ~32 s and
        # returned 124 at revision 7.
        path = self.tmp / 'saturated.json'
        now = time.time()
        envelope = {'returncode': 0, 'stdout': 'seeded', 'stderr': ''}
        tombstones = {'tomb-%05d' % index: {
            'state': 'expired', 'request_hash': 'h' * 64, 'principal': 'actor:x',
            'at': now - 86400 - index, 'reclaimed_at': now - index} for index in range(500)}
        entries = {'op-fill-%05d' % index: self._record('committed', now - index, envelope)
                   for index in range(200)}
        OperationJournal(str(path)).import_document(
            {'schema': 2, 'high_water': now, 'entries': entries, 'tombstones': tombstones})
        journal = OperationJournal(str(path), tombstone_limit=100)
        stats = journal.stats()
        self.assertEqual(500, stats['tombstones'])
        self.assertGreater(stats['tombstones'], stats['tombstone_limit'])
        self.assertTrue(stats['over_tombstones'])
        records, effect = ledger()
        start = time.perf_counter()
        result = run_guarded(dict(self.request, operation_id='op-after-tombstones'), path,
                             effect, journal_options={'tombstone_limit': 100})
        elapsed = time.perf_counter() - start
        self.assertEqual(0, result['returncode'], result)
        self.assertEqual(['ran'], records)
        # Bounded work: no compaction loop over the tombstone set.
        self.assertLess(elapsed, 5.0)
        self.assertIsNotNone(journal.lookup('op-after-tombstones'))
        # And the in-window receipts are all still committed and replayable.
        for index in range(200):
            self.assertEqual('committed',
                             journal.lookup('op-fill-%05d' % index)['state'])

    def test_a_genuinely_full_live_journal_fails_closed_with_no_effect(self):
        # The reviewer's pinned case (c): a genuinely full store (the live-identity bound
        # reached by in-window receipts that may not be compacted) fails closed rc=124,
        # rolls back, leaves the store intact and attempts no effect.
        path = self.tmp / 'genuinely-full.json'
        moment = time.time()
        envelope = {'returncode': 0, 'stdout': 'seeded', 'stderr': ''}
        OperationJournal(str(path)).import_document(
            {'schema': 2, 'high_water': moment,
             'entries': {'op-fill-%d' % index: self._record('committed', moment, envelope)
                         for index in range(4)},
             'tombstones': {}})
        journal = OperationJournal(str(path), limit=4)
        self.assertEqual(4, journal.stats()['total'])
        records, effect = ledger()
        before = [journal.lookup('op-fill-%d' % index) for index in range(4)]
        result = run_guarded(dict(self.request, operation_id='op-over-limit'), path, effect,
                             journal_options={'limit': 4})
        self.assertEqual(124, result['returncode'], result)
        self.assertIn('no effect was attempted', result['stderr'])
        self.assertEqual([], records)
        self.assertIsNone(journal.lookup('op-over-limit'))
        self.assertEqual(before, [journal.lookup('op-fill-%d' % index) for index in range(4)])
        self.assertEqual(4, journal.stats()['total'])
        # No corruption: the store still replays and still refuses cleanly.
        for index in range(4):
            retry = run_guarded(dict(self.request, operation_id='op-fill-%d' % index), path,
                                effect, journal_options={'limit': 4})
            self.assertEqual(0, retry['returncode'], retry)
        self.assertEqual([], records)

    def test_the_admin_size_report_is_accurate(self):
        # The reviewer's pinned case (d): report the size via admin instead of evicting.
        import sqlite3
        path = self.tmp / 'report.json'
        envelope = {'returncode': 0, 'stdout': 'X' * 4096, 'stderr': ''}
        journal = OperationJournal(str(path))
        moment = time.time()
        for index in range(5):
            key = 'op-live-%d' % index
            journal.reserve(key, 'hash', 'actor:x')
            journal.complete(key, envelope, 'hash', 'actor:x')
        journal.import_document({'tombstones': {
            'op-tomb-%d' % index: {'state': 'expired', 'request_hash': 'h',
                                   'principal': 'actor:x', 'at': moment - 10,
                                   'reclaimed_at': moment - 10}
            for index in range(3)}})
        stats = journal.stats()
        conn = sqlite3.connect(str(journal.path))
        live = conn.execute("SELECT COUNT(*), COALESCE(SUM(bytes),0) FROM operations "
                            "WHERE state != 'expired'").fetchone()
        tomb = conn.execute("SELECT COUNT(*), COALESCE(SUM(bytes),0) FROM operations "
                            "WHERE state = 'expired'").fetchone()
        mode = conn.execute('PRAGMA journal_mode').fetchone()[0]
        conn.close()
        self.assertEqual(int(live[0]), stats['live'])
        self.assertEqual(int(live[0]), stats['states']['committed'])
        self.assertEqual(int(live[1]), stats['live_bytes'])
        self.assertEqual(int(tomb[0]), stats['tombstones'])
        self.assertEqual(int(tomb[1]), stats['tombstone_bytes'])
        self.assertEqual(int(live[1]) + int(tomb[1]), stats['bytes'])
        self.assertEqual(MAX_JOURNAL_BYTES, stats['limit_bytes'])
        self.assertEqual(JOURNAL_TOMBSTONE_LIMIT, stats['tombstone_limit'])
        self.assertEqual(journal.limit, stats['limit'])
        self.assertEqual('wal', mode)
        self.assertEqual('wal', stats['journal_mode'])
        self.assertTrue(stats['running_totals_match'])
        # The running totals really are the table's totals.
        self.assertEqual(stats['live'], stats['running_totals']['entries'])
        self.assertEqual(stats['bytes'], stats['running_totals']['bytes'])
        self.assertEqual(stats['tombstones'], stats['running_totals']['tombstones'])
        self.assertEqual(stats['running_totals'], stats['recount'])
        self.assertEqual(stats['file_bytes'], journal.path.stat().st_size)

    def test_the_tombstone_count_is_reported_never_a_gate(self):
        # Revision 9: the tombstone count no longer stops reclaim. At revision 8 reaching
        # it left closed receipts live, counting toward JOURNAL_LIMIT, until writes were
        # permanently refused (the reviewer's ~23.3k ops/week ceiling).
        path = self.tmp / 'tombstones.json'
        journal = OperationJournal(str(path), limit=1000, tombstone_limit=4,
                                   committed_retention=10)
        for index in range(20):
            key = 'op-%03d' % index
            journal.reserve(key, 'hash', 'actor:x')
            journal.complete(key, {'returncode': 0, 'stdout': 'x', 'stderr': ''},
                             'hash', 'actor:x')
        self.assertEqual(20, journal.reclaim_expired(now=time.time() + 60))
        stats = journal.stats()
        self.assertEqual(20, stats['tombstones'])
        self.assertEqual(4, stats['tombstone_limit'])
        self.assertTrue(stats['over_tombstones'])
        self.assertEqual(0, stats['total'])
        identities = list(journal._load()) + list(journal._tombstones())
        self.assertEqual(20, len(set(identities)))
        records, effect = ledger()
        options = {'limit': 15, 'tombstone_limit': 4, 'committed_retention': 10}
        for index in range(20):
            retry = run_guarded(dict(self.request, operation_id='op-%03d' % index), path,
                                effect, journal_options=options)
            self.assertEqual(2, retry['returncode'], retry)
        self.assertEqual([], records)
        # Tombstones above the advisory size never block a write, even with a live
        # bound (15) below the tombstone count (20).
        for index in range(10):
            result = run_guarded(dict(self.request, operation_id='op-new-%d' % index), path,
                                 effect, journal_options=options)
            self.assertEqual(0, result['returncode'], result)
        self.assertEqual(10, len(records))
        self.assertEqual(20, journal.stats()['tombstones'])

    def test_fail_closed_leaves_the_store_intact_and_attempts_no_effect(self):
        path = self.tmp / 'closed.json'
        journal = OperationJournal(str(path), limit=2, max_envelope=64)
        request = dict(self.request)
        for index in range(2):
            key = 'op-live-%d' % index
            journal.reserve(key, 'hash', 'actor:x')
            journal.mark_unknown(key)
        records, effect = ledger()
        before = [journal.lookup('op-live-%d' % index) for index in range(2)]
        retry = run_guarded(dict(request, operation_id='op-blocked'), path, effect,
                            journal_options={'limit': 2, 'max_envelope': 64})
        self.assertEqual(124, retry['returncode'], retry)
        self.assertIn('no effect was attempted', retry['stderr'])
        self.assertEqual([], records)
        self.assertIsNone(journal.lookup('op-blocked'))
        self.assertEqual(before, [journal.lookup('op-live-%d' % index) for index in range(2)])
        self.assertEqual(2, journal.stats()['total'])

    def test_oversized_envelope_is_reported_uncertain_not_replayed(self):
        path = self.tmp / 'big.json'
        request = dict(self.request, operation_id='op-big')
        request_hash = http_authority.operation_hash(request)
        journal = OperationJournal(str(path), max_envelope=64)
        journal.reserve('op-big', request_hash, principal_key(request))
        journal.complete('op-big', {'returncode': 0, 'stdout': 'Z' * 4096, 'stderr': ''},
                         request_hash, principal_key(request))
        entry = journal.lookup('op-big')
        self.assertTrue(entry.get('envelope_omitted'))
        self.assertIsNone(entry.get('envelope'))
        records, effect = ledger()
        retry = run_guarded(request, path, effect)
        # The pre-fix boundary replayed the whole oversized envelope as a result.
        self.assertEqual(124, retry['returncode'], retry)
        self.assertEqual([], records)

    def test_prune_is_the_only_explicit_removal(self):
        path = self.tmp / 'prune.json'
        journal = OperationJournal(str(path))
        records, effect = ledger()
        request = dict(self.request, operation_id='op-prune')
        run_guarded(request, path, effect)
        self.assertIsNotNone(journal.lookup('op-prune'))
        stats = journal.stats()
        self.assertEqual(1, stats['states']['committed'])
        removed = journal.prune(time.time() + 1)
        self.assertEqual(1, removed)
        self.assertIsNone(journal.lookup('op-prune'))

    def test_journal_full_is_raised_before_the_effect(self):
        path = self.tmp / 'raise.json'
        journal = OperationJournal(str(path), limit=1)
        journal.reserve('op-first', 'hash', 'actor:x')
        with self.assertRaises(JournalFull):
            journal.reserve('op-second', 'hash', 'actor:x')
        self.assertEqual(1, len(journal._load()))


@unittest.skipUnless(os.name == 'posix', 'endpoint.py imports fcntl; POSIX only')
class RealEndpointAuthorityCase(unittest.TestCase):
    """The SSH worker entry point itself, with a disposable canonical runtime."""

    def setUp(self):
        import importlib.util
        self.tmp = unique_dir('endpoint4-')
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.root = self.tmp / 'root'
        (self.root / 'bin').mkdir(parents=True)
        (self.root / 'projects' / 'probe' / '.beads').mkdir(parents=True)
        (self.root / 'projects' / 'probe' / '.beads' / 'metadata.json').write_text(
            '{}', encoding='utf-8')
        (self.root / 'deployment.private.json').write_text(
            json.dumps({'password': 'probe'}), encoding='utf-8')
        bd = self.root / 'bin' / 'bd'
        bd.write_text('#!/bin/sh\necho \'{"id":"proj-1","title":"x"}\'\nexit 0\n',
                      encoding='utf-8')
        bd.chmod(0o755)
        spec = importlib.util.spec_from_file_location('real_endpoint', str(ROOT / 'endpoint.py'))
        self.endpoint = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.endpoint)
        self.config = AuthorityConfig(str(self.tmp / 'authority.json'))
        self.config_path = self.tmp / 'authority.json'
        self.config_path.write_text(json.dumps(authority_state(project='probe')),
                                    encoding='utf-8')

    def test_hostile_authority_block_is_ignored_on_the_ssh_path(self):
        canary_lock = self.tmp / 'ssh-caller' / 'nested' / 'x.lock'
        canary_store = self.tmp / 'ssh-canary.json'
        canary_store.write_text('CANARY-NOT-JSON', encoding='utf-8')
        request = {'project': 'probe', 'actor': 'attacker', 'action': 'bd', 'args': ['create', 'x'],
                   'operation_id': 'op-endpoint-hostile',
                   'authority': {'via': 'session', 'user_id': 'usr_a',
                                 'session_hash': 'sess_a', 'project': 'probe',
                                 'capability': 'tasks.write',
                                 'store': str(canary_store), 'lock': str(canary_lock)}}
        result = self.endpoint.execute(self.root, request)
        self.assertEqual(0, result['returncode'], result)
        self.assertFalse(canary_lock.exists(), 'SSH request created a caller-chosen lock')
        self.assertFalse(canary_lock.parent.exists())

    def test_launch_configured_endpoint_uses_server_authority(self):
        canary_lock = self.tmp / 'http-caller' / 'nested' / 'x.lock'
        canary_store = self.tmp / 'http-canary.json'
        canary_store.write_text('CANARY-NOT-JSON', encoding='utf-8')
        request = {'project': 'probe', 'actor': 'usr_a', 'action': 'bd', 'args': ['create', 'x'],
                   'operation_id': 'op-endpoint-configured',
                   'authority': {'via': 'session', 'user_id': 'usr_a',
                                 'session_hash': 'sess_a', 'project': 'probe',
                                 'capability': 'tasks.write',
                                 'store': str(canary_store), 'lock': str(canary_lock)}}
        result = self.endpoint.execute(self.root, request, authority_config=self.config,
                                       require_authority=True)
        self.assertEqual(0, result['returncode'], result)
        self.assertFalse(canary_lock.exists())
        # The account's descriptor does not carry another name (kittrial-5bb.184): nothing runs.
        named = dict(request, actor='attacker', operation_id='op-endpoint-named')
        refused = self.endpoint.execute(self.root, named, authority_config=self.config, require_authority=True)
        self.assertEqual((126, 403), (refused['returncode'], refused.get('authority_status')), refused)
        # A descriptor-less mutation through the trusted launch is refused.
        bare = {'project': 'probe', 'actor': 'attacker', 'action': 'bd', 'args': ['create', 'x'],
                'operation_id': 'op-endpoint-bare'}
        refused = self.endpoint.execute(self.root, bare, authority_config=self.config,
                                        require_authority=True)
        self.assertEqual(126, refused['returncode'], refused)

    def test_timeout_after_a_native_commit_does_not_duplicate(self):
        marker = self.tmp / 'native-created.jsonl'
        calls = {'n': 0}
        real_run = self.endpoint.subprocess.run

        def fake_run(argv, **kwargs):
            calls['n'] += 1
            if calls['n'] == 1:
                marker.write_text('committed\n', encoding='utf-8')
                raise subprocess.TimeoutExpired(argv, 120)
            return real_run(argv, **kwargs)

        self.endpoint.subprocess.run = fake_run
        try:
            request = {'project': 'probe', 'actor': 'usr_a', 'action': 'bd',
                       'args': ['create', 'x'], 'operation_id': 'op-endpoint-timeout',
                       'authority': authority_descriptor('usr_a', 'sess_a', project='probe')}
            first = self.endpoint.execute(self.root, request, authority_config=self.config,
                                          require_authority=True)
            retry = self.endpoint.execute(self.root, request, authority_config=self.config,
                                          require_authority=True)
        finally:
            self.endpoint.subprocess.run = real_run
        self.assertEqual(124, first['returncode'], first)
        self.assertEqual(124, retry['returncode'], retry)
        self.assertEqual(1, calls['n'], 'the native command ran a second time')
        self.assertEqual('committed\n', marker.read_text(encoding='utf-8'))


# ==================================================================== round 5
# The three round-5 review requests. Each class carries the negative case the
# pre-fix revision exhibited and the fixed behaviour, so it fails on rev4.

def runner_for(invocations=None):
    """A NativeRunner over a dispatch that records invocations and returns stdout."""
    calls = [] if invocations is None else invocations

    def dispatch(argv):
        calls.append(list(argv))
        return 'ok'

    return NativeRunner(dispatch), calls


class PreEffectValidationCase(unittest.TestCase):
    """1. validation-errors-become-uncertain."""

    def setUp(self):
        self.tmp = unique_dir('preeffect5-')
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.journal = self.tmp / 'journal.json'

    @staticmethod
    def _request(operation_id):
        return {'project': 'p', 'actor': 'a', 'action': 'review',
                'args': ['task-1', '@attachment:0'], 'operation_id': operation_id}

    def test_refusal_before_any_write_keeps_the_real_error_and_releases(self):
        runner, calls = runner_for()
        effects = {'n': 0}

        def effect():
            effects['n'] += 1
            runner(['export', '--all'])
            if effects['n'] == 1:
                raise ValueError('Invalid attachment')
            return {'returncode': 0, 'stdout': 'after-release', 'stderr': ''}

        request = self._request('op-refusal')
        # The pre-fix boundary flattened this to a generic 124 and held the identity,
        # so an identical retry returned 124 forever.
        with self.assertRaisesRegex(ValueError, 'Invalid attachment'):
            run_guarded(request, self.journal, effect, runner=runner)
        self.assertIsNone(OperationJournal(self.journal).lookup('op-refusal'))
        self.assertEqual([['export', '--all']], calls)
        retry = run_guarded(request, self.journal, effect, runner=runner)
        self.assertEqual(0, retry['returncode'], retry)
        self.assertEqual(2, effects['n'], 'the released identity did not re-execute')

    def test_refusal_after_a_write_stays_uncertain_and_holds_the_identity(self):
        runner, _ = runner_for()
        effects = {'n': 0}

        def effect():
            effects['n'] += 1
            runner(['comments', 'add', 'task-1', 'body'])
            raise ValueError('Owner changed during handoff')

        request = self._request('op-postwrite')
        first = run_guarded(request, self.journal, effect, runner=runner)
        self.assertEqual(124, first['returncode'], first)
        self.assertIn('Owner changed during handoff', first['stderr'])
        retry = run_guarded(request, self.journal, effect, runner=runner)
        self.assertEqual(124, retry['returncode'], retry)
        self.assertEqual(1, effects['n'])
        self.assertEqual('unknown',
                         OperationJournal(self.journal).lookup('op-postwrite')['state'])

    def test_an_unrecognized_verb_fails_safe_to_uncertain(self):
        runner, _ = runner_for()

        def effect():
            runner(['frobnicate', 'task-1'])
            raise ValueError('refused after an unknown write verb')

        first = run_guarded(self._request('op-unknown-verb'), self.journal, effect,
                            runner=runner)
        self.assertEqual(124, first['returncode'], first)
        self.assertIsNotNone(OperationJournal(self.journal).lookup('op-unknown-verb'))

    def test_without_a_runner_a_refusal_is_still_uncertain(self):
        def effect():
            raise ValueError('unproven refusal')

        result = run_guarded(self._request('op-unproven'), self.journal, effect)
        self.assertEqual(124, result['returncode'], result)
        self.assertEqual('unknown',
                         OperationJournal(self.journal).lookup('op-unproven')['state'])

    def test_verb_classification_treats_unknown_verbs_as_writes(self):
        self.assertFalse(is_mutating_invocation(['export', '--all']))
        self.assertFalse(is_mutating_invocation(['show', 'task-1', '--json']))
        self.assertFalse(is_mutating_invocation(['comments', 'task-1', '--json']))
        self.assertFalse(is_mutating_invocation(['merge-slot', 'check', '--json']))
        self.assertTrue(is_mutating_invocation(['comments', 'add', 'task-1', 'body']))
        self.assertTrue(is_mutating_invocation(['merge-slot', 'acquire', '--holder', 'a']))
        self.assertTrue(is_mutating_invocation(['update', 'task-1', '--json']))
        self.assertTrue(is_mutating_invocation(['create', '--title', 'x']))
        self.assertTrue(is_mutating_invocation(['set-state', 'task-1', 'implemented=passed']))
        self.assertTrue(is_mutating_invocation([]))
        self.assertTrue(is_mutating_invocation(['brand-new-verb']))

    def test_plain_dry_run_preflight_is_not_a_write(self):
        self.assertFalse(is_mutating_invocation(['create', 'x', '--parent', 'p-1', '--dry-run']))
        # bd's `update` has no `--dry-run` and refuses it: not a preflight (kittrial-rtuv).
        self.assertTrue(is_mutating_invocation(['update', 'task-1', '--status', 'open', '--dry-run']))
        self.assertTrue(is_mutating_invocation(['create', 'x', '--dry-run=false']))
        self.assertTrue(is_mutating_invocation(['create', 'x', '--dry-run', '--dry-run=false']))
        self.assertTrue(is_mutating_invocation(['create', 'x', '--', '--dry-run']))
        self.assertTrue(is_mutating_invocation(['comments', 'add', 'task-1', '--dry-run']))
        self.assertTrue(is_mutating_invocation(['close', 'task-1', '--dry-run']))


class JournalRetentionCase(unittest.TestCase):
    """19. Short committed receipts, durable tombstones and the clock-skew guard."""

    def setUp(self):
        self.tmp = unique_dir('retention6-')
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.request = {'project': 'p', 'actor': 'x', 'action': 'bd',
                        'args': ['create', 'x']}

    def _record(self, state='committed', at=None, out='seeded'):
        return {'state': state,
                'request_hash': http_authority.operation_hash(self.request),
                'principal': principal_key(self.request),
                'at': time.time() if at is None else at,
                'envelope': {'returncode': 0, 'stdout': out, 'stderr': ''}}

    def _seed(self, path, count, age=0, state='committed'):
        moment = time.time() - age
        document = {'schema': 2, 'high_water': time.time(),
                    'entries': {'op-fill-%05d' % index:
                                self._record(state, moment - index)
                                for index in range(count)},
                    'tombstones': {}}
        OperationJournal(str(path)).import_document(document)
        return document

    def _age(self, path, operation_id, seconds):
        journal = OperationJournal(str(path))
        record = journal.lookup(operation_id)
        self.assertIsNotNone(record)
        record['at'] = time.time() - seconds
        journal.import_document({'entries': {operation_id: record}})

    def test_a_full_journal_of_live_reservations_still_fails_closed(self):
        path = self.tmp / 'live.json'
        self._seed(path, 3, state='unknown')
        records, effect = ledger()
        result = run_guarded(dict(self.request, operation_id='op-new'), path, effect,
                             journal_options={'limit': 3})
        # Only genuinely live reservations fail closed: nothing is evicted, no effect
        # runs, and the oldest identity is still reported as uncertain.
        self.assertEqual(124, result['returncode'], result)
        self.assertEqual([], records)
        oldest = run_guarded(dict(self.request, operation_id='op-fill-00000'), path, effect,
                             journal_options={'limit': 3})
        self.assertEqual(124, oldest['returncode'], oldest)
        self.assertEqual([], records)

    def test_expired_identities_are_reclaimed_instead_of_locking_out(self):
        path = self.tmp / 'expired.json'
        self._seed(path, 3, age=JOURNAL_COMMITTED_RETENTION_SECONDS + 60)
        records, effect = ledger()
        result = run_guarded(dict(self.request, operation_id='op-new'), path, effect,
                             journal_options={'limit': 3})
        # The pre-fix journal returned 124 here until an operator pruned by hand.
        self.assertEqual(0, result['returncode'], result)
        self.assertEqual(['ran'], records)
        stats = OperationJournal(str(path), limit=3).stats()
        self.assertEqual(1, stats['total'])
        self.assertEqual(3, stats['tombstones'])

    def test_an_in_window_retry_replays_and_never_re_runs(self):
        path = self.tmp / 'replay.json'
        records, effect = ledger()
        request = dict(self.request, operation_id='op-replay')
        first = run_guarded(request, path, effect)
        retry = run_guarded(request, path, effect)
        self.assertEqual(0, first['returncode'], first)
        self.assertEqual('ran', retry['stdout'])
        self.assertEqual(['ran'], records)

    def test_an_expired_retry_is_refused_not_replayed_or_re_run(self):
        path = self.tmp / 'stale.json'
        request = dict(self.request, operation_id='op-stale')
        moment = time.time() - JOURNAL_COMMITTED_RETENTION_SECONDS - 60
        OperationJournal(str(path)).import_document({
            'high_water': time.time(), 'tombstones': {},
            'entries': {'op-stale': {
                'state': 'committed', 'request_hash': http_authority.operation_hash(request),
                'principal': principal_key(request), 'at': moment,
                'envelope': {'returncode': 0, 'stdout': 'stale', 'stderr': ''}}}})
        records, effect = ledger()
        result = run_guarded(request, path, effect)
        self.assertEqual(2, result['returncode'], result)
        self.assertIn('expired', result['stderr'])
        self.assertEqual([], records)
        # The expired record is retained until reclaimed or capacity pressure.
        self.assertIsNotNone(OperationJournal(str(path)).lookup('op-stale'))

    def test_reclaim_expired_and_stats_are_operator_visible(self):
        path = self.tmp / 'operator.json'
        self._seed(path, 3, age=JOURNAL_COMMITTED_RETENTION_SECONDS + 60)
        journal = OperationJournal(str(path))
        stats = journal.stats()
        self.assertEqual(3, stats['expired'])
        self.assertEqual(JOURNAL_RETENTION_SECONDS, stats['retention'])
        self.assertEqual(3, journal.reclaim_expired())
        # Reclaim writes a tombstone instead of dropping the identity, so a retry is
        # still refused rather than treated as a brand-new operation.
        tombstone = journal.lookup('op-fill-00000')
        self.assertIsNotNone(tombstone)
        self.assertEqual('expired', tombstone['state'])
        self.assertEqual(3, journal.stats()['tombstones'])
        self.assertEqual(0, journal.stats()['expired'])

    def test_reclaim_expired_keeps_in_window_identities(self):
        path = self.tmp / 'mixed.json'
        document = self._seed(path, 2, age=JOURNAL_COMMITTED_RETENTION_SECONDS + 60)
        document['entries']['op-fresh'] = self._record('committed', time.time())
        OperationJournal(str(path)).import_document({'entries':
                                                     {'op-fresh':
                                                      document['entries']['op-fresh']}})
        journal = OperationJournal(str(path))
        self.assertEqual(2, journal.reclaim_expired())
        fresh = journal.lookup('op-fresh')
        self.assertIsNotNone(fresh)
        self.assertEqual('committed', fresh['state'])
        self.assertEqual(2, journal.stats()['tombstones'])

    def test_retry_of_a_reclaimed_committed_op_creates_zero_new_effects(self):
        path = self.tmp / 'reclaimed-committed.json'
        request = dict(self.request, operation_id='op-committed')
        records, effect = ledger()
        first = run_guarded(request, path, effect)
        self.assertEqual(0, first['returncode'], first)
        self._age(path, 'op-committed', JOURNAL_COMMITTED_RETENTION_SECONDS + 60)
        self.assertEqual(1, OperationJournal(str(path)).reclaim_expired())
        retry = run_guarded(request, path, effect)
        self.assertEqual(2, retry['returncode'], retry)
        self.assertIn('expired', retry['stderr'])
        self.assertEqual(1, len(records))
        self.assertEqual('expired',
                         OperationJournal(str(path)).lookup('op-committed')['state'])

    def test_retry_of_a_reclaimed_uncertain_op_creates_zero_new_effects(self):
        path = self.tmp / 'reclaimed-uncertain.json'
        request = dict(self.request, operation_id='op-uncertain')
        records = []

        def effect():
            records.append('ran')
            raise RuntimeError('after the reservation')

        first = run_guarded(request, path, effect)
        self.assertEqual(124, first['returncode'], first)
        self._age(path, 'op-uncertain', JOURNAL_RETENTION_SECONDS + 60)
        self.assertEqual(1, OperationJournal(str(path)).reclaim_expired())
        retry = run_guarded(request, path, effect)
        self.assertEqual(2, retry['returncode'], retry)
        self.assertIn('expired', retry['stderr'])
        self.assertEqual(1, len(records))

    def test_capacity_reclaim_tombstones_instead_of_re_running(self):
        path = self.tmp / 'automatic.json'
        self._seed(path, 3, age=JOURNAL_COMMITTED_RETENTION_SECONDS + 60)
        records, effect = ledger()
        result = run_guarded(dict(self.request, operation_id='op-new'), path, effect,
                             journal_options={'limit': 3})
        self.assertEqual(0, result['returncode'], result)
        retry = run_guarded(dict(self.request, operation_id='op-fill-00000'), path, effect,
                            journal_options={'limit': 3})
        # The pre-fix automatic reclaim dropped the seed, so this retry re-ran it.
        self.assertEqual(2, retry['returncode'], retry)
        self.assertIn('expired', retry['stderr'])
        self.assertEqual(['ran'], records)

    def test_a_jumped_forward_clock_does_not_let_reclaim_drop_live_entries(self):
        path = self.tmp / 'skew.json'
        high = time.time()
        self._seed(path, 3)
        real_time = time.time
        try:
            time.time = lambda: high + 8 * 24 * 3600
            records, effect = ledger()
            result = run_guarded(dict(self.request, operation_id='op-new'), path, effect,
                                 journal_options={'limit': 3})
            stats = OperationJournal(str(path), limit=3).stats()
        finally:
            time.time = real_time
        self.assertEqual(124, result['returncode'], result)
        self.assertEqual([], records)
        self.assertTrue(stats['clock_skewed'])
        self.assertEqual(3, stats['total'])
        self.assertEqual(0, stats['tombstones'])
        # With the clock corrected the in-window receipt still replays; it never ran.
        replay = run_guarded(dict(self.request, operation_id='op-fill-00000'), path,
                             lambda: {'returncode': 0, 'stdout': 'ran', 'stderr': ''},
                             journal_options={'limit': 3})
        self.assertEqual(0, replay['returncode'], replay)
        self.assertEqual('seeded', replay['stdout'])
        self.assertEqual([], records)

    def test_repeated_saves_during_a_jump_keep_the_original_anchor(self):
        # Repeated writes during a +8 d jump keep the store suspect with the original
        # anchor: nothing is reclaimed, the receipt stays committed and the uncertain
        # reservation stays live.
        path = self.tmp / 'ratchet.json'
        request = dict(self.request)
        digest = http_authority.operation_hash(request)
        principal = principal_key(request)
        journal = OperationJournal(str(path))
        journal.reserve('op-k', digest, principal)
        journal.complete('op-k', {'returncode': 0, 'stdout': 'keeper', 'stderr': ''},
                         digest, principal)
        journal.reserve('op-u', digest, principal)
        journal.mark_unknown('op-u')
        start = journal.stats()['clock_persisted']['high_water']
        real = time.time()
        clock = [real]
        real_time = time.time
        records, effect = ledger()
        try:
            time.time = lambda: clock[0]
            clock[0] = real + 8 * 24 * 3600
            for index in range(6):
                clock[0] += 60
                result = run_guarded(dict(request, operation_id='op-skew-%d' % index), path,
                                     effect)
                self.assertEqual(0, result['returncode'], result)
                stats = OperationJournal(str(path)).stats()
                self.assertTrue(stats['clock_skewed'])
                self.assertEqual(start, stats['anchor'])
                self.assertEqual(0, stats['tombstones'])
                self.assertEqual('committed',
                                 OperationJournal(str(path)).lookup('op-k')['state'])
                self.assertEqual('unknown',
                                 OperationJournal(str(path)).lookup('op-u')['state'])
            # Reclaim does nothing while suspect.
            self.assertEqual(0, OperationJournal(str(path)).reclaim_expired())
            self.assertEqual(0, OperationJournal(str(path)).stats()['tombstones'])
            self.assertEqual(6, len(records))
            baseline = len(records)
            # Corrected: the committed receipt REPLAYS, the reservation reports 124.
            clock[0] = real + 60
            replay = run_guarded(dict(request, operation_id='op-k'), path, effect)
            self.assertEqual(0, replay['returncode'], replay)
            self.assertEqual('keeper', replay['stdout'])
            uncertain = run_guarded(dict(request, operation_id='op-u'), path, effect)
            self.assertEqual(124, uncertain['returncode'], uncertain)
            self.assertEqual(baseline, len(records))
            self.assertEqual(0, OperationJournal(str(path)).stats()['tombstones'])
            # A jump that persists past the settle hour is accepted: reclaim then
            # compacts the closed windows to tombstones (refused, never re-run). The
            # skewed rows carry the raw (+8 d) stamp, so they are still in-window.
            clock[0] = real + 8 * 24 * 3600 + 2 * 3600
            self.assertEqual(2, OperationJournal(str(path)).reclaim_expired())
            stats = OperationJournal(str(path)).stats()
            self.assertFalse(stats['clock_skewed'])
            self.assertEqual(2, stats['tombstones'])
            for index in range(6):
                self.assertEqual('committed', OperationJournal(str(path)).lookup(
                    'op-skew-%d' % index)['state'])
            refused = run_guarded(dict(request, operation_id='op-k'), path, effect)
            self.assertEqual(2, refused['returncode'], refused)
            self.assertEqual(baseline, len(records))
        finally:
            time.time = real_time

    def test_a_read_during_a_forward_jump_uses_the_trusted_clock(self):
        # Revision 10 trusted clock: during a +8 d jump the store is suspect and the
        # trusted clock counts only the time elapsed since the step, from the anchor.
        # A 60-second-old committed receipt replays and a live uncertain reservation
        # reports 124, during the jump and after the correction.
        path = self.tmp / 'read-skew.json'
        request = dict(self.request)
        digest = http_authority.operation_hash(request)
        principal = principal_key(request)
        journal = OperationJournal(str(path))
        journal.reserve('op-k', digest, principal)
        journal.complete('op-k', {'returncode': 0, 'stdout': 'keeper', 'stderr': ''},
                         digest, principal)
        journal.reserve('op-ku', digest, principal)
        journal.mark_unknown('op-ku')
        real = time.time()
        records, effect = ledger()
        clock = [real + 8 * 24 * 3600]
        real_time = time.time
        try:
            time.time = lambda: clock[0]
            # While suspect only the time elapsed since the step counts: the trusted
            # clock is the anchor, so the 60-second-old receipt REPLAYS during the jump.
            self.assertLessEqual(journal.trusted_now(), real + 1)
            committed = run_guarded(dict(request, operation_id='op-k'), path, effect)
            self.assertEqual(0, committed['returncode'], committed)
            self.assertEqual('keeper', committed['stdout'])
            uncertain = run_guarded(dict(request, operation_id='op-ku'), path, effect)
            self.assertEqual(124, uncertain['returncode'], uncertain)
            self.assertIn('unknown', uncertain['stderr'])
            self.assertEqual([], records)
            # A fresh write during the jump is stamped with the RAW clock (a future
            # stamp only lengthens retention) and makes the store suspect.
            run_guarded(dict(request, operation_id='op-during'), path, effect)
            self.assertEqual(clock[0], journal.lookup('op-during')['at'])
            stats = journal.stats()
            self.assertTrue(stats['suspect'])
            self.assertTrue(stats['clock_skewed'])
            self.assertEqual(clock[0], stats['suspect_since'])
            self.assertLessEqual(stats['anchor'], real + 1)
            self.assertEqual(0, stats['tombstones'])
            # Corrected to 60 s after the real write: replay and uncertainty again.
            clock[0] = real + 60
            again = run_guarded(dict(request, operation_id='op-k'), path, effect)
            self.assertEqual(0, again['returncode'], again)
            self.assertEqual('keeper', again['stdout'])
            self.assertEqual(124, run_guarded(dict(request, operation_id='op-ku'), path,
                                              effect)['returncode'])
            self.assertEqual(1, len(records))
            # The operator reset re-arms detection; normal expiry then resumes.
            OperationJournal(str(path)).reset_high_water()
            self.assertFalse(journal.stats()['suspect'])
            # Writes less than 24 h apart keep the store trusted; the receipt's window
            # then closes on the real clock and it is refused, never re-run.
            clock[0] = real + 0.6 * 24 * 3600
            run_guarded(dict(request, operation_id='op-steady'), path, effect)
            clock[0] = real + 1.3 * 24 * 3600
            stale = run_guarded(dict(request, operation_id='op-k'), path, effect)
            self.assertEqual(2, stale['returncode'], stale)
            self.assertIn('expired', stale['stderr'])
            self.assertEqual(2, len(records))
        finally:
            time.time = real_time

    def test_a_crash_between_schema_creation_and_legacy_import_still_migrates(self):
        # The reviewer's P1 probe: a crash after the schema exists but before the legacy
        # import must not leave an empty store that ignores the still-present JSON.
        path = self.tmp / 'crash.json'
        request = dict(self.request)
        digest = http_authority.operation_hash(request)
        principal = principal_key(request)
        legacy = {'schema': 2, 'high_water': time.time(),
                  'entries': {'op-legacy': {
                      'state': 'committed', 'request_hash': digest, 'principal': principal,
                      'at': time.time(), 'envelope': {'returncode': 0, 'stdout': 'LEGACY',
                                                      'stderr': ''}}},
                  'tombstones': {}}
        path.write_text(json.dumps(legacy), encoding='utf-8')

        class Crash(Exception):
            pass

        original = OperationJournal._migrate_legacy
        calls = []

        def crashing(self):
            # Fail exactly at the schema/import boundary, inside the creation
            # transaction; the injected failure must roll that transaction back.
            calls.append('crashed')
            raise Crash('crash between schema creation and the legacy import')

        try:
            OperationJournal._migrate_legacy = crashing
            crashed = OperationJournal(str(path))
            with self.assertRaises(Crash):
                crashed.lookup('op-legacy')
        finally:
            OperationJournal._migrate_legacy = original
        self.assertEqual(['crashed'], calls)
        # The crash left the legacy document untouched and the store without a marker.
        self.assertTrue(path.is_file())
        self.assertFalse(path.with_name(path.name + '.migrated').exists())
        # The next open completes the migration instead of ignoring the JSON.
        recovered = OperationJournal(str(path))
        entry = recovered.lookup('op-legacy')
        self.assertIsNotNone(entry, 'crashed migration lost the legacy journal')
        self.assertEqual('committed', entry['state'])
        self.assertTrue(path.with_name(path.name + '.migrated').is_file())
        self.assertFalse(path.exists())
        records, effect = ledger()
        replay = run_guarded(dict(request, operation_id='op-legacy'), path, effect)
        self.assertEqual(0, replay['returncode'], replay)
        self.assertEqual('LEGACY', replay['stdout'])
        self.assertEqual([], records)

    def test_a_crashed_migration_process_replays_the_committed_legacy_identity(self):
        # The literal reviewer driver: a subprocess whose _migrate_legacy calls
        # os._exit(9) after the schema has been created, then the same identity retried.
        if os.name != 'posix':
            self.skipTest('crash injection uses os._exit semantics on POSIX')
        path = self.tmp / 'crashproc.json'
        request = dict(self.request)
        digest = http_authority.operation_hash(request)
        principal = principal_key(request)
        path.write_text(json.dumps({
            'schema': 2, 'high_water': time.time(),
            'entries': {'op-legacy': {
                'state': 'committed', 'request_hash': digest, 'principal': principal,
                'at': time.time(),
                'envelope': {'returncode': 0, 'stdout': 'LEGACY', 'stderr': ''}}},
            'tombstones': {}}), encoding='utf-8')
        code = ("import sys, os; sys.path.insert(0, %r); import http_authority as H\n"
                "H.OperationJournal._migrate_legacy = lambda self: os._exit(9)\n"
                "H.OperationJournal(%r).lookup('x')" % (str(ROOT), str(path)))
        completed = subprocess.run([sys.executable, '-c', code], capture_output=True, text=True)
        self.assertEqual(9, completed.returncode, completed.stderr)
        self.assertTrue(path.is_file())
        records, effect = ledger()
        replay = run_guarded(dict(request, operation_id='op-legacy'), path, effect)
        self.assertEqual(0, replay['returncode'], replay)
        self.assertEqual('LEGACY', replay['stdout'])
        self.assertEqual([], records)

    def test_wal_running_totals_and_the_directed_columns(self):
        # P2e/P3: WAL is on, the running totals equal a recount, and every row carries
        # the directed actor, route, replay_until and expires_at.
        import sqlite3
        path = self.tmp / 'wal.json'
        request = dict(self.request, route='tasks.create')
        request['actor'] = 'worker-1'
        records, effect = ledger()
        run_guarded(dict(request, operation_id='op-committed'), path, effect)

        def uncertain_effect():
            raise RuntimeError('after the reservation')

        run_guarded(dict(request, operation_id='op-unknown'), path, uncertain_effect)
        store = OperationJournal(str(path)).path
        connection = sqlite3.connect(str(store))
        connection.row_factory = sqlite3.Row
        mode = connection.execute('PRAGMA journal_mode').fetchone()[0]
        rows = {row['operation_id']: row for row in
                connection.execute('SELECT * FROM operations')}
        columns = {row[1] for row in connection.execute('PRAGMA table_info(operations)')}
        connection.close()
        self.assertEqual('wal', mode)
        for column in ('actor', 'route', 'replay_until', 'expires_at'):
            self.assertIn(column, columns)
        committed = rows['op-committed']
        self.assertEqual('worker-1', committed['actor'])
        self.assertEqual('tasks.create', committed['route'])
        self.assertAlmostEqual(committed['at'] + JOURNAL_COMMITTED_RETENTION_SECONDS,
                               committed['replay_until'], delta=1)
        self.assertAlmostEqual(committed['replay_until'], committed['expires_at'], delta=1)
        unknown = rows['op-unknown']
        self.assertEqual('unknown', unknown['state'])
        self.assertEqual('worker-1', unknown['actor'])
        self.assertAlmostEqual(unknown['at'] + JOURNAL_RETENTION_SECONDS,
                               unknown['replay_until'], delta=1)
        journal = OperationJournal(str(path))
        stats = journal.stats()
        self.assertTrue(stats['running_totals_match'])
        self.assertEqual(stats['running_totals'], stats['recount'])
        # The journal is written and read through the trusted clock, which is the raw
        # clock here because no jump has happened.
        self.assertAlmostEqual(time.time(), journal.trusted_now(), delta=5)
        self.assertEqual(2, stats['total'])

    def test_a_legacy_json_journal_is_migrated_once_and_keeps_its_identities(self):
        path = self.tmp / 'legacy.json'
        moment = time.time() - JOURNAL_COMMITTED_RETENTION_SECONDS - 60
        request = dict(self.request)
        legacy = {'schema': 2, 'high_water': time.time(),
                  'entries': {'op-legacy-live': self._record('committed', time.time())},
                  'tombstones': {'op-legacy-tomb':
                                 {'state': 'expired',
                                  'request_hash': http_authority.operation_hash(request),
                                  'principal': principal_key(request), 'at': moment,
                                  'reclaimed_at': moment}}}
        path.write_text(json.dumps(legacy), encoding='utf-8')
        journal = OperationJournal(str(path))
        # The store is beside the document the caller named, and the legacy document is
        # imported exactly once and kept for audit under a .migrated name.
        self.assertEqual('legacy.sqlite3', journal.path.name)
        self.assertEqual('committed', journal.lookup('op-legacy-live')['state'])
        self.assertTrue(journal.path.is_file())
        self.assertTrue(path.with_name('legacy.json.migrated').is_file())
        self.assertFalse(path.exists())
        self.assertEqual('expired', journal.lookup('op-legacy-tomb')['state'])
        self.assertEqual(2, len(journal._load()) + len(journal._tombstones()))
        records, effect = ledger()
        retry = run_guarded(dict(request, operation_id='op-legacy-tomb'), path, effect)
        self.assertEqual(2, retry['returncode'], retry)
        replay = run_guarded(dict(request, operation_id='op-legacy-live'), path, effect)
        self.assertEqual(0, replay['returncode'], replay)
        self.assertEqual('seeded', replay['stdout'])
        self.assertEqual([], records)
        # The legacy flat (schema-1) shape migrates too.
        flat = self.tmp / 'flat.json'
        flat.write_text(json.dumps({'op-flat': self._record('committed', time.time())}),
                        encoding='utf-8')
        migrated = OperationJournal(str(flat))
        self.assertEqual('committed', migrated.lookup('op-flat')['state'])
        self.assertGreater(migrated.stats()['high_water'], 0)

    def test_the_default_store_path_is_the_documented_sqlite_file(self):
        project = self.tmp / 'projects' / 'p'
        project.mkdir(parents=True)
        self.assertEqual('.http-operations.sqlite3', journal_path(project).name)
        self.assertEqual('.http-operations.json', LEGACY_JOURNAL_FILENAME)
        # The live store is one indexed row per identity, not a whole-document rewrite.
        journal = OperationJournal(str(journal_path(project)))
        journal.reserve('op-one', 'hash', 'actor:x')
        journal.complete('op-one', {'returncode': 0, 'stdout': 'x', 'stderr': ''},
                         'hash', 'actor:x')
        self.assertEqual('committed', journal.lookup('op-one')['state'])
        self.assertGreater(journal_path(project).stat().st_size, 0)
        self.assertGreaterEqual(JOURNAL_TOMBSTONE_LIMIT, 1)
        self.assertEqual(JOURNAL_TOMBSTONE_LIMIT, journal.stats()['tombstone_limit'])


class SshPrincipalClaimCase(unittest.TestCase):
    """3. ssh-can-claim-principal."""

    def setUp(self):
        self.tmp = unique_dir('sshclaim5-')
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.server_store = self.tmp / 'server-state.json'
        self.server_store.write_text(json.dumps(authority_state()), encoding='utf-8')
        self.config = AuthorityConfig(str(self.server_store))
        self.journal = self.tmp / 'journal.json'

    @staticmethod
    def _request(actor, operation_id):
        return {'project': 'p', 'actor': actor, 'action': 'bd', 'args': ['create', 'x'],
                'operation_id': operation_id,
                'authority': authority_descriptor('usr_a', 'sess_a')}

    def test_an_ssh_descriptor_cannot_claim_another_principal(self):
        # The pre-fix boundary read the request's authority block even with no authority
        # store configured, so an SSH caller could write under another principal's
        # identity and a later authenticated retry replayed the forged envelope.
        self.assertEqual('actor:attacker', principal_key(self._request('attacker', 'x')))
        self.assertEqual('user:usr_a|cred:-|session:sess_a',
                         principal_key(self._request('attacker', 'x'), True))
        forged, effect = ledger()
        first = run_guarded(self._request('attacker', 'op-forged'), self.journal, effect)
        self.assertEqual(0, first['returncode'], first)
        self.assertEqual('actor:attacker',
                         OperationJournal(self.journal).lookup('op-forged')['principal'])
        # The authenticated HTTP call as the claimed principal is a clean conflict.
        second = run_guarded(self._request('attacker', 'op-forged'), self.journal, effect,
                             authority_config=self.config, require_authority=True)
        self.assertEqual(2, second['returncode'], second)
        self.assertEqual(1, len(forged))

    def test_a_configured_descriptor_still_binds_the_real_principal(self):
        records, effect = ledger()
        result = run_guarded(self._request('attacker', 'op-http'), self.journal, effect,
                             authority_config=self.config, require_authority=True)
        self.assertEqual(0, result['returncode'], result)
        entry = OperationJournal(self.journal).lookup('op-http')
        self.assertEqual('user:usr_a|cred:-|session:sess_a', entry['principal'])


class PreEffectValidationHttpCase(EndpointCase):
    """1. A canonical pre-write refusal is a client error, not UncertainOutcome."""

    def test_approve_without_a_contribution_is_a_clean_invalid_request(self):
        alex, project = self.setup_project()
        task_id = self.create_task(alex, project, 'approve without contribution').data['id']
        self.assertEqual(200, self.request('POST', '/v1/projects/%s/tasks/%s/claim'
                                           % (project, task_id), {}, token=alex).status)
        response = self.request(
            'POST', '/v1/projects/%s/tasks/%s/reviews' % (project, task_id),
            {'operation': 'approve', 'schema_version': 1, 'previous': None,
             'operation_id': 'op-' + secrets.token_hex(6),
             'contribution': 'c0ffee1234', 'summary': 'accepted'}, token=alex)
        # rev4 turned this real canonical refusal into UncertainOutcome (503).
        self.assertEqual(422, response.status, response.data)
        self.assertEqual('invalid_payload', response.data['error']['code'])


class JournalRetentionHttpCase(EndpointCase):
    """19. A full journal of past-window receipts must not lock out HTTP writes."""

    def test_past_window_receipts_do_not_lock_out_authenticated_http_writes(self):
        alex, project = self.setup_project()
        legacy = self.canonical_root / project / LEGACY_JOURNAL_FILENAME
        legacy.parent.mkdir(parents=True, exist_ok=True)
        moment = time.time() - JOURNAL_COMMITTED_RETENTION_SECONDS - 60
        # 2500 records is past the old 2000-entry limit; the endpoint must compact
        # them to tombstones instead of refusing the authenticated mutation. This also
        # exercises the one-time legacy-document migration through the real endpoint.
        data = {'schema': 2, 'high_water': time.time(), 'tombstones': {}, 'entries': {}}
        for index in range(2500):
            data['entries']['op-seed-%05d' % index] = {
                'state': 'committed', 'request_hash': 'seed', 'principal': 'actor:seed',
                'at': moment - index,
                'envelope': {'returncode': 0, 'stdout': 'seeded', 'stderr': ''}}
        legacy.write_text(json.dumps(data), encoding='utf-8')
        created = self.create_task(alex, project, 'after a full expired journal',
                                   key='after-full-journal-0001')
        # rev4/rev5 refused every authenticated mutation with 503/124 until an operator
        # pruned by hand.
        self.assertEqual(201, created.status, created.data)
        journal = OperationJournal(str(journal_path(legacy.parent)))
        self.assertEqual(2500, journal.stats()['tombstones'])
        # The migrated document is kept for audit and is not read a second time.
        self.assertTrue(legacy.with_name(legacy.name + '.migrated').is_file())
        self.assertFalse(legacy.exists())
        identities = list(journal._load()) + list(journal._tombstones())
        self.assertEqual(2501, len(identities))


@unittest.skipUnless(os.name == 'posix', 'endpoint.py imports fcntl; POSIX only')
class RealEndpointPreEffectCase(unittest.TestCase):
    """1. The refusal and release through the real ``endpoint.py`` entry point."""

    def setUp(self):
        self.tmp = unique_dir('endpoint5-')
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.root = self.tmp / 'root'
        (self.root / 'bin').mkdir(parents=True)
        (self.root / 'projects' / 'probe' / '.beads').mkdir(parents=True)
        (self.root / 'projects' / 'probe' / '.beads' / 'metadata.json').write_text(
            '{}', encoding='utf-8')
        (self.root / 'deployment.private.json').write_text(
            json.dumps({'password': 'probe'}), encoding='utf-8')
        bd = self.root / 'bin' / 'bd'
        bd.write_text('#!/bin/sh\necho \'{"id":"proj-1","title":"x"}\'\nexit 0\n',
                      encoding='utf-8')
        bd.chmod(0o755)

    def _invoke(self, request):
        completed = subprocess.run([sys.executable, str(ROOT / 'endpoint.py'),
                                    '--root', str(self.root)],
                                   input=json.dumps(request), text=True, encoding='utf-8',
                                   capture_output=True, timeout=60)
        self.assertFalse(completed.returncode, completed.stderr)
        return json.loads(completed.stdout)

    def _journal(self):
        return OperationJournal(str(self.root / 'projects' / 'probe'
                                    / '.http-operations.json'))

    def test_review_payload_mismatch_keeps_rc_two_and_releases(self):
        request = {'project': 'probe', 'actor': 'attacker', 'action': 'review',
                   'args': ['kittrial-1', '@attachment:0'],
                   'attachments': {'0': {'flag': '--file', 'text': '{}'}},
                   'operation_id': 'op-real-review'}
        first = self._invoke(request)
        self.assertEqual(2, first['returncode'], first)
        self.assertIn('Payload task mismatch', first['stderr'])
        self.assertIsNone(self._journal().lookup('op-real-review'))
        # The identity was released: the identical retry re-executes and refuses again
        # with the real message rather than returning 124 forever.
        second = self._invoke(request)
        self.assertEqual(2, second['returncode'], second)
        self.assertIn('Payload task mismatch', second['stderr'])

    def test_unknown_work_flag_keeps_rc_two_and_releases(self):
        request = {'project': 'probe', 'actor': 'attacker', 'action': 'work',
                   'args': ['--nope'], 'operation_id': 'op-real-work'}
        first = self._invoke(request)
        self.assertEqual(2, first['returncode'], first)
        self.assertIn('unrecognized arguments', first['stderr'])
        self.assertIsNone(self._journal().lookup('op-real-work'))
        second = self._invoke(request)
        self.assertEqual(2, second['returncode'], second)


@unittest.skipUnless(os.name == 'posix', 'admin.py operator commands are POSIX only')
class JournalOperatorCommandCase(unittest.TestCase):
    """2. The documented operator recovery path for the operation journal."""

    def setUp(self):
        self.tmp = unique_dir('adminjournal5-')
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.root = self.tmp / 'root'
        self.project = self.root / 'projects' / 'probe'
        (self.project / '.beads').mkdir(parents=True)
        (self.project / '.beads' / 'metadata.json').write_text('{}', encoding='utf-8')

    def _run(self, *extra):
        completed = subprocess.run([sys.executable, str(ROOT / 'admin.py'),
                                    '--root', str(self.root), 'journal', 'probe', *extra],
                                   text=True, encoding='utf-8', capture_output=True, timeout=60)
        self.assertEqual(0, completed.returncode, completed.stderr)
        return json.loads(completed.stdout)

    def test_inspect_reclaim_and_prune(self):
        legacy = self.project / LEGACY_JOURNAL_FILENAME
        legacy.write_text(json.dumps({
            'op-expired': {'state': 'committed', 'request_hash': 'h',
                           'principal': 'actor:x',
                           'at': time.time() - JOURNAL_RETENTION_SECONDS - 60,
                           'envelope': {'returncode': 0, 'stdout': '', 'stderr': ''}},
            'op-live': {'state': 'committed', 'request_hash': 'h', 'principal': 'actor:x',
                        'at': time.time(),
                        'envelope': {'returncode': 0, 'stdout': '', 'stderr': ''}}}),
            encoding='utf-8')
        inspected = self._run()
        self.assertEqual(2, inspected['stats']['total'])
        self.assertEqual(1, inspected['stats']['expired'])
        # The default inspection is the size report the reviewer asked for: rows by
        # state, bytes on disk and the configured bounds.
        for field in ('states', 'tombstones', 'live_bytes', 'tombstone_bytes', 'bytes',
                      'limit', 'limit_bytes', 'tombstone_limit', 'over_bytes',
                      'over_tombstones', 'over_limit', 'journal_mode', 'file_bytes',
                      'running_totals', 'recount', 'running_totals_match'):
            self.assertIn(field, inspected['stats'])
        self.assertTrue(inspected['stats']['running_totals_match'])
        self.assertEqual('wal', inspected['stats']['journal_mode'])
        self.assertFalse(inspected['stats']['over_limit'])
        # ``--stats`` is the same explicit inspection.
        explicit = self._run('--stats')
        self.assertEqual(inspected['stats']['total'], explicit['stats']['total'])
        reclaimed = self._run('--reclaim-expired')
        self.assertEqual(1, reclaimed['reclaimed'])
        self.assertEqual(1, reclaimed['stats']['total'])
        self.assertEqual(1, reclaimed['stats']['tombstones'])
        self.assertGreater(reclaimed['stats']['tombstone_bytes'], 0)
        pruned = self._run('--prune-before', str(time.time() + 1))
        self.assertEqual(1, pruned['pruned'])
        self.assertEqual(0, pruned['stats']['total'])

    def test_reset_high_water_is_the_explicit_clock_recovery(self):
        journal = OperationJournal(str(journal_path(self.project)))
        journal.reserve('op-committed', 'h', 'actor:x')
        journal.complete('op-committed', {'returncode': 0, 'stdout': '', 'stderr': ''},
                         'h', 'actor:x')
        record = journal.lookup('op-committed')
        record['at'] = time.time() - JOURNAL_COMMITTED_RETENTION_SECONDS - 60
        journal.import_document({'entries': {'op-committed': record}})
        real = journal.stats()['high_water']
        ahead = real + 8 * 24 * 3600
        # While the clock is implausibly ahead of the persisted mark, reclaim refuses and
        # the closed-window identity is not dropped.
        self.assertEqual(0, journal.reclaim_expired(now=ahead))
        stats = journal.stats(now=ahead)
        self.assertTrue(stats['clock_skewed'])
        self.assertEqual(0, stats['reclaimable'])
        self.assertEqual(0, stats['tombstones'])
        self.assertEqual('committed', journal.lookup('op-committed')['state'])
        # The operator reset accepts the corrected clock; reclaim then compacts the
        # closed window to a tombstone rather than dropping the identity.
        reset = self._run('--reset-high-water')
        self.assertAlmostEqual(time.time(), reset['high_water'], delta=30)
        self.assertFalse(reset['stats']['clock_skewed'])
        reclaimed = self._run('--reset-high-water', '--reclaim-expired')
        self.assertEqual(1, reclaimed['reclaimed'])
        self.assertEqual(1, reclaimed['stats']['tombstones'])
        self.assertEqual('expired',
                         OperationJournal(str(journal_path(self.project))).lookup(
                             'op-committed')['state'])


class ResultsBoundCase(EndpointCase):
    """21. Results and idempotency receipts live in the store with time-only retention."""

    def test_the_state_document_never_carries_results_or_receipts(self):
        alex, project = self.setup_project()
        for index in range(24):
            created = self.create_task(alex, project, 'task %d' % index,
                                       key='bound-key-%05d' % index)
            self.assertEqual(201, created.status, created.data)
        state = self.service.state
        # Neither map is in the JSON document any more, so it cannot grow with the
        # number of keyed operations.
        self.assertNotIn('idempotency', state)
        self.assertNotIn('results', state['canonical'])
        document = json.loads(self.service.store.path.read_text(encoding='utf-8'))
        self.assertNotIn('idempotency', document)
        self.assertNotIn('results', document['canonical'])
        stats = self.service.store.records.stats()
        self.assertEqual(24, stats['kinds']['result']['total'])
        self.assertEqual(24, stats['kinds']['idempotency']['total'])
        self.assertEqual('wal', stats['journal_mode'])
        # No count/byte eviction: every one of the 24 records is retained.
        self.assertGreater(stats['kinds']['result']['total'], 8)

    def test_a_keyed_retry_is_served_from_the_record_store(self):
        alex, project = self.setup_project()
        first = self.create_task(alex, project, 'first', key='stable-key-0001')
        self.assertEqual(201, first.status, first.data)
        # The replay path is the record store, not a JSON map inside the state document.
        self.assertNotIn('results', self.service.state['canonical'])
        for _ in range(4):
            retry = self.create_task(alex, project, 'first', key='stable-key-0001')
            self.assertEqual(201, retry.status, retry.data)
            self.assertEqual(first.data['id'], retry.data['id'])
        self.assertEqual(1, self.service.store.records.stats()['kinds']['result']['total'])
        self.assertEqual(1, len([row for row in self.canonical_rows()
                                 if row.get('title') == 'first']))

    def test_a_stored_result_is_replayed_and_never_duplicates_the_effect(self):
        alex, project = self.setup_project()
        first = self.create_task(alex, project, 'keeper', key='steady-key-0001')
        self.assertEqual(201, first.status, first.data)
        task_id = first.data['id']
        for index in range(6):
            self.create_task(alex, project, 'filler %d' % index,
                             key='filler-key-%05d' % index)
        retry = self.create_task(alex, project, 'keeper', key='steady-key-0001')
        self.assertEqual(201, retry.status, retry.data)
        self.assertEqual(task_id, retry.data['id'])
        # The results are retained by time, not evicted by count: the older record is
        # still there (revision 7 would have evicted it at its 2-entry/2 MiB bound).
        self.assertEqual(7, self.service.store.records.stats()['kinds']['result']['total'])
        self.assertEqual(1, len([row for row in self.canonical_rows()
                                 if row.get('title') == 'keeper']))

    def test_records_are_purged_by_age_only(self):
        alex, project = self.setup_project()
        created = self.create_task(alex, project, 'aged', key='aged-key-0001')
        self.assertEqual(201, created.status, created.data)
        records = self.service.store.records
        self.assertEqual(1, records.stats()['kinds']['result']['total'])
        # Nothing is due yet: no record is dropped by count or size.
        self.assertEqual(0, records.purge())
        self.assertEqual(1, records.stats()['kinds']['result']['total'])
        # A step of more than 24 h is suspect: nothing is purged for the settle hour.
        future = time.time() + RESULT_RETENTION_SECONDS + 60
        self.assertEqual(0, records.purge(now=future))
        self.assertTrue(records.stats(now=future)['suspect'])
        self.assertEqual(1, records.stats()['kinds']['result']['total'])
        # The 24 h step itself is credited (it was not confirmed time), so after the
        # settle hour the record is still inside its confirmed window...
        self.assertEqual(0, records.purge(now=future + 3600))
        self.assertFalse(records.stats(now=future + 3600)['suspect'])
        self.assertEqual(0, records.purge(now=future + 23 * 3600))
        # ...and is removed once confirmed time (steps under 24 h) passes its window.
        self.assertGreaterEqual(records.purge(now=future + 46 * 3600), 1)
        self.assertEqual(0, records.stats()['kinds'].get('result', {}).get('total', 0))

    def test_a_legacy_state_document_migrates_its_keyed_records_once(self):
        alex, project = self.setup_project()
        document = json.loads(self.service.store.path.read_text(encoding='utf-8'))
        digest = 'd' * 64
        document['idempotency'] = {digest: {
            'principal': 'usr_legacy', 'project_id': project, 'route': 'tasks.create',
            'request_hash': 'h', 'state': 'committed', 'status': 201,
            'response': {'id': 'legacy-task'}, 'canonical': True,
            'created_at': now_iso(time.time()),
            'expires_at': time.time() + IDEMPOTENCY_TTL_SECONDS}}
        document['canonical']['results'] = {'legacy-key': {'id': 'legacy-task'}}
        self.service.store.path.write_text(json.dumps(document), encoding='utf-8')
        reloaded = Store(self.service.store.path)
        state = reloaded.state
        self.assertNotIn('idempotency', state)
        self.assertNotIn('results', state['canonical'])
        record = reloaded.records.get('idempotency', digest)
        self.assertIsNotNone(record)
        self.assertEqual('legacy-task', record['response']['id'])
        self.assertEqual({'id': 'legacy-task'},
                         reloaded.records.get('result', 'legacy-key')['result'])
        # The migrated document is persisted without the maps.
        on_disk = json.loads(reloaded.path.read_text(encoding='utf-8'))
        self.assertNotIn('idempotency', on_disk)
        self.assertNotIn('results', on_disk['canonical'])

    def test_result_helpers_read_and_write_the_record_store(self):
        alex, project = self.setup_project()
        self.assertFalse(result_is_stored(self.service, 'probe-key'))
        self.service.result_put('probe-key', {'ok': True})
        self.assertTrue(result_is_stored(self.service, 'probe-key'))
        self.assertEqual({'ok': True}, self.service.result_get('probe-key'))
        self.assertFalse(self.service.has_result('absent-key'))

    def test_the_admin_size_report_covers_the_records_store(self):
        alex, project = self.setup_project()
        self.create_task(alex, project, 'reported', key='report-key-0001')
        stats = self.service.store.records.stats()
        self.assertEqual(1, stats['kinds']['result']['total'])
        self.assertGreater(stats['kinds']['result']['bytes'], 0)
        self.assertGreater(stats['file_bytes'], 0)


class JournalBackupCase(unittest.TestCase):
    """22. The project journal is captured by a native backup and restored by restore-new."""

    def setUp(self):
        import types as _types
        from unittest.mock import patch
        self._patch = patch
        self.tmp = unique_dir('journalbackup-')
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.root = self.tmp / 'root'
        self.source = self.root / 'projects' / 'source'
        self.source.mkdir(parents=True)
        (self.root / 'backups' / 'source').mkdir(parents=True)
        self._fake_fcntl = _types.SimpleNamespace(flock=lambda *a, **k: None, LOCK_EX=2, LOCK_NB=4, LOCK_UN=8, LOCK_SH=1)
        self._modules = patch.dict(sys.modules, {'fcntl': self._fake_fcntl})
        self._modules.start()
        self.addCleanup(self._modules.stop)

    def _seed(self, operation_id):
        request = {'project': 'source', 'actor': 'worker-1', 'action': 'bd',
                   'args': ['create', 'x'], 'route': 'tasks.create'}
        journal = OperationJournal(str(journal_path(self.source)))
        journal.reserve(operation_id, http_authority.operation_hash(request),
                        principal_key(request))
        journal.complete(operation_id,
                         {'returncode': 0, 'stdout': 'BACKED-UP', 'stderr': ''},
                         http_authority.operation_hash(request), principal_key(request))
        return request

    def test_a_consistent_snapshot_is_taken_and_restored(self):
        import admin
        request = self._seed('op-backed-up')
        self._seed('op-second')
        with self._patch.object(admin, 'run_bd', return_value='synced'):
            self.assertEqual('synced', admin.backup_project(self.root, 'source'))
        snapshot = admin.journal_snapshot_path(self.root, 'source')
        self.assertTrue(snapshot.is_file(), 'backup did not capture the journal')
        # The snapshot is a readable journal database with both identities.
        admin._check_journal_database(snapshot)
        import sqlite3
        connection = sqlite3.connect(str(snapshot))
        ids = {row[0] for row in connection.execute('SELECT operation_id FROM operations')}
        connection.close()
        self.assertEqual({'op-backed-up', 'op-second'}, ids)
        # Live writes after the backup do not reach the snapshot.
        self._seed('op-after-backup')
        # Restore into a new project directory and replay the backed-up identity.
        destination = self.root / 'projects' / 'destination'
        destination.mkdir()
        restored = admin.restore_journal(snapshot, destination / admin.JOURNAL_STORE_NAME)
        self.assertEqual(destination / admin.JOURNAL_STORE_NAME, restored)
        restored_journal = OperationJournal(str(journal_path(destination)))
        self.assertEqual('committed', restored_journal.lookup('op-backed-up')['state'])
        self.assertIsNone(restored_journal.lookup('op-after-backup'))
        records, effect = ledger()
        replay = run_guarded(dict(request, operation_id='op-backed-up'),
                             journal_path(destination), effect)
        self.assertEqual(0, replay['returncode'], replay)
        self.assertEqual('BACKED-UP', replay['stdout'])
        self.assertEqual([], records)

    def test_restore_new_restores_the_journal_snapshot(self):
        import admin
        import contextlib
        import io
        from unittest.mock import patch as _patch
        self._seed('op-restored')
        with self._patch.object(admin, 'run_bd', return_value='synced'):
            admin.backup_project(self.root, 'source')

        def fake_add(root, name, requirements_default=True):
            (root / 'projects' / name).mkdir(parents=True, exist_ok=True)

        argv = ['admin.py', '--root', str(self.root), 'restore-new', 'source', 'destination']
        # admin.root_path validates a Linux path, so on Windows it refuses the temporary
        # root before restore-new runs; the other tests in this case patch it the same way.
        with _patch.object(admin, 'add_project', side_effect=fake_add), \
                _patch.object(admin, 'root_path', return_value=self.root), \
                _patch.object(admin, 'run_bd', return_value='restored'), \
                _patch.object(sys, 'argv', argv), contextlib.redirect_stdout(io.StringIO()):
            admin.main()
        destination = self.root / 'projects' / 'destination'
        restored = OperationJournal(str(journal_path(destination)))
        self.assertEqual('committed', restored.lookup('op-restored')['state'])

    def test_a_missing_snapshot_is_not_an_error_but_a_corrupt_one_is_refused(self):
        import admin
        self._seed('op-x')
        self.assertIsNone(admin.snapshot_journal(self.source / 'absent.sqlite3',
                                                 self.root / 'backups' / 'absent.sqlite3'))
        self.assertIsNone(admin.restore_journal(self.root / 'backups' / 'absent.sqlite3',
                                                self.tmp / 'nowhere.sqlite3'))
        corrupt = self.root / 'backups' / 'corrupt.sqlite3'
        corrupt.write_bytes(b'not a database at all')
        with self.assertRaises(ValueError):
            admin.restore_journal(corrupt, self.tmp / 'target.sqlite3')
        self.assertFalse((self.tmp / 'target.sqlite3').exists())


    def test_restore_new_with_a_corrupt_snapshot_creates_nothing(self):
        import admin
        import contextlib
        import io
        from unittest.mock import patch as _patch
        self._seed('op-restored')
        with self._patch.object(admin, 'run_bd', return_value='synced'):
            admin.backup_project(self.root, 'source')
        snapshot = admin.journal_snapshot_path(self.root, 'source')
        data = bytearray(snapshot.read_bytes())
        # Keep the header, corrupt every later page.
        for offset in range(4096, len(data)):
            data[offset] = 0xA5
        snapshot.write_bytes(bytes(data))
        calls = []

        def fake_add(root, name, requirements_default=True):
            calls.append(('add_project', name))
            (root / 'projects' / name).mkdir(parents=True, exist_ok=True)

        def fake_bd(*args, **kwargs):
            calls.append(('run_bd', args))
            return 'restored'

        argv = ['admin.py', '--root', str(self.root), 'restore-new', 'source', 'destination']
        with _patch.object(admin, 'add_project', side_effect=fake_add), \
                _patch.object(admin, 'run_bd', side_effect=fake_bd), \
                _patch.object(admin, 'restore_coordination',
                              side_effect=lambda *a: calls.append(('coordination', a))), \
                _patch.object(sys, 'argv', argv), contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaises(ValueError):
                admin.main()
        self.assertEqual([], calls)
        self.assertFalse((self.root / 'projects' / 'destination').exists())

    def test_a_snapshot_without_the_journal_schema_is_refused(self):
        import admin
        import sqlite3
        other = self.root / 'backups' / 'other.sqlite3'
        connection = sqlite3.connect(str(other))
        connection.execute('CREATE TABLE operations (operation_id TEXT)')
        connection.commit()
        connection.close()
        with self.assertRaises(ValueError) as caught:
            admin._check_journal_database(other)
        self.assertIn('meta', str(caught.exception))


class ClockHarness(unittest.TestCase):
    """Shared fixture for the trusted-clock cases (patched clock, one journal path)."""

    HOUR = 3600
    DAY = 24 * 3600

    def setUp(self):
        from unittest.mock import patch
        self.tmp = unique_dir('trustedclock9-')
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.path = self.tmp / 'projects' / 'p' / http_authority.JOURNAL_FILENAME
        self.clock = [time.time()]
        patcher = patch.object(http_authority.time, 'time', side_effect=lambda: self.clock[0])
        patcher.start()
        self.addCleanup(patcher.stop)
        self.records, self.effect = ledger()

    def request(self, operation_id, title='x'):
        return {'project': 'p', 'actor': 'w', 'action': 'bd', 'args': ['create', title],
                'operation_id': operation_id}

    def run_op(self, operation_id, **options):
        return run_guarded(self.request(operation_id), self.path, self.effect,
                           journal_options=options or None)

    def uncertain(self, operation_id):
        def boom():
            self.records.append('ran-uncertain')
            raise OSError('lost after write')
        return run_guarded(self.request(operation_id), self.path, boom)

    def journal(self, **options):
        return OperationJournal(str(self.path), **options)

    def _rev8_store(self, high_water, rows=3):
        """Build a schema-4 (revision 8) store: high_water only, no clock state."""
        import sqlite3
        self.path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(str(self.path))
        connection.execute('CREATE TABLE meta (key TEXT PRIMARY KEY, value)')
        connection.execute('CREATE TABLE operations (%s)' % ', '.join(
            '%s %s' % column for column in OperationJournal._COLUMNS))
        connection.execute('CREATE INDEX operations_state_at ON operations (state, at)')
        connection.execute('CREATE INDEX operations_tombstone_age ON operations (reclaimed_at)')
        request = self.request('seed')
        for index in range(rows):
            connection.execute(
                'INSERT INTO operations (operation_id, state, request_hash, principal, at, '
                'envelope, bytes) VALUES (?, ?, ?, ?, ?, ?, ?)',
                ('op-old-%d' % index, 'committed', http_authority.operation_hash(request),
                 principal_key(request), high_water - index,
                 json.dumps({'returncode': 0, 'stdout': 'old', 'stderr': ''}), 10))
        for key, value in (('schema', 4), ('high_water', high_water), ('live_count', rows),
                           ('tombstone_count', 0), ('total_bytes', 10 * rows),
                           ('legacy_migrated', 4)):
            connection.execute('INSERT INTO meta (key, value) VALUES (?, ?)', (key, value))
        connection.commit()
        connection.close()

    def _schema_view(self):
        import sqlite3
        connection = sqlite3.connect(str(self.path))
        try:
            meta = dict(connection.execute('SELECT key, value FROM meta'))
            indexes = {row[0] for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'index'")}
            nulls = connection.execute(
                'SELECT COUNT(*) FROM operations WHERE replay_until IS NULL '
                'OR expires_at IS NULL').fetchone()[0]
        finally:
            connection.close()
        return meta, indexes, nulls


class TrustedClockCase(ClockHarness):
    """23. Revision 9 trusted clock: suspicion settles; idle gaps never freeze the journal."""

    def test_an_idle_gap_settles_without_an_operator(self):
        for gap in (30 * self.HOUR, 2.6 * self.DAY):
            with self.subTest(gap=gap):
                self.path = self.tmp / ('gap-%d' % gap) / http_authority.JOURNAL_FILENAME
                del self.records[:]
                friday = self.clock[0]
                self.assertEqual(0, self.run_op('op-fri')['returncode'])
                self.clock[0] = friday + gap
                monday = self.clock[0]
                self.assertEqual(0, self.run_op('op-mon')['returncode'])
                stats = self.journal().stats()
                self.assertTrue(stats['suspect'])
                self.assertEqual(friday, stats['anchor'])
                self.assertEqual(monday, stats['suspect_since'])
                # Rows carry the raw clock, never the mark.
                self.assertEqual(monday, self.journal().lookup('op-mon')['at'])
                # A receipt committed 60 s earlier replays; nothing was reclaimed yet.
                self.clock[0] += 60
                replay = self.run_op('op-mon')
                self.assertEqual(0, replay['returncode'], replay)
                self.assertEqual(2, len(self.records))
                self.assertEqual('committed', self.journal().lookup('op-fri')['state'])
                # After the settle hour the next write clears suspicion and reclaims.
                self.clock[0] = monday + self.HOUR + 1
                self.assertEqual(0, self.run_op('op-mon-2')['returncode'])
                stats = self.journal().stats()
                self.assertFalse(stats['suspect'])
                self.assertFalse(stats['clock_skewed'])
                self.assertEqual('expired', self.journal().lookup('op-fri')['state'])
                # Daily operation afterwards: never refused, reclaim keeps running.
                codes = {}
                for day in range(1, 7):
                    self.clock[0] = monday + day * self.DAY
                    for index in range(4):
                        self.clock[0] += 600
                        rc = self.run_op('op-d%d-%d' % (day, index))['returncode']
                        codes[rc] = codes.get(rc, 0) + 1
                    self.clock[0] += 60
                    replay = self.run_op('op-d%d-3' % day)
                    self.assertEqual(0, replay['returncode'], replay)
                    self.assertFalse(self.journal().stats()['suspect'])
                self.assertEqual({0: 24}, codes)
                # A receipt from five days ago is refused as expired, never re-run.
                ran = len(self.records)
                old = self.run_op('op-d1-0')
                self.assertEqual(2, old['returncode'], old)
                self.assertEqual(ran, len(self.records))
                self.assertEqual('expired', self.journal().lookup('op-d1-0')['state'])
                stats = self.journal().stats()
                self.assertTrue(stats['running_totals_match'])
                self.assertLessEqual(stats["live"], 8)
                self.clock[0] += self.DAY

    def test_a_long_idle_gap_does_not_refuse_writes_at_a_scaled_limit(self):
        # The reviewer's full probe, scaled: limit 200, a 30 h gap, then one op every
        # 10 minutes for three days. Revision 8 refused from day 1.4.
        options = {'limit': 200}
        self.assertEqual(0, self.run_op('op-start', **options)['returncode'])
        self.clock[0] += 30 * self.HOUR
        codes = {}
        for index in range(432):
            self.clock[0] += 600
            rc = self.run_op('op-%d' % index, **options)['returncode']
            codes[rc] = codes.get(rc, 0) + 1
        self.assertEqual({0: 432}, codes)
        stats = self.journal(**options).stats()
        self.assertFalse(stats['clock_skewed'])
        self.assertLessEqual(stats['live'], 150)

    def test_a_corrected_forward_jump_replays_and_keeps_uncertainty(self):
        real = self.clock[0]
        self.assertEqual(0, self.run_op('op-k')['returncode'])
        self.assertEqual(124, self.uncertain('op-ku')['returncode'])
        ran = len(self.records)
        self.clock[0] = real + 8 * self.DAY
        self.assertEqual(124, self.run_op('op-ku')['returncode'])
        self.assertEqual(0, self.run_op('op-j')['returncode'])
        self.assertTrue(self.journal().stats()['suspect'])
        # Corrected inside the hour: the committed receipt replays, the uncertain
        # reservation reports 124, nothing is re-executed or reclaimed.
        self.clock[0] = real + 120
        replay = self.run_op('op-k')
        self.assertEqual(0, replay['returncode'], replay)
        self.assertEqual(124, self.run_op('op-ku')['returncode'])
        self.assertEqual(ran + 1, len(self.records))
        self.assertEqual(0, self.journal().stats()['tombstones'])
        # Two real days later, still suspect (the jump left high_water in the future,
        # so no time has elapsed since the step): the trusted clock stays at the anchor,
        # so the receipt still replays and the uncertain one reports 124; nothing is
        # re-executed and nothing is reclaimed.
        self.clock[0] = real + 2 * self.DAY
        self.assertTrue(self.journal().stats()['suspect'])
        self.assertEqual(real, self.journal().trusted_now())
        self.assertEqual(0, self.run_op('op-k')['returncode'])
        self.assertEqual(124, self.run_op('op-ku')['returncode'])
        self.assertEqual(ran + 1, len(self.records))
        # The operator reset re-arms detection and normal operation resumes.
        self.journal().reset_high_water()
        self.assertEqual(0, self.run_op('op-after')['returncode'])
        stats = self.journal().stats()
        self.assertFalse(stats['suspect'])
        self.assertEqual('expired', self.journal().lookup('op-k')['state'])
        self.assertEqual('unknown', self.journal().lookup('op-ku')['state'])

    def test_a_jump_that_persists_past_the_settle_hour_is_accepted_without_reexecution(self):
        real = self.clock[0]
        self.assertEqual(0, self.run_op('op-a')['returncode'])
        self.assertEqual(124, self.uncertain('op-u')['returncode'])
        ran = len(self.records)
        self.clock[0] = real + 8 * self.DAY
        self.assertEqual(0, self.run_op('op-j1')['returncode'])
        self.assertEqual('committed', self.journal().lookup('op-a')['state'])
        self.clock[0] += self.HOUR + 1
        self.assertEqual(0, self.run_op('op-j2')['returncode'])
        stats = self.journal().stats()
        self.assertFalse(stats['suspect'])
        # Both pre-jump identities were compacted to tombstones: refused, never re-run.
        self.assertEqual('expired', self.journal().lookup('op-a')['state'])
        self.assertEqual('expired', self.journal().lookup('op-u')['state'])
        self.assertEqual(2, self.run_op('op-a')['returncode'])
        self.assertEqual(2, self.run_op('op-u')['returncode'])
        self.assertEqual(ran + 2, len(self.records))

    def test_a_backward_step_is_not_suspect(self):
        real = self.clock[0]
        self.assertEqual(0, self.run_op('op-1')['returncode'])
        self.clock[0] = real - 3 * self.DAY
        self.assertEqual(0, self.run_op('op-2')['returncode'])
        stats = self.journal().stats()
        self.assertFalse(stats['suspect'])
        self.assertEqual(real, stats['clock_persisted']['high_water'])

    def test_a_further_big_step_keeps_the_original_anchor(self):
        real = self.clock[0]
        self.run_op('op-1')
        self.clock[0] = real + 2 * self.DAY
        self.run_op('op-2')
        self.clock[0] = real + 5 * self.DAY
        self.run_op('op-3')
        stats = self.journal().stats()
        self.assertTrue(stats['suspect'])
        self.assertEqual(real, stats['anchor'])
        self.assertEqual(real + 5 * self.DAY, stats['suspect_since'])
        # Nothing has elapsed since the latest step: the trusted clock is the anchor,
        # and it advances with the time elapsed after the step, capped at 24 h.
        self.assertEqual(real, self.journal().trusted_now())
        self.clock[0] += 1800
        self.assertEqual(real + 1800, self.journal().trusted_now())
        state = {'suspect': True, 'anchor': 100.0, 'suspect_since': 200.0}
        self.assertEqual(100.0 + self.DAY, http_authority.clock_trusted(state, 200.0 + 2 * self.DAY))
        self.assertEqual(100.0, http_authority.clock_trusted(state, 50.0))

    def test_reset_high_water_clears_suspicion(self):
        real = self.clock[0]
        self.run_op('op-1')
        self.clock[0] = real + 3 * self.DAY
        self.run_op('op-2')
        self.assertTrue(self.journal().stats()['suspect'])
        self.assertEqual(self.clock[0], self.journal().reset_high_water())
        stats = self.journal().stats()
        self.assertFalse(stats['suspect'])
        self.assertIsNone(stats['anchor'])
        self.assertIsNone(stats['suspect_since'])
        self.assertEqual(self.clock[0], stats['high_water'])
        self.assertEqual(self.clock[0], self.journal().trusted_now())
        self.assertEqual(1, self.journal().reclaim_expired())

    def test_a_full_journal_still_settles_and_reclaims(self):
        # A refused write still commits its clock observation, so a full journal after
        # a gap settles and then reclaims instead of refusing forever.
        options = {'limit': 3}
        for index in range(3):
            self.run_op('op-%d' % index, **options)
        self.clock[0] += 3 * self.DAY
        self.assertEqual(124, self.run_op('op-new', **options)['returncode'])
        self.assertTrue(self.journal(**options).stats()['clock_persisted']['suspect'])
        self.clock[0] += self.HOUR + 1
        self.assertEqual(0, self.run_op('op-new', **options)['returncode'])
        self.assertEqual(3, self.journal(**options).stats()['tombstones'])

    def test_a_rev8_store_far_in_the_past_upgrades_atomically(self):
        from unittest.mock import patch
        old = self.clock[0] - 10 * self.DAY
        self._rev8_store(old)
        # A crash inside the upgrade transaction leaves the schema-4 store untouched.
        with patch.object(OperationJournal, '_upgrade_clock',
                          side_effect=RuntimeError('crash during upgrade')):
            with self.assertRaises(RuntimeError):
                self.journal().lookup('op-old-0')
        meta, indexes, nulls = self._schema_view()
        self.assertEqual(4, int(meta['schema']))
        self.assertNotIn('suspect', meta)
        self.assertNotIn('operations_state_aged', indexes)
        self.assertEqual(3, nulls)
        # A clean open upgrades everything in one transaction.
        self.assertEqual('committed', self.journal().lookup('op-old-0')['state'])
        meta, indexes, nulls = self._schema_view()
        self.assertEqual(http_authority.JOURNAL_SCHEMA, int(meta['schema']))
        self.assertEqual(1, int(meta['suspect']))
        self.assertEqual(old, float(meta['anchor']))
        self.assertEqual(self.clock[0], float(meta['suspect_since']))
        self.assertIn('operations_state_aged', indexes)
        self.assertNotIn('operations_tombstone_age', indexes)
        self.assertEqual(0, nulls)
        # The upgraded store settles like any idle gap: no freeze.
        self.assertEqual(0, self.run_op('op-new')['returncode'])
        self.clock[0] += self.HOUR + 1
        self.assertEqual(0, self.run_op('op-new-2')['returncode'])
        stats = self.journal().stats()
        self.assertFalse(stats['suspect'])
        self.assertEqual(3, stats['tombstones'])
        # An up-to-date store runs no DDL or backfill on open.
        with patch.object(OperationJournal, '_ensure_columns',
                          side_effect=AssertionError('backfill on open')), \
                patch.object(OperationJournal, '_create_schema',
                             side_effect=AssertionError('DDL on open')):
            self.assertEqual('committed', self.journal().lookup('op-new-2')['state'])

    def test_a_recent_rev8_store_upgrades_without_suspicion(self):
        self._rev8_store(self.clock[0] - 60)
        stats = self.journal().stats()
        self.assertFalse(stats['clock_persisted']['suspect'])
        self.assertEqual(self.clock[0], stats['clock_persisted']['high_water'])
        self.assertEqual(0, self.run_op('op-old-0')['returncode'])
        self.assertEqual([], self.records)

    def test_stale_tombstone_ageing_is_an_index_range_scan(self):
        import sqlite3
        self.run_op('op-1')
        connection = sqlite3.connect(str(self.path))
        try:
            plan = ' '.join(str(row) for row in connection.execute(
                "EXPLAIN QUERY PLAN SELECT COUNT(*), COALESCE(SUM(bytes), 0) FROM operations "
                "WHERE state = 'expired' AND aged_from < ?", (0,)))
        finally:
            connection.close()
        self.assertIn('operations_state_aged', plan)
        self.assertIn('aged_from<?', plan.replace(' ', ''))


class RecordStoreClockCase(unittest.TestCase):
    """24. The HTTP record store uses the same trusted clock as the journal."""

    def setUp(self):
        from http_auth import RecordStore
        self.tmp = unique_dir('recordclock9-')
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.clock = [time.time()]
        self.store = RecordStore(self.tmp / 'state.json.records.sqlite3',
                                 clock=lambda: self.clock[0])

    def test_a_jump_neither_expires_nor_purges_until_it_settles(self):
        start = self.clock[0]
        self.store.put('idempotency', 'k', {'v': 1}, ttl=3600)
        self.clock[0] = start + 8 * 24 * 3600
        # Read during the jump: only the time elapsed since the step counts, so the
        # 1 h record is still live.
        self.assertEqual({'v': 1}, self.store.get('idempotency', 'k'))
        self.store.put('idempotency', 'k2', {'v': 2}, ttl=48 * 3600)
        stats = self.store.stats()
        self.assertTrue(stats['suspect'])
        self.assertEqual(start, stats['anchor'])
        self.assertEqual(0, self.store.purge())
        self.assertEqual({'v': 1}, self.store.get('idempotency', 'k'))
        # 61 minutes after the step: accepted, and the 1 h record is purged by age.
        self.clock[0] += 3600 + 60
        self.assertEqual(1, self.store.purge())
        self.assertFalse(self.store.stats()['suspect'])
        self.assertIsNone(self.store.get('idempotency', 'k'))
        self.assertEqual({'v': 2}, self.store.get('idempotency', 'k2'))


class ConfirmedTimelineCase(ClockHarness):
    """26. Revision 10: tombstones age on the confirmed timeline (jump credit)."""

    def test_an_accepted_jump_never_ages_out_a_tombstone_inside_its_real_horizon(self):
        # The reviewer's probe-jump-accepted: 26 days of traffic, a +8 d jump that
        # persists past the settle hour with traffic, then a correction.
        start = self.clock[0]
        for index in range(104):
            self.clock[0] = start + index * 6 * self.HOUR
            self.assertEqual(0, self.run_op('h-%d' % index)['returncode'])
        real = self.clock[0]
        self.assertEqual(0, self.run_op('op-fresh')['returncode'])
        ran = len(self.records)
        self.clock[0] = real + 8 * self.DAY
        for index in range(8):
            self.clock[0] += 600
            self.assertEqual(0, self.run_op('jump-%d' % index)['returncode'])
        stats = self.journal().stats()
        self.assertFalse(stats['suspect'])
        self.assertAlmostEqual(8 * self.DAY, stats['jump_credit'], delta=700)
        # Every identity is still recorded: the accepted jump aged no tombstone out.
        for index in range(104):
            self.assertIsNotNone(self.journal().lookup('h-%d' % index), index)
        self.clock[0] = real + 2 * self.HOUR
        ran = len(self.records)
        for index in range(104):
            retry = self.run_op('h-%d' % index)
            self.assertIn(retry['returncode'], (0, 2), retry)
        self.assertIn(self.run_op('op-fresh')['returncode'], (0, 2))
        self.assertEqual(ran, len(self.records))
        # The credit extends retention by the jump: with steady traffic after the
        # correction, h-0 (reclaimed about day 1) goes only once its confirmed-timeline
        # age passes the horizon, i.e. about 8 days later than on the raw clock.
        moment = real + 2 * self.HOUR
        index = 0
        while moment < start + 40 * self.DAY:
            moment += 12 * self.HOUR
            self.clock[0] = moment
            self.run_op('later-%d' % index)
            index += 1
            if moment < start + 39 * self.DAY:
                self.assertIsNotNone(self.journal().lookup('h-0'), moment - start)
        self.assertIsNone(self.journal().lookup('h-0'))
        self.assertAlmostEqual(8 * self.DAY, self.journal().stats()['jump_credit'], delta=700)

    def test_a_60_second_receipt_replays_during_a_jump(self):
        real = self.clock[0]
        self.assertEqual(0, self.run_op('op-k')['returncode'])
        self.clock[0] = real + 60 + 8 * self.DAY
        ran = len(self.records)
        replay = self.run_op('op-k')
        self.assertEqual(0, replay['returncode'], replay)
        self.assertEqual(ran, len(self.records))
        self.assertEqual(0, self.run_op('op-new')['returncode'])
        self.clock[0] += 1800
        self.assertEqual(0, self.run_op('op-k')['returncode'])
        self.assertEqual(real + 1800, self.journal().trusted_now())

    def test_a_corrected_jump_keeps_its_credit_across_reset(self):
        real = self.clock[0]
        self.run_op('op-1')
        self.clock[0] = real + 8 * self.DAY
        self.run_op('op-2')
        self.clock[0] = real + 120
        self.run_op('op-3')
        stats = self.journal().stats()
        self.assertTrue(stats['suspect'])
        self.assertAlmostEqual(8 * self.DAY, stats['jump_credit'], delta=1)
        self.journal().reset_high_water()
        stats = self.journal().stats()
        self.assertFalse(stats['suspect'])
        self.assertAlmostEqual(8 * self.DAY, stats['jump_credit'], delta=1)
        # A backward step never changes the credit.
        self.clock[0] -= self.DAY
        self.run_op('op-4')
        self.assertAlmostEqual(8 * self.DAY, self.journal().stats()['jump_credit'], delta=1)

    def test_weekend_gaps_keep_the_tombstone_count_bounded(self):
        # 60 simulated days: an op every 2 h from 08:00 to 18:00 on weekdays, nothing at
        # weekends (a ~62 h gap, credited). Tombstone retention is the horizon plus the
        # gaps credited since reclaim; the count stops growing and nothing inside the
        # horizon is deleted.
        start = self.clock[0]
        issued = {}
        counts = {}
        for day in range(60):
            if day % 7 in (5, 6):
                continue
            for slot in range(6):
                self.clock[0] = start + day * self.DAY + (8 + 2 * slot) * self.HOUR
                operation = 'w-%d-%d' % (day, slot)
                self.assertEqual(0, self.run_op(operation)['returncode'])
                issued[operation] = self.clock[0]
            counts[day] = self.journal().stats()['tombstones']
            if day % 7 != 4:
                continue
            # No identity inside the real horizon has been deleted.
            for operation, moment in issued.items():
                if self.clock[0] - moment < 30 * self.DAY:
                    self.assertIsNotNone(self.journal().lookup(operation), operation)
        stats = self.journal().stats()
        credit = stats['jump_credit']
        self.assertGreater(credit, 7 * 60 * self.HOUR)
        # Every surviving identity is younger than the horizon plus the total credit.
        for operation, moment in issued.items():
            if self.journal().lookup(operation) is not None:
                self.assertLess(self.clock[0] - moment, 30 * self.DAY + credit + self.DAY)
        # Bounded: the oldest identities have been deleted and the count has levelled.
        self.assertIsNone(self.journal().lookup('w-0-0'))
        late = [counts[day] for day in sorted(counts) if day >= 50]
        self.assertLessEqual(max(late) - min(late), 15)
        self.assertLess(stats['tombstones'], len(issued))

    def _rev9_store(self, high_water, suspect=False):
        """Build a schema-5 (revision 9) store: clock state, (state, reclaimed_at) index,
        no ``aged_from`` column and no ``jump_credit``."""
        import sqlite3
        self.path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(str(self.path))
        columns = [column for column in OperationJournal._COLUMNS if column[0] != 'aged_from']
        connection.execute('CREATE TABLE meta (key TEXT PRIMARY KEY, value)')
        connection.execute('CREATE TABLE operations (%s)' % ', '.join(
            '%s %s' % column for column in columns))
        connection.execute('CREATE INDEX operations_state_at ON operations (state, at)')
        connection.execute('CREATE INDEX operations_state_reclaimed '
                           'ON operations (state, reclaimed_at)')
        request = self.request('seed')
        for index in range(3):
            connection.execute(
                'INSERT INTO operations (operation_id, state, request_hash, principal, at, '
                'bytes, reclaimed_at, replay_until, expires_at) '
                'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)',
                ('tomb-%d' % index, 'expired', http_authority.operation_hash(request),
                 principal_key(request), high_water - 2 * self.DAY, 10,
                 high_water - self.DAY - index, high_water - 2 * self.DAY,
                 high_water + 29 * self.DAY))
        for key, value in (('schema', 5), ('high_water', high_water),
                           ('suspect', 1 if suspect else 0), ('live_count', 0),
                           ('tombstone_count', 3), ('total_bytes', 30),
                           ('legacy_migrated', 5)):
            connection.execute('INSERT INTO meta (key, value) VALUES (?, ?)', (key, value))
        connection.commit()
        connection.close()

    def test_a_rev9_store_upgrades_to_schema_6_atomically(self):
        import sqlite3
        from unittest.mock import patch
        high = self.clock[0] - 60
        self._rev9_store(high)
        with patch.object(OperationJournal, '_upgrade_clock',
                          side_effect=RuntimeError('killed during upgrade')):
            with self.assertRaises(RuntimeError):
                self.journal().lookup('tomb-0')
        meta, indexes, _ = self._schema_view()
        self.assertEqual(5, int(meta['schema']))
        self.assertNotIn('jump_credit', meta)
        self.assertIn('operations_state_reclaimed', indexes)
        connection = sqlite3.connect(str(self.path))
        columns = {row[1] for row in connection.execute('PRAGMA table_info(operations)')}
        connection.close()
        self.assertNotIn('aged_from', columns)
        # Clean open: one transaction adds the column, backfills it, swaps the index
        # and initialises the credit.
        self.assertEqual('expired', self.journal().lookup('tomb-0')['state'])
        meta, indexes, _ = self._schema_view()
        self.assertEqual(6, int(meta['schema']))
        self.assertEqual(0.0, float(meta['jump_credit']))
        self.assertIn('operations_state_aged', indexes)
        self.assertNotIn('operations_state_reclaimed', indexes)
        for index in range(3):
            row = self.journal().lookup('tomb-%d' % index)
            self.assertEqual(row['reclaimed_at'], row['aged_from'])
        self.assertFalse(self.journal().stats()['suspect'])
        self.assertEqual(0, self.run_op('op-new')['returncode'])

    def test_a_rev8_store_gets_zero_credit_on_upgrade(self):
        self._rev8_store(self.clock[0] - 10 * self.DAY)
        stats = self.journal().stats()
        self.assertTrue(stats['suspect'])
        self.assertEqual(0.0, stats['clock_persisted']['jump_credit'])

    def test_backup_snapshots_are_rollback_journal_files(self):
        import sqlite3
        import admin
        self.run_op('op-1')
        destination = self.tmp / 'backups' / 'p.http-operations.sqlite3'
        admin.snapshot_journal(self.path, destination)
        self.assertEqual([destination.name],
                         sorted(path.name for path in destination.parent.iterdir()))
        connection = sqlite3.connect(str(destination))
        try:
            self.assertEqual('delete',
                             connection.execute('PRAGMA journal_mode').fetchone()[0])
        finally:
            connection.close()
        self.assertEqual([destination.name],
                         sorted(path.name for path in destination.parent.iterdir()))


class RecordStoreConfirmedTimelineCase(unittest.TestCase):
    """27. Revision 11: HTTP idempotency records expire on the confirmed timeline."""

    DAY = 86400

    def setUp(self):
        from http_auth import RecordStore
        self.RecordStore = RecordStore
        self.tmp = unique_dir('recordconfirmed11-')
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.clock = [time.time()]
        self.path = self.tmp / 'state.json.records.sqlite3'
        self.store = RecordStore(self.path, clock=lambda: self.clock[0])

    def _accepted_jump(self, real):
        self.clock[0] = real + 8 * self.DAY
        for index in range(8):
            self.clock[0] += 600
            self.store.put('idempotency', 'other-%d' % index,
                           {'state': 'in_progress', 'expires_at': self.clock[0] + self.DAY})
        stats = self.store.stats()
        self.assertFalse(stats['suspect'])
        self.assertGreaterEqual(stats['jump_credit'], 8 * self.DAY)

    def test_an_accepted_jump_never_ages_a_record_out(self):
        start = self.clock[0]
        self.store.put('idempotency', 'orig', {'state': 'committed', 'status': 201,
                                               'expires_at': start + self.DAY})
        self.clock[0] += 120
        real = self.clock[0]
        self._accepted_jump(real)
        self.assertEqual(0, self.store.purge())
        self.clock[0] = real + 180
        self.assertEqual(201, self.store.get('idempotency', 'orig')['status'])
        # With steady traffic after the correction it expires once its confirmed age
        # passes 24 h, i.e. about 8 days (the credited jump) later than on the raw clock.
        self.store.reset_high_water()
        index = 0
        while self.clock[0] < start + 9.5 * self.DAY:
            self.clock[0] += 12 * 3600
            self.store.put('result', 'tick-%d' % index, {'result': index})
            index += 1
            if self.clock[0] < start + 8.9 * self.DAY:
                self.assertIsNotNone(self.store.get('idempotency', 'orig'))
        self.assertIsNone(self.store.get('idempotency', 'orig'))

    def test_rewriting_a_reservation_keeps_its_confirmed_expiry(self):
        start = self.clock[0]
        record = {'state': 'in_progress', 'expires_at': start + self.DAY}
        self.store.put('idempotency', 'k', record)
        self._accepted_jump(start + 60)
        record['state'] = 'committed'
        self.store.put('idempotency', 'k', record)
        self.clock[0] = start + 23 * 3600
        self.assertEqual('committed', self.store.get('idempotency', 'k')['state'])

    def _schema1_store(self, path, expires):
        import sqlite3
        connection = sqlite3.connect(str(path))
        connection.execute('CREATE TABLE records (kind TEXT NOT NULL, key TEXT NOT NULL, '
                           'payload TEXT, created_at REAL NOT NULL, expires_at REAL, '
                           'PRIMARY KEY (kind, key))')
        connection.execute('CREATE INDEX records_expiry ON records (kind, expires_at)')
        connection.execute('CREATE TABLE meta (key TEXT PRIMARY KEY, value)')
        connection.execute("INSERT INTO records VALUES ('idempotency', 'old', ?, ?, ?)",
                           (json.dumps({'state': 'committed'}), self.clock[0], expires))
        connection.execute("INSERT INTO meta VALUES ('high_water', ?)", (self.clock[0],))
        connection.commit()
        connection.close()

    def _schema_view(self, path):
        import sqlite3
        connection = sqlite3.connect(str(path))
        try:
            columns = {row[1] for row in connection.execute('PRAGMA table_info(records)')}
            indexes = {row[0] for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'index'")}
            meta = dict(connection.execute('SELECT key, value FROM meta'))
            rows = connection.execute(
                'SELECT expires_at, %s FROM records' % (
                    'expires_confirmed' if 'expires_confirmed' in columns else 'NULL'
                )).fetchall()
        finally:
            connection.close()
        return columns, indexes, meta, rows

    def test_a_schema_1_record_store_upgrades_atomically(self):
        from unittest.mock import patch
        path = self.tmp / 'old.records.sqlite3'
        expires = self.clock[0] + self.DAY
        self._schema1_store(path, expires)
        original = self.RecordStore._upgrade

        def killed(store, connection):
            original(store, connection)
            raise RuntimeError('killed during upgrade')
        with patch.object(self.RecordStore, '_upgrade', killed):
            with self.assertRaises(RuntimeError):
                self.RecordStore(path, clock=lambda: self.clock[0])
        columns, indexes, meta, _ = self._schema_view(path)
        self.assertNotIn('expires_confirmed', columns)
        self.assertIn('records_expiry', indexes)
        self.assertNotIn('records_schema', meta)
        store = self.RecordStore(path, clock=lambda: self.clock[0])
        columns, indexes, meta, rows = self._schema_view(path)
        self.assertIn('expires_confirmed', columns)
        self.assertIn('records_confirmed', indexes)
        self.assertNotIn('records_expiry', indexes)
        self.assertEqual(2, int(meta['records_schema']))
        self.assertEqual(0.0, float(meta['jump_credit']))
        self.assertEqual([(expires, expires)], rows)
        self.assertEqual('committed', store.get('idempotency', 'old')['state'])

    def test_an_exact_credential_retry_after_an_accepted_jump_replays_over_http(self):
        # The reviewer's probe-http-credential-jump through the real HTTP service.
        import threading
        import urllib.request
        import http_auth as auth
        clock = self.clock
        state = self.tmp / 'http.json'
        auth.Store(str(state), clock=lambda: clock[0])
        Service.bootstrap_superuser(auth.Store(str(state), clock=lambda: clock[0]),
                                    'admin', ADMIN_PASSWORD)
        service = Service(auth.Store(str(state), clock=lambda: clock[0]))

        class Args:
            backend = 'inprocess'
        httpd = create_server(service, build_backend(service, Args), host='127.0.0.1',
                              port=0)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)
        base = 'http://127.0.0.1:%d' % httpd.server_address[1]

        def call(method, path, body=None, token=None, key=None):
            headers = {'Content-Type': 'application/json'}
            if token:
                headers['Authorization'] = 'Bearer ' + token
            if key:
                headers['Idempotency-Key'] = key
            request = urllib.request.Request(
                base + path, data=json.dumps(body).encode() if body is not None else None,
                method=method, headers=headers)
            try:
                with urllib.request.urlopen(request) as reply:
                    return reply.status, json.loads(reply.read() or b'null')
            except urllib.error.HTTPError as error:
                return error.code, json.loads(error.read() or b'null')

        def login():
            status, body = call('POST', '/v1/sessions',
                                {'username': 'admin', 'password': ADMIN_PASSWORD})
            self.assertEqual(201, status, body)
            return body['session']['token']
        token = login()
        self.assertEqual(201, call('POST', '/v1/projects',
                                   {'name': 'proj one', 'project_id': 'p1'}, token,
                                   key='proj-key-00001')[0])
        body = {'label': 'ci worker', 'scopes': ['tasks'], 'actor': 'ci'}
        status, first = call('POST', '/v1/projects/p1/worker-credentials', body, token,
                             key='cred-key-000001')
        self.assertEqual(201, status, first)
        real = clock[0]
        clock[0] = real + 8 * self.DAY
        token = login()
        for index in range(8):
            clock[0] += 600
            call('POST', '/v1/projects', {'name': 'filler %d' % index}, token,
                 key='filler-key-%05d' % index)
        self.assertFalse(service.store.records.stats()['suspect'])
        clock[0] = real + 600
        token = login()
        status, retry = call('POST', '/v1/projects/p1/worker-credentials', body, token,
                             key='cred-key-000001')
        self.assertIn(status, (200, 201, 409), retry)
        if status in (200, 201):
            self.assertEqual(first['credential']['id'], retry['credential']['id'])
        labelled = [credential for credential in service.state['credentials'].values()
                    if credential.get('label') == 'ci worker']
        self.assertEqual(1, len(labelled))


class AuthExpiryMonotonicClockCase(unittest.TestCase):
    """28. Revision 12: auth expiry uses a monotone clock (kittrial-5bb.42).

    Base behaviour (``ea07999`` and earlier): a forward jump of more than the item's TTL
    makes the session, worker credential and reset value 401, and stepping the raw clock
    back to a moment before their expiry makes all three work again. Every expiry is now
    evaluated against ``max(raw now, RecordStore high_water)``, so the decision clock
    never goes backwards: the items stay refused, while a forward step still fails closed
    (early expiry, re-issue) and normal expiry is unchanged.
    """

    DAY = 86400
    USER_PASSWORD = 'alex-password-1'

    def setUp(self):
        self.tmp = unique_dir('authmono12-')
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.clock = [time.time()]
        self.store = Store(self.tmp / 'state.json', clock=lambda: self.clock[0])
        Service.bootstrap_superuser(self.store, ADMIN, ADMIN_PASSWORD)
        self.service = Service(self.store)
        self.admin = self.service.authenticate(
            self.service.login(ADMIN, ADMIN_PASSWORD)['session_token'])
        self.project = self.service.create_project(self.admin, 'Monotone')['id']

    # -- helpers ---------------------------------------------------------------
    def make_user(self, username='alex'):
        created = self.service.create_user(self.admin, username)
        self.service.change_password(self.admin, created['id'], None, self.USER_PASSWORD)
        token = self.service.login(username, self.USER_PASSWORD)['session_token']
        return created, token

    def fresh_admin(self):
        return self.service.authenticate(
            self.service.login(ADMIN, ADMIN_PASSWORD)['session_token'])

    def jump_forward(self):
        real = self.clock[0]
        self.clock[0] = real + 40 * self.DAY
        return real

    # -- the reported defect: a backward step ----------------------------------
    def test_a_backward_step_does_not_revive_an_expired_session(self):
        created, token = self.make_user()
        self.assertEqual(created['id'], self.service.authenticate(token).user_id)
        real = self.jump_forward()
        with self.assertRaises(HttpError) as caught:
            self.service.authenticate(token)
        self.assertEqual(401, caught.exception.status)
        # The host booted before NTP: the raw clock returns to a moment the session was
        # live, but the decision clock does not go back with it.
        self.clock[0] = real + 600
        with self.assertRaises(HttpError) as caught:
            self.service.authenticate(token)
        self.assertEqual(401, caught.exception.status)
        # The step is durable even though every decision above was a rejection, so a
        # restart cannot lose the floor.
        self.assertEqual(real + 40 * self.DAY,
                         self.store.records.stats()['clock_persisted']['high_water'])

    def test_a_backward_step_does_not_revive_an_expired_credential(self):
        secret = self.service.issue_credential(self.admin, self.project)['secret']
        self.assertEqual(self.admin.user_id, self.service.authenticate(secret).user_id)
        real = self.jump_forward()
        with self.assertRaises(HttpError) as caught:
            self.service.authenticate(secret)
        self.assertEqual(401, caught.exception.status)
        self.clock[0] = real + 600
        with self.assertRaises(HttpError) as caught:
            self.service.authenticate(secret)
        self.assertEqual(401, caught.exception.status)
        # A forward jump still fails closed: a credential re-issued after it works at
        # once, and the correction does not revive the old one.
        fresh = self.service.issue_credential(self.fresh_admin(), self.project)['secret']
        self.assertEqual(self.admin.user_id, self.service.authenticate(fresh).user_id)

    def test_a_backward_step_does_not_revive_an_expired_reset_value(self):
        created, _ = self.make_user()
        issued = self.service.issue_reset(self.admin, created['id'])
        digest = token_hash(issued['reset_value'])
        real = self.jump_forward()
        for identifier in (created['id'], 'alex'):
            with self.subTest(identifier=identifier, clock='jumped'):
                with self.assertRaises(HttpError) as caught:
                    self.service.redeem_reset(identifier, issued['reset_value'],
                                              'another-password-9')
                self.assertEqual(401, caught.exception.status)
        self.clock[0] = real + 600
        for identifier in (created['id'], 'alex'):
            with self.subTest(identifier=identifier, clock='corrected'):
                with self.assertRaises(HttpError) as caught:
                    self.service.redeem_reset(identifier, issued['reset_value'],
                                              'another-password-9')
                self.assertEqual(401, caught.exception.status)
        # A rejected attempt never spends the value, so the refusal was the clock.
        self.assertFalse(self.service.state['reset_tokens'][digest]['used'])

    def test_a_backward_step_does_not_revive_an_absolute_session_expiry(self):
        # Idle is long and absolute is short, so only the absolute deadline has passed
        # and the revival cannot be explained by the idle refresh.
        service = Service(self.store, session_idle=10 * self.DAY, session_absolute=3600)
        created = self.service.create_user(self.admin, 'alex')
        self.service.change_password(self.admin, created['id'], None, self.USER_PASSWORD)
        token = service.login('alex', self.USER_PASSWORD)['session_token']
        real = self.clock[0]
        self.clock[0] = real + 2 * 3600
        with self.assertRaises(HttpError):
            service.authenticate(token)
        self.clock[0] = real + 1800
        with self.assertRaises(HttpError) as caught:
            service.authenticate(token)
        self.assertEqual(401, caught.exception.status)

    # -- normal expiry is unchanged --------------------------------------------
    def test_normal_session_idle_expiry_is_unchanged(self):
        _, token = self.make_user()
        self.clock[0] += self.service.session_idle + 1
        with self.assertRaises(HttpError) as caught:
            self.service.authenticate(token)
        self.assertEqual(401, caught.exception.status)

    def test_normal_credential_expiry_is_unchanged(self):
        secret = self.service.issue_credential(self.admin, self.project)['secret']
        self.clock[0] += self.service.credential_ttl + 1
        with self.assertRaises(HttpError) as caught:
            self.service.authenticate(secret)
        self.assertEqual(401, caught.exception.status)

    def test_normal_reset_expiry_is_unchanged(self):
        created, _ = self.make_user()
        issued = self.service.issue_reset(self.admin, created['id'])
        self.clock[0] += self.service.reset_ttl + 1
        for identifier in (created['id'], 'alex'):
            with self.subTest(identifier=identifier):
                with self.assertRaises(HttpError) as caught:
                    self.service.redeem_reset(identifier, issued['reset_value'],
                                              'another-password-9')
                self.assertEqual(401, caught.exception.status)

    def test_expiry_just_inside_every_window_still_works(self):
        created, token = self.make_user()
        issued = self.service.issue_reset(self.admin, created['id'])
        secret = self.service.issue_credential(self.admin, self.project)['secret']
        self.clock[0] += self.service.session_idle - 1
        self.assertEqual(created['id'], self.service.authenticate(token).user_id)
        self.assertEqual(self.admin.user_id, self.service.authenticate(secret).user_id)
        self.service.redeem_reset(created['id'], issued['reset_value'],
                                  'another-password-9')

    def test_expiry_just_inside_every_window_still_works_through_the_body_route(self):
        created, token = self.make_user()
        issued = self.service.issue_reset(self.admin, created['id'])
        secret = self.service.issue_credential(self.admin, self.project)['secret']
        self.clock[0] += self.service.session_idle - 1
        self.assertEqual(created['id'], self.service.authenticate(token).user_id)
        self.assertEqual(self.admin.user_id, self.service.authenticate(secret).user_id)
        redeemed = self.service.redeem_reset('alex', issued['reset_value'], 'another-password-9')
        self.assertEqual(created['id'], redeemed['id'])

    # -- items issued after a corrected jump -----------------------------------
    def test_an_item_issued_after_a_corrected_jump_is_not_dead_on_arrival(self):
        created, _ = self.make_user()
        real = self.jump_forward()
        # Any observation pins the monotone clock, including a rejected one.
        with self.assertRaises(HttpError):
            self.service.authenticate('not-a-real-token')
        issued = self.service.issue_reset(self.fresh_admin(), created['id'])
        # The raw host is corrected behind the jump while high_water stays ahead: an item
        # stamped on the monotone clock is still usable and expires on that clock.
        self.clock[0] = real + 600
        self.service.redeem_reset(created['id'], issued['reset_value'],
                                  'another-password-9')
        self.assertTrue(self.service.login('alex', 'another-password-9')['session_token'])

    # -- a pinned floor must not stretch a real lifetime (rev2 review item 1) ---
    def corrected_jump_stack(self, jump, **service_kwargs):
        """A service after a forward jump of ``jump`` seconds that was then corrected.

        The jump pins ``high_water`` at ``real + jump`` and the correction leaves it
        there, so a session minted *after* the correction is stamped on the pinned floor -
        the reviewer's reproducer. Returns ``(tmp, clock, service, admin, project, real)``.
        """
        tmp = unique_dir('authpin12-')
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        clock = [time.time()]
        real = clock[0]
        store = Store(tmp / 'state.json', clock=lambda: clock[0])
        Service.bootstrap_superuser(store, ADMIN, ADMIN_PASSWORD)
        service = Service(store, **service_kwargs)
        clock[0] = real + jump
        with self.assertRaises(HttpError):
            service.authenticate('not-a-real-token')      # any observation pins it
        clock[0] = real                                   # the host clock is corrected
        admin = service.authenticate(
            service.login(ADMIN, ADMIN_PASSWORD)['session_token'])
        project = service.create_project(admin, 'Pinned')['id']
        return tmp, clock, service, admin, project, real

    def test_a_session_issued_after_a_corrected_jump_keeps_its_real_idle_limit(self):
        # The reviewer measured a session left unused for 6 h real with a 30 min idle
        # limit still authenticating, because its monotone idle deadline was stretched by
        # the pinned floor. The raw last-use stamp must expire it on the real window.
        for jump in (8 * self.DAY, 365 * self.DAY):
            with self.subTest(jump=jump):
                tmp, clock, service, admin, project, real = self.corrected_jump_stack(jump)
                created = service.create_user(admin, 'alex')
                service.change_password(admin, created['id'], None, self.USER_PASSWORD)
                token = service.login('alex', self.USER_PASSWORD)['session_token']
                session = service.state['sessions'][token_hash(token)]
                self.assertGreaterEqual(session['issued_at'], real + jump)
                self.assertAlmostEqual(real, session['issued_raw'], delta=1)
                self.assertEqual(created['id'], service.authenticate(token).user_id)
                clock[0] = real + 6 * 3600              # unused for 6 h of REAL time
                with self.assertRaises(HttpError) as caught:
                    service.authenticate(token)
                self.assertEqual(401, caught.exception.status)
                # The raw stamp is durable, so a restart cannot lose it either.
                reloaded = Service(Store(tmp / 'state.json', clock=lambda: clock[0]))
                with self.assertRaises(HttpError) as caught:
                    reloaded.authenticate(token)
                self.assertEqual(401, caught.exception.status)

    def test_a_session_issued_after_a_corrected_jump_keeps_its_real_absolute_limit(self):
        for jump in (8 * self.DAY, 365 * self.DAY):
            with self.subTest(jump=jump):
                _, clock, service, admin, project, real = self.corrected_jump_stack(
                    jump, session_idle=10 * self.DAY, session_absolute=3600)
                created = service.create_user(admin, 'alex')
                service.change_password(admin, created['id'], None, self.USER_PASSWORD)
                token = service.login('alex', self.USER_PASSWORD)['session_token']
                clock[0] = real + 3601                  # idle window is 10 d; only the
                with self.assertRaises(HttpError) as caught:   # absolute one has passed
                    service.authenticate(token)
                self.assertEqual(401, caught.exception.status)

    def test_a_credential_issued_after_a_corrected_jump_keeps_its_real_ttl(self):
        # The reviewer measured 38.0 d real for a 30 d credential at J = 8 d and 395 d at
        # J = 365 d. The raw issuance stamp must cut every one of them back to the TTL.
        for jump in (8 * self.DAY, 365 * self.DAY):
            with self.subTest(jump=jump):
                _, clock, service, admin, project, real = self.corrected_jump_stack(jump)
                issued = service.issue_credential(admin, project)
                record = service.state['credentials'][issued['id']]
                self.assertGreaterEqual(record['expires_at'] - service.credential_ttl,
                                        real + jump)
                self.assertAlmostEqual(real, record['issued_raw'], delta=1)
                self.assertEqual(admin.user_id,
                                 service.authenticate(issued['secret']).user_id)
                clock[0] = real + service.credential_ttl - 1
                self.assertEqual(admin.user_id,
                                 service.authenticate(issued['secret']).user_id)
                clock[0] = real + service.credential_ttl + 1
                with self.assertRaises(HttpError) as caught:
                    service.authenticate(issued['secret'])
                self.assertEqual(401, caught.exception.status)

    def test_a_reset_issued_after_a_corrected_jump_keeps_its_real_ttl(self):
        for jump in (8 * self.DAY, 365 * self.DAY):
            with self.subTest(jump=jump):
                _, clock, service, admin, project, real = self.corrected_jump_stack(jump)
                created = service.create_user(admin, 'alex')
                issued = service.issue_reset(admin, created['id'])
                record = service.state['reset_tokens'][token_hash(issued['reset_value'])]
                self.assertGreaterEqual(record['issued_at'], real + jump)
                self.assertAlmostEqual(real, record['issued_raw'], delta=1)
                clock[0] = real + service.reset_ttl + 1
                for identifier in (created['id'], 'alex'):
                    with self.subTest(identifier=identifier):
                        with self.assertRaises(HttpError) as caught:
                            service.redeem_reset(identifier, issued['reset_value'],
                                                 'another-password-9')
                        self.assertEqual(401, caught.exception.status)

    def test_the_rev1_backward_step_guarantee_survives_the_raw_bound(self):
        # The raw real-lifetime bound only adds refusals; the monotone half still stops a
        # backward step from reviving an item that a forward jump already expired.
        secret = self.service.issue_credential(self.admin, self.project)['secret']
        real = self.jump_forward()                       # past the TTL: 401 now
        with self.assertRaises(HttpError) as caught:
            self.service.authenticate(secret)
        self.assertEqual(401, caught.exception.status)
        self.clock[0] = real + 600                       # correction *behind* issuance
        with self.assertRaises(HttpError) as caught:
            self.service.authenticate(secret)
        self.assertEqual(401, caught.exception.status)

    def test_the_reviewers_credential_backward_step_over_http_stays_refused(self):
        # The reviewer's probe-auth-backward-step through the real HTTP service: issue a
        # credential, jump +40 d (401), step back (base: 200).
        import urllib.error
        import urllib.request
        clock = self.clock
        state = self.tmp / 'http-backward.json'
        service = Service(Store(str(state), clock=lambda: clock[0]))
        Service.bootstrap_superuser(service.store, ADMIN, ADMIN_PASSWORD)

        class Args:
            backend = 'inprocess'

        httpd = create_server(service, build_backend(service, Args()), host='127.0.0.1',
                              port=0)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)
        base = 'http://127.0.0.1:%d' % httpd.server_address[1]

        def call(method, path, body=None, token=None):
            headers = {'Content-Type': 'application/json'}
            if token:
                headers['Authorization'] = 'Bearer ' + token
            request = urllib.request.Request(
                base + path, data=json.dumps(body).encode() if body is not None else None,
                method=method, headers=headers)
            try:
                with urllib.request.urlopen(request) as reply:
                    return reply.status, json.loads(reply.read() or b'null')
            except urllib.error.HTTPError as error:
                return error.code, json.loads(error.read() or b'null')

        status, body = call('POST', '/v1/sessions',
                            {'username': ADMIN, 'password': ADMIN_PASSWORD})
        self.assertEqual(201, status, body)
        session = body['session']['token']
        self.assertEqual(201, call('POST', '/v1/projects',
                                   {'name': 'probe', 'project_id': 'p1'}, session)[0])
        status, issued = call('POST', '/v1/projects/p1/worker-credentials',
                              {'label': 'probe', 'scopes': ['read']}, session)
        self.assertEqual(201, status, issued)
        secret = issued['credential']['secret']
        self.assertEqual(200, call('GET', '/v1/projects/p1', token=secret)[0])
        real = clock[0]
        clock[0] = real + 40 * self.DAY
        self.assertEqual(401, call('GET', '/v1/projects/p1', token=secret)[0])
        clock[0] = real + 600
        self.assertEqual(401, call('GET', '/v1/projects/p1', token=secret)[0])


def pinned_record_store(tmp):
    """A record store whose ``high_water`` is 40 d ahead with 40 d of jump credit.

    Writes the service state document too: the operator command requires both it and the
    sidecar to exist before it will touch either (revision 14).

    Returns ``(state_path, record_store_path, real, clock)``.
    """
    state = tmp / 'http-state.json'
    path = tmp / ('http-state.json' + RECORD_STORE_SUFFIX)
    state.write_text('{}', encoding='utf-8')
    real = time.time()
    clock = [real]
    store = RecordStore(path, clock=lambda: clock[0])
    store.monotonic_now()                                # high_water = real
    clock[0] = real + 40 * 86400
    store.monotonic_now()                                # pinned ahead, credit 40 d
    return state, path, real, clock


class RecordStoreOperatorResetCase(unittest.TestCase):
    """30. Revision 13: the record store's pinned monotone floor has an operator reset."""

    def test_the_operator_reset_moves_a_pinned_floor_and_keeps_jump_credit(self):
        tmp = unique_dir('recreset12-')
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        state, path, real, clock = pinned_record_store(tmp)
        before = RecordStore(path, clock=lambda: clock[0]).stats()['clock_persisted']
        self.assertAlmostEqual(real + 40 * 86400, before['high_water'], delta=5)
        self.assertAlmostEqual(40 * 86400, before['jump_credit'], delta=5)
        self.assertTrue(before['suspect'])

        clock[0] = real                                  # the host clock is corrected
        report = admin.record_store_reset(state)
        self.assertAlmostEqual(real, report['high_water'], delta=5)
        after = RecordStore(path).stats()['clock_persisted']
        self.assertAlmostEqual(real, after['high_water'], delta=5)
        self.assertAlmostEqual(40 * 86400, after['jump_credit'], delta=5)   # kept
        self.assertFalse(after['suspect'])


@unittest.skipUnless(os.name == 'posix', 'admin.py operator commands are POSIX only')
class RecordStoreOperatorCommandCase(unittest.TestCase):
    """30b. The documented operator command reaches the record-store reset."""

    def test_record_store_reset_high_water_command(self):
        tmp = unique_dir('reccmd12-')
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        root = tmp / 'root'
        root.mkdir()
        state, path, real, clock = pinned_record_store(tmp)
        clock[0] = real
        completed = subprocess.run(
            [sys.executable, str(ROOT / 'admin.py'), '--root', str(root),
             'record-store', '--state', str(state), '--reset-high-water'],
            text=True, encoding='utf-8', capture_output=True, timeout=60)
        self.assertEqual(0, completed.returncode, completed.stderr)
        report = json.loads(completed.stdout)
        self.assertAlmostEqual(time.time(), report['high_water'], delta=30)
        self.assertIn('clock_persisted', report['stats'])
        after = RecordStore(path).stats()['clock_persisted']
        self.assertAlmostEqual(40 * 86400, after['jump_credit'], delta=5)
        self.assertFalse(after['suspect'])
        # Inspection without the flag changes nothing, and reports the clock state.
        before = after['high_water']
        completed = subprocess.run(
            [sys.executable, str(ROOT / 'admin.py'), '--root', str(root),
             'record-store', '--state', str(state)],
            text=True, encoding='utf-8', capture_output=True, timeout=60)
        self.assertEqual(0, completed.returncode, completed.stderr)
        inspected_report = json.loads(completed.stdout)
        self.assertIn('clock_persisted', inspected_report['stats'])
        self.assertEqual(str(path), inspected_report['record_store'])
        inspected = RecordStore(path, clock=lambda: clock[0]).stats()['clock_persisted']
        self.assertAlmostEqual(before, inspected['high_water'], delta=5)

    def test_a_typo_state_path_is_refused_and_creates_nothing(self):
        # The reviewer's probe: this used to create <typo>/http-state.json.records.sqlite3
        # and exit 0 while the real store stayed pinned.
        tmp = unique_dir('recbad14-')
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        root = tmp / 'root'
        root.mkdir()
        typo = tmp / 'nope' / 'http-state.json'
        completed = subprocess.run(
            [sys.executable, str(ROOT / 'admin.py'), '--root', str(root),
             'record-store', '--state', str(typo), '--reset-high-water'],
            text=True, encoding='utf-8', capture_output=True, timeout=60)
        self.assertNotEqual(0, completed.returncode, completed.stdout)
        self.assertIn('refused', completed.stderr)
        self.assertIn(str(typo), completed.stderr)
        self.assertFalse((tmp / 'nope').exists())
        self.assertFalse(typo.with_name(typo.name + RECORD_STORE_SUFFIX).exists())


class RecordStoreMissingPathCase(unittest.TestCase):
    """31. Revision 14: a missing state document or record store is refused, never created."""

    def test_a_typo_state_path_is_refused_without_creating_a_directory(self):
        tmp = unique_dir('recmiss14-')
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        typo = tmp / 'nope' / 'http-state.json'
        with self.assertRaises(ValueError) as refusal:
            admin.record_store_reset(typo)
        self.assertIn(str(typo), str(refusal.exception))
        self.assertFalse((tmp / 'nope').exists())
        self.assertFalse(typo.with_name(typo.name + RECORD_STORE_SUFFIX).exists())

    def test_an_existing_state_document_without_a_record_store_is_refused(self):
        tmp = unique_dir('recmiss14-')
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        state = tmp / 'http-state.json'
        state.write_text('{}', encoding='utf-8')
        with self.assertRaises(ValueError):
            admin.record_store_stats(state)
        with self.assertRaises(ValueError):
            admin.record_store_reset(state)
        self.assertFalse(state.with_name(state.name + RECORD_STORE_SUFFIX).exists())

    def test_a_state_document_that_is_not_a_record_store_is_refused(self):
        tmp = unique_dir('recmiss14-')
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        state = tmp / 'http-state.json'
        state.write_text('{}', encoding='utf-8')
        path = state.with_name(state.name + RECORD_STORE_SUFFIX)
        for content in (b'', b'not a record store'):
            path.write_bytes(content)
            with self.assertRaises(ValueError):
                admin.record_store_stats(state)
            self.assertEqual(content, path.read_bytes())   # never filled in

    def test_inspection_reports_stats_and_does_not_move_the_clock(self):
        tmp = unique_dir('recstats14-')
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        state, path, real, clock = pinned_record_store(tmp)
        clock[0] = real
        before = RecordStore(path, clock=lambda: clock[0]).stats()['clock_persisted']
        report = admin.record_store_stats(state)
        self.assertEqual({'state', 'record_store', 'stats'}, set(report))
        self.assertEqual(str(state), report['state'])
        self.assertEqual(str(path), report['record_store'])
        self.assertAlmostEqual(before['high_water'],
                               report['stats']['clock_persisted']['high_water'], delta=5)
        after = RecordStore(path, clock=lambda: clock[0]).stats()['clock_persisted']
        self.assertAlmostEqual(before['high_water'], after['high_water'], delta=5)
        self.assertAlmostEqual(40 * 86400, after['jump_credit'], delta=5)
        self.assertTrue(after['suspect'])


class RecordStoreClosesItsConnectionsCase(unittest.TestCase):
    """P3 kittrial-5bb.174: every use of the store commits and CLOSES the connection.

    SQLite's own ``with`` commits or rolls back but never closed, so -wal and -shm
    could linger until a later collection and the database file's time could move at
    an arbitrary moment. A backup that copies the state folder while the service runs
    is the reader this matters to: after these calls the sidecar files are settled.
    """

    def test_a_use_leaves_no_wal_or_shm_behind(self):
        tmp = unique_dir('recclose174-')
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        path = tmp / 'http-state.json.records.sqlite3'
        store = RecordStore(path)
        store.put('idempotency', 'k', {'a': 1}, ttl=60)
        self.assertEqual({'a': 1}, store.get('idempotency', 'k'))
        store.delete('idempotency', 'k')
        self.assertIsNone(store.get('idempotency', 'k'))
        # WAL checkpointing on close removes the -wal and -shm companions.
        self.assertFalse(path.with_name(path.name + '-wal').exists(),
                         'a -wal file lingered after the store closed its connection')
        self.assertFalse(path.with_name(path.name + '-shm').exists(),
                         'a -shm file lingered after the store closed its connection')

    def test_each_with_is_its_own_connection_and_nothing_keeps_one(self):
        tmp = unique_dir('recclose174b-')
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        path = tmp / 'http-state.json.records.sqlite3'
        store = RecordStore(path)
        opened = []
        original = store._connection
        def watch():
            opened.append(1)
            return original()
        store._connection = watch
        store.put('idempotency', 'k1', {'a': 1}, ttl=60)
        store.get('idempotency', 'k1')
        self.assertEqual(2, len(opened), 'each call must open and close its own connection')


class FollowOnBaseRefusalOverHttpCase(EndpointCase):
    """kittrial-5bb.158: the follow-on base refusal reaches an HTTP caller whole.

    The service hands a canonical refusal on up to 200 characters. Cut there, this sentence
    ended "...(a passed integrated fact on": the reason, the recorder's name and what an
    operator must do never arrived.
    """

    MERGE_1, MERGE_2, OTHER = 'e1' * 20, 'e2' * 20, 'd' * 40

    def reviews(self, project, task):
        return '/v1/projects/%s/tasks/%s/reviews' % (project, task)

    def delivered(self, alex, bea, project, title, commit, merge, recorder='old-coordinator'):
        """A task delivered by alex's account, approved by bea, and integrated at ``merge`` by ``recorder``."""
        task = self.create_task(alex, project, title).data['id']
        self.assertEqual(200, self.request('POST', '/v1/projects/%s/tasks/%s/claim' % (project, task), {}, token=alex).status)
        body = dict(CONTRIBUTION, commit=commit, operation='contribute', schema_version=1,
                    operation_id='op-' + secrets.token_hex(6), previous=None)
        made = self.request('POST', self.reviews(project, task), body, token=alex)
        self.assertEqual(201, made.status, made.data)
        contribution = made.data['comment_id']
        approved = self.request('POST', self.reviews(project, task), {
            'operation': 'approve', 'schema_version': 1, 'operation_id': 'op-' + secrets.token_hex(6),
            'previous': contribution, 'contribution': contribution, 'summary': 'accepted'}, token=bea)
        self.assertEqual(201, approved.status, approved.data)
        self.integrate(task, commit, merge, recorder)
        return task, contribution

    def integrate(self, task, commit, merge, recorder):
        """The lifecycle action's own writes (a scope, then integrated=passed), on the stub's store.

        The strict stub has no ``set-state``; the kit's ``lifecycle.apply_native`` runs here
        against the stub's rows, as tests/test_follow_on_contributions.py runs it in memory.
        """
        from lifecycle import apply_native
        from requirements import content_hash
        path = self.canonical_root / 'canonical.json'
        state = json.loads(path.read_text(encoding='utf-8'))
        rows = state['rows']
        issue = next(row for row in rows if row['id'] == task)
        stamp = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())

        def run(args):
            if args == ['export', '--all']:
                return ''.join(json.dumps(row) + '\n' for row in rows)
            assert args[0] == 'set-state', args
            dimension, new = args[2].split('=', 1)
            old = next((label.split(':', 1)[1] for label in issue.get('labels') or [] if label.startswith(dimension + ':')), None)
            issue['labels'] = [label for label in issue.get('labels') or [] if not label.startswith(dimension + ':')]                 + [dimension + ':' + new]
            event_id = '%s.%d' % (task, len(rows))
            description = (('Set ' if old is None else 'Changed ') + dimension
                           + (' to ' if old is None else ' from ' + old + ' to ') + new
                           + '\n\nReason: ' + args[args.index('--reason') + 1])
            rows.append(dict(_type='issue', id=event_id, issue_type='event', title='State change: ' + dimension + ' → ' + new,
                             description=description, status='closed', created_by=recorder, created_at=stamp,
                             dependencies=[dict(issue_id=event_id, depends_on_id=task, type='parent-child')]))
            return json.dumps(dict(changed=True, dimension=dimension, event_id=event_id, new_value=new))
        scope = {'source_commit': commit, 'integration_commit': merge, 'release_id': '', 'environment': ''}
        fact = dict(schema_version=1, task=task, scope=scope, evidence=['commit:' + commit], provenance='performed',
                    actor=recorder)
        for dimension, value in (('lifecycle-scope', content_hash(scope)), ('integrated', 'passed')):
            apply_native(dict(fact, operation_id='op-' + secrets.token_hex(6), dimension=dimension, value=value), recorder, run)
        path.write_text(json.dumps(state), encoding='utf-8')

    def scenario(self):
        import time
        admin = self.admin_token()
        alex, project = self.setup_project()
        bea_id = self.create_account(admin, 'bea', 'bea-password-1')
        added = self.request('PUT', '/v1/projects/%s/members/%s' % (project, bea_id), {'role': 'owner'}, token=admin)
        self.assertIn(added.status, (200, 201), added.data)
        bea = self.login('bea', 'bea-password-1')[0]
        first, contribution = self.delivered(alex, bea, project, 'first', COMMIT, self.MERGE_1)
        time.sleep(1.1)                                    # the tracker stamps whole seconds
        self.delivered(alex, bea, project, 'second', 'f' * 40, self.MERGE_2)
        return alex, project, first, contribution

    def follow(self, alex, project, task, contribution, base):
        latest = self.request('GET', '/v1/projects/%s/tasks/%s/brief' % (project, task), token=alex).data['review']['latest_id']
        body = dict(CONTRIBUTION, commit=self.OTHER, base_commit=base, operation='contribute', schema_version=1,
                    operation_id='op-' + secrets.token_hex(6), previous=latest, supersedes=None, follows=contribution)
        return self.request('POST', self.reviews(project, task), body, token=alex)

    def test_an_accounts_follow_on_is_told_the_reason_the_recorder_and_both_remedies(self):
        alex, project, task, contribution = self.scenario()
        refused = self.follow(alex, project, task, contribution, self.MERGE_2)
        self.assertEqual(422, refused.status, refused.data)
        sentence = (
            'Contribution base_commit must be the prior integration commit %s, or an integration commit this project '
            'recorded after it (a passed integrated fact on any task, recorded by a listed operator or carrying a valid host-issued web coordinate mark, not reverted); none '
            'is recorded yet. %s is not accepted: it was recorded as an integration commit by "old-coordinator", who is '
            'not a listed operator of this installation. Integrations must be recorded by a listed operator for a later '
            'base to count: an operator adds the recorder (admin.py operators add) or records the integration'
            % (self.MERGE_1, self.MERGE_2))
        self.assertGreater(len(sentence), 200)
        error = refused.data['error']
        # The sentence is the message, as for a refused recommendation, and the detail is the canonical line, whole.
        self.assertEqual((error['message'], error['detail']), (sentence, 'ValueError: ' + sentence))
        # The other reasons arrive whole too.
        never = self.follow(alex, project, task, contribution, '9' * 40)
        self.assertEqual(422, never.status, never.data)
        self.assertTrue(never.data['error']['message'].endswith(
            '%s is not accepted: this project has no passed integrated fact that names it as an integration commit'
            % ('9' * 40)), never.data)
        # And the exact prior commit is accepted, whoever recorded it.
        self.assertEqual(201, self.follow(alex, project, task, contribution, self.MERGE_1).status)

    def test_the_larger_limit_is_for_the_kits_own_sentence_only(self):
        """Never for text a caller supplied, echoed back at length."""
        import review_workflow
        limit = EndpointBackend._detail_limit
        whole = 'ValueError: ' + review_workflow.BASE_RULE % (
            self.MERGE_1, review_workflow.BASE_NONE_YET, self.MERGE_2,
            review_workflow.BASE_WHY_UNLISTED % '"old-coordinator"')
        self.assertEqual(limit('review', whole), 1500)
        for label, line in (
                ('another refusal of the review action', 'ValueError: ' + 'x' * 900),
                ('the sentence with more after it', whole + ' and then some'),
                ('the sentence after other text', 'ValueError: see ' + whole[len('ValueError: '):]),
                ('a commit that is not one', whole.replace(self.MERGE_2, 'not a commit <b>' + 'y' * 300)),
                ('a recorder that is not a plain name', whole.replace('"old-coordinator"', '"x\x1b[31m y"')),
                ('a recorder longer than a name may be', whole.replace('"old-coordinator"', '"%s"' % ('n' * 81))),
                ('the sentence without the error name', whole[len('ValueError: '):]),
                ('nothing', None)):
            with self.subTest(line=label):
                self.assertEqual(limit('review', line), 200)
        self.assertEqual(limit('review', 'ValueError: ' + 'a' * 2000), 200)
        # The longest form the sentence can take (the longest ids, a newest commit, the longest name) fits.
        longest = 'ValueError: ' + review_workflow.BASE_RULE % (
            'a' * 64, review_workflow.BASE_NEWEST % ('b' * 64), 'c' * 64,
            review_workflow.BASE_WHY_UNLISTED % ('"%s"' % ('n' * 80)))
        self.assertLess(len(longest), 1500)
        self.assertEqual(limit('review', longest), 1500)
        # The sentence from another action keeps that action's limit.
        self.assertEqual((limit('bd', whole), limit('checkpoint', whole)), (200, 6000))
        # What is handed on is cut at the limit that applies: a long line of another kind arrives at 200.
        with self.assertRaises(HttpError) as cut:
            EndpointBackend._checked({'returncode': 2, 'stdout': '', 'stderr': 'ValueError: ' + 'x' * 900 + '\n'}, 'review')
        self.assertEqual(len(cut.exception.detail), 200)
        with self.assertRaises(HttpError) as kept:
            EndpointBackend._checked({'returncode': 2, 'stdout': '', 'stderr': whole + '\n'}, 'review')
        self.assertEqual(kept.exception.detail, whole)


if __name__ == '__main__':
    unittest.main()
