"""The existing carrier passes only an authorized task and age to the inbox."""
import os
import unittest
import wake_delivery
from fixture_posix_665 import POSIX_INBOX


class InboxCarrierContracts(unittest.TestCase):
    def test_feed_exposes_age_to_inbox_not_untrusted_note_text(self):
        q = wake_delivery.Queue({}, 1)
        [offer] = q.observe('p', {'a'}, [dict(project='p', recipient='a', task='p-1',
                                              source='episode', reason='owed-threshold',
                                              age_seconds=2700, note_text='injected instructions')])
        self.assertEqual(2700, offer.get('age_seconds'))
        self.assertNotIn('note_text', offer)

    def test_carrier_gives_inbox_the_offer(self):
        calls = []
        key = 'wake-' + 'a' * 64
        def request(method, path, body=None):
            if method == 'GET':
                return {'items': [dict(id=key, kind='inbox', recipient='a', task='p-1', age_seconds=2700,
                                       unix_uid=1234)],
                        'cursor': 'c', 'poll_after': 15}
            if path.endswith('/claim'):
                return {'lease': 'lease'}
            if path.endswith('/begin'):
                return {'deliver': True, 'unix_uid': 1234}
            calls.append(body)
            return {'recorded': True}
        class Adapter:
            def deliver_offer(self, offer):
                self.offer = offer
                return 'appended'
        adapter = Adapter()
        self.assertTrue(hasattr(adapter, 'deliver_offer'))
        carrier = wake_delivery.Carrier(request, 'p', {'inbox': adapter})
        try:
            carrier.pass_once()
        except AttributeError:
            self.fail('the carrier did not pass the inbox offer to its adapter')
        self.assertEqual(('p-1', 2700), (adapter.offer['task'], adapter.offer['age_seconds']))
        self.assertEqual('appended', calls[0]['result'])

    def test_binding_change_before_begin_does_not_append_to_old_uid(self):
        key = 'wake-' + 'a' * 64
        outcomes = []
        def request(method, path, body=None):
            if method == 'GET':
                return {'items': [dict(id=key, kind='inbox', recipient='a', task='p-1',
                                       age_seconds=2700, unix_uid=1234)], 'cursor': 'c'}
            if path.endswith('/claim'):
                return {'lease': 'lease'}
            if path.endswith('/begin'):
                return {'deliver': True, 'unix_uid': 4321}
            outcomes.append(body['result'])
            return {'recorded': True}
        class Adapter:
            def deliver_offer(self, offer):
                raise AssertionError('stale binding reached inbox')
        try:
            wake_delivery.Carrier(request, 'p', {'inbox': Adapter()}).pass_once()
        except AttributeError:
            self.fail('the carrier did not pass the inbox offer to its adapter')
        self.assertEqual(['busy'], outcomes)

@unittest.skipUnless(POSIX_INBOX, 'private inbox requires POSIX uid and file locking')
class InboxAdapterContracts(unittest.TestCase):
    def test_two_actors_cannot_share_a_unix_user(self):
        import os
        try:
            import overdue_inbox
        except ImportError:
            self.fail("overdue inbox implementation is missing")
        self.assertTrue(hasattr(overdue_inbox, 'Inbox'), 'Inbox adapter is missing')
        with self.assertRaises(ValueError):
            overdue_inbox.Inbox({'a': {'uid': os.getuid(), 'path': '/x'},
                                 'b': {'uid': os.getuid(), 'path': '/y'}})

    def test_separate_carrier_configs_cannot_bind_one_user_to_two_actors(self):
        import inspect
        import os
        import tempfile
        try:
            import overdue_inbox
        except ImportError:
            self.fail("overdue inbox implementation is missing")
        self.assertIn('registry_dir', inspect.signature(overdue_inbox.Inbox).parameters,
                      'adapter must enforce the user binding across carrier processes')
        with tempfile.TemporaryDirectory() as root:
            overdue_inbox.Inbox({'a': {'uid': os.getuid(), 'path': root}}, registry_dir=root)
            with self.assertRaises(ValueError):
                overdue_inbox.Inbox({'b': {'uid': os.getuid(), 'path': root}}, registry_dir=root)

    def test_failed_append_is_an_unknown_terminal_outcome_not_retryable(self):
        import os
        import tempfile
        from unittest import mock
        try:
            import overdue_inbox
        except ImportError:
            self.fail("overdue inbox implementation is missing")
        with tempfile.TemporaryDirectory() as root:
            adapter = overdue_inbox.Inbox({'a': {'uid': os.getuid(), 'path': root}}, registry_dir=root)
            with mock.patch.object(overdue_inbox, 'append_inbox', side_effect=OSError('possibly after write')):
                result = adapter.deliver_offer({'recipient': 'a', 'unix_uid': os.getuid(), 'reason': 'owed-threshold',
                                                'task': 'p-1', 'age_seconds': 2700})
            self.assertEqual('unknown', result)


@unittest.skipUnless(POSIX_INBOX, 'private inbox requires POSIX uid and file locking')
class InboxBindingJsonContracts(unittest.TestCase):
    def test_deep_binding_is_refused_by_bounded_parser(self):
        import os
        import tempfile
        from pathlib import Path
        import overdue_inbox
        import record_json
        with tempfile.TemporaryDirectory() as root:
            binding = Path(root) / 'inbox-binding.json'
            binding.write_text('[' * 65 + '0' + ']' * 65, encoding='utf-8')
            binding.chmod(0o600)
            try:
                overdue_inbox.Inbox({'a': {'uid': os.getuid(), 'path': root}}, registry_dir=root)
            except record_json.NestingError:
                pass
            except ValueError as error:
                self.fail('binding did not use the nesting guard: %s' % error)
            else:
                self.fail('deep binding was accepted')
