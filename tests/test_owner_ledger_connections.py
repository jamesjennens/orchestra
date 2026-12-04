"""Preserve regular RecordStore connection policy alongside the owner ledger."""
from contextlib import closing
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from http_auth import HttpError, Store
import owner_ledger


class OwnerLedgerConnectionTests(unittest.TestCase):
    def setUp(self):
        scratch = TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.store = Store(Path(scratch.name) / 'http-state.json')

    def assert_connection_policy(self, db):
        actual = {pragma: db.execute('PRAGMA ' + pragma).fetchone()[0]
                  for pragma in ('busy_timeout', 'journal_mode', 'synchronous')}
        self.assertEqual({'busy_timeout': 30000, 'journal_mode': 'wal', 'synchronous': 2}, actual)

    def test_shared_record_store_keeps_explicit_busy_timeout_wal_and_full_sync(self):
        connect = sqlite3.connect
        commands = []

        def trace(*args, **kwargs):
            db = connect(*args, **kwargs)
            db.set_trace_callback(commands.append)
            return db

        with patch.object(sqlite3, 'connect', side_effect=trace):
            with self.store.records._connection() as db:
                self.assert_connection_policy(db)
        for command in ('PRAGMA busy_timeout = 30000', 'PRAGMA journal_mode = WAL',
                        'PRAGMA synchronous = FULL'):
            self.assertIn(command, commands)

    def test_owner_ledger_has_independent_configured_connection_and_closes_it(self):
        with self.store.lock, patch.object(self.store.records, '_connection',
                                          side_effect=AssertionError('Shared connection used')):
            with owner_ledger.transaction(self.store, write=True, initialize=True) as db:
                self.assert_connection_policy(db)
                self.assertEqual(owner_ledger.SCHEMA_VERSION, db.execute(
                    'SELECT value FROM meta WHERE key=?', (owner_ledger.SCHEMA_MARKER,)).fetchone()[0])
            with self.assertRaises(sqlite3.ProgrammingError):
                db.execute('SELECT 1')
        with closing(sqlite3.connect(str(self.store.records.path))) as db:
            self.assertEqual('wal', db.execute('PRAGMA journal_mode').fetchone()[0])

    def test_owner_ledger_reports_missing_sidecar_without_creating_an_empty_one(self):
        with self.store.lock, owner_ledger.transaction(self.store, write=True, initialize=True):
            pass
        self.store.records.path.unlink()
        with self.store.lock, self.assertRaises(HttpError) as error:
            with owner_ledger.transaction(self.store):
                self.fail('A missing ledger was opened')
        self.assertEqual(503, error.exception.status)
        self.assertFalse(self.store.records.path.exists())

    def test_f9_bound_ledger_refuses_initialization_after_sidecar_loss_and_restart(self):
        with self.store.lock, owner_ledger.transaction(self.store, write=True, initialize=True):
            pass
        instance = self.store.state[owner_ledger.INSTANCE_MARKER]
        sidecar = self.store.records.path
        sidecar.unlink()

        reopened = Store(self.store.path)
        self.assertEqual(instance, reopened.state[owner_ledger.INSTANCE_MARKER])
        # Restart recreates the shared record sidecar. The owner ledger must
        # still refuse the write that would normally initialize its schema.
        self.assertTrue(sidecar.is_file())
        with reopened.lock, self.assertRaises(HttpError) as error:
            with owner_ledger.transaction(reopened, write=True, initialize=True):
                pass
        self.assertEqual(503, error.exception.status)
        self.assertEqual(instance, Store(self.store.path).state[owner_ledger.INSTANCE_MARKER])
        with closing(sqlite3.connect(sidecar)) as db:
            self.assertEqual([], db.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name GLOB 'owner_*'").fetchall())
            self.assertEqual([], db.execute('SELECT key FROM meta WHERE key IN (?, ?)',
                                           (owner_ledger.SCHEMA_MARKER, owner_ledger.INSTANCE_MARKER)).fetchall())

    def test_symlinked_owner_sidecar_is_refused(self):
        with self.store.lock, owner_ledger.transaction(self.store, write=True, initialize=True):
            pass
        sidecar = self.store.records.path
        target = sidecar.with_name('original.sqlite')
        sidecar.rename(target)
        try:
            sidecar.symlink_to(target)
        except (NotImplementedError, OSError):
            self.skipTest('Symlink creation is unavailable')
        with self.store.lock, self.assertRaises(HttpError) as error:
            with owner_ledger.transaction(self.store):
                pass
        self.assertEqual(503, error.exception.status)

    def test_store_rejects_a_different_valid_owner_ledger(self):
        other = Store(self.store.path.with_name('other-state.json'))
        for store in (self.store, other):
            with store.lock, owner_ledger.transaction(store, write=True, initialize=True):
                pass
        other.records.path.replace(self.store.records.path)
        with self.store.lock, self.assertRaises(HttpError) as error:
            with owner_ledger.transaction(self.store):
                pass
        self.assertEqual(503, error.exception.status)

    def test_f2_first_schema_failure_can_retry_after_reopening(self):
        # Fail mid-schema, after one CREATE has succeeded in the transaction.
        definitions = dict(owner_ledger.SCHEMA)
        definitions['owner_steward_events'] = '('
        with self.store.lock, patch.object(owner_ledger, 'SCHEMA', definitions):
            with self.assertRaises(HttpError) as error:
                with owner_ledger.transaction(self.store, write=True, initialize=True):
                    self.fail('The first initialization unexpectedly succeeded')
        self.assertEqual(503, error.exception.status)
        reopened = Store(self.store.path)
        with reopened.lock, owner_ledger.transaction(reopened, write=True, initialize=True) as db:
            self.assertEqual(0, db.execute('SELECT count(*) FROM owner_stewards').fetchone()[0])
        with reopened.lock, owner_ledger.transaction(reopened) as db:
            self.assertIsNotNone(db)

    def test_failed_binding_promotion_can_retry_after_reopening(self):
        save = self.store.save
        writes = []

        def interrupt_promotion():
            writes.append(None)
            if len(writes) == 2:
                raise OSError('Fixture interrupted binding promotion')
            save()

        with self.store.lock, patch.object(self.store, 'save', side_effect=interrupt_promotion):
            with self.assertRaises(HttpError) as error:
                with owner_ledger.transaction(self.store, write=True, initialize=True):
                    pass
        self.assertEqual(503, error.exception.status)
        reopened = Store(self.store.path)
        self.assertEqual(reopened.state, self.store.state)
        with closing(sqlite3.connect(reopened.records.path)) as db:
            committed = db.execute('SELECT value FROM meta WHERE key=?',
                                   (owner_ledger.INSTANCE_MARKER,)).fetchone()[0]
        with reopened.lock, owner_ledger.transaction(reopened) as db:
            self.assertIsNone(db)
        with reopened.lock, owner_ledger.transaction(reopened, write=True, initialize=True) as db:
            instance = db.execute('SELECT value FROM meta WHERE key=?',
                                  (owner_ledger.INSTANCE_MARKER,)).fetchone()[0]
            self.assertEqual(committed, instance)
        restored = Store(self.store.path)
        self.assertEqual(committed, restored.state[owner_ledger.INSTANCE_MARKER])
        self.assertEqual(owner_ledger.SCHEMA_VERSION, restored.state[owner_ledger.REQUIRED_MARKER])
