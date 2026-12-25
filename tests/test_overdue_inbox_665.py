"""Contracts for the overdue recipient wake and private inbox (.665)."""
import importlib
import importlib.util
import os
import stat
import tempfile
import unittest
from pathlib import Path
from fixture_posix_665 import POSIX_INBOX


def implementation(test):
    spec = importlib.util.find_spec('overdue_inbox')
    test.assertIsNotNone(spec, 'overdue inbox implementation is not present')
    return importlib.import_module('overdue_inbox')


class OverdueInboxContracts(unittest.TestCase):
    def test_one_crossing_for_episode_across_repeated_scans_and_threshold_changes(self):
        mod = implementation(self)
        state = {}
        item = {'task': 'p-1', 'source': 'episode-1', 'since': '2026-01-01T00:00:00Z', 'age_seconds': 2700}
        first = mod.crossings(state, 'p', 'a', [item], 45, complete=True, now=1800000000)
        self.assertEqual(1, len(first))
        self.assertEqual(first, mod.crossings(state, 'p', 'a', [item], 60, complete=True, now=1800000000))
        self.assertEqual(1, len(state))
        second = dict(item, source='episode-2')
        self.assertNotEqual(first[0]['source'], mod.crossings(state, 'p', 'a', [second], 45, complete=True, now=1800000000)[0]['source'])

    def test_ledger_never_reoffers_a_crossed_episode_after_receipt(self):
        import wake_delivery
        mod = implementation(self)
        state = {}
        ledger = {}
        row = {'task': 'p-1', 'source': 's', 'since': '2026-01-01T00:00:00Z', 'age_seconds': 2700}
        moves = mod.crossings(state, 'p', 'a', [row], 45, complete=True, now=1800000000)
        queue = wake_delivery.Queue(ledger, 100)
        [offer] = queue.observe('p', {'a'}, moves)
        lease = queue.claim(offer['id'], 'carrier')
        self.assertTrue(queue.begin(offer['id'], 'carrier', lease))
        self.assertTrue(queue.result(offer['id'], 'carrier', lease, 'appended'))
        later = wake_delivery.Queue(ledger, 200)
        moves = mod.crossings(state, 'p', 'a', [row], 45, complete=True, now=1800000000)
        self.assertEqual([], later.observe('p', {'a'}, moves))
        self.assertEqual(1, len(later.rows))

    def test_complete_disappearance_then_return_starts_a_new_episode(self):
        mod = implementation(self)
        state = {}
        row = {'task': 'p-1', 'source': 's', 'since': '2026-01-01T00:00:00Z', 'age_seconds': 2700}
        first = mod.crossings(state, 'p', 'a', [row], 45, complete=True, now=1800000000)[0]['source']
        mod.crossings(state, 'p', 'a', [], 45, complete=True, now=1800000000)
        second = mod.crossings(state, 'p', 'a', [row], 45, complete=True, now=1800000000)[0]['source']
        self.assertNotEqual(first, second)

    def test_finished_crossing_history_is_pruned_only_after_receipt_is_gone(self):
        import inspect
        mod = implementation(self)
        self.assertIn('now', inspect.signature(mod.crossings).parameters)
        state = {}
        row = {'task': 'p-1', 'source': 's', 'since': '1970-01-01T00:00:00Z', 'age_seconds': 2700}
        mod.crossings(state, 'p', 'a', [row], 45, complete=True, now=2700)
        mod.crossings(state, 'p', 'a', [], 45, complete=True, now=2701)
        mod.crossings(state, 'p', 'a', [], 45, complete=True, now=92700, retained=lambda *args: True)
        self.assertEqual(1, len(state))
        mod.crossings(state, 'p', 'a', [], 45, complete=True, now=92700, retained=lambda *args: False)
        self.assertEqual({}, state)

    def test_same_source_is_same_episode_if_since_is_corrected(self):
        mod = implementation(self)
        state = {}
        row = {'task': 'p-1', 'source': 's', 'since': '2026-01-01T00:00:00Z', 'age_seconds': 2700}
        first = mod.crossings(state, 'p', 'a', [row], 45, complete=True, now=1800000000)[0]['source']
        changed = dict(row, since='2026-01-01T00:01:00Z')
        second = mod.crossings(state, 'p', 'a', [changed], 45, complete=True, now=1800000000)[0]['source']
        self.assertEqual(first, second)

    def test_unknown_and_partial_do_not_invent_or_forget_crossings(self):
        mod = implementation(self)
        state = {}
        row = {'task': 'p-1', 'source': 's', 'since': '2026-01-01T00:00:00Z', 'age_seconds': 2700}
        mod.crossings(state, 'p', 'a', [row], 45, complete=True, now=1800000000)
        mod.crossings(state, 'p', 'a', [], 45, complete=False)
        self.assertEqual(1, len(state))
        self.assertEqual([], mod.crossings({}, 'p', 'a', [dict(row, age_seconds=None)], 45, complete=True, now=1800000000))
        mod.crossings(state, 'p', 'a', [], 45, complete=True, now=1800000000)
        self.assertFalse(any(row['active'] for row in state.values()))

    def test_inbox_is_off_by_default(self):
        mod = implementation(self)
        self.assertFalse(mod.inbox_enabled({}))

    @unittest.skipUnless(POSIX_INBOX, 'private inbox requires POSIX uid and file locking')
    def test_only_task_id_and_age_are_appended_at_0600(self):
        mod = implementation(self)
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            path = mod.append_inbox(root, 'p-1', 2700, enabled=True, max_bytes=128)
            self.assertEqual('p-1 2700\n', path.read_text())
            self.assertEqual(0o600, stat.S_IMODE(path.stat().st_mode))
            with self.assertRaises(ValueError):
                mod.append_inbox(root, 'p-1\nINJECTED NOTE', 2700, enabled=True, max_bytes=128)

    @unittest.skipUnless(POSIX_INBOX, 'private inbox requires POSIX uid and file locking')
    def test_inbox_size_cap_cannot_be_disabled_by_configuration(self):
        mod = implementation(self)
        with tempfile.TemporaryDirectory() as temp:
            with self.assertRaises(ValueError):
                mod.append_inbox(Path(temp), 'p-1', 2700, enabled=True, max_bytes=10**12)

    @unittest.skipUnless(POSIX_INBOX, 'private inbox requires POSIX uid and file locking')
    def test_bounded_rotation(self):
        mod = implementation(self)
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            for _ in range(30):
                path = mod.append_inbox(root, 'p-1', 2700, enabled=True, max_bytes=24)
            self.assertLessEqual(path.stat().st_size, 24)
            self.assertLessEqual(sum(p.stat().st_size for p in root.iterdir() if p.is_file()), 48)

    def test_confirmed_append_clears_undelivered(self):
        mod = implementation(self)
        state = {'["p","a","p-1"]': 'no-live-carrier'}
        self.assertEqual('no-live-carrier', mod.undelivered(state, 'p', 'a', 'p-1'))
        self.assertIsNone(mod.undelivered(state, 'p', 'other', 'p-1'))
        mod.delivery_result(state, 'p', 'a', 'p-1', 'appended')
        self.assertIsNone(mod.undelivered(state, 'p', 'a', 'p-1'))

class UnboundRetentionContracts(unittest.TestCase):
    def test_unbound_pending_request_is_bounded_and_can_resume_without_new_identity(self):
        import wake_delivery
        ledger = {}
        move = {'project': 'p', 'recipient': 'a', 'task': 'p-1', 'source': 'episode',
                'reason': 'owed-threshold', 'crossed_at': '2026-12-22T10:45:00Z',
                'observed_at': '2026-12-22T11:00:00Z', 'age_seconds': 3600}
        first = wake_delivery.Queue(ledger, 100)
        [offer] = first.observe('p', {'a'}, [move])
        later = wake_delivery.Queue(ledger, 100 + wake_delivery.RECEIPT_RETENTION_SECONDS)
        withdraw = getattr(later, 'withdraw_unbound', None)
        self.assertIsNotNone(withdraw, 'withdraw_unbound is missing')
        withdraw(set())
        self.assertEqual('withdrawn', later.rows[offer['id']]['state'])
        resumed = wake_delivery.Queue(ledger, later.now + 1)
        again = resumed.observe('p', {'a'}, [move])
        self.assertEqual(1, len(again))
        self.assertEqual(offer['id'], again[0]['id'])


class CrossingClockContracts(unittest.TestCase):
    def test_crossings_require_a_supplied_observation_clock(self):
        mod = implementation(self)
        row = {'task': 'p-1', 'source': 's', 'since': '2026-01-01T00:00:00Z', 'age_seconds': 2700}
        with self.assertRaisesRegex(ValueError, 'observation time'):
            mod.crossings({}, 'p', 'a', [row], 45, complete=True)

    def test_crossing_never_occurs_in_future(self):
        mod = implementation(self)
        from datetime import datetime, timezone
        now = datetime(2026, 12, 22, 12, tzinfo=timezone.utc).timestamp()
        item = dict(task='p-1', source='s', since='2026-12-22T12:30:00Z', age_seconds=3600)
        self.assertEqual([], mod.crossings({}, 'p', 'a', [item], 45, complete=True, now=now))


@unittest.skipUnless(POSIX_INBOX, 'private inbox requires POSIX uid and file locking')
class InboxSafetyR2(unittest.TestCase):
    def test_fifo_paths_are_refused_without_blocking(self):
        import subprocess
        import sys
        source = '''
import os, sys
from pathlib import Path
import overdue_inbox as m
root, name = sys.argv[1:]
os.mkfifo(os.path.join(root, name), 0o600)
try:
    if name == 'inbox-binding.json':
        m.Inbox({'a': {'uid': os.getuid(), 'path': root}}, registry_dir=root)
    else:
        if name == 'inbox.1':
            Path(root, 'inbox').write_text('x' * 30)
            Path(root, 'inbox').chmod(0o600)
        m.append_inbox(Path(root), 'p-1', 1, enabled=True, max_bytes=16)
except (OSError, ValueError):
    sys.exit(0)
sys.exit(1)
'''
        for name in ('inbox', 'inbox.1', 'inbox-binding.json'):
            with self.subTest(name=name), tempfile.TemporaryDirectory() as root:
                try:
                    run = subprocess.run([sys.executable, '-c', source, root, name], timeout=3,
                                         capture_output=True, text=True)
                except subprocess.TimeoutExpired:
                    self.fail('%s FIFO blocked' % name)
                self.assertEqual(0, run.returncode, name + ': ' + run.stderr)

    def _symlink(self, name):
        mod = implementation(self)
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / 'root'
            root.mkdir(mode=0o700)
            target = Path(temp) / 'target'
            target.write_text('original')
            target.chmod(0o600)
            if name == 'root':
                link = Path(temp) / 'link'
                link.symlink_to(root, target_is_directory=True)
                root = link
            else:
                (root / name).symlink_to(target)
                if name == 'inbox.1':
                    (root / 'inbox').write_text('x' * 30)
                    (root / 'inbox').chmod(0o600)
            with self.assertRaises((OSError, ValueError)):
                mod.append_inbox(root, 'p-1', 1, enabled=True, max_bytes=16)
            self.assertEqual('original', target.read_text())

    def test_symlink_inbox_refused(self): self._symlink('inbox')
    def test_symlink_lock_refused(self): self._symlink('.inbox.lock')
    def test_symlink_rotation_refused(self): self._symlink('inbox.1')
    def test_symlink_root_refused(self): self._symlink('root')

    def test_wrong_owner_refused(self):
        from unittest import mock
        mod = implementation(self)
        with tempfile.TemporaryDirectory() as root, mock.patch.object(mod.os, 'getuid', return_value=os.getuid() + 1):
            with self.assertRaises(ValueError):
                mod.append_inbox(Path(root), 'p-1', 1, enabled=True)

    def test_wrong_file_owner_refused(self):
        from unittest import mock
        from types import SimpleNamespace
        mod = implementation(self)
        real_fstat = os.fstat
        def wrong_file(fd):
            info = real_fstat(fd)
            if stat.S_ISREG(info.st_mode):
                return SimpleNamespace(st_mode=info.st_mode, st_uid=info.st_uid + 1, st_size=info.st_size)
            return info
        with tempfile.TemporaryDirectory() as root, mock.patch.object(mod.os, 'fstat', side_effect=wrong_file):
            with self.assertRaises(ValueError):
                mod.append_inbox(Path(root), 'p-1', 1, enabled=True)

    def test_acl_refused(self):
        from unittest import mock
        mod = implementation(self)
        if not hasattr(os, 'listxattr'):
            self.skipTest('xattrs unavailable')
        with tempfile.TemporaryDirectory() as root, mock.patch.object(mod.os, 'listxattr', return_value=['system.posix_acl_access']):
            with self.assertRaises(ValueError):
                mod.append_inbox(Path(root), 'p-1', 1, enabled=True)

    def _mode(self, mode, directory):
        mod = implementation(self)
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            target = root if directory else root / 'inbox'
            if not directory:
                target.write_text('')
            target.chmod(mode)
            with self.assertRaises(ValueError):
                mod.append_inbox(root, 'p-1', 1, enabled=True)

    def test_folder_group_write_refused(self): self._mode(0o720, True)
    def test_folder_world_write_refused(self): self._mode(0o702, True)
    def test_file_group_write_refused(self): self._mode(0o620, False)
    def test_file_world_write_refused(self): self._mode(0o602, False)

    def test_oversized_old_inbox_is_bounded(self):
        mod = implementation(self)
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / 'inbox').write_text('x' * 100)
            (root / 'inbox').chmod(0o600)
            mod.append_inbox(root, 'p-1', 1, enabled=True, max_bytes=16)
            self.assertLessEqual(sum(p.stat().st_size for p in root.iterdir()), 32)

    def test_string_root_returns_path(self):
        mod = implementation(self)
        with tempfile.TemporaryDirectory() as root:
            try:
                path = mod.append_inbox(root, 'p-1', 1, enabled=True)
            except TypeError as exc:
                self.fail('string root must be accepted: %s' % exc)
            self.assertEqual(Path(root) / 'inbox', path)


if __name__ == '__main__':
    unittest.main()
