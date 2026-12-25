"""kittrial-5bb.207 addendum 2, the delivery condition T4d (v4 MUST-4 d): the kill boundary, the PM's race point.

A disposable CHILD process serves the state. A test-side hook in the child (no product hook) pauses it after a wait's
reply has been written and BEFORE the handoff publication (the accept into the shared map). The parent reads the whole
Content-Length body while the barrier is closed, then tells the child to exit with code 17 and verifies that code.
Before any restart, the state file is byte-identical to the pre-request image: in this one-observation fixture a kill
there loses exactly that one private use, and writes nothing half-way. After a restart the credential authenticates
(fresh authority), and its next due use is written.
"""
import http.client
import json
import subprocess
import sys
import unittest
from pathlib import Path

import http_auth
import test_coordinator_grant

KIT = Path(__file__).resolve().parents[1]

CHILD = r'''
import os, sys
sys.path[:0] = [sys.argv[1], os.path.join(sys.argv[1], 'tests')]
import http_service
from http_auth import Service, Store
store = Store(sys.argv[2])
service = Service(store)
backend = http_service.InProcessBackend(service)
real_send = http_service.ApiHandler._send_json

def paused(self, ctx, status, response):
    real_send(self, status, response)          # the reply is written: the client holds every byte
    sys.stdout.write('SENT\n'); sys.stdout.flush()
    sys.stdin.readline()                       # the barrier: closed until the parent read the whole body
    os._exit(17)                               # BEFORE the handoff publication
http_service.ApiHandler._send_wait = paused
httpd = http_service.create_server(service, backend, host='127.0.0.1', port=0)
sys.stdout.write('PORT %d\n' % httpd.server_address[1]); sys.stdout.flush()
httpd.serve_forever()
'''


class KillBoundaryTests(test_coordinator_grant.Grants):
    def test_a_kill_after_the_reply_and_before_the_handoff_loses_only_that_use(self):
        credential_id = self.service.authenticate(self.agent).credential_id
        with self.service.store.lock:
            credential = self.service.state['credentials'][credential_id]
            credential['last_used'] = (credential.get('last_used') or self.service._expiry_now()) - 600
            self.service.store.save()
        self._stop_server()
        path = Path(self.service.store.path)
        image = path.read_bytes()
        before = json.loads(image)
        child = subprocess.Popen([sys.executable, '-c', CHILD, str(KIT), str(path)], stdin=subprocess.PIPE,
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            line = child.stdout.readline().split()
            self.assertEqual('PORT', line[0], child.stderr.read() if not line else line)
            connection = http.client.HTTPConnection('127.0.0.1', int(line[1]), timeout=30)
            connection.request('GET', '/v1/agents/me/wait', headers={'Authorization': 'Bearer ' + self.agent})
            answer = connection.getresponse()
            body = answer.read(int(answer.getheader('Content-Length')))
            self.assertEqual(200, answer.status, body)
            self.assertIn('fingerprint', json.loads(body))
            self.assertEqual('SENT', child.stdout.readline().strip())
            child.stdin.write('\n')
            child.stdin.flush()
            self.assertEqual(17, child.wait(30))
        finally:
            if child.poll() is None:
                child.kill()
                child.wait(10)
        after = path.read_bytes()
        self.assertEqual(image, after)                                # nothing half-way, nothing at all
        stored = json.loads(after)
        self.assertEqual(before['credentials'][credential_id]['last_used'],
                         stored['credentials'][credential_id]['last_used'])
        self.assertEqual(before['agents'][self.agent_id].get('last_seen_at'),
                         stored['agents'][self.agent_id].get('last_seen_at'))
        self.assertEqual(before['projects'][self.project]['name'], stored['projects'][self.project]['name'])
        # a restart: fresh authority, and the next DUE use is written
        restarted = http_auth.Service(http_auth.Store(path))
        principal = restarted.authenticate(self.agent)
        self.assertEqual(credential_id, principal.credential_id)
        restarted.store.save()
        self.assertNotEqual(before['credentials'][credential_id]['last_used'],
                            json.loads(path.read_bytes())['credentials'][credential_id]['last_used'])


for name in unittest.defaultTestLoader.getTestCaseNames(test_coordinator_grant.Grants):
    if name not in vars(KillBoundaryTests) and name.startswith('test_'):
        setattr(KillBoundaryTests, name, None)

if __name__ == '__main__':
    unittest.main()
