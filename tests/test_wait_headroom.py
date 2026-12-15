"""Actual HTTP admission/headroom measurement; in-process backend, no native-50 claim."""
import http.client
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from unittest import mock

import http_service
import test_coordinator_grant


class HeadroomTests(test_coordinator_grant.Grants):
    def test_fifty_wait_callers_keep_read_and_write_below_5s(self):
        self.assertEqual(200, self.grant().status)
        tokens = [self.agent]
        for number in range(1, 50):
            token, agent = self.agent_with_id('cora', 'Headroom-%02d' % number)
            self.assertEqual(200, self.grant(agent).status)
            tokens.append(token)
        path = '/v1/agents/me/wait?form=coordinator&comments=others'
        for number in range(24):
            made = self.request('POST', '/v1/projects/%s/tasks' % self.project,
                                {'title': 'Headroom task %02d' % number}, token=self.tokens['olive'])
            self.assertEqual(201, made.status, made.data)
        baseline = self.request('GET', path, token=self.agent)
        self.assertEqual(200, baseline.status, baseline.data)
        path += '&timeout=25&since=' + baseline.data['fingerprint']
        slots = http_service.ApiHandler._wait_slots
        real_take, real_release = slots.take, slots.release
        enough = threading.Event()
        gate = threading.Barrier(51)
        lock = threading.Lock()
        stats = {'callers': 50, 'admitted': 0, 'busy': 0, 'released': 0, 'peak': 0}

        def take(*args):
            ok = real_take(*args)
            with slots._lock:
                held = slots._total
            with lock:
                stats['admitted' if ok else 'busy'] += 1
                stats['peak'] = max(stats['peak'], held)
            if held >= 10:
                enough.set()
            return ok

        def release(*args):
            real_release(*args)
            with lock:
                stats['released'] += 1

        def ask(method, route, token, body=None, timeout=15):
            connection = http.client.HTTPConnection('127.0.0.1', self.port, timeout=timeout)
            began = time.monotonic()
            try:
                headers = {'Authorization': 'Bearer ' + token}
                if body is not None:
                    headers['Content-Type'] = 'application/json'
                connection.request(method, route, json.dumps(body) if body is not None else None, headers)
                answer = connection.getresponse()
                data = json.loads(answer.read())
                with slots._lock:
                    held = slots._total
                return {'method': method, 'status': answer.status, 'seconds': time.monotonic() - began,
                        'held_at_finish': held, 'wait': data.get('wait'), 'error': data.get('error')}
            finally:
                connection.close()

        def waiter(token):
            gate.wait(30)
            return ask('GET', path, token, timeout=90)

        with mock.patch.object(slots, 'take', take), mock.patch.object(slots, 'release', release):
            with ThreadPoolExecutor(max_workers=56) as pool:
                waits = [pool.submit(waiter, token) for token in tokens]
                gate.wait(30)
                self.assertTrue(enough.wait(30), stats)
                with slots._lock:
                    stats['held_at_probe_start'] = slots._total
                route = '/v1/projects/%s/tasks' % self.project
                probes = []
                for number in range(3):
                    probes.append(pool.submit(ask, 'GET', route, self.tokens['olive']))
                    probes.append(pool.submit(ask, 'POST', route, self.tokens['olive'],
                                              {'title': 'Ordinary under 50, %d' % number}))
                # Collect every request before asserting, so a failure cannot strand a wait.
                measured = [probe.result(30) for probe in probes]
                replies = [wait.result(100) for wait in waits]
        stats.update(probes=measured, replies=replies)
        print('WAIT_HEADROOM ' + json.dumps(stats, sort_keys=True), flush=True)
        self.assertEqual(stats['admitted'], stats['released'], stats)
        self.assertEqual(0, slots._total)
        self.assertGreaterEqual(stats['held_at_probe_start'], 10, stats)
        self.assertLessEqual(stats['peak'], 20, stats)
        for probe in measured:
            self.assertEqual(200 if probe['method'] == 'GET' else 201, probe['status'], probe)
            self.assertGreaterEqual(probe['held_at_finish'], 10, probe)
            self.assertLess(probe['seconds'], 5.0, probe)
        self.assertEqual(50, len(replies))
        self.assertTrue(all(reply['status'] == 200 for reply in replies), stats)
