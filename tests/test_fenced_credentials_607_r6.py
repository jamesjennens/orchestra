"""kittrial-5bb.607 r6: two merge fixes on r5 (codexrev merge check ff9abd57; the coordinator's request 01a253ab).

- fenced-retry-instruction-lost: with the office lock held, fenced-credentials is refused with r4's whole instruction
  (stop the service, then run fenced-credentials again). Main's own refusals stay byte-for-byte: restore-new's, and the
  bulk extension's generic one.
- suspended-reported-as-expired: the bulk-extension preview names a SUSPENDED credential with time remaining
  'suspended', never 'expired'; an expired one is still 'expired'. A semantic resolution of the merge: main's generic
  not-live branch could not know r4's suspended state.
"""
import os
import shutil
import tempfile
import unittest
from pathlib import Path

import admin
import test_http_state_restore_truth as truth


def held_lock(test):
    try:
        import fcntl
    except ImportError:
        test.skipTest('no fcntl')
    root = Path(tempfile.mkdtemp(prefix='office-607r6-'))
    test.addCleanup(shutil.rmtree, root, ignore_errors=True)
    fd = os.open(str(root / 'office-service.lock'), os.O_CREAT | os.O_RDWR, 0o600)
    test.addCleanup(os.close, fd)
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    return root


class LockRefusalTests(unittest.TestCase):
    def refusal(self, root, **words):
        with self.assertRaises(ValueError) as refused:
            admin.office_service_lock(root, **words)
        return str(refused.exception)

    def test_fenced_credentials_keeps_r4s_retry_instruction(self):
        root = held_lock(self)
        self.assertEqual(
            'Refusing fenced-credentials: a web service is running for this runtime (it holds %s). '
            'Stop the service first, then run fenced-credentials again: a running service keeps the state in '
            'memory and writes it back over the file, so the change would be silently undone. '
            'Nothing was changed.' % (root / 'office-service.lock'),
            self.refusal(root, command='fenced-credentials', again='run fenced-credentials again'))

    def test_mains_refusals_are_unchanged(self):
        root = held_lock(self)
        self.assertEqual('Refusing agent-credentials-extend-all: the runtime lock is held. Stop the service first. '
                         'Nothing was changed.', self.refusal(root, command='agent-credentials-extend-all'))
        self.assertEqual(
            'Refusing --restore-http-state: a web service is running for this runtime (it holds %s). '
            'Stop the service first, then run restore-new again: a running service keeps the state in '
            'memory and writes it back over the restored file, so the restore would be silently undone. '
            'Nothing was changed.' % (root / 'office-service.lock'), self.refusal(root))


class SuspendedPreviewTests(truth.BulkAgentCredentialExtensionTests):
    def test_a_suspended_credential_is_reported_suspended_and_an_expired_one_expired(self):
        _agent, suspended = self.pair('Suspended key')
        _other, expired = self.pair('Expired key')
        keys = self.service.state['credentials']
        self.assertGreater(keys[suspended]['expires_at'], self.tick[0] + self.DAY)    # time remaining
        keys[suspended]['suspended'] = {'at': '2026-12-08T00:00:00Z', 'reason': 'written by another kit'}
        keys[expired]['expires_at'] = self.tick[0]
        self.store.save()
        preview = self.result('--dry-run')
        reasons = {row['credential_id']: row['reason'] for row in preview['refused']}
        self.assertEqual('suspended', reasons[suspended])
        self.assertEqual('expired', reasons[expired])
        self.assertNotIn(suspended, [row['credential_id'] for row in preview['eligible']])


for name in unittest.defaultTestLoader.getTestCaseNames(truth.BulkAgentCredentialExtensionTests):
    if name not in vars(SuspendedPreviewTests):
        setattr(SuspendedPreviewTests, name, None)

if __name__ == '__main__':
    unittest.main()
