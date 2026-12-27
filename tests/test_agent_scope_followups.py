"""Credential regressions through a real disposable loopback service."""
import copy
import contextlib
import io
import json
import shutil
import subprocess
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'tests'))

import http_auth
import http_service
import test_http_agents
from test_http_agents import AgentHarness


class AgentScopeFollowupTests(AgentHarness):
    def setUp(self):
        super().setUp()
        self.admin = self.admin_token()
        self.owner_id = self.create_account(self.admin, 'alex', 'alex-password-1')
        self.owner = self.login('alex', 'alex-password-1')[0]
        self.project = self.create_project(self.admin, 'Alpha')
        self.assertEqual(200, self.request('PUT', '/v1/projects/%s/members/%s' %
                         (self.project, self.owner_id), {'role': 'contributor'}, token=self.admin).status)

    def agent(self, scopes=None, name='Kestrel'):
        return self.agent_secret(self.owner, name=name, projects=[self.project],
                                 scopes=scopes or ['read', 'tasks'])

    def renew(self, aid, scopes=None, token=None, key=None, label='display only'):
        body = {'label': label}
        if scopes is not None:
            body['scopes'] = scopes
        return self.request('POST', '/v1/agents/%s/credentials' % aid, body,
                            token=token or self.owner, key=key)

    def legacy(self, aid):
        with self.store.lock:
            self.service.state['agents'][aid].pop('scopes')
            self.service.state['agents'][aid].pop('scopes_source')
            self.store.save()

    def test_nonowner_cannot_confirm_equal_narrower_or_wider_inferred_lists(self):
        aid, _, _ = self.agent()
        self.legacy(aid)
        before = copy.deepcopy(self.service.state['credentials'])
        for scopes in (['read', 'tasks'], ['read'], ['read', 'tasks', 'reviews']):
            with self.subTest(scopes=scopes):
                reply = self.renew(aid, scopes, token=self.admin)
                self.assertEqual(403, reply.status, reply.data)
                self.assertIn('Only this agent', reply.data['error']['message'])
                self.assertNotIn('credential', reply.data)
                self.assertNotIn('scopes', self.service.state['agents'][aid])
                self.assertEqual(before, self.service.state['credentials'])
        self.assertEqual(201, self.renew(aid, ['read']).status)

    def test_nonowner_cannot_choose_unknown_scopes(self):
        aid, _, made = self.agent()
        self.service.state['credentials'][made['credential']['id']]['revoked'] = True
        self.legacy(aid)
        plain = self.renew(aid, token=self.admin)
        self.assertEqual(409, plain.status, plain.data)
        self.assertIn('Ask that account', plain.data['error']['message'])
        self.assertEqual(403, self.renew(aid, ['read'], token=self.admin).status)
        self.assertNotIn('scopes', self.service.state['agents'][aid])
        self.assertEqual(201, self.renew(aid, ['read']).status)

    def test_newest_dead_credential_never_supplies_scopes(self):
        aid, _, made = self.agent(['read'])
        newest = self.renew(aid, ['read', 'tasks', 'reviews']).data['credential']
        with self.store.lock:
            # A positive epoch and no raw-lifetime fallback isolate absolute expiry.
            for cid in (made['credential']['id'], newest['id']):
                credential = self.service.state['credentials'][cid]
                credential['expires_at'] = time.time() - 10
                credential.pop('issued_raw', None)
            self.store.save()
        self.legacy(aid)
        seen = self.request('GET', '/v1/agents/%s' % aid, token=self.owner).data
        self.assertEqual((None, 'unknown'), (seen['scopes'], seen['scopes_source']))
        self.assertEqual([], seen['scopes_differ'])
        before = set(self.service.state['credentials'])
        self.assertEqual(409, self.renew(aid).status)
        self.assertEqual(before, set(self.service.state['credentials']))

    def test_stored_scopes_win_when_only_newest_dead_credential_is_wide(self):
        aid, _, made = self.agent(['read'])
        newest = self.renew(aid, ['read', 'tasks', 'reviews']).data['credential']
        with self.store.lock:
            self.service.state['agents'][aid]['scopes'] = ['read']
            for cid in (made['credential']['id'], newest['id']):
                self.service.state['credentials'][cid]['revoked'] = True
            self.service.state['credentials'][made['credential']['id']]['issued_raw'] = 1
            self.service.state['credentials'][newest['id']]['issued_raw'] = 2
            self.store.save()
        seen = self.request('GET', '/v1/agents/%s' % aid, token=self.owner).data
        self.assertEqual((['read'], 'set'), (seen['scopes'], seen['scopes_source']))
        renewed = self.renew(aid)
        self.assertEqual(201, renewed.status, renewed.data)
        self.assertEqual(['read'], renewed.data['credential']['scopes'])
        self.assertEqual(403, self.request('POST', '/v1/projects/%s/tasks' % self.project,
                                          {'title': 'must be denied'},
                                          token=renewed.data['credential']['secret']).status)

    def test_stored_inferred_source_does_not_become_confirmed_on_read(self):
        aid, _, _ = self.agent(['read'])
        self.service.state['agents'][aid]['scopes_source'] = 'inferred'
        self.store.save()
        seen = self.request('GET', '/v1/agents/%s' % aid, token=self.owner).data
        self.assertEqual((['read'], 'inferred'), (seen['scopes'], seen['scopes_source']))
        self.assertEqual(403, self.renew(aid, ['read'], token=self.admin).status)
        self.assertEqual('inferred', self.service.state['agents'][aid]['scopes_source'])

    def test_actual_inference_keeps_its_zero_moment_when_clock_advances(self):
        aid, _, made = self.agent(['read'])
        self.legacy(aid)
        credential = self.service.state['credentials'][made['credential']['id']]
        credential['expires_at'] = 1
        credential.pop('issued_raw', None)
        agent = self.service.state['agents'][aid]
        # A zero snapshot is a real instant. A liveness helper replacing it by
        # a second reading (100) changes the inference during this single read.
        with mock.patch.object(self.service, '_expiry_now', side_effect=[0, 100, 100]), \
                mock.patch.object(self.service, '_now', return_value=100):
            self.assertEqual((('read',), 'inferred'), self.service.agent_scopes(agent))
        self.assertNotIn('scopes', agent)

    def test_http_inference_at_zero_excludes_expired_wider_credential(self):
        aid, _, made = self.agent(['read'])
        wider = self.renew(aid, ['read', 'tasks']).data['credential']['id']
        self.legacy(aid)
        for cid, expiry in ((made['credential']['id'], 1), (wider, 0)):
            credential = self.service.state['credentials'][cid]
            credential['expires_at'] = expiry
            credential.pop('issued_raw', None)
        # The inference reading is 0 while a second reading taken during the inference
        # is 100: the mutant "time zero treated as false" (a liveness helper re-reading
        # a falsy moment) then treats the live credential as expired and is caught. A
        # mock answering 0 to every call cannot see that mutant (kittrial-5bb.255 U3).
        inside = []
        real_scopes = self.service.agent_scopes

        def scopes(agent, moment=None):
            inside.append(0)
            try:
                return real_scopes(agent, moment=moment)
            finally:
                inside.pop()

        def expiry_now():
            if not inside:
                return 0
            inside[-1] += 1
            return 100

        # Exercise the ordinary agent read, including metadata projection. Raw
        # time is deliberately different from the captured expiry instant.
        with mock.patch.object(self.service, '_expiry_now', side_effect=expiry_now), \
                mock.patch.object(self.service, 'agent_scopes', side_effect=scopes), \
                mock.patch.object(self.service, '_now', return_value=100):
            reply = self.request('GET', '/v1/agents/%s' % aid, token=self.owner)
        self.assertEqual(200, reply.status, reply.data)
        self.assertEqual((['read'], 'inferred'), (reply.data['scopes'], reply.data['scopes_source']))
        self.assertEqual([], reply.data['scopes_differ'])
        self.assertNotIn('scopes', self.service.state['agents'][aid])

    def test_redundant_revoke_saves_and_receipts_without_duplicate_audit(self):
        aid, _, made = self.agent(['read'])
        cid = made['credential']['id']
        path = '/v1/agents/%s/credentials/%s/revoke' % (aid, cid)
        self.assertEqual(204, self.request('POST', path, {}, token=self.owner).status)
        before = copy.deepcopy(self.service.state['audit'])
        # Defer the best-effort authentication stamp, isolating the route's save.
        # Authentication and live authority still run normally.
        with mock.patch.object(self.store, 'save_soon', return_value=False), \
                mock.patch.object(self.store, '_write', wraps=self.store._write) as saved, \
                mock.patch.object(self.service, 'idempotency_commit', wraps=self.service.idempotency_commit) as receipt:
            reply = self.request('POST', path, {}, token=self.owner, key='redundant-revoke')
            self.assertEqual(204, reply.status, reply.data)
            self.assertEqual(1, saved.call_count)
            self.assertEqual(1, receipt.call_count)
            self.assertEqual(204, self.request('POST', path, {}, token=self.owner, key='redundant-revoke').status)
            self.assertEqual(1, saved.call_count)
            self.assertEqual(1, receipt.call_count)
        self.assertEqual(before, self.service.state['audit'])
        reloaded = http_auth.Store(self.store.path)
        self.assertTrue(reloaded.state['credentials'][cid]['revoked'])

    def test_redundant_revoke_persists_a_prior_failed_save_before_receipt(self):
        aid, secret, made = self.agent(['read'])
        cid = made['credential']['id']
        path = '/v1/agents/%s/credentials/%s/revoke' % (aid, cid)
        write = self.store._write
        def fail():
            if self.service.state['credentials'][cid]['revoked']:
                raise OSError('synthetic revoke save failure')
            return write()
        with mock.patch.object(self.store, '_write', side_effect=fail):
            self.assertEqual(500, self.request('POST', path, {}, token=self.owner, key='pending-revoke').status)
        self.assertTrue(self.service.state['credentials'][cid]['revoked'])
        self.assertFalse(json.loads(self.store.path.read_text(encoding='utf-8'))['credentials'][cid]['revoked'])
        events = copy.deepcopy(self.service.state['audit'])
        commit = self.service.idempotency_commit
        def receipt(*args, **kw):
            self.assertTrue(json.loads(self.store.path.read_text(encoding='utf-8'))['credentials'][cid]['revoked'])
            return commit(*args, **kw)
        with mock.patch.object(self.store, 'save_soon', return_value=False), \
                mock.patch.object(self.store, '_write', wraps=self.store._write) as saved, \
                mock.patch.object(self.service, 'idempotency_commit', side_effect=receipt) as receipted:
            reply = self.request('POST', path, {}, token=self.owner, key='pending-revoke')
        self.assertEqual(204, reply.status, reply.data)
        self.assertEqual((1, 1), (saved.call_count, receipted.call_count))
        self.assertEqual(events, self.service.state['audit'])
        self.assertIsNone(self.store.unsaved_since)
        reloaded = http_auth.Service(http_auth.Store(self.store.path))
        with self.assertRaises(http_auth.HttpError) as denied:
            reloaded.authenticate(secret)
        self.assertEqual(401, denied.exception.status)

    def test_label_bounds_strip_and_omit_audit_payload(self):
        aid, _, _ = self.agent(['read'])
        for label in ('x' * 65, 'line\nbreak', 'bad\x00label'):
            with self.subTest(label=repr(label)):
                self.assertEqual(422, self.renew(aid, label=label).status)
        reply = self.renew(aid, label='  display text  ')
        self.assertEqual(201, reply.status, reply.data)
        self.assertEqual('display text', reply.data['credential']['label'])
        event = self.service.state['audit'][-1]
        self.assertNotIn('display text', json.dumps(event))
        self.assertNotIn('label', event)

    def test_refused_audit_stays_pending_when_save_is_busy(self):
        aid, _, _ = self.agent(['read'])
        before = copy.deepcopy(self.service.state['credentials'])
        write = self.store._write
        def busy():
            if self.service.state['audit'][-1]['action'] == 'agents.credentials.issue':
                raise TimeoutError('synthetic busy refusal save')
            return write()
        with mock.patch.object(self.store, '_write', side_effect=busy):
            reply = self.renew(aid, ['tasks'], token=self.admin)
        self.assertEqual(403, reply.status, reply.data)
        self.assertEqual(before, self.service.state['credentials'])
        self.assertIsNotNone(self.store.unsaved_since)
        self.assertEqual('denied', self.service.state['audit'][-1]['outcome'])
        self.store.save()
        self.assertIsNone(self.store.unsaved_since)
        disk = json.loads(self.store.path.read_text(encoding='utf-8'))
        self.assertEqual(reply.data['request_id'], disk['audit'][-1]['request_id'])

    def test_failed_issue_preserves_prior_pending_state_and_unrelated_audit(self):
        aid, _, _ = self.agent(['read'])
        before = copy.deepcopy(self.service.state['credentials'])
        with mock.patch.object(self.store, '_write', side_effect=TimeoutError('synthetic busy state')):
            with self.store.lock:
                queued = self.service.audit('pending-before', None, 'fixture', 'committed')
                self.assertFalse(self.store.save_soon('the queued fixture audit'))
                pending_since = self.store.unsaved_since
            self.assertIsNotNone(pending_since)
            reply = self.renew(aid, ['read', 'tasks'], key='failed-issue')
        self.assertEqual(503, reply.status, reply.data)
        self.assertEqual(pending_since, self.store.unsaved_since)
        self.assertIn(queued, self.service.state['audit'])
        self.assertEqual(before, self.service.state['credentials'])
        self.assertEqual(['read'], self.service.state['agents'][aid]['scopes'])
        self.assertFalse(any(event.get('scopes_after') == ['read', 'tasks']
                             for event in self.service.state['audit']))
        self.service.audit('unrelated-after', None, 'fixture', 'committed')
        self.store.save()
        self.assertEqual('unrelated-after', self.service.state['audit'][-1]['request_id'])
        disk = json.loads(self.store.path.read_text(encoding='utf-8'))
        self.assertIn(queued, disk['audit'])

    def test_concurrent_audit_waits_for_failed_issue_and_survives(self):
        aid, _, _ = self.agent(['read'])
        write = self.store._write
        started, finished = threading.Event(), threading.Event()
        worker = []
        def other():
            started.set()
            self.service.audit('unrelated-concurrent', None, 'fixture', 'committed')
            finished.set()
        def fail():
            if self.service.state['audit'][-1].get('scopes_after') == ['read', 'tasks']:
                thread = threading.Thread(target=other)
                worker.append(thread)
                thread.start()
                self.assertTrue(started.wait(2))
                self.assertFalse(finished.wait(.05))
                raise OSError('synthetic issue failure')
            return write()
        with mock.patch.object(self.store, '_write', side_effect=fail):
            reply = self.renew(aid, ['read', 'tasks'])
        self.assertEqual(500, reply.status, reply.data)
        self.assertEqual(1, len(worker))
        worker[0].join(timeout=3)
        self.assertTrue(finished.is_set())
        self.assertEqual('unrelated-concurrent', self.service.state['audit'][-1]['request_id'])
        self.assertEqual(['read'], self.service.state['agents'][aid]['scopes'])

    def test_full_audit_refusal_does_not_copy_or_compare_existing_entries(self):
        aid, _, _ = self.agent(['read'])
        counts = {'copy': 0, 'compare': 0}

        class AuditEntry(dict):
            def __deepcopy__(self, memo):
                counts['copy'] += 1
                return dict(self)

            def __eq__(self, other):
                counts['compare'] += 1
                return dict.__eq__(self, other)

        with self.store.lock:
            self.service.state['audit'] = [AuditEntry(action='fixture', outcome='committed',
                                                     request_id=str(i))
                                           for i in range(http_auth.AUDIT_LIMIT)]
            self.store.save()
        reply = self.renew(aid, ['tasks'], token=self.admin)
        self.assertEqual(403, reply.status, reply.data)
        self.assertEqual({'copy': 0, 'compare': 0}, counts)
        audit = self.service.state['audit']
        self.assertEqual(http_auth.AUDIT_LIMIT, len(audit))
        self.assertEqual('1', audit[0]['request_id'])
        self.assertEqual('denied', audit[-1]['outcome'])
        self.assertEqual(1, sum(event.get('request_id') == reply.data['request_id'] for event in audit))
        self.assertIsNone(self.store.unsaved_since)

    def test_receipt_is_committed_only_after_the_credential_is_on_disk(self):
        aid, _, _ = self.agent(['read'])
        commit = self.service.idempotency_commit
        seen = []

        def verify(digest, status, response, written_at=None, **more):
            cid = response['credential']['id']
            disk = json.loads(self.store.path.read_text(encoding='utf-8'))
            seen.append(cid in disk['credentials'])
            return commit(digest, status, response, written_at=written_at, **more)

        with mock.patch.object(self.service, 'idempotency_commit', side_effect=verify):
            reply = self.renew(aid, ['read', 'tasks'], key='durable-first')
        self.assertEqual(201, reply.status, reply.data)
        self.assertEqual([True], seen)
        replay = self.renew(aid, ['read', 'tasks'], key='durable-first')
        self.assertEqual(200, replay.status, replay.data)
        self.assertNotIn('secret', replay.data['credential'])

    def test_ordinary_routes_retry_after_failed_save_without_in_progress_refusal(self):
        for fault in (OSError, TimeoutError):
            for operation in ('notes', 'create-agent', 'disable-agent', 'create-account'):
                with self.subTest(fault=fault.__name__, operation=operation):
                    aid, _, _ = self.agent(['read'], name=fault.__name__ + operation)
                    method, path, body, token, action, expected = {
                        'notes': ('PATCH', '/v1/agents/' + aid, {'notes': 'saved notes'},
                                  self.owner, 'agents.update', 200),
                        'create-agent': ('POST', '/v1/agents', {'name': 'Retry agent ' + fault.__name__,
                                         'projects': [self.project], 'scopes': ['read']},
                                         self.owner, 'agents.create', 200),
                        'disable-agent': ('POST', '/v1/agents/' + aid + '/disable', {},
                                          self.owner, 'agents.disable', 200),
                        'create-account': ('POST', '/v1/accounts', {'username': 'retry-' + fault.__name__.lower(),
                                           'display_name': 'Retry account'}, self.admin, 'accounts.create', 201),
                    }[operation]
                    write = self.store._write
                    fired = []
                    def fail_once():
                        if not fired and len(self.service.state['audit']) > audit_start and self.service.state['audit'][-1]['action'] == action:
                            fired.append(True)
                            raise fault('synthetic ordinary mutation save failure')
                        return write()
                    key = fault.__name__ + operation
                    audit_start = len(self.service.state['audit'])
                    with mock.patch.object(self.store, '_write', side_effect=fail_once):
                        first = self.request(method, path, body, token=token, key=key)
                    self.assertEqual([True], fired)
                    self.assertEqual(500 if fault is OSError else 503, first.status, first.data)
                    retry = self.request(method, path, body, token=token, key=key)
                    self.assertEqual(expected, retry.status, retry.data)
                    events = [e for e in self.service.state['audit'][audit_start:]
                              if e['action'] == action and e['outcome'] == 'committed']
                    self.assertEqual(1, len(events))

    def test_refused_revoke_does_not_mark_saved_state_pending(self):
        aid, secret, made = self.agent(['read'])
        path = '/v1/agents/%s/credentials/%s/revoke' % (aid, made['credential']['id'])
        cases = ((404, path.replace(made['credential']['id'], 'cred_missing'), self.owner),
                 (403, path, secret), (422, path, self.owner))
        for status, target, token in cases:
            with self.subTest(status=status):
                refused = mock.patch.object(self.service, 'revoke_agent_credential',
                                            side_effect=http_auth.invalid('synthetic refusal')) if status == 422 else contextlib.nullcontext()
                with refused:
                    reply = self.request('POST', target, {}, token=token)
                self.assertEqual(status, reply.status, reply.data)
                self.assertFalse(self.service.state['credentials'][made['credential']['id']]['revoked'])
                self.assertIsNone(self.store.unsaved_since)
                self.assertEqual(reply.data['request_id'], json.loads(self.store.path.read_text())['audit'][-1]['request_id'])

    def test_refused_revoke_preserves_busy_refusal_audit(self):
        aid, _, made = self.agent(['read'])
        path = '/v1/agents/%s/credentials/cred_missing/revoke' % aid
        write = self.store._write
        def busy_refusal():
            if self.service.state['audit'][-1]['action'] == 'agents.credentials.revoke':
                raise TimeoutError('synthetic refusal save busy')
            return write()
        with mock.patch.object(self.store, '_write', side_effect=busy_refusal):
            reply = self.request('POST', path, {}, token=self.owner)
        self.assertEqual(404, reply.status, reply.data)
        self.assertIsNotNone(self.store.unsaved_since)
        self.assertFalse(self.service.state['credentials'][made['credential']['id']]['revoked'])
        self.store.save()
        self.assertIsNone(self.store.unsaved_since)
        self.assertEqual(reply.data['request_id'], json.loads(self.store.path.read_text())['audit'][-1]['request_id'])

    def test_open_credential_boundary_retains_prefix_but_saves_only_audit_tail(self):
        aid, _, _ = self.agent(['read'])
        with self.store.lock:
            self.service.state['audit'] = [dict(action='fixture', request_id=str(i))
                                           for i in range(http_auth.AUDIT_LIMIT)]
            with self.service._agent_credential_transaction(self.service.state['agents'][aid]):
                self.service.audit('append-inside', None, 'fixture', 'committed')
                self.assertEqual(http_auth.AUDIT_LIMIT + 1, len(self.service.state['audit']))
                self.assertEqual('0', self.service.state['audit'][0]['request_id'])
                self.store.save()
                disk = json.loads(self.store.path.read_text())['audit']
                self.assertEqual(http_auth.AUDIT_LIMIT, len(disk))
                self.assertEqual(('1', 'append-inside'), (disk[0]['request_id'], disk[-1]['request_id']))
            self.assertEqual(http_auth.AUDIT_LIMIT, len(self.service.state['audit']))

    def test_failed_issue_restores_exact_prior_unsaved_stamp(self):
        aid, _, _ = self.agent(['read'])
        agent = self.service.state['agents'][aid]
        for prior in (None, 1234.5):
            with self.subTest(prior=prior), self.store.lock:
                self.store.unsaved_since = prior
                with self.assertRaises(TimeoutError):
                    with self.service._agent_credential_transaction(agent):
                        agent['scopes'] = ['read', 'tasks']
                        self.store.unsaved_since = 9999.0
                        raise TimeoutError('synthetic failed issuance')
                self.assertEqual(prior, self.store.unsaved_since)
                self.assertEqual(['read'], agent['scopes'])
        self.store.save()

    def test_credential_liveness_uses_positive_current_expiry_time(self):
        aid, _, made = self.agent(['read'])
        credential = self.service.state['credentials'][made['credential']['id']]
        credential.pop('issued_raw', None)
        credential['expires_at'] = time.time() - 10
        self.assertFalse(self.service._credential_live(credential))
        self.assertFalse(self.service._credential_live(credential, time.time()))

    def test_renewal_prunes_expired_credentials_at_positive_current_time(self):
        aid, _, made = self.agent(['read'])
        template = self.service.state['credentials'][made['credential']['id']]
        with self.store.lock:
            for i in range(http_auth.AGENT_DEAD_CREDENTIALS_KEPT + 1):
                expired = dict(template, id='cred_expired_%d' % i,
                               token_hash='synthetic-expired-hash-%d' % i,
                               expires_at=time.time() - 10)
                expired.pop('issued_raw', None)
                self.service.state['credentials'][expired['id']] = expired
                self.service.state['credential_tokens'][expired['token_hash']] = expired['id']
            self.store.save()
        reply = self.renew(aid)
        self.assertEqual(201, reply.status, reply.data)
        expired_ids = [cid for cid in self.service.state['credentials'] if cid.startswith('cred_expired_')]
        self.assertEqual(http_auth.AGENT_DEAD_CREDENTIALS_KEPT, len(expired_ids))
        self.assertNotIn('cred_expired_0', self.service.state['credentials'])
        self.assertNotIn('synthetic-expired-hash-0', self.service.state['credential_tokens'])

    def test_failed_receipt_keeps_saved_credential_and_reservation(self):
        aid, _, _ = self.agent(['read'])
        before = set(self.service.state['credentials'])
        with mock.patch.object(self.service, 'idempotency_commit', side_effect=OSError('synthetic receipt failure')):
            reply = self.renew(aid, ['read', 'tasks'], key='receipt-failed')
        self.assertEqual(500, reply.status, reply.data)
        added = set(self.service.state['credentials']) - before
        self.assertEqual(1, len(added))
        disk = json.loads(self.store.path.read_text(encoding='utf-8'))
        self.assertTrue(added <= set(disk['credentials']))
        self.assertEqual(409, self.renew(aid, ['read', 'tasks'], key='receipt-failed').status)
        self.assertEqual(before | added, set(self.service.state['credentials']))

    def test_subprocess_crash_before_state_or_receipt_never_replays_nonexistent_credential(self):
        for phase in ('state', 'receipt'):
            with self.subTest(phase=phase):
                aid, _, _ = self.agent(['read'], name='Crash ' + phase)
                before = set(self.service.state['credentials'])
                script = '''
import http.client, json, os, sys, threading
from http_auth import Store, Service
from http_service import create_server, InProcessBackend
store = Store(sys.argv[1]); service = Service(store)
count = len(store.state['credentials'])
write = store._write
def crash_write():
    if len(store.state['credentials']) > count: os._exit(23)
    return write()
if sys.argv[2] == 'state': store._write = crash_write
else: service.idempotency_commit = lambda *args, **kw: os._exit(23)
server = create_server(service, InProcessBackend(service), host='127.0.0.1', port=0)
threading.Thread(target=server.serve_forever, daemon=True).start()
client = http.client.HTTPConnection('127.0.0.1', server.server_address[1], timeout=15)
client.request('POST', '/v1/agents/' + sys.argv[3] + '/credentials',
               json.dumps({'label': 'display only', 'scopes': ['read', 'tasks']}),
               {'Authorization': 'Bearer ' + sys.argv[4], 'Content-Type': 'application/json',
                'Idempotency-Key': 'crash-' + sys.argv[2]})
client.getresponse()
'''
                done = subprocess.run([sys.executable, '-X', 'utf8', '-c', script,
                                       str(self.store.path), phase, aid, self.owner],
                                      cwd=test_http_agents.ROOT, capture_output=True, text=True, timeout=25)
                self.assertEqual(23, done.returncode, done.stderr)
                self._stop_server()
                self.store = http_auth.Store(self.store.path)
                self.service = http_auth.Service(self.store)
                self.backend = http_service.InProcessBackend(self.service)
                self.httpd = http_service.create_server(self.service, self.backend, host='127.0.0.1', port=0)
                self.port = self.httpd.server_address[1]
                self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
                self.thread.start()
                added = set(self.service.state['credentials']) - before
                self.assertEqual(0 if phase == 'state' else 1, len(added))
                retry = self.renew(aid, ['read', 'tasks'], key='crash-' + phase)
                self.assertEqual(409, retry.status, retry.data)
                self.assertIn('already in progress', retry.data['error']['message'])
                self.assertNotIn('credential', retry.data)
                self.assertEqual(before | added, set(self.service.state['credentials']))

    def test_node_absence_note_is_emitted_by_actual_unittest_runner(self):
        captured = io.StringIO()
        case = test_http_agents.AgentsPageTests('test_the_agents_page_under_node_against_the_real_service')
        with mock.patch('test_http_agents.shutil.which', return_value=None), contextlib.redirect_stderr(captured):
            result = unittest.TextTestRunner(stream=captured, verbosity=2).run(case)
        self.assertEqual((1, 1, 0, 0), (result.testsRun, len(result.skipped), len(result.errors), len(result.failures)))
        self.assertIn('NOTE: AgentsPageTests.test_the_agents_page_under_node', captured.getvalue())
        self.assertIn('was SKIPPED: node is not installed', captured.getvalue())

    def test_disable_routes_name_affected_agent_and_credential_ids(self):
        for operation in ('agent', 'update', 'account'):
            with self.subTest(operation=operation):
                aid, secret, made = self.agent(['read'], name='Disable ' + operation)
                cid = made['credential']['id']
                dead = self.renew(aid).data['credential']['id']
                self.service.state['credentials'][dead]['revoked'] = True
                self.store.save()
                if operation == 'agent':
                    reply = self.request('POST', '/v1/agents/%s/disable' % aid, {}, token=self.owner)
                    action = 'agents.disable'
                elif operation == 'update':
                    reply = self.request('PATCH', '/v1/agents/%s' % aid, {'enabled': False}, token=self.owner)
                    action = 'agents.update'
                else:
                    reply = self.request('POST', '/v1/accounts/%s/disable' % self.owner_id, {}, token=self.admin)
                    action = 'accounts.disable'
                self.assertEqual(200, reply.status, reply.data)
                event = next(event for event in reversed(self.service.state['audit']) if event['action'] == action)
                self.assertIn(aid, event['agent_ids'])
                self.assertIn(cid, event['target_credential_ids'])
                self.assertNotIn(dead, event['target_credential_ids'])
                self.assertEqual(401, self.request('GET', '/v1/agents/me', token=secret).status)
                self.assertNotIn(secret, json.dumps(event))

    def test_filtered_pages_are_bounded_owner_visible_and_query_bound(self):
        ids = []
        for i in range(5):
            aid, _, _ = self.agent(['read'], name='Page ' + str(i))
            ids.append(aid)
            if i != 0:
                self.legacy(aid)
        path = '/v1/agents?limit=2&unconfirmed=true'
        first = self.request('GET', path, token=self.admin)
        self.assertEqual(200, first.status, first.data)
        self.assertEqual(4, first.data['total'])
        self.assertEqual(2, len(first.data['items']))
        cursor = first.data['next_cursor']
        next_page = self.request('GET', path + '&cursor=' + cursor, token=self.admin)
        self.assertEqual(200, next_page.status, next_page.data)
        self.assertEqual(2, len(next_page.data['items']))
        self.assertIsNone(next_page.data['next_cursor'])
        self.assertEqual(set(ids[1:]), {item['id'] for item in first.data['items'] + next_page.data['items']})
        self.assertEqual(409, self.request('GET', path.replace('true', 'false') + '&cursor=' + cursor,
                                          token=self.admin).status)
        other_id = self.create_account(self.admin, 'blair', 'blair-password-1')
        other = self.login('blair', 'blair-password-1')[0]
        private = self.request('GET', path, token=other)
        self.assertEqual((0, []), (private.data['total'], private.data['items']))
        self.assertNotEqual(other_id, self.owner_id)

    def test_actual_page_reads_every_page_and_the_filtered_list_whole(self):
        from test_http_web import run_node_module
        node = shutil.which('node')
        if not node:
            print('NOTE: agent pagination page SKIPPED: node is not installed.', file=sys.stderr)
            self.skipTest('node is not installed; agent pagination page not run')
        ids = []
        for i in range(5):
            aid, _, _ = self.agent(['read'], name='Rendered page ' + str(i))
            ids.append(aid)
            if i:
                self.legacy(aid)
        root = test_http_agents.ROOT
        done = run_node_module(self, node, 'await import(process.argv[1])',
                               (root / 'tests/web_agent_pages.mjs').as_uri(),
                               (root / 'tests/web_dom_shim.mjs').as_uri(),
                               (root / 'web/js/api.js').as_uri(), (root / 'web/js/views/agents.js').as_uri(),
                               'http://127.0.0.1:%d' % self.port, self.admin, self.owner_id)
        self.assertEqual(0, done.returncode, done.stderr[-3000:])
        seen = json.loads(done.stdout.strip().splitlines()[-1])
        # kittrial-5bb.630: the Previous/Next buttons are gone; the page reads the whole list by following
        # next_cursor (the harness forces a page of 2, so several cursors are followed) and shows each agent once.
        self.assertEqual(len(seen['first']), len(set(seen['first'])))
        self.assertTrue(set(ids) <= set(seen['first']))
        self.assertGreater(len(seen['first']), 2)
        self.assertFalse([b for b in seen['buttons'] if b in ('Next agents', 'Previous agents')])
        # the audit view reads unconfirmed=true, also whole
        self.assertEqual(set(ids[1:]), set(seen['filteredFirst']))
        self.assertEqual(len(seen['filteredFirst']), len(set(seen['filteredFirst'])))
        agent_reads = [path for path in seen['reads'] if path.startswith('/v1/agents?')]
        # kittrial-5bb.650.4 Slice 2 adds ONE read beside the accounts: the signed-in person's
        # cross-project scores for the owner's score line under each agent, fired after the rows are
        # drawn and never once per row (test_web_agent_scores pins that nothing waits for it and
        # that a redraw reads nothing again).
        self.assertEqual(['/v1/accounts', '/v1/scores?days=30&limit=50'],
                         [path for path in seen['reads'] if path not in agent_reads])
        self.assertTrue(agent_reads)
        # the harness wraps the api to page by 2 on the wire
        self.assertTrue(all('limit=2' in path for path in agent_reads))
        plain = [path for path in agent_reads if 'unconfirmed=true' not in path]
        filtered = [path for path in agent_reads if 'unconfirmed=true' in path]
        self.assertGreater(len(plain), 1)
        self.assertNotIn('cursor=', plain[0])
        self.assertTrue(all('cursor=' in path for path in plain[1:]))
        self.assertGreater(len(filtered), 1)
        self.assertNotIn('cursor=', filtered[0])
        self.assertTrue(all('cursor=' in path for path in filtered[1:]))
        # kittrial-5bb.636: the page asks for the route's maximum page, 100 (it asked for 20).
        self.assertTrue(seen['requestedLimits'])
        self.assertTrue(all(limit == 100 for limit in seen['requestedLimits']))

    def test_failed_revocation_keeps_access_revoked_and_next_save_persists(self):
        aid, secret, made = self.agent(['read'])
        cid = made['credential']['id']
        write = self.store._write

        def fail():
            if self.service.state['credentials'][cid]['revoked']:
                raise OSError('synthetic failed revocation save')
            return write()

        with mock.patch.object(self.store, '_write', side_effect=fail):
            reply = self.request('POST', '/v1/agents/%s/credentials/%s/revoke' % (aid, cid),
                                 {}, token=self.owner, key='revoke-failed')
        self.assertEqual(500, reply.status, reply.data)
        self.assertTrue(self.service.state['credentials'][cid]['revoked'])
        self.assertIsNotNone(self.store.unsaved_since)
        self.assertEqual(401, self.request('GET', '/v1/agents/me', token=secret).status)
        self.store.save()
        disk = json.loads(self.store.path.read_text(encoding='utf-8'))
        self.assertTrue(disk['credentials'][cid]['revoked'])
        self.assertIsNone(self.store.unsaved_since)
        retry = self.request('POST', '/v1/agents/%s/credentials/%s/revoke' % (aid, cid),
                             {}, token=self.owner, key='revoke-failed')
        self.assertEqual(204, retry.status, retry.data)
        events = [event for event in self.service.state['audit']
                  if event['action'] == 'agents.credentials.revoked'
                  and event['target_credential_id'] == cid]
        self.assertEqual(1, len(events))

    def test_issue_and_revoke_each_leave_one_private_metadata_event(self):
        aid, _, _ = self.agent(['read'])
        marker = len(self.service.state['audit'])
        reply = self.renew(aid, ['read', 'tasks'], label='PRIVATE LABEL')
        self.assertEqual(201, reply.status, reply.data)
        cid = reply.data['credential']['id']
        revoked = self.request('POST', '/v1/agents/%s/credentials/%s/revoke' % (aid, cid),
                               {}, token=self.owner)
        self.assertEqual(204, revoked.status, revoked.data)
        events = self.service.state['audit'][marker:]
        self.assertEqual(2, len(events), events)
        for event in events:
            self.assertTrue({'agent_id', 'target_credential_id', 'user_id', 'actor', 'request_id',
                             'time', 'credential_scopes', 'scopes_before', 'scopes_after',
                             'scopes_source_before', 'scopes_source_after'} <= set(event))
            self.assertEqual(aid, event['agent_id'])
            self.assertEqual(cid, event['target_credential_id'])
            self.assertEqual(self.owner_id, event['user_id'])
            self.assertTrue(event['actor'])
            self.assertTrue(event['request_id'])
            self.assertTrue(event['time'])
        self.assertEqual((['read'], ['read', 'tasks']),
                         (events[0]['scopes_before'], events[0]['scopes_after']))
        self.assertEqual((['read', 'tasks'], ['read', 'tasks']),
                         (events[1]['scopes_before'], events[1]['scopes_after']))
        self.assertEqual(('set', 'set'), (events[1]['scopes_source_before'], events[1]['scopes_source_after']))
        self.assertEqual(['read', 'tasks'], events[1]['credential_scopes'])
        raw = json.dumps(events)
        for private in ['PRIVATE LABEL', reply.data['credential']['secret'], 'token_hash', 'working_directory']:
            self.assertNotIn(private, raw)


    def test_account_audit_uses_final_actual_keep_and_revoke_ids(self):
        def make_account(name):
            password = name + '-password-1'
            user_id = self.create_account(self.admin, name, password)
            token = self.login(name, password)[0]
            return user_id, token, password

        def make_agent(token, name):
            aid, _, made = self.agent_secret(token, name=name, projects=[], scopes=['read'])
            return aid, made['credential']['id']

        def final_with_late_credential(source_id, late_id, call, worker_source_id=None, late_worker_id=None):
            real_impact = self.service._account_change_impact
            injected = []

            def impact(user_id, revoke):
                if not injected:
                    injected.append(True)
                    with self.store.lock:
                        late = copy.deepcopy(self.service.state['credentials'][source_id])
                        late.update(id=late_id, token_hash=http_auth.token_hash(late_id), revoked=False)
                        self.service.state['credentials'][late_id] = late
                        self.service.state['credential_tokens'][late['token_hash']] = late_id
                        if worker_source_id is not None:
                            worker = copy.deepcopy(self.service.state['credentials'][worker_source_id])
                            worker.update(id=late_worker_id, token_hash=http_auth.token_hash(late_worker_id),
                                          revoked=False)
                            self.service.state['credentials'][late_worker_id] = worker
                            self.service.state['credential_tokens'][worker['token_hash']] = late_worker_id
                return real_impact(user_id, revoke)

            with mock.patch.object(self.service, '_account_change_impact', side_effect=impact):
                reply = call()
            self.assertEqual([True], injected)
            return reply

        def committed_event(action):
            return next(event for event in reversed(self.service.state['audit'])
                        if event['action'] == action and event['outcome'] == 'committed')

        def assert_actual_audit(user_id, event, revoke, expected_revoked, expected_kept):
            actual_revoked = sorted(cid for cid, credential in self.service.state['credentials'].items()
                                    if credential['user_id'] == user_id and credential['revoked'])
            actual_kept = sorted(cid for cid, credential in self.service.state['credentials'].items()
                                 if credential['user_id'] == user_id and not credential['revoked'])
            self.assertEqual(sorted(expected_revoked), actual_revoked)
            self.assertEqual(sorted(expected_kept), actual_kept)
            self.assertEqual(actual_revoked, event['target_credential_ids'])
            self.assertEqual(actual_kept, event['kept_credential_ids'])
            self.assertIs(event['revoke_agent_credentials_on_account_change'], revoke)

        with self.subTest(operation='redeem'):
            user_id, token, _ = make_account('audit-redeem')
            aid, first_id = make_agent(token, 'Audit redeem')
            late_id = 'cred_audit_redeem_late'
            issued = self.request('POST', '/v1/accounts/%s/reset' % user_id,
                                  {'revoke_agent_credentials_on_account_change': True}, token=self.admin)
            self.assertEqual(201, issued.status, issued.data)
            reset_value = issued.data['reset_value']
            body = {'identifier': 'audit-redeem', 'reset_value': reset_value,
                    'new_password': 'redeem-new-password'}
            preview = self.request('POST', '/v1/accounts/reset/redeem', dict(body, preview=True))
            self.assertEqual(200, preview.status, preview.data)
            self.assertEqual([first_id], [item['credential_id'] for item in preview.data['agent_credentials']])
            reply = final_with_late_credential(
                first_id, late_id,
                lambda: self.request('POST', '/v1/accounts/reset/redeem', body))
            self.assertEqual(200, reply.status, reply.data)
            assert_actual_audit(user_id, committed_event('accounts.reset.redeem'), True,
                                (first_id, late_id), ())

        policy = self.request('PATCH', '/v1/admin/agent-credential-policy',
                              {'profile': 'home', 'reason': 'final account audit snapshot test'},
                              token=self.admin)
        self.assertEqual(200, policy.status, policy.data)
        self.assertIs(policy.data['policy']['revoke_agent_credentials_on_account_change'], False)

        with self.subTest(operation='password'):
            user_id, token, password = make_account('audit-password')
            _, first_id = make_agent(token, 'Audit password')
            late_id = 'cred_audit_password_late'
            body = {'current_password': password, 'new_password': 'password-new-password'}
            preview = self.request('POST', '/v1/accounts/%s/password' % user_id,
                                   dict(body, preview=True), token=token)
            self.assertEqual(200, preview.status, preview.data)
            self.assertEqual([first_id], [item['credential_id'] for item in preview.data['agent_credentials']])
            reply = final_with_late_credential(
                first_id, late_id,
                lambda: self.request('POST', '/v1/accounts/%s/password' % user_id, body, token=token))
            self.assertEqual(200, reply.status, reply.data)
            assert_actual_audit(user_id, committed_event('accounts.password'), False,
                                (), (first_id, late_id))

        with self.subTest(operation='disable'):
            user_id, token, _ = make_account('audit-disable')
            aid, first_id = make_agent(token, 'Audit disable')
            late_id = 'cred_audit_disable_late'
            late_worker_id = 'cred_audit_disable_worker_late'
            membership = self.request('PUT', '/v1/projects/%s/members/%s' % (self.project, user_id),
                                      {'role': 'owner'}, token=self.admin)
            self.assertEqual(200, membership.status, membership.data)
            worker = self.request('POST', '/v1/projects/%s/worker-credentials' % self.project,
                                  {'label': 'disable audit worker', 'actor': 'audit-disable-worker'},
                                  token=token)
            self.assertEqual(201, worker.status, worker.data)
            worker_id = worker.data['credential']['id']
            preview = self.request('POST', '/v1/accounts/%s/disable' % user_id,
                                   {'preview': True}, token=self.admin)
            self.assertEqual(200, preview.status, preview.data)
            self.assertEqual([first_id], [item['credential_id'] for item in preview.data['agent_credentials']])
            reply = final_with_late_credential(
                first_id, late_id,
                lambda: self.request('POST', '/v1/accounts/%s/disable' % user_id, {}, token=self.admin),
                worker_source_id=worker_id, late_worker_id=late_worker_id)
            self.assertEqual(200, reply.status, reply.data)
            event = committed_event('accounts.disable')
            self.assertIn(aid, event['agent_ids'])
            assert_actual_audit(user_id, event, False, (worker_id, late_worker_id), (first_id, late_id))
            self.assertTrue(self.service.state['credentials'][worker_id]['revoked'])
            self.assertTrue(self.service.state['credentials'][late_worker_id]['revoked'])
            self.assertFalse(self.service.state['credentials'][first_id]['revoked'])
            self.assertFalse(self.service.state['credentials'][late_id]['revoked'])


class AgentScopePinTests(unittest.TestCase):
    """The My agents scope list offers exactly the server's credential scopes (kittrial-5bb.505).

    A scope the server can grant but the form does not offer is unusable by its owner; one the
    form offers that the server lacks is refused on save. The nudge carrier is never a form choice.
    """

    def web_scopes(self):
        from test_http_web import run_node_module
        node = shutil.which('node')
        if not node:
            self.skipTest('node is not installed; the My agents scope list is not read')
        root = test_http_agents.ROOT
        done = run_node_module(self, node, 'const m = await import(process.argv[1]); '
                               'console.log(JSON.stringify(m.SCOPES));',
                               (root / 'web/js/views/agents.js').as_uri())
        self.assertEqual(0, done.returncode, done.stderr[-3000:])
        return json.loads(done.stdout.strip().splitlines()[-1])

    def test_the_form_offers_every_server_scope_except_nudges(self):
        import http_authority
        offered = self.web_scopes()
        names = [scope for scope, _ in offered]
        self.assertEqual(len(names), len(set(names)))
        # kittrial-5bb.607: a fenced scope (rooms) is never combined with another, so the form's check boxes do
        # not offer it either, as they do not offer nudges.
        expected = set(http_authority.SCOPE_CAPABILITIES) - {
            http_authority.NUDGES_SCOPE,
            http_authority.VERIFY_SCOPE,
        } - http_authority.FENCED_SCOPES
        self.assertEqual(expected, set(names))
        self.assertIn(['records', 'File and change records'], [list(item) for item in offered])
