"""kittrial-5bb.630 condition 4: the installation setting `agent_credential_extend_all`.

The Agents page shows "Extend all expiring" only when this installation's deployment.private.json says
`"agent_credential_extend_all": true`. It is read through the backend's `_read_deployment_setting`, like
`invites_enabled`, on every paged GET /v1/agents (the read the page makes):
- absent file or key, false, or anything but the JSON value true: off (a non-boolean is warned about);
- an unreadable or unparsable file: the usual 503 (server_configuration).
The service-local backend is off unless a test turns it on; a backend without the reader is off. The answer carries
`extend_all_expiring` on the paged read only. Its admin display and change audit come with .629.
"""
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
            self.assertIs(read(), False)                                  # no file at all
            marker = root / 'deployment.private.json'
            for value, expected in ((None, False), (False, False), (True, True), ('true', False), (1, False)):
                with self.subTest(value=value):
                    marker.write_text(json.dumps({} if value is None else {'agent_credential_extend_all': value}), encoding='utf-8')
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
        self.backend = http_service.InProcessBackend(self.service)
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

    def test_the_paged_read_says_off_by_default_and_on_when_set(self):
        status, body = self.call('GET', '/v1/agents?limit=100')
        self.assertEqual((200, False), (status, body.get('extend_all_expiring')))
        self.backend.agent_credential_extend_all = True
        self.assertIs(True, self.call('GET', '/v1/agents?limit=100')[1].get('extend_all_expiring'))

    def test_a_backend_without_the_reader_is_off(self):
        with mock.patch.object(http_service.InProcessBackend, 'get_agent_credential_extend_all', None):
            self.assertIs(False, self.call('GET', '/v1/agents?limit=100')[1].get('extend_all_expiring'))

    def test_an_unreadable_setting_answers_the_read_503(self):
        refused = http_auth.HttpError(503, 'server_configuration', 'unreadable')
        with mock.patch.object(http_service.InProcessBackend, 'get_agent_credential_extend_all', side_effect=refused):
            status, body = self.call('GET', '/v1/agents?limit=100')
        self.assertEqual((503, 'server_configuration'), (status, body['error']['code']))

    def test_the_service_local_backend_is_off_by_default(self):
        self.assertIs(False, http_service.InProcessBackend(self.service).get_agent_credential_extend_all())


if __name__ == '__main__':
    unittest.main()
