"""Regression pins for the account-change r6 security review."""
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import http_client


class PreviewFlagTypeR6Tests(unittest.TestCase):
    def setUp(self):
        self.client = http_client.Client('http://127.0.0.1:8080')

    def test_high_level_methods_reject_every_non_bool_before_request(self):
        methods = (
            lambda value: self.client.change_password('usr 1', 'new-password', 'current-password', preview=value),
            lambda value: self.client.redeem_reset('alex', 'reset-code', 'new-password', preview=value),
            lambda value: self.client.disable_account('usr 1', preview=value),
        )
        for method in methods:
            for value in (1, 0, 'true', '', None):
                with self.subTest(method=method, value=value), \
                        mock.patch.object(self.client, 'request', return_value={}) as request:
                    with self.assertRaisesRegex(TypeError, 'preview must be a boolean'):
                        method(value)
                    request.assert_not_called()

    def test_low_level_legacy_preview_rejects_non_bool_before_connection(self):
        paths = (
            '/v1/accounts/usr%201/password',
            '/v1/accounts/reset/redeem',
            '/v1/accounts/usr%201/disable',
        )
        for path in paths:
            for value in (1, 'true', None):
                with self.subTest(path=path, value=value), \
                        mock.patch.object(self.client, '_connection') as connection:
                    with self.assertRaisesRegex(TypeError, 'preview must be a boolean'):
                        self.client.request('POST', path, {'preview': value})
                    connection.assert_not_called()

    def test_omitted_and_false_previews_keep_the_final_contract(self):
        with mock.patch.object(self.client, 'request', return_value={}) as request:
            self.client.change_password('usr 1', 'new-password', 'current-password')
            self.client.change_password('usr 1', 'new-password', 'current-password', preview=False)
            self.client.redeem_reset('alex', 'reset-code', 'new-password')
            self.client.redeem_reset('alex', 'reset-code', 'new-password', preview=False)
            self.client.disable_account('usr 1')
            self.client.disable_account('usr 1', preview=False)
        for call in request.call_args_list:
            body = call.args[2] if len(call.args) > 2 else None
            if body is not None:
                self.assertNotIn('preview', body)
            self.assertTrue(all('/preview' not in arg for arg in call.args[:2] if isinstance(arg, str)))


if __name__ == '__main__':
    unittest.main()
