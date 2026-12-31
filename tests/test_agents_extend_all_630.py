"""Extend all follows saved policy, deployment setting and profile precedence."""
import http.client
import json
import sys
import tempfile
import threading
import types
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import admin  # noqa: E402
import http_auth  # noqa: E402
import http_service  # noqa: E402
from http_auth import Service, Store  # noqa: E402


class EndpointSettingTests(unittest.TestCase):
    def backend(self, root):
        fake = types.SimpleNamespace(root=str(root), CONFIGURATION_UNREADABLE=http_service.EndpointBackend.CONFIGURATION_UNREADABLE)
        fake._read_deployment_setting = lambda fn: http_service.EndpointBackend._read_deployment_setting(fake, fn)
        return lambda: http_service.EndpointBackend.get_agent_credential_extend_all(fake)

    def test_absent_false_true_and_not_a_boolean(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            read = self.backend(root)
            self.assertIsNone(read())                                     # no file at all
            marker = root / 'deployment.private.json'
            marker.write_text('{}', encoding='utf-8')
            self.assertIsNone(read())                                     # file without the key
            for value, expected in ((None, False), (False, False), (True, True), ('true', False), (1, False)):
                with self.subTest(value=value):
                    marker.write_text(json.dumps({'agent_credential_extend_all': value}), encoding='utf-8')
                    self.assertIs(read(), expected)
            warnings = []
            marker.write_text(json.dumps({'agent_credential_extend_all': 'yes'}), encoding='utf-8')
            self.assertIs(admin.agent_credential_extend_all(root, warnings=warnings), False)
            self.assertIn('agent_credential_extend_all is "yes" (str), not the JSON value true or false', warnings[0])

    def test_an_unreadable_configuration_is_the_usual_503(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / 'deployment.private.json').write_text('{not json', encoding='utf-8')
            with self.assertRaises(http_auth.HttpError) as refused:
                self.backend(Path(tmp))()
            self.assertEqual((refused.exception.status, refused.exception.code), (503, 'server_configuration'))

    def test_a_configuration_that_cannot_be_opened_is_the_usual_503(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / 'deployment.private.json').write_text('{}', encoding='utf-8')
            with mock.patch.object(admin, 'deployment_document', side_effect=PermissionError(13, 'Permission denied')):
                with self.assertRaises(http_auth.HttpError) as refused:
                    self.backend(Path(tmp))()
            self.assertEqual(refused.exception.status, 503)


class AgentsListCarriesTheSettingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        store = Store(Path(self.tmp.name) / 'state.json')
        Service.bootstrap_superuser(store, 'admin', 'correct-horse-battery-1')
        self.service = Service(store, public_url='https://office.example.invalid')
        self.marker = Path(self.tmp.name) / 'deployment.private.json'
        self.backend = http_service.EndpointBackend(sys.executable, str(Path(admin.__file__).with_name('endpoint.py')),
                                                   self.tmp.name, service=self.service)
        self.httpd = http_service.create_server(self.service, self.backend, host='127.0.0.1', port=0)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.addCleanup(self.httpd.server_close)
        self.addCleanup(self.httpd.shutdown)
        status, body = self.call('POST', '/v1/sessions', {'username': 'admin', 'password': 'correct-horse-battery-1'})
        self.assertEqual(201, status, body)
        self.token = body['session']['token']

    def call(self, method, path, body=None):
        connection = http.client.HTTPConnection('127.0.0.1', self.httpd.server_address[1], timeout=60)
        headers = {'Content-Type': 'application/json'} if body is not None else {}
        if getattr(self, 'token', None):
            headers['Authorization'] = 'Bearer ' + self.token
        connection.request(method, path, None if body is None else json.dumps(body), headers)
        answer = connection.getresponse()
        data = json.loads(answer.read() or b'null')
        connection.close()
        return answer.status, data

    def effective(self):
        status, body = self.call('GET', '/v1/agents?limit=100')
        self.assertEqual(200, status, body)
        return body['extend_all_expiring']

    def write_file_switch(self, value):
        self.marker.write_text(json.dumps({'agent_credential_extend_all': value}), encoding='utf-8')

    def save_switch(self, value):
        status, body = self.call('PATCH', '/v1/admin/agent-credential-policy',
                                 {'agent_credential_extend_all': value, 'reason': 'Test effective switch'})
        self.assertEqual(200, status, body)

    def test_explicit_first_save_never_reads_the_file(self):
        self.marker.write_text('{broken', encoding='utf-8')
        with mock.patch.object(self.backend, 'get_agent_credential_extend_all',
                               wraps=self.backend.get_agent_credential_extend_all) as read:
            self.save_switch(True)
            read.assert_not_called()
        self.assertTrue(self.effective())

    def test_later_save_keeps_stored_switch_over_file(self):
        self.save_switch(True)
        self.write_file_switch(False)
        status, body = self.call('PATCH', '/v1/admin/agent-credential-policy',
                                 {'agent_credential_days': 45, 'reason': 'Change lifetime only'})
        self.assertEqual(200, status, body)
        self.assertIs(True, body['policy']['agent_credential_extend_all'])
        self.assertTrue(self.effective())

    def test_file_alone_overrides_the_profile_for_either_boolean(self):
        self.assertIs(self.effective(), False)
        self.write_file_switch(True)
        self.assertIs(self.effective(), True)
        self.service.agent_credential_profile = 'home'
        self.write_file_switch(False)
        self.assertIs(self.effective(), False)
        self.marker.write_text('{}', encoding='utf-8')
        self.assertIs(self.effective(), True)

    def test_a_saved_policy_alone_decides_the_paged_read(self):
        self.save_switch(True)
        self.assertIs(self.effective(), True)
        self.save_switch(False)
        self.assertIs(self.effective(), False)

    def test_a_saved_policy_wins_in_both_directions_over_the_file(self):
        self.write_file_switch(False)
        self.save_switch(True)
        self.assertIs(self.effective(), True)
        self.write_file_switch(True)
        self.save_switch(False)
        self.assertIs(self.effective(), False)
        self.marker.write_text('{broken', encoding='utf-8')
        self.assertIs(self.effective(), False)

    def test_policy_panel_and_first_save_keep_the_file_switch(self):
        path = '/v1/admin/agent-credential-policy'
        self.write_file_switch(True)
        status, body = self.call('GET', path)
        self.assertEqual(200, status, body)
        self.assertIs(body['policy']['agent_credential_extend_all'], True)
        self.assertIs(self.effective(), True)

        status, body = self.call('PATCH', path, {'agent_credential_days': 45, 'reason': 'Change only the lifetime'})
        self.assertEqual(200, status, body)
        self.assertIs(body['policy']['agent_credential_extend_all'], True)
        self.write_file_switch(False)
        self.assertIs(self.effective(), True)
        event = next(e for e in self.service.state['audit'] if e['action'] == 'agent-credential-policy.update')
        self.assertEqual({'agent_credential_days': {'before': 30, 'after': 45}}, event['changes'])

    def test_first_save_carries_the_explicit_file_switch_across_a_profile_change(self):
        self.write_file_switch(False)
        status, body = self.call('PATCH', '/v1/admin/agent-credential-policy',
                                 {'profile': 'home', 'reason': 'Use the Home lifetime'})
        self.assertEqual(200, status, body)
        self.assertEqual(365, body['policy']['agent_credential_days'])
        self.assertIs(body['policy']['agent_credential_extend_all'], False)
        self.assertIs(self.effective(), False)

    def test_a_backend_without_the_reader_uses_the_profile(self):
        with mock.patch.object(self.backend, 'get_agent_credential_extend_all', None):
            self.assertIs(self.effective(), False)
            self.service.agent_credential_profile = 'home'
            self.assertIs(self.effective(), True)

    def test_an_unreadable_legacy_setting_answers_the_read_503(self):
        self.marker.write_text('{broken', encoding='utf-8')
        status, body = self.call('GET', '/v1/agents?limit=100')
        self.assertEqual((503, 'server_configuration'), (status, body['error']['code']))

    def test_service_local_backend_without_override_defers_to_the_profile(self):
        self.assertIsNone(http_service.InProcessBackend(self.service).get_agent_credential_extend_all())


if __name__ == '__main__':
    unittest.main()
