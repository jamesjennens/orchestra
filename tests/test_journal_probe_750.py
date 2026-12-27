"""kittrial-5bb.750 slice 2: the read-only journal probe before the merge gate (M66, M69-M75).

``http_authority.journal_request_conflict`` reads one operation id through
``OperationJournal.peek``: a private verified copy between two samples, a lock query on
Linux x86_64 only, never a SQLite open of a source file, never a write. Its answer comes
BEFORE ``merge_gate.decide``; a journal it cannot read reliably refuses (W2); after its
``None`` base's own comparison in ``run_guarded`` is unchanged (W3, M75).

Layout (PLAN-k750-r11 §5 "Platforms and skips"):
- ``PortableProbeTests`` runs everywhere, Windows included: it imports neither ``endpoint``
  nor ``fcntl`` and patches the lock seam.
- ``Live*`` classes run on Linux x86_64 only (``LIVE``, a module constant needing nothing
  from the code under test); each first asserts the lock API is present.
- ``Endpoint*`` classes also need the endpoint (POSIX). They use the fake bd of
  tests/k750_support.py, so they need no real bd and run here.
- ``load_tests`` turns any skip recorded on Linux x86_64 into a failure (F15, B5).

Fail first: new symbols are read with getattr, and each setUp asserts them with a message
naming kittrial-5bb.750, so the tests-only commit FAILS, never ERRORS.
"""
import contextlib
import copy
import errno
import hashlib
import json
import os
import platform
import shutil
import sqlite3
import stat
import struct
import subprocess
import sys
import tempfile
import threading
import types
import unittest
import urllib.parse
from pathlib import Path
from unittest import mock
from unittest.mock import patch

KIT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(KIT), str(KIT / 'tests')]
import http_authority  # noqa: E402

MARK = '(kittrial-5bb.750)'
LIVE = sys.platform.startswith('linux') and platform.machine() == 'x86_64'
LIVE_ONLY = unittest.skipUnless(LIVE, 'live OFD lock tests run on Linux x86_64 only')
OP = 'op-probe-1'
STORE = '.http-operations.sqlite3'
LEGACY = '.http-operations.json'
NAMES = (STORE, STORE + '-wal', STORE + '-shm', STORE + '-journal', LEGACY, LEGACY + '.migrated')


def symbol(name):
    return getattr(http_authority, name, None)


def require(test, *names):
    for name in names:
        test.assertIsNotNone(symbol(name), 'http_authority.%s is missing %s' % (name, MARK))


def unknown_sentence(reason):
    return ('Operation conflict unknown (%s): the operation journal could not be read reliably, so this '
            'request was not checked against it. Nothing was done. Retry; if this persists, an operator '
            "must recover the project's operation journal first." % reason)


def make_store(directory, rows=(('op-0', 'h0', 'actor:z'),)):
    """A WAL store written by base's OperationJournal, closed (main file only)."""
    store = Path(directory) / STORE
    journal = http_authority.OperationJournal(store)
    for operation_id, request_hash, principal in rows:
        journal.reserve(operation_id, request_hash, principal)
    return store


def legacy_document(entries=None, tombstones=None, **extra):
    document = {'high_water': 0, 'entries': entries or {}, 'tombstones': tombstones or {}}
    document.update(extra)
    return document


def legacy_entry(principal, request_hash, state='committed'):
    return {'state': state, 'principal': principal, 'request_hash': request_hash, 'at': 1.0}


def snapshot(directory):
    """W1: the journal's own artifacts (the store and -wal by sha256 and size, -shm by existence)."""
    out = {}
    for name in NAMES:
        path = Path(directory) / name
        if os.path.lexists(path):
            if name.endswith('-shm'):
                out[name] = 'exists'
            elif path.is_symlink():
                out[name] = ('link', os.readlink(path))
            else:
                data = path.read_bytes()
                out[name] = (hashlib.sha256(data).hexdigest(), len(data))
    return out


class StandIn(types.ModuleType):
    """A stand-in ``fcntl`` module for the portable cases."""

    def __init__(self, answer=None, error=None, constants=True):
        super().__init__('fcntl')
        self.calls = []
        self._answer, self._error = answer, error
        if constants:
            self.F_OFD_GETLK, self.F_RDLCK, self.F_WRLCK, self.F_UNLCK = 36, 0, 1, 2

    def fcntl(self, descriptor, command, argument):
        self.calls.append((command, struct.unpack('@hhqqi', bytes(argument)[:28])))
        if self._error is not None:
            raise self._error
        return argument[:0] + struct.pack('@hhqqi', self.F_UNLCK, 0, 0, 0, 0) + b'\0' * 4


@contextlib.contextmanager
def lock_seam(module, machine='x86_64', opens=None):
    """Everything before the query, patched: fcntl, the platform, the flags and the query's open."""
    def query_open(path, flags):
        if opens is not None:
            opens.append(path)
        return os.open(path, os.O_RDONLY | getattr(os, 'O_BINARY', 0))
    with patch.dict(sys.modules, {'fcntl': module}), \
            patch.object(http_authority, '_lock_platform', return_value=('linux', machine), create=True), \
            patch.object(os, 'O_NOFOLLOW', 0x20000, create=True), \
            patch.object(os, 'O_NONBLOCK', 0x800, create=True), \
            patch.object(http_authority, '_query_open', query_open, create=True):
        yield


class PortableProbeTests(unittest.TestCase):
    """Runs everywhere: no endpoint, no fcntl; the lock seam is patched (M72, M74, B2)."""

    def setUp(self):
        require(self, 'journal_request_conflict', 'OperationJournalUnknown', '_lock_api', '_lock_platform',
                '_query_open')
        self.assertTrue(hasattr(http_authority.OperationJournal, 'peek'), 'OperationJournal.peek is missing ' + MARK)
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.dir = Path(directory.name)

    def peek(self, operation_id=OP):
        return http_authority.OperationJournal(self.dir / STORE).peek(operation_id)

    def assert_unknown(self, reason, call=None, label='(M74)'):
        """``label`` names the mutant the calling test is for (kittrial-5bb.750)."""
        call = call or self.peek
        try:
            call()
        except http_authority.OperationJournalUnknown as error:
            self.assertEqual(error.reason, reason)
            self.assertEqual(str(error), unknown_sentence(reason))
            return error
        except (ImportError, AttributeError) as exc:
            self.fail('lock support missing escaped as %r %s' % (exc, label))
        self.fail('expected UNKNOWN(%s), got an answer %s' % (reason, label))

    # -- missing lock support (M74) ------------------------------------------------
    def test_missing_module_is_unreadable_store(self):
        make_store(self.dir)
        with lock_seam(None):
            self.assert_unknown('unreadable-store')

    def test_missing_constant_is_unreadable_store(self):
        make_store(self.dir)
        module = StandIn()
        del module.F_OFD_GETLK
        with lock_seam(module):
            self.assert_unknown('unreadable-store')
        self.assertEqual(module.calls, [])

    def test_failing_query_is_unreadable_store_and_was_reached(self):
        make_store(self.dir)
        module = StandIn(error=OSError(errno.EINVAL, 'Invalid argument'))
        opens = []
        with lock_seam(module, opens=opens):
            error = self.assert_unknown('unreadable-store')
        self.assertEqual(len(module.calls), 1, 'the injected query was not reached (M74)')
        self.assertEqual(module.calls[0][0], module.F_OFD_GETLK, 'the injected query was not reached (M74)')
        self.assertNotEqual(error.reason, 'changed-during-read')

    def test_aarch64_is_rejected_before_any_query(self):
        """B2: Linux on aarch64 with working lock support is unreadable-store, with no query."""
        make_store(self.dir)
        module = StandIn()
        opens = []
        with lock_seam(module, machine='aarch64', opens=opens):
            self.assert_unknown('unreadable-store', label='(B2, M74): the allowlist was widened')
        self.assertEqual(opens, [], 'a query was opened on aarch64: the allowlist was widened (B2, M74)')
        self.assertEqual(module.calls, [], 'a query was made on aarch64: the allowlist was widened (B2, M74)')

    def test_working_stand_in_reads_the_store(self):
        """The B2 control: the same stand-in on x86_64 reads the row, so the refusal above is the machine."""
        make_store(self.dir, rows=(('op-0', 'h0', 'actor:z'), (OP, 'hX', 'actor:ops')))
        module = StandIn()
        with lock_seam(module):
            row = self.peek()
        self.assertEqual(row, {'principal': 'actor:ops', 'request_hash': 'hX'})
        self.assertEqual(len(module.calls), 2)

    def test_no_store_reads_the_legacy_document_without_fcntl(self):
        (self.dir / LEGACY).write_text(json.dumps(legacy_document(entries={OP: legacy_entry('actor:ops', 'hX')})))
        with lock_seam(None):
            row = self.peek()
        self.assertEqual(row, {'principal': 'actor:ops', 'request_hash': 'hX'})
        self.assertFalse((self.dir / STORE).exists())
        self.assertFalse((self.dir / (LEGACY + '.migrated')).exists())

    @unittest.skipUnless(sys.platform.startswith('linux'), 'the F15 guard is for Linux runners')
    def test_linux_runs_every_k750_probe_test(self):
        """F15, A-R10-03: on Linux x86_64 nothing here may skip; elsewhere on Linux a store is refused."""
        if LIVE:
            self.assertIsNotNone(endpoint, 'a k750 probe test would skip on Linux (F15): endpoint did not import')
            self.assertIsNotNone(http_authority._lock_api(),
                                 'a k750 probe test would skip on Linux (F15): no OFD lock query')
            link = self.dir / 'link'
            try:
                os.symlink(str(self.dir / 'target'), str(link))
            except OSError as error:
                self.fail('a k750 probe test would skip on Linux (F15): no symlink (%s)' % error)
            self.assertTrue(link.is_symlink())
        else:
            make_store(self.dir)
            self.assert_unknown('unreadable-store')

    def test_absent_journal_is_none_and_creates_nothing(self):
        self.assertIsNone(self.peek())
        self.assertEqual(sorted(os.listdir(self.dir)), [])

    # -- malformed legacy containers and records (M72) -----------------------------------
    def test_malformed_containers(self):
        for label, document in (('entries map, tombstones list', {'entries': {}, 'tombstones': []}),
                                ('tombstones map, entries string', {'tombstones': {}, 'entries': 'x'}),
                                ('entries empty map, tombstones empty list', {'entries': {}, 'tombstones': []}),
                                ('entries list, tombstones map', {'entries': [], 'tombstones': {}}),
                                ('entries map, tombstones null', {'entries': {OP: legacy_entry('a', 'b')},
                                                                  'tombstones': None})):
            with self.subTest(case=label):
                (self.dir / LEGACY).write_text(json.dumps(dict(document, high_water=0)))
                try:
                    self.assert_unknown('malformed-legacy', label='(M72)')
                except AttributeError as exc:
                    self.fail('an unclassified AttributeError escaped the probe (M72): %r' % exc)

    def test_supported_shapes_stay_readable(self):
        entry = legacy_entry('actor:ops', 'hX')
        for label, document in (('entries only', {'high_water': 0, 'entries': {OP: entry}}),
                                ('tombstones only', {'high_water': 0, 'tombstones': {OP: entry}}),
                                ('flat', {OP: entry})):
            with self.subTest(case=label):
                (self.dir / LEGACY).write_text(json.dumps(document))
                base = http_authority.read_legacy_journal(self.dir / LEGACY)
                self.assertIsNotNone(base)
                try:
                    row = self.peek()
                except AttributeError as exc:
                    self.fail('an unclassified AttributeError escaped the probe (M72): %r' % exc)
                self.assertEqual(row, {'principal': 'actor:ops', 'request_hash': 'hX'})

    def test_unreadable_document(self):
        (self.dir / LEGACY).write_text('{"entries": {')
        self.assert_unknown('unreadable-legacy')

    def test_principal_that_is_not_a_string(self):
        for principal in (None, 5):
            with self.subTest(principal=principal):
                (self.dir / LEGACY).write_text(json.dumps(legacy_document(
                    entries={OP: legacy_entry(principal, 'hX')})))
                self.assert_unknown('malformed-record')

    def test_helper_with_a_non_string_principal(self):
        """M72: journal_request_conflict checks the type before .startswith, same account included."""
        request = {'operation_id': OP, 'project': 'pp', 'action': 'web-merge-slot', 'actor': 'u',
                   'args': ['{}'], 'authority': {'user_id': 'usr_1', 'session_hash': 's2'}}
        for principal in (None, 5):
            with self.subTest(principal=principal):
                with patch.object(http_authority.OperationJournal, 'peek',
                                  return_value={'principal': principal, 'request_hash': 'h'}):
                    try:
                        http_authority.journal_request_conflict(request, self.dir / STORE, object(),
                                                                same_account=True)
                    except http_authority.OperationJournalUnknown as error:
                        self.assertEqual(error.reason, 'malformed-record')
                        continue
                    except AttributeError as exc:
                        self.fail('an unclassified AttributeError escaped the probe (M72): %r' % exc)
                    self.fail('a non-string principal was not refused (M72)')

    def test_helper_without_an_operation_id_opens_nothing(self):
        with patch.object(http_authority.OperationJournal, 'peek', side_effect=AssertionError('peek called')):
            self.assertIsNone(http_authority.journal_request_conflict({'actor': 'a'}, self.dir / STORE, None))

    def test_helper_same_principal_and_same_account(self):
        request = {'operation_id': OP, 'project': 'pp', 'action': 'web-merge-slot', 'actor': 'u',
                   'args': ['{}'], 'authority': {'user_id': 'usr_1', 'session_hash': 's2'}}
        mine = http_authority.principal_key(request, True)
        other = 'user:usr_1|cred:-|session:s1'
        same_hash = http_authority.operation_hash(request, True)
        other_hash = http_authority.operation_hash(request, True, principal=other)
        cases = ((mine, same_hash, None), (mine, 'changed', http_authority.REUSED_SENTENCE),
                 (other, other_hash, http_authority.OTHER_SESSION_SENTENCE),
                 (other, 'changed', http_authority.REUSED_SENTENCE),
                 ('user:usr_2|cred:-|session:s9', 'changed', None))
        for stored, stored_hash, expected in cases:
            with self.subTest(stored=stored, hash=stored_hash):
                with patch.object(http_authority.OperationJournal, 'peek',
                                  return_value={'principal': stored, 'request_hash': stored_hash}):
                    answer = http_authority.journal_request_conflict(request, self.dir / STORE, object(),
                                                                     same_account=True)
                self.assertEqual(answer, expected, 'the same-account rule is wrong (M70)')
        with patch.object(http_authority.OperationJournal, 'peek',
                          return_value={'principal': other, 'request_hash': other_hash}):
            self.assertIsNone(http_authority.journal_request_conflict(request, self.dir / STORE, object()),
                              'the host must not apply the same-account rule')

    def test_operation_hash_override_is_keyword_only_and_off_by_default(self):
        request = {'project': 'pp', 'action': 'x', 'actor': 'a', 'args': []}
        self.assertEqual(http_authority.operation_hash(request), http_authority.operation_hash(request, principal=None))
        self.assertNotEqual(http_authority.operation_hash(request), http_authority.operation_hash(request,
                                                                                                principal='p'))

    def test_peek_against_lookup_on_a_copy(self):
        """The readable fixtures: peek on the original and base's lookup on a copy agree."""
        make_store(self.dir, rows=((OP, 'hX', 'actor:ops'),))
        with lock_seam(StandIn()):
            row = self.peek()
        copy = Path(tempfile.mkdtemp(dir=self.dir)) / STORE
        shutil.copy(self.dir / STORE, copy)
        base = http_authority.OperationJournal(copy).lookup(OP)
        self.assertEqual(row, {'principal': base['principal'], 'request_hash': base['request_hash']})

    def test_path_with_query_characters(self):
        """agy R7-1: the private copy's URI is quoted, so '?', '#' and '%' open the intended copy.

        r2 addendum 1 (MUST 14): Windows forbids '?' in a file name (WinError 123), so there the
        names keep '#' and '%', which the URI quoting must still handle.
        """
        query = '' if os.name == 'nt' else '?'
        odd = self.dir / ('a%sb#c%%d' % query)
        odd.mkdir()
        make_store(odd, rows=((OP, 'hX', 'actor:ops'),))
        private = odd / ('tmp%s#%%' % query)
        private.mkdir()
        with lock_seam(StandIn()), patch.object(tempfile, 'tempdir', str(private)):
            row = http_authority.OperationJournal(odd / STORE).peek(OP)
        self.assertEqual(row, {'principal': 'actor:ops', 'request_hash': 'hX'})


def _guarded(test):
    test.assertTrue(callable(symbol('_lock_api')), 'lock support is missing on Linux x86_64 (M74)')
    test.assertIsNotNone(http_authority._lock_api(), 'lock support is missing on Linux x86_64 (M74)')


CHILD = r'''
import fcntl, os, sqlite3, sys
sys.path.insert(0, sys.argv[1])
import http_authority as ha
store = sys.argv[2]
c = None
fds = []
print("ready", flush=True)
for line in sys.stdin:
    a = line.split()
    try:
        if a[0] == "open":
            c = sqlite3.connect(store, isolation_level=None, timeout=5)
            c.execute("SELECT count(*) FROM sqlite_master").fetchone()
        elif a[0] == "read":
            c.execute("BEGIN"); c.execute("SELECT count(*) FROM operations").fetchone()
        elif a[0] == "immediate":
            c.execute("BEGIN IMMEDIATE")
        elif a[0] == "rollback":
            c.execute("ROLLBACK")
        elif a[0] == "close":
            c.close(); c = None
        elif a[0] == "reserve":
            ha.OperationJournal(store).reserve(a[1], a[2], a[3])
        elif a[0] == "shmshared":
            fd = os.open(store + "-shm", os.O_RDWR); fcntl.lockf(fd, fcntl.LOCK_SH | fcntl.LOCK_NB, 1, 120, 0); fds.append(fd)
        elif a[0] == "quit":
            break
        print("ok", flush=True)
    except Exception as e:
        print("err %s: %s" % (type(e).__name__, e), flush=True)
'''


class Child:
    """A process holding the journal (closing a descriptor drops a process's own locks)."""

    def __init__(self, test, store):
        env = dict(os.environ)
        self.process = subprocess.Popen([sys.executable, '-c', CHILD, str(KIT), str(store)],
                                        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, env=env)
        test.addCleanup(self.end)
        test.assertEqual(self.process.stdout.readline().strip(), 'ready')

    def do(self, *command):
        self.process.stdin.write(' '.join(command) + '\n')
        self.process.stdin.flush()
        answer = self.process.stdout.readline().strip()
        if answer != 'ok':
            raise AssertionError('child: %s' % answer)

    def end(self):
        if self.process.poll() is None:
            try:
                self.process.stdin.write('quit\n')
                self.process.stdin.flush()
                self.process.wait(5)
            except (OSError, subprocess.TimeoutExpired):
                self.process.kill()
                self.process.wait(5)


def still_held(store):
    """A second process's BEGIN IMMEDIATE with a 0.2 s timeout is refused while the lock stands."""
    code = ('import sqlite3,sys\nc=sqlite3.connect(sys.argv[1],timeout=0.2,isolation_level=None)\n'
            'try:\n c.execute("BEGIN IMMEDIATE")\nexcept sqlite3.OperationalError:\n print("held")\nelse:\n print("free")')
    return subprocess.run([sys.executable, '-c', code, str(store)], capture_output=True, text=True,
                          timeout=30).stdout.strip() == 'held'


@contextlib.contextmanager
def short_busy_wait(sleeps, limit=0.3):
    clock = {'t': 0.0}

    def tick():
        clock['t'] += 0.01
        return clock['t']

    def sleep(seconds):
        sleeps.append(seconds)
        clock['t'] += 0.05
    with patch.object(http_authority, '_peek_clock', tick), patch.object(http_authority, '_peek_sleep', sleep), \
            patch.object(http_authority, 'PEEK_BUSY_SECONDS', limit):
        yield


@contextlib.contextmanager
def fcntl_calls(calls):
    import fcntl
    real = fcntl.fcntl

    def spy(descriptor, command, argument=0):
        if isinstance(argument, (bytes, bytearray)) and len(argument) >= 28:
            fields = struct.unpack('@hhqqi', bytes(argument)[:28])
            calls.append((command, fields[0], fields[2], fields[3], os.readlink('/proc/self/fd/%d' % descriptor)))
        return real(descriptor, command, argument)
    with patch.object(fcntl, 'fcntl', spy):
        yield


@contextlib.contextmanager
def hooks(actions):
    """Run ``actions[name]()`` at the probe's step boundary ``name`` (the M73 seam)."""
    def hook(name):
        action = actions.get(name)
        if action is not None:
            actions.pop(name)
            action()
    with patch.object(http_authority, '_peek_hook', hook):
        yield


@LIVE_ONLY
class LiveProbeTests(unittest.TestCase):
    """The live lock query, the window and the migrations (M72-M74), on Linux x86_64."""

    def setUp(self):
        require(self, 'journal_request_conflict', 'OperationJournalUnknown', '_peek_hook')
        _guarded(self)
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.dir = Path(directory.name)
        self.store = self.dir / STORE

    def peek(self, operation_id=OP):
        return http_authority.OperationJournal(self.store).peek(operation_id)

    def outcome(self, operation_id=OP):
        try:
            return self.peek(operation_id)
        except http_authority.OperationJournalUnknown as error:
            return 'UNKNOWN(%s)' % error.reason

    def held_open(self, conflicting=True):
        """The readable control: a child holds a read transaction; the row is only in the -wal."""
        make_store(self.dir)
        child = Child(self, self.store)
        child.do('open')
        child.do('read')
        if conflicting:
            http_authority.OperationJournal(self.store).reserve(OP, 'hX', 'actor:ops')
        self.assertTrue((self.dir / (STORE + '-wal')).exists())
        self.assertTrue((self.dir / (STORE + '-shm')).exists())
        return child

    def test_readable_control_finds_the_wal_row_with_the_pinned_queries(self):
        """M74: exactly (F_OFD_GETLK, F_RDLCK, 120, 3) on -shm and (…, 0x40000000, 2) on the store, twice."""
        import fcntl
        self.held_open()
        before = snapshot(self.dir)
        calls = []
        with fcntl_calls(calls):
            row = self.peek()
        self.assertEqual(row, {'principal': 'actor:ops', 'request_hash': 'hX'})
        shm, store = str(self.dir / (STORE + '-shm')), str(self.store)
        expected = [(fcntl.F_OFD_GETLK, fcntl.F_RDLCK, 120, 3, shm),
                    (fcntl.F_OFD_GETLK, fcntl.F_RDLCK, 0x40000000, 2, store)] * 2
        self.assertEqual([call[:4] + (os.path.realpath(call[4]),) for call in calls],
                         [call[:4] + (os.path.realpath(call[4]),) for call in expected],
                         'lock command or probe type changed (M74)')
        self.assertEqual(snapshot(self.dir), before)

    def test_busy_source_is_refused_and_the_writer_keeps_its_lock(self):
        """M74: a writer's BEGIN IMMEDIATE (WAL) is waited for, then unreadable-store."""
        make_store(self.dir, rows=(('op-0', 'h0', 'actor:z'), (OP, 'hX', 'actor:ops')))
        child = Child(self, self.store)
        child.do('open')
        child.do('immediate')
        before = snapshot(self.dir)
        shm_bytes = (self.dir / (STORE + '-shm')).read_bytes()
        sleeps = []
        with short_busy_wait(sleeps):
            answer = self.outcome()
        self.assertEqual(answer, 'UNKNOWN(unreadable-store)', 'a busy source was read as quiet (M74)')
        self.assertGreater(len(sleeps), 0)
        self.assertEqual(snapshot(self.dir), before)
        self.assertEqual((self.dir / (STORE + '-shm')).read_bytes(), shm_bytes)
        self.assertTrue(still_held(self.store), 'the probe dropped the writer lock (M74)')

    def test_writer_released_during_the_wait_is_read(self):
        make_store(self.dir, rows=(('op-0', 'h0', 'actor:z'), (OP, 'hX', 'actor:ops')))
        child = Child(self, self.store)
        child.do('open')
        child.do('immediate')
        sleeps = []

        def sleep(seconds):
            sleeps.append(seconds)
            if len(sleeps) == 2:
                child.do('rollback')
        with patch.object(http_authority, '_peek_sleep', sleep):
            self.assertEqual(self.peek(), {'principal': 'actor:ops', 'request_hash': 'hX'})

    def test_fixture_a_own_posix_lock_is_seen_once(self):
        """M74 (the command): F_OFD_GETLK sees this process's POSIX lock; F_GETLK would not."""
        import fcntl
        self.held_open()
        descriptor = os.open(self.dir / (STORE + '-shm'), os.O_RDWR)
        self.addCleanup(os.close, descriptor)
        fcntl.lockf(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB, 1, 120, 0)
        sleeps = []
        with short_busy_wait(sleeps, limit=5.0):
            row = self.peek()
        self.assertEqual(len(sleeps), 1, 'lock command or probe type changed (M74): %d waits' % len(sleeps))
        self.assertEqual(row, {'principal': 'actor:ops', 'request_hash': 'hX'})

    def test_fixture_b_a_shared_lock_is_not_busy(self):
        """M74 (the probe type): another process's F_RDLCK on -shm byte 120 is not a writer."""
        self.held_open()
        other = Child(self, self.store)
        other.do('open')
        other.do('shmshared')
        sleeps = []
        with short_busy_wait(sleeps):
            self.assertEqual(self.outcome(), {'principal': 'actor:ops', 'request_hash': 'hX'},
                             'lock command or probe type changed (M74)')
        self.assertEqual(sleeps, [])

    def test_rollback_mode_writer_is_unreadable_store(self):
        connection = sqlite3.connect(self.store, isolation_level=None)
        connection.execute('PRAGMA journal_mode=DELETE')
        connection.execute('CREATE TABLE operations (operation_id TEXT PRIMARY KEY, principal TEXT, '
                           'request_hash TEXT)')
        connection.close()
        child = Child(self, self.store)
        child.do('open')
        child.do('immediate')
        sleeps = []
        with short_busy_wait(sleeps):
            self.assertEqual(self.outcome(), 'UNKNOWN(unreadable-store)', 'a busy source was read as quiet (M74)')

    def test_last_close_during_the_probe(self):
        """M73/M69: the writer's last close after S0 (sidecars removed) is changed-during-read."""
        child = self.held_open()
        captured = {}

        def close():
            child.do('rollback')
            child.do('close')
            captured['after'] = snapshot(self.dir)
        with hooks({'shm0': close}):
            self.assertEqual(self.outcome(), 'UNKNOWN(changed-during-read)')
        self.assertEqual(snapshot(self.dir), captured['after'])
        self.assertNotIn(STORE + '-wal', captured['after'])
        self.assertNotIn(STORE + '-shm', captured['after'])

    def test_commit_during_the_copy(self):
        """M69 (the copy proof): a commit after the copy is changed-during-read, never a miss."""
        self.held_open(conflicting=False)
        captured = {}

        def commit():
            http_authority.OperationJournal(self.store).reserve(OP, 'hX', 'actor:ops')
            captured['after'] = snapshot(self.dir)
        with hooks({'copy': commit}):
            self.assertEqual(self.outcome(), 'UNKNOWN(changed-during-read)',
                             'a commit during the copy was missed (M69)')
        self.assertEqual(snapshot(self.dir), captured['after'])

    def test_name_going_away(self):
        """M72: a removed document or a renamed store after S0 is changed-during-read."""
        (self.dir / LEGACY).write_text(json.dumps(legacy_document(entries={OP: legacy_entry('a', 'b')})))
        with hooks({'S0': lambda: (self.dir / LEGACY).unlink()}):
            self.assertEqual(self.outcome(), 'UNKNOWN(changed-during-read)')
        (self.dir / LEGACY).unlink(missing_ok=True)
        make_store(self.dir)
        with hooks({'S0': lambda: self.store.rename(self.dir / 'moved')}):
            self.assertEqual(self.outcome(), 'UNKNOWN(changed-during-read)')

    def test_dangling_links(self):
        """M72: a dangling link at each journal name is never absent."""
        for name, reason in ((STORE, 'unreadable-store'), (STORE + '-wal', 'unreadable-store'),
                             (STORE + '-shm', 'unreadable-store'), (STORE + '-journal', 'unreadable-store'),
                             (LEGACY, 'unreadable-legacy'), (LEGACY + '.migrated', 'unreadable-legacy')):
            with self.subTest(name=name):
                for leftover in os.listdir(self.dir):
                    path = self.dir / leftover
                    path.unlink() if path.is_symlink() or path.is_file() else shutil.rmtree(path)
                if name != STORE and not name.startswith(LEGACY):
                    make_store(self.dir)
                link = self.dir / name
                os.symlink(self.dir / 'missing-target', link)
                self.assertFalse(link.exists())
                self.assertFalse(link.is_file())
                answer = self.outcome()
                if name == STORE + '-wal':
                    self.assertIn(answer, ('UNKNOWN(unreadable-store)', 'UNKNOWN(wal-without-shm)'))
                else:
                    self.assertEqual(answer, 'UNKNOWN(%s)' % reason, 'a dangling link was read as absent (M72)')
                self.assertEqual(os.readlink(link), str(self.dir / 'missing-target'))

    def migration_fixture(self, kind):
        """A legacy-only journal, or a store without its marker beside a document, holding OP."""
        document = legacy_document(entries={OP: legacy_entry('actor:ops', 'hX')})
        if kind == 'store-without-marker':
            make_store(self.dir)
            connection = sqlite3.connect(self.store)
            connection.execute("DELETE FROM meta WHERE key = 'legacy_migrated'")
            connection.commit()
            connection.close()
        (self.dir / LEGACY).write_text(json.dumps(document))

    def migrate(self, step):
        """Base's own migration, split: 'commit' (the store, rename held back), then 'rename'."""
        if step == 'commit':
            journal = http_authority.OperationJournal(self.store)
            with patch.object(Path, 'replace', lambda self_, target: None):
                journal._ensure_store()
        else:
            (self.dir / LEGACY).replace(self.dir / (LEGACY + '.migrated'))

    def test_migration_between_the_two_halves(self):
        """M73: every placement of the commit and the rename gives the identity or UNKNOWN, never a miss."""
        steps = ('S-mid', 'S0', 'locks0', 'shm0', 'legacy', 'copy', 'S1-names', 'S1')
        for kind in ('legacy-only', 'store-without-marker'):
            for i, commit_at in enumerate(steps):
                for rename_at in steps[i:]:
                    with self.subTest(kind=kind, commit=commit_at, rename=rename_at):
                        for leftover in os.listdir(self.dir):
                            (self.dir / leftover).unlink()
                        self.migration_fixture(kind)
                        actions = {}
                        if commit_at == rename_at:
                            actions[commit_at] = lambda: (self.migrate('commit'), self.migrate('rename'))
                        else:
                            actions[commit_at] = lambda: self.migrate('commit')
                            actions[rename_at] = lambda: self.migrate('rename')
                        with hooks(actions):
                            answer = self.outcome()
                        self.assertIn(answer, ({'principal': 'actor:ops', 'request_hash': 'hX'},
                                               'UNKNOWN(changed-during-read)', 'UNKNOWN(unreadable-store)'),
                                      'a migration inside the window was missed (M73)')

    def test_split_s0_schedule(self):
        """M73: commit and rename between S0's store and legacy samples: the no-store arm must take S1."""
        self.migration_fixture('legacy-only')
        with hooks({'S-mid': lambda: (self.migrate('commit'), self.migrate('rename'))}):
            answer = self.outcome()
        self.assertNotEqual(answer, None, 'the no-store arm skipped S1 (M73)')
        self.assertEqual(answer, 'UNKNOWN(changed-during-read)', 'the no-store arm skipped S1 (M73)')

    def test_late_read_schedule(self):
        """M73: commit and rename after S1: decided from the document already read (the conflict)."""
        self.migration_fixture('legacy-only')
        with hooks({'S1': lambda: (self.migrate('commit'), self.migrate('rename'))}):
            answer = self.outcome()
        self.assertEqual(answer, {'principal': 'actor:ops', 'request_hash': 'hX'}, 'a legacy read after S1 (M73)')

    def test_writer_during_s1(self):
        """M73: a writer between S1's queries, or committing after S1's lock queries, is never missed."""
        self.held_open()
        writer = Child(self, self.store)
        writer.do('open')
        with hooks({'S1-between-queries': lambda: writer.do('immediate')}):
            answer = self.outcome()
        self.assertIn(answer, ({'principal': 'actor:ops', 'request_hash': 'hX'}, 'UNKNOWN(unreadable-store)'),
                      'a writer during S1 was missed (M73)')
        self.assertTrue(still_held(self.store))
        writer.do('rollback')
        # A commit of an unrelated row after S1's lock queries, seen only by the content checks.
        coarse = lambda sampled: None if sampled is None else sampled[:3]
        with patch.object(http_authority, '_peek_lstat_view', coarse), \
                hooks({'S1-locks': lambda: writer.do('reserve', 'op-unrelated', 'h', 'actor:z')}):
            self.assertEqual(self.outcome(), 'UNKNOWN(changed-during-read)', 'a writer during S1 was missed (M73)')

    def test_this_ids_row_after_s1_locks(self):
        """M73 r9 order: this id's row committed right after S1's lock queries is not a miss."""
        self.held_open(conflicting=False)
        writer = Child(self, self.store)
        with patch.object(http_authority, '_peek_lstat_view', lambda s: None if s is None else s[:3]), \
                hooks({'S1-locks': lambda: writer.do('reserve', OP, 'hX', 'actor:ops')}):
            answer = self.outcome()
        self.assertEqual(answer, 'UNKNOWN(changed-during-read)', 'a writer during S1 was missed (M73)')


try:
    import k750_support as k
    endpoint = k.endpoint
except ImportError:  # pragma: no cover - k750_support needs the review fixtures
    k = endpoint = None
NEEDS_ENDPOINT = unittest.skipIf(endpoint is None, 'endpoint imports fcntl (POSIX-only)')


def forget_http(harness):
    """Only the endpoint journal keeps the operation: the HTTP receipts and result rows go."""
    with harness.service.store.lock:
        records = harness.service.store.records
        with records._connection() as connection:
            connection.execute('BEGIN IMMEDIATE')
            connection.execute("DELETE FROM records WHERE kind IN ('idempotency', 'result')")
            connection.execute('COMMIT')


def journal_row(store, operation_id):
    """S1's complete row, read from a COPY of the store (and its -wal) with a plain SELECT *."""
    directory = tempfile.mkdtemp()
    try:
        for suffix in ('', '-wal'):
            if os.path.exists(str(store) + suffix):
                shutil.copy(str(store) + suffix, os.path.join(directory, 'copy' + suffix))
        connection = sqlite3.connect(os.path.join(directory, 'copy'))
        try:
            cursor = connection.execute('SELECT * FROM operations WHERE operation_id = ?', (operation_id,))
            names = tuple(column[0] for column in cursor.description)
            return names, cursor.fetchone()
        finally:
            connection.close()
    finally:
        shutil.rmtree(directory, ignore_errors=True)


COLUMNS = ('operation_id', 'state', 'request_hash', 'principal', 'at', 'envelope', 'envelope_sha256',
           'envelope_omitted', 'bytes', 'reclaimed_at', 'actor', 'route', 'replay_until', 'expires_at', 'aged_from')


class ProbeEndpointCase(unittest.TestCase):
    def setUp(self):
        require(self, 'journal_request_conflict', 'OperationJournalUnknown', 'REUSED_SENTENCE',
                'OTHER_SESSION_SENTENCE')
        self.assertIsNotNone(getattr(k, 'endpoint', None))
        import merge_gate  # noqa: F401 - present on the code commit only
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root, self.project = k.make_root(directory.name, operators=['ops', k.OPERATOR])
        self.review = k.Review()
        self.contribution = self.review.contribute(k.COMMIT_1)
        self.review.approve(self.contribution)
        self.native = k.Native(self.review.rows)
        self.decides = []
        import merge_gate
        real = merge_gate.decide

        def counted(*args, **kwargs):
            self.decides.append(1)
            return real(*args, **kwargs)
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch.object(merge_gate, 'decide', counted))
        self.store = self.project / STORE

    def host(self, actor='ops', operation_id=OP, **payload):
        return k.host(self.root, self.native, actor, k.acquire_payload(**payload), operation_id=operation_id)

    def host_request(self, actor='ops', operation_id=OP, **payload):
        return {'project': 'pp', 'actor': actor, 'action': 'coordinate',
                'args': [json.dumps(k.acquire_payload(**payload))], 'attachments': {}, 'operation_id': operation_id}

    def context(self):
        path = self.project / k.CONTEXT
        return path.read_bytes() if path.exists() else None


@NEEDS_ENDPOINT
class JournalOnlyConflictTests(ProbeEndpointCase):
    """M66: a changed request under a journaled id is a conflict BEFORE the gate."""

    def test_host_case_only_change_both_orders(self):
        for first, second in ((k.COMMIT_1, k.COMMIT_1.upper()), (k.COMMIT_1.upper(), k.COMMIT_1)):
            with self.subTest(first=first[:3]):
                self.setUp()
                self.assertEqual(self.host(head=first)['returncode'], 0)
                context = self.context()
                self.native.calls.clear()
                self.decides.clear()
                answer = self.host(head=second)
                self.assertEqual(answer['returncode'], 2, answer)
                self.assertEqual(answer['stderr'], http_authority.REUSED_SENTENCE + '\n')
                self.assertNotIn('refused', answer)
                self.assertEqual(self.decides, [], 'a changed request reached decide (M66)')
                self.assertEqual((self.native.slot_probes(), self.native.takes()), (0, 0))
                self.assertEqual(self.context(), context)

    def test_host_tightened_rule_and_changed_request(self):
        self.assertEqual(self.host(actor='w1', head=k.COMMIT_1)['returncode'], 0)
        k.deployment(self.root, ['ops', k.OPERATOR], coordinator_writes=True)
        self.decides.clear()
        from review_workflow import CoordinatorRuleRefusal
        try:
            answer = self.host(actor='w1', head=k.COMMIT_1.upper())
        except CoordinatorRuleRefusal as error:
            self.fail('the rule refusal came before the conflict: %s (M66) %s' % (error, k.MARK))
        self.assertEqual(answer['stderr'], http_authority.REUSED_SENTENCE + '\n',
                         'the rule refusal came before the conflict (M66)')
        self.assertEqual(self.decides, [], 'a changed request reached decide (M66)')
        # The identical control is judged by the gate: the recorded refusal is raised (Q13).
        from review_workflow import CoordinatorRuleRefusal
        with self.assertRaises(CoordinatorRuleRefusal):
            self.host(actor='w1', head=k.COMMIT_1)
        self.assertEqual(len(self.decides), 1)

    def test_host_identical_replay_judges_the_gate_once(self):
        first = self.host(head=k.COMMIT_1.upper())
        self.decides.clear()
        again = self.host(head=k.COMMIT_1.upper())
        self.assertIs(again.get('replayed'), True)
        self.assertEqual(again['stdout'], first['stdout'])
        self.assertEqual(len(self.decides), 1)

    def test_another_principal_after_the_gate(self):
        self.assertEqual(self.host(actor='ops', head=k.COMMIT_1)['returncode'], 0)
        answer = self.host(actor='coordinator', head=k.COMMIT_1)
        self.assertEqual(answer['returncode'], 2)
        self.assertEqual(answer['stderr'], 'Operation identity belongs to a different principal\n')
        self.assertEqual(len(self.decides), 2, 'another principal is judged after the gate, as at base')
        self.assertEqual(answer['stdout'], '')


class WebProbeCase(ProbeEndpointCase):
    """The web harness, the endpoint in process, every envelope captured."""

    def setUp(self):
        super().setUp()
        self.answers = []
        self.harness, self.token = k.web_harness(self, self.root, self.native, capture=self.answers)

    def envelope(self):
        for request, answer in reversed(self.answers):
            if request.get('action') == 'web-merge-slot':
                return request, answer
        return None, None

    def session(self):
        return self.harness.admin_token()


@NEEDS_ENDPOINT
class WebJournalTests(WebProbeCase):
    """M66 and M70 on the web: HTTP asserts what HTTP returns, the endpoint its envelope."""

    def test_case_only_change_is_409_conflict_never_422(self):
        reply = k.web_acquire(self.harness, self.token, 'K', head=k.COMMIT_1)
        self.assertEqual(reply.status, 200, reply.data)
        forget_http(self.harness)
        k.deployment(self.root, ['ops', k.OPERATOR], independent_approval=True)
        self.decides.clear()
        self.native.calls.clear()
        reply = k.web_acquire(self.harness, self.token, 'K', head=k.COMMIT_1.upper())
        self.assertEqual(reply.status, 409, 'a journal-only conflict was not 409 (M66) %r' % reply.data)
        self.assertEqual(reply.data['error']['code'], 'conflict')
        self.assertEqual(reply.data['error']['message'], http_authority.REUSED_SENTENCE)
        _request, answer = self.envelope()
        self.assertEqual((answer['returncode'], answer.get('merge_slot_status')), (2, 409),
                         'the web conflict lacks merge_slot_status 409 (M66)')
        self.assertNotIn('refused', answer)
        self.assertNotIn('merge_gate_refusal', answer)
        self.assertEqual(self.decides, [], 'a changed request reached decide (M66)')
        self.assertEqual((self.native.slot_probes(), self.native.takes()), (0, 0))

    def test_two_sessions_of_one_account(self):
        """M70: S2's changed or identical retry is a pre-gate 409; S1's row is unchanged."""
        s2 = self.session()
        reply = k.web_acquire(self.harness, self.token, 'K2', head=k.COMMIT_1)
        self.assertEqual(reply.status, 200, reply.data)
        request, _answer = self.envelope()
        operation_id = request['operation_id']
        context = self.context()
        for label, head, tighten, sentence in (
                ('changed head', k.COMMIT_2, False, http_authority.REUSED_SENTENCE),
                ('case only', k.COMMIT_1.upper(), False, http_authority.REUSED_SENTENCE),
                ('changed, rule tightened', k.COMMIT_2, True, http_authority.REUSED_SENTENCE),
                ('identical', k.COMMIT_1, False, http_authority.OTHER_SESSION_SENTENCE),
                ('identical, rule tightened', k.COMMIT_1, True, http_authority.OTHER_SESSION_SENTENCE)):
            with self.subTest(case=label):
                forget_http(self.harness)
                k.deployment(self.root, ['ops', k.OPERATOR], **({'independent_approval': True} if tighten else {}))
                names, before = journal_row(self.store, operation_id)
                self.assertIsNotNone(before, "S1's row is missing (M70)")
                self.assertEqual(names, COLUMNS)
                self.decides.clear()
                self.native.calls.clear()
                reply = k.web_acquire(self.harness, s2, 'K2', head=head)
                self.assertEqual(reply.status, 409, 'S2 was not refused before the gate (M70) %r' % reply.data)
                self.assertEqual(reply.data['error']['message'], sentence, 'the wrong S2 answer (M70)')
                self.assertNotIn('result', reply.data)
                _request, answer = self.envelope()
                self.assertEqual(answer.get('merge_slot_status'), 409)
                self.assertEqual(answer.get('stdout'), '')
                self.assertNotIn('server_time', answer)
                self.assertNotIn('replayed', answer)
                self.assertEqual(self.decides, [], 'S2 reached decide (M70)')
                self.assertEqual((self.native.slot_probes(), self.native.takes()), (0, 0))
                self.assertEqual(self.context(), context)
                self.assertEqual(journal_row(self.store, operation_id), (names, before),
                                 "S1's row changed (M70)")
        # The control: S1's own identical retry still replays, through decide.
        forget_http(self.harness)
        k.deployment(self.root, ['ops', k.OPERATOR])
        self.decides.clear()
        reply = k.web_acquire(self.harness, self.token, 'K2', head=k.COMMIT_1)
        self.assertEqual(reply.status, 200, reply.data)
        self.assertEqual(len(self.decides), 2)  # once before the journal, once with the slot (kittrial-eu96)

    def test_catch_width(self):
        """M71: slot_identity appends 409 for OperationJournalUnknown only."""
        reply = k.web_acquire(self.harness, self.token, 'Kc', head=k.COMMIT_1)
        self.assertEqual(reply.status, 200)
        request, _ = self.envelope()
        self.native.holder = None
        (self.project / k.CONTEXT).unlink()
        retry = dict(request, operation_id='fresh-op')
        with patch.object(http_authority, 'journal_request_conflict',
                          side_effect=http_authority.OperationJournalUnknown('unreadable-store')):
            answer = k.replay_direct(self.root, self.native, retry, self.harness)
        self.assertEqual(answer.get('merge_slot_status'), 409, 'the web catch dropped the 409 (M71)')
        with patch.object(http_authority, 'journal_request_conflict',
                          side_effect=http_authority.OperationRequestConflict('x')):
            answer = k.replay_direct(self.root, self.native, dict(retry, operation_id='fresh-op-2'), self.harness)
        self.assertNotIn('merge_slot_status', answer,
                         'the web catch is wider than OperationJournalUnknown (M71)')


def wal_without_shm(test, store, rows):
    """M71's fixture: rows held only in a -wal with no -shm, built in scratch with base's journal."""
    scratch = Path(tempfile.mkdtemp())
    test.addCleanup(shutil.rmtree, scratch, True)
    built = make_store(scratch)
    child = Child(test, built)
    child.do('open')
    child.do('read')
    journal = http_authority.OperationJournal(built)
    for row in rows:
        journal.reserve(*row)
    shutil.copy(built, store)
    shutil.copy(str(built) + '-wal', str(store) + '-wal')
    child.end()
    control = Path(tempfile.mkdtemp(dir=scratch)) / STORE
    shutil.copy(store, control)
    shutil.copy(str(store) + '-wal', str(control) + '-wal')
    return http_authority.OperationJournal(control).lookup(rows[-1][0])


@NEEDS_ENDPOINT
@LIVE_ONLY
class WalWithoutShmTests(ProbeEndpointCase):
    """M71: a row only in a -wal with no -shm refuses every retry before the gate."""

    def test_host(self):
        _guarded(self)
        request = self.host_request(head=k.COMMIT_1)
        principal = http_authority.principal_key(request, False)
        control = wal_without_shm(self, self.store, [(OP, http_authority.operation_hash(request, False), principal)])
        self.assertEqual(control['principal'], principal)
        before = snapshot(self.project)
        for label, head in (('identical', k.COMMIT_1), ('changed', k.COMMIT_2), ('case', k.COMMIT_1.upper())):
            with self.subTest(retry=label):
                self.decides.clear()
                answer = self.host(head=head)
                self.assertEqual(answer['returncode'], 2, answer)
                self.assertEqual(answer['stderr'], unknown_sentence('wal-without-shm') + '\n',
                                 'a wal-only row lost precedence (M71)')
                self.assertNotIn('merge_slot_status', answer)
                self.assertEqual(self.decides, [], 'UNKNOWN reached decide (M71)')
                self.assertEqual(self.native.takes(), 0)
                self.assertEqual(snapshot(self.project), before)
                self.assertNotIn(STORE + '-shm', snapshot(self.project))


def idempotency_rows(harness):
    """The HTTP record store's idempotency rows (``http_service.py``: released on a refusal)."""
    records = harness.service.store.records
    with records._connection() as connection:
        return connection.execute("SELECT COUNT(*) FROM records WHERE kind = 'idempotency'").fetchone()[0]


@NEEDS_ENDPOINT
@LIVE_ONLY
class WalWithoutShmWebTests(WebProbeCase):
    """M71 on the web: all three layers in one test, the cache hit, and the recovery."""

    def first_acquire(self, key):
        """S1's real acquire with ``key``; then only its row survives, held in a -wal with no -shm."""
        _guarded(self)
        reply = k.web_acquire(self.harness, self.token, key, head=k.COMMIT_1)
        self.assertEqual(reply.status, 200, reply.data)
        request, _ = self.envelope()
        names, row = journal_row(self.store, request['operation_id'])
        record = dict(zip(names, row))
        self.native.holder = None
        (self.project / k.CONTEXT).unlink()
        for suffix in ('', '-wal', '-shm'):
            path = Path(str(self.store) + suffix)
            if path.exists():
                path.unlink()
        control = wal_without_shm(self, self.store, [(record['operation_id'], record['request_hash'],
                                                      record['principal'])])
        self.assertEqual((control['principal'], control['request_hash']),
                         (record['principal'], record['request_hash']), 'the control lost the row (M71)')
        return reply, request

    def test_three_layers_for_every_retry(self):
        self.first_acquire('K')
        forget_http(self.harness)
        sentence = unknown_sentence('wal-without-shm')
        s2 = self.session()
        before = snapshot(self.project)
        for label, token, head, tighten in (
                ('S1 changed head', self.token, k.COMMIT_2, False),
                ('S1 case only', self.token, k.COMMIT_1.upper(), False),
                ('S1 identical', self.token, k.COMMIT_1, False),
                ('S1 identical, rule tightened', self.token, k.COMMIT_1, True),
                ('S2 changed head', s2, k.COMMIT_2, False),
                ('S2 identical', s2, k.COMMIT_1, False),
                ('S2 identical, rule tightened', s2, k.COMMIT_1, True)):
            with self.subTest(retry=label):
                k.deployment(self.root, ['ops', k.OPERATOR], **({'independent_approval': True} if tighten else {}))
                self.decides.clear()
                self.native.calls.clear()
                del self.answers[:]
                reply = k.web_acquire(self.harness, token, 'K', head=head)
                self.assertEqual(reply.status, 409, 'a wal-only row lost precedence (M71) %r' % reply.data)
                self.assertEqual(reply.data['error']['code'], 'conflict')
                self.assertEqual(reply.data['error']['message'], sentence, 'the HTTP message is not the sentence (M71)')
                self.assertEqual(idempotency_rows(self.harness), 0, 'the refused key was kept (M71)')
                _request, answer = self.envelope()
                self.assertEqual(answer['returncode'], 2)
                self.assertEqual(answer.get('merge_slot_status'), 409,
                                 'UNKNOWN was not recorded as 409 (M71)')
                self.assertEqual(answer['stderr'], sentence + '\n')
                self.assertEqual(answer.get('stdout'), '')
                for absent in ('refused', 'merge_gate_refusal', 'server_time', 'replayed'):
                    self.assertNotIn(absent, answer)
                self.assertEqual(self.decides, [], 'UNKNOWN reached decide (M71)')
                self.assertEqual((self.native.slot_probes(), self.native.takes()), (0, 0))
                self.assertEqual(snapshot(self.project), before)
                self.assertNotIn(STORE + '-shm', snapshot(self.project))

    def test_cache_hit_is_not_probed(self):
        """An exact receipt hit replays before the probe, by design (§3.3.2 "Who it applies to")."""
        # The slot stays held: a stored answer goes out only to its holder (kittrial-eu96).
        first = k.web_acquire(self.harness, self.token, 'K', head=k.COMMIT_1)
        self.assertEqual(first.status, 200, first.data)
        import http_authority as authority
        calls = []
        real = authority.OperationJournal.peek

        def counted(journal, operation_id):
            calls.append(operation_id)
            return real(journal, operation_id)
        with patch.object(authority.OperationJournal, 'peek', counted):
            reply = k.web_acquire(self.harness, self.token, 'K', head=k.COMMIT_1)
        self.assertEqual(reply.status, 200, reply.data)
        self.assertEqual(reply.data, first.data)
        self.assertEqual(calls, [], 'a receipt hit was probed')

    def test_recovery_by_the_operator(self):
        self.first_acquire('K')
        forget_http(self.harness)
        done = subprocess.run([sys.executable, str(KIT / 'admin.py'), '--root', str(self.root), 'journal', 'pp'],
                              capture_output=True, text=True, env=dict(os.environ))
        self.assertEqual(done.returncode, 0, done.stderr)
        self.decides.clear()
        reply = k.web_acquire(self.harness, self.token, 'K', head=k.COMMIT_2)
        self.assertEqual(reply.status, 409, reply.data)
        self.assertEqual(reply.data['error']['message'], http_authority.REUSED_SENTENCE)
        self.assertEqual(self.decides, [])


@NEEDS_ENDPOINT
@LIVE_ONLY
class ProbeWritesNothingTests(ProbeEndpointCase):
    """M69 at the endpoint: W1, the SQLite and file-open spies, and exactly one peek."""

    def spied(self, call):
        """Run ``call`` with spies scoped to journal_request_conflict (opens and peek calls)."""
        real_helper = http_authority.journal_request_conflict
        real_peek = http_authority.OperationJournal.peek
        connects, opens, peeks, problems = [], [], [], []
        real_connect, real_open = sqlite3.connect, os.open
        journal_names = {os.path.realpath(self.project / name) for name in NAMES}
        test = self

        def connect(database, *args, **kwargs):
            connects.append(database)
            if not str(database).startswith('file:'):
                problems.append('a plain SQLite path %r (M69)' % (database,))
            else:
                parts = urllib.parse.urlsplit(str(database))
                path = os.path.realpath(urllib.parse.unquote(parts.path))
                if 'kit-journal-peek-' not in path or parts.query != 'mode=rw':
                    problems.append('a source or non-private SQLite open %r (M69)' % (database,))
            return real_connect(database, *args, **kwargs)

        def os_open(path, flags, *args, **kwargs):
            if os.path.realpath(path) in journal_names:
                opens.append((path, flags))
                bad = flags & (os.O_CREAT | os.O_TRUNC | os.O_APPEND | os.O_EXCL)
                if flags & os.O_ACCMODE != os.O_RDONLY or bad:
                    problems.append('a journal name opened for writing %r (M69)' % (path,))
            return real_open(path, flags, *args, **kwargs)

        def peek(self_, operation_id):
            peeks.append(operation_id)
            return real_peek(self_, operation_id)

        def helper(*args, **kwargs):
            with patch.object(sqlite3, 'connect', connect), patch.object(os, 'open', os_open):
                return real_helper(*args, **kwargs)

        with patch.object(http_authority, 'journal_request_conflict', helper), \
                patch.object(http_authority.OperationJournal, 'peek', peek):
            answer = call()
        test.assertEqual(problems, [], 'the probe opened the journal for writing (M69): %r' % problems)
        return answer, peeks

    def test_no_journal_yet(self):
        _guarded(self)
        self.review.contribute(k.COMMIT_2, supersedes=self.contribution)
        answer, peeks = self.spied(lambda: self.host(head=k.COMMIT_1))
        self.assertEqual(answer.get('merge_gate_refusal'), 'not-approved')
        self.assertEqual(len(peeks), 1, 'the probe was bypassed (M69)')
        self.assertEqual(snapshot(self.project), {}, 'the probe created the journal (M69)')

    def test_current_store_closed(self):
        _guarded(self)
        make_store(self.project)
        before = snapshot(self.project)
        self.review.contribute(k.COMMIT_2, supersedes=self.contribution)
        answer, peeks = self.spied(lambda: self.host(head=k.COMMIT_1))
        self.assertEqual(answer.get('merge_gate_refusal'), 'not-approved')
        self.assertEqual(len(peeks), 1, 'the probe was bypassed (M69)')
        self.assertEqual(snapshot(self.project), before, 'the probe changed the store (M69)')

    def test_older_store(self):
        _guarded(self)
        make_store(self.project)
        connection = sqlite3.connect(self.store)
        connection.execute("UPDATE meta SET value = 5 WHERE key = 'schema'")
        connection.commit()
        connection.close()
        before = snapshot(self.project)
        self.review.contribute(k.COMMIT_2, supersedes=self.contribution)
        answer, peeks = self.spied(lambda: self.host(head=k.COMMIT_1))
        self.assertEqual(answer.get('merge_gate_refusal'), 'not-approved')
        self.assertEqual(snapshot(self.project), before, 'the probe upgraded the store (M69)')
        connection = sqlite3.connect(self.store)
        self.assertEqual(connection.execute("SELECT value FROM meta WHERE key = 'schema'").fetchone()[0], 5)
        connection.close()

    def test_legacy_only_conflict(self):
        _guarded(self)
        request = self.host_request(head=k.COMMIT_1)
        (self.project / LEGACY).write_text(json.dumps(legacy_document(
            entries={OP: legacy_entry(http_authority.principal_key(request, False), 'another-request')})))
        before = snapshot(self.project)
        answer, peeks = self.spied(lambda: self.host(head=k.COMMIT_1))
        self.assertEqual(answer['stderr'], http_authority.REUSED_SENTENCE + '\n',
                         'a legacy-only conflict was ignored (M69)')
        self.assertEqual(self.decides, [], 'a legacy-only conflict reached decide (M69)')
        self.assertEqual(snapshot(self.project), before, 'the probe migrated the legacy document (M69)')

    def test_store_without_marker_beside_a_legacy_conflict(self):
        _guarded(self)
        request = self.host_request(head=k.COMMIT_1)
        make_store(self.project)
        connection = sqlite3.connect(self.store)
        connection.execute("DELETE FROM meta WHERE key = 'legacy_migrated'")
        connection.commit()
        connection.close()
        principal = http_authority.principal_key(request, False)
        (self.project / LEGACY).write_text(json.dumps(legacy_document(
            entries={OP: legacy_entry(principal, http_authority.operation_hash(request, False))},
            tombstones={OP: legacy_entry(principal, 'another-request', state='expired')})))
        answer, _peeks = self.spied(lambda: self.host(head=k.COMMIT_1))
        self.assertEqual(answer['stderr'], http_authority.REUSED_SENTENCE + '\n')

    def test_peek_runs_before_any_journal_connection(self):
        """M74: when peek is entered, this process holds no connection to the journal."""
        _guarded(self)
        make_store(self.project)
        events = []
        open_now = {'n': 0}
        real_connection = http_authority.OperationJournal._connection
        real_peek = http_authority.OperationJournal.peek

        @contextlib.contextmanager
        def connection(self_, *args, **kwargs):
            events.append('connection')
            open_now['n'] += 1
            try:
                with real_connection(self_, *args, **kwargs) as handle:
                    yield handle
            finally:
                open_now['n'] -= 1

        def peek(self_, operation_id):
            events.append(('peek', open_now['n']))
            return real_peek(self_, operation_id)

        with patch.object(http_authority.OperationJournal, '_connection', connection), \
                patch.object(http_authority.OperationJournal, 'peek', peek):
            self.assertEqual(self.host(head=k.COMMIT_1)['returncode'], 0)
        self.assertEqual(events[0], ('peek', 0), 'peek ran while this process held the journal open (M74)')


@NEEDS_ENDPOINT
@LIVE_ONLY
class LateCommitTests(ProbeEndpointCase):
    """W3, M75, B1: a late commit at the endpoint path never turns into a merge base refuses.

    The writer is a child process using base's own OperationJournal, which takes neither the
    project lock nor the authority lock. B1: the M75 case asserts a FIXED refusal (base's
    "reused with a different request", zero native takes, one gate call), an independent
    oracle; the helper-disabled control fires the same writer events at the equivalent gate
    and journal boundaries and asserts each one fired.
    """

    def setUp(self):
        super().setUp()
        _guarded(self)

    def fixture(self, seed, principal):
        for name in os.listdir(self.project):
            if name.startswith('.http-operations'):
                os.unlink(self.project / name)
        rows = [('op-0', 'h0', 'actor:z')]
        if seed == 'conflict':
            rows.append((OP, 'hX', principal))
        make_store(self.project, rows)
        if seed.startswith('stale-tombstone'):
            request_hash = 'hX' if seed.endswith('other') else self.request_hash
            (self.project / LEGACY).write_text(json.dumps(legacy_document(tombstones={OP: dict(
                legacy_entry(principal, request_hash, state='expired'), reclaimed_at=1)})))
            connection = sqlite3.connect(self.store)
            connection.execute("DELETE FROM meta WHERE key = 'legacy_migrated'")
            connection.commit()
            connection.close()
            http_authority.OperationJournal(self.store).lookup('op-0')   # base's own import

    def run_schedule(self, send, principal, mode, seed, writer_kind, at, gate_open):
        """One schedule; returns (outcome, gate calls, native takes, events fired, exact envelope).

        r2 (RC item 5, C-R750S2-05): the envelope is the answer itself, kept whole: the return
        code, the stderr, the refusal markers and, on the web arm, the HTTP status, code and
        message the service maps the endpoint answer to (``web_answer``).
        """
        import merge_gate
        self.fixture(seed, principal)
        if not gate_open:
            self.native.rows = k.Review().rows
            review = k.Review()
            review.contribute(k.COMMIT_1)            # unapproved: the gate refuses not-approved
            self.native.rows = review.rows
        else:
            self.native.rows = self.review.rows
        self.native.holder = None
        (self.project / k.CONTEXT).unlink(missing_ok=True)
        self.native.calls.clear()
        writer = Child(self, self.store)
        fired, gate_calls = [], []
        commit_point = {'split-S1': 'S1', 'after-final-header': 'S1', 'after-gate': 'after-gate',
                        'lookup-reserve': 'after-lookup', 'after-reserve': 'after-reserve'}[at]

        def event(point):
            if point in fired:
                return
            if at == 'split-S1' and point == 'S1-between-queries':
                fired.append(point)
                writer.do('open')
                writer.do('immediate')
            if point == commit_point:
                fired.append(point)
                if at == 'split-S1':
                    writer.do('rollback')
                if writer_kind == 'tombstone-drop':
                    writer.do('reserve', 'op-other', 'hO', 'actor:z')
                else:
                    writer.do('reserve', OP, 'hW', principal if writer_kind == 'same-principal' else 'actor:b')

        real_decide = merge_gate.decide

        def decide(*args, **kwargs):
            if mode == 'base':
                # The helper is disabled: the S1 events fire where its window would end, at the
                # start of the gate, the same place relative to base's own reads.
                event('S1-between-queries')
                event('S1')
            gate_calls.append(1)
            decision = real_decide(*args, **kwargs)
            event('after-gate')
            return decision

        real_lookup = http_authority.OperationJournal.lookup
        real_reserve = http_authority.OperationJournal.reserve

        def lookup(self_, operation_id):
            found = real_lookup(self_, operation_id)
            if operation_id == OP:
                event('after-lookup')
            return found

        def reserve(self_, operation_id, *args, **kwargs):
            done = real_reserve(self_, operation_id, *args, **kwargs)
            if operation_id == OP:
                event('after-reserve')
            return done

        def hook(name):
            if mode == 'helper' and name in ('S1-between-queries', 'S1'):
                event(name)

        with contextlib.ExitStack() as stack:
            stack.enter_context(patch.object(merge_gate, 'decide', decide))
            stack.enter_context(patch.object(http_authority.OperationJournal, 'lookup', lookup))
            stack.enter_context(patch.object(http_authority.OperationJournal, 'reserve', reserve))
            stack.enter_context(patch.object(http_authority, '_peek_hook', hook))
            if mode == 'base':
                stack.enter_context(patch.object(http_authority, 'journal_request_conflict', return_value=None))
            try:
                answer = send()
            except Exception as error:  # noqa: BLE001 - an installation rule raises (Q13)
                answer = {'returncode': 'raised', 'stderr': str(error)}
        writer.end()
        return (self.classify(answer, gate_calls), len(gate_calls), self.native.takes(), fired,
                self.envelope(answer))

    def envelope(self, answer):
        """The exact answer of one arm: nothing reduced to a category or a substring."""
        kept = tuple((key, answer.get(key)) for key in ('returncode', 'stderr', 'stdout', 'merge_slot_status',
                                                         'refused', 'merge_gate_refusal', 'replayed'))
        if getattr(self, 'arm', 'host') == 'web' and answer.get('returncode') != 'raised':
            kept += (('web', self.web_answer(answer)),)
        return kept

    def web_answer(self, answer):
        """``(status, code, message)`` the HTTP service gives for this endpoint answer, or the payload.

        The service's own mapping (``EndpointBackend._run`` for ``web-merge-slot``), with only its
        transport replaced by the answer, so the web status is the one a client receives.
        """
        import http_auth
        backend = self.web_harness.backend
        with patch.object(backend, '_endpoint', return_value=copy.deepcopy(answer)):
            try:
                payload = backend._run('web-merge-slot', 'pp', 'actor', ['{}'], operation_id=OP)
            except http_auth.HttpError as error:
                return ('error', error.status, error.code, error.message)
        return ('ok', 200, json.dumps(payload, sort_keys=True))

    def classify(self, answer, gate_calls):
        stderr = answer.get('stderr') or ''
        if answer.get('returncode') == 0:
            return 'MERGED'
        if answer.get('merge_gate_refusal'):
            return 'gate-refusal'
        if stderr.startswith('Operation conflict unknown'):
            return 'UNKNOWN'
        if http_authority.REUSED_SENTENCE in stderr:
            return 'helper-conflict' if not gate_calls else 'base:reused'
        if 'different principal' in stderr:
            return 'base:different-principal'
        if 'expired' in stderr:
            return 'base:expired'
        if 'outcome unknown' in stderr:
            return 'base:124-reserved'
        return 'rc%s:%s' % (answer.get('returncode'), stderr.strip()[:60])

    def host_send(self):
        return self.host(head=k.COMMIT_1)

    def prepare_host(self):
        self.arm = 'host'
        request = self.host_request(head=k.COMMIT_1)
        self.request_hash = http_authority.operation_hash(request, False)
        return self.host_send, http_authority.principal_key(request, False)

    def prepare_web(self):
        captured = []
        harness, token = k.web_harness(self, self.root, self.native, capture=captured)
        self.arm, self.web_harness = 'web', harness
        self.assertEqual(k.web_acquire(harness, token, 'seed', head=k.COMMIT_1).status, 200)
        self.native.holder = None
        request = next(r for r, _a in reversed(captured) if r.get('action') == 'web-merge-slot')
        request = dict(request, operation_id=OP)
        self.request_hash = http_authority.operation_hash(request, True)
        principal = http_authority.principal_key(request, True)
        return (lambda: k.replay_direct(self.root, self.native, request, harness)), principal

    def test_m75_fixed_refusal_after_the_gate(self):
        """B1: the post-gate commit of the same principal's other request on an absent id."""
        for path in ('host', 'web'):
            with self.subTest(path=path):
                send, principal = self.prepare_host() if path == 'host' else self.prepare_web()
                outcome, gates, takes, fired, envelope = self.run_schedule(
                    send, principal, 'helper', 'none', 'same-principal', 'after-gate', True)
                self.assertEqual(fired, ['after-gate'])
                self.assertEqual(takes, 0, 'a late commit turned into a merge base refuses (W3)')
                self.assertEqual(outcome, 'base:reused', 'a late commit turned into a merge base refuses (W3)')
                self.assertEqual(gates, 1, 'one gate call when base\'s later lookup first finds the conflict (B1)')
                # r2 (RC item 5): the FIXED envelope, written from base's contract, not observed.
                self.assertEqual(dict(envelope), M75_ENVELOPE[path],
                                 'the post-gate conflict answer is not base\'s exact envelope (C-R750S2-05) ' + MARK)

    def test_named_cases(self):
        """Codex's two named cases, with fixed expectations (B1)."""
        send, principal = self.prepare_host()
        for gate_open, expected in ((True, 'base:reused'), (False, 'gate-refusal')):
            outcome, gates, takes, fired, _envelope = self.run_schedule(send, principal, 'helper', 'none',
                                                                        'same-principal', 'split-S1', gate_open)
            self.assertEqual(fired, ['S1-between-queries', 'S1'])
            self.assertEqual((outcome, gates, takes), (expected, 1, 0),
                             'a late commit turned into a merge base refuses (W3)')
        outcome, gates, takes, _, _envelope = self.run_schedule(send, principal, 'helper', 'conflict',
                                                                'same-principal', 'after-final-header', True)
        self.assertEqual((outcome, gates, takes), ('helper-conflict', 0, 0),
                         'zero gate calls when the probe observes the conflict (B1)')
        outcome, gates, takes, _, _envelope = self.run_schedule(send, principal, 'helper', 'none',
                                                                'same-principal', 'after-final-header', True)
        self.assertEqual((outcome, gates, takes), ('base:reused', 1, 0))

    def test_outcome_set_against_the_helper_disabled_control(self):
        """W3's outcome set over the schedules, each event asserted fired in both runs (B1), host arm."""
        self.assertEqual(self.matrix(*self.prepare_host()), [])

    def test_outcome_set_on_the_web_arm(self):
        """r2 (RC item 5, C-R750S2-05): the same schedule/control matrix on the real web endpoint arm."""
        self.assertEqual(self.matrix(*self.prepare_web()), [])

    def matrix(self, send, principal):
        """Run every schedule with the helper and with it disabled; fail on any violation.

        Where the probe did not answer, the two runs must give the SAME exact envelope (return
        code, stderr, markers and, on the web arm, HTTP status, code and message), not only the
        same category (r2, C-R750S2-05).
        """
        violations = []
        for seed in ('none', 'conflict', 'stale-tombstone-other', 'stale-tombstone-same'):
            kinds = ('tombstone-drop',) if seed.startswith('stale') else ('same-principal', 'other-principal')
            for kind in kinds:
                for at in ('split-S1', 'after-final-header', 'after-gate', 'lookup-reserve', 'after-reserve'):
                    for gate_open in (True, False):
                        if not gate_open and at in ('after-gate', 'lookup-reserve', 'after-reserve'):
                            continue
                        built = self.run_schedule(send, principal, 'helper', seed, kind, at, gate_open)
                        base = self.run_schedule(send, principal, 'base', seed, kind, at, gate_open)
                        label = (self.arm, seed, kind, at, gate_open)
                        expected_events = ['S1-between-queries', 'S1'] if at == 'split-S1' else [
                            {'after-final-header': 'S1', 'after-gate': 'after-gate', 'lookup-reserve': 'after-lookup',
                             'after-reserve': 'after-reserve'}[at]]
                        if at == 'after-reserve' and seed != 'none':
                            # A seeded row makes base refuse at its lookup, so this request never
                            # reserves: the placement is unreachable, and asserted so in both runs.
                            expected_events = []
                            if base[0] in ('MERGED',) or base[2] != 0:
                                violations.append((label, 'base reserved past a seeded row', base[0]))
                        probe_answered = built[0] in ('helper-conflict', 'UNKNOWN')
                        if base[3] != expected_events:
                            violations.append((label, 'control event not fired', base[3]))
                        if not probe_answered and built[3] != expected_events:
                            violations.append((label, 'event not fired', built[3]))
                        if probe_answered and built[1] != 0:
                            violations.append((label, 'gate called after the probe answered', built[1]))
                        if not probe_answered and built[0] != base[0]:
                            violations.append((label, 'outcome differs from base', built[0], base[0]))
                        if not probe_answered and built[4] != base[4]:
                            violations.append((label, 'exact envelope differs from base (C-R750S2-05)',
                                               built[4], base[4]))
                        if 'gate-refusal' in (built[0], base[0]) and built[0] == base[0]:
                            if dict(built[4]).get('merge_gate_refusal') != 'not-approved':
                                violations.append((label, 'the gate refusal is not not-approved', built[4]))
                        if built[0] == 'MERGED' and base[0] != 'MERGED':
                            violations.append((label, 'a late commit turned into a merge base refuses (W3)'))
                        if built[0] != 'MERGED' and built[2] != 0:
                            violations.append((label, 'a refusal took the slot', built[2]))
        if violations:
            self.fail('a late commit turned into a merge base refuses (W3), arm %s: %r' % (self.arm, violations))
        return violations


#: r2 (RC item 5, C-R750S2-05): the FIXED answer to M75's post-gate conflict on each arm.
#: The host and endpoint fields are base's own envelope for a reused operation identity
#: (``guarded_write``: rc 2, empty stdout, the sentence on stderr, no merge-gate markers). The
#: web arm adds what the HTTP service maps that endpoint answer to: base's ``invalid()``
#: (http_auth.py:394, 422 ``invalid_payload``) raised by the canonical-command mapping
#: (http_service.py, "Canonical command rejected the request").
#: r3 (RC r2 MUST 2, C-R750S2-21): the sentence is a LITERAL, base's own words
#: (2f6042d6:http_authority.py:3655-3656), never the constant the code under test uses.
M75_REUSED_STDERR = 'Operation identity reused with a different request\n'
M75_HOST = {'returncode': 2, 'stderr': M75_REUSED_STDERR, 'stdout': '',
            'merge_slot_status': None, 'refused': None, 'merge_gate_refusal': None, 'replayed': None}
M75_ENVELOPE = {'host': M75_HOST,
                'web': dict(M75_HOST, web=('error', 422, 'invalid_payload', 'Canonical command rejected the request'))}


class LegacyRecordSelectionTests(unittest.TestCase):
    """RC item 3 (C-R750S2-03): the tombstone or entry is chosen by key presence, then validated."""

    def setUp(self):
        require(self, 'journal_request_conflict', 'OperationJournalUnknown')
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.dir = Path(directory.name)

    def peek(self):
        return http_authority.OperationJournal(self.dir / STORE).peek(OP)

    def assert_malformed(self, label):
        try:
            row = self.peek()
        except http_authority.OperationJournalUnknown as error:
            self.assertEqual(error.reason, 'malformed-record', label)
            self.assertEqual(str(error), unknown_sentence('malformed-record'))
            return
        self.fail('an empty legacy tombstone lost its precedence (%s, C-R750S2-03) %s: got %r'
                  % (label, MARK, row))

    def test_empty_tombstone_alone(self):
        (self.dir / LEGACY).write_text(json.dumps(legacy_document(tombstones={OP: {}})))
        self.assert_malformed('alone')

    def test_empty_tombstone_over_an_older_entry(self):
        (self.dir / LEGACY).write_text(json.dumps(legacy_document(
            entries={OP: legacy_entry('actor:ops', 'hX')}, tombstones={OP: {}})))
        self.assert_malformed('over an older entry')

    def test_empty_entry_alone(self):
        (self.dir / LEGACY).write_text(json.dumps(legacy_document(entries={OP: {}})))
        self.assert_malformed('entry alone')

    def test_tombstone_still_wins_over_an_entry(self):
        (self.dir / LEGACY).write_text(json.dumps(legacy_document(
            entries={OP: legacy_entry('actor:old', 'h1')},
            tombstones={OP: legacy_entry('actor:ops', 'hX', state='expired')})))
        self.assertEqual(self.peek(), {'principal': 'actor:ops', 'request_hash': 'hX'})


@NEEDS_ENDPOINT
class LegacyRecordEndpointTests(ProbeEndpointCase):
    """RC item 3 at the endpoint: the empty tombstone answers UNKNOWN before the gate, zero gate calls."""

    def test_empty_tombstone_is_unknown_before_the_gate(self):
        _guarded(self)
        request = self.host_request(head=k.COMMIT_1)
        principal = http_authority.principal_key(request, False)
        for label, entries in (('alone', {}), ('over an older entry', {OP: legacy_entry(principal, 'hX')})):
            with self.subTest(case=label):
                (self.project / LEGACY).write_text(json.dumps(legacy_document(entries=entries,
                                                                              tombstones={OP: {}})))
                self.decides.clear()
                self.native.calls.clear()
                answer = self.host(head=k.COMMIT_1)
                self.assertEqual(answer.get('stderr'), unknown_sentence('malformed-record') + '\n',
                                 'an empty tombstone did not answer malformed-record UNKNOWN (C-R750S2-03) %s %r'
                                 % (MARK, answer))
                self.assertEqual(self.decides, [], 'the gate ran before the malformed-record refusal (C-R750S2-03) '
                                 + MARK)
                self.assertEqual(self.native.takes(), 0)


class CountingHandle:
    """Counts every byte a regular-file handle returns (the M4 read spy)."""

    def __init__(self, handle, counts):
        self._handle, self._counts = handle, counts

    def read(self, *args):
        data = self._handle.read(*args)
        self._counts.append(len(data))
        return data

    def __getattr__(self, name):
        return getattr(self._handle, name)


@contextlib.contextmanager
def counted_reads(counts, fake_size=None):
    """Spy on regular_file.open_regular; ``fake_size`` makes fstat report a smaller file (a growing file)."""
    import regular_file
    real = regular_file.open_regular

    @contextlib.contextmanager
    def spy(path, *args, **kwargs):
        if fake_size is not None and 'validate' in kwargs and kwargs['validate'] is not None:
            check = kwargs['validate']

            def lying(opened):
                return check(os.stat_result((opened.st_mode, opened.st_ino, opened.st_dev, opened.st_nlink,
                                             opened.st_uid, opened.st_gid, fake_size, int(opened.st_atime),
                                             int(opened.st_mtime), int(opened.st_ctime))))
            kwargs['validate'] = lying
        with real(path, *args, **kwargs) as handle:
            yield CountingHandle(handle, counts)
    with patch.object(regular_file, 'open_regular', spy):
        yield


class ReadBoundTests(unittest.TestCase):
    """RC item 4 (C-R750S2-04 = A-R750S2-04): one ceiling for every probe read and copy.

    The ceiling is ``http_authority.PROBE_READ_LIMIT`` (64 MiB). Boundaries are tested with a
    patched ceiling or a SPARSE file: no test allocates a large document.
    """

    def setUp(self):
        require(self, 'journal_request_conflict', 'OperationJournalUnknown')
        self.assertIsNotNone(symbol('PROBE_READ_LIMIT'), 'http_authority.PROBE_READ_LIMIT is missing ' + MARK)
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.dir = Path(directory.name)

    def peek(self):
        return http_authority.OperationJournal(self.dir / STORE).peek(OP)

    def reason(self, call):
        try:
            call()
        except http_authority.OperationJournalUnknown as error:
            return error.reason
        return None

    def test_the_ceiling_is_64_mib(self):
        self.assertEqual(http_authority.PROBE_READ_LIMIT, 64 * 1024 * 1024)

    def legacy_of_size(self, size):
        """A valid legacy document padded with spaces to exactly ``size`` bytes."""
        text = json.dumps(legacy_document(entries={OP: legacy_entry('actor:ops', 'hX')}))
        self.assertLessEqual(len(text), size)
        (self.dir / LEGACY).write_text(text + ' ' * (size - len(text)))

    def test_legacy_at_and_over_a_patched_ceiling(self):
        with patch.object(http_authority, 'PROBE_READ_LIMIT', 4096):
            self.legacy_of_size(4096)
            counts = []
            with counted_reads(counts):
                self.assertEqual(self.peek(), {'principal': 'actor:ops', 'request_hash': 'hX'},
                                 'a document at the ceiling must read (C-R750S2-04)')
            self.legacy_of_size(4097)
            counts = []
            with counted_reads(counts):
                self.assertEqual(self.reason(self.peek), 'unreadable-legacy',
                                 'a legacy document over the ceiling was read (C-R750S2-04) ' + MARK)
            self.assertEqual(sum(counts), 0, 'bytes were read from a file whose size is over the ceiling ' + MARK)

    def test_legacy_growing_while_read_is_cut_at_the_ceiling(self):
        """The size seen at open is under the ceiling; the read itself must stop at ceiling + 1."""
        with patch.object(http_authority, 'PROBE_READ_LIMIT', 4096):
            self.legacy_of_size(9000)
            counts = []
            with counted_reads(counts, fake_size=100):
                self.assertEqual(self.reason(self.peek), 'unreadable-legacy',
                                 'a growing legacy document was read past the ceiling (C-R750S2-04) ' + MARK)
            self.assertLessEqual(sum(counts), 4097, 'the read was not bounded while reading ' + MARK)

    def test_sparse_legacy_over_the_real_ceiling(self):
        path = self.dir / LEGACY
        with open(path, 'wb') as handle:
            handle.truncate(64 * 1024 * 1024 + 1)          # sparse: no blocks are allocated
        counts = []
        with counted_reads(counts):
            self.assertEqual(self.reason(self.peek), 'unreadable-legacy', 'C-R750S2-04 ' + MARK)
        self.assertEqual(sum(counts), 0, 'the probe read a document over 64 MiB (C-R750S2-04) ' + MARK)

    def test_sparse_store_file_over_the_real_ceiling_is_not_read(self):
        """The store family's ceiling is checked on the OPENED file, before any read (C-R750S2-04).

        A sparse file of 64 MiB + 1 byte: the private copy (``_copy_hashed``) and the S1 re-hash
        (``_sha256_file``) each answer ``unreadable-store`` and read nothing from it.
        """
        source = self.dir / 'sparse-store'
        with open(source, 'wb') as handle:
            handle.truncate(64 * 1024 * 1024 + 1)          # sparse: no blocks are allocated
        calls = (('copied', lambda: http_authority._copy_hashed(str(source), str(self.dir / 'copy-sparse'))),
                 ('re-hashed', lambda: http_authority._sha256_file(str(source))))
        for label, call in calls:
            with self.subTest(call=label):
                counts = []
                with counted_reads(counts):
                    self.assertEqual(self.reason(call), 'unreadable-store',
                                     'a store file over 64 MiB was %s (C-R750S2-04) %s' % (label, MARK))
                self.assertEqual(sum(counts), 0, 'bytes were %s from a store file over the ceiling '
                                 '(C-R750S2-04) %s' % (label, MARK))

    @LIVE_ONLY
    def test_store_copy_and_rehash_are_capped(self):
        """``_copy_hashed`` (and the S1 re-hash) get the same ceiling: over it is unreadable-store."""
        make_store(self.dir, rows=(('op-0', 'h0', 'actor:z'), (OP, 'hX', 'actor:ops')))
        size = (self.dir / STORE).stat().st_size
        with patch.object(http_authority, 'PROBE_READ_LIMIT', size):
            self.assertEqual(self.peek(), {'principal': 'actor:ops', 'request_hash': 'hX'},
                             'a store at the ceiling must read (C-R750S2-04)')
        with patch.object(http_authority, 'PROBE_READ_LIMIT', size - 1):
            counts = []
            with counted_reads(counts):
                self.assertEqual(self.reason(self.peek), 'unreadable-store',
                                 'a store over the ceiling was copied (C-R750S2-04) ' + MARK)
            self.assertLessEqual(sum(counts), size, 'the copy read past the ceiling ' + MARK)
        copied = []
        with patch.object(http_authority, 'PROBE_READ_LIMIT', 1000):
            source = self.dir / 'big'
            source.write_bytes(b'x' * 5000)
            with self.assertRaises(http_authority.OperationJournalUnknown,
                                   msg='a store file over the ceiling was copied (C-R750S2-04) ' + MARK) as caught:
                http_authority._copy_hashed(str(source), str(self.dir / 'copy-big'))
            self.assertEqual(caught.exception.reason, 'unreadable-store')
            with self.assertRaises(http_authority.OperationJournalUnknown) as caught:
                http_authority._sha256_file(str(source))
            self.assertEqual(caught.exception.reason, 'unreadable-store')
            counts = []
            with counted_reads(counts, fake_size=10):
                with self.assertRaises(http_authority.OperationJournalUnknown):
                    http_authority._copy_hashed(str(source), str(self.dir / 'copy-big-2'))
            self.assertLessEqual(sum(counts), 1001, 'the copy was not bounded while reading ' + MARK)
        del copied


class StoreFamilyOrderTests(unittest.TestCase):
    """RC item 9, CAND-C and CAND-D (A-R750S2-03): the rollback journal and a sidecar without a store."""

    def setUp(self):
        require(self, 'journal_request_conflict', 'OperationJournalUnknown')
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.dir = Path(directory.name)

    def reason(self):
        try:
            http_authority.OperationJournal(self.dir / STORE).peek(OP)
        except http_authority.OperationJournalUnknown as error:
            return error.reason
        return None

    def test_rollback_journal_is_refused(self):
        make_store(self.dir)
        (self.dir / (STORE + '-journal')).write_bytes(b'\0' * 512)
        with lock_seam(StandIn()):
            self.assertEqual(self.reason(), 'rollback-journal', 'a rollback journal was not refused (CAND-C) ' + MARK)

    def test_rollback_journal_without_a_store_is_refused(self):
        (self.dir / (STORE + '-journal')).write_bytes(b'\0' * 512)
        self.assertEqual(self.reason(), 'rollback-journal', 'a rollback journal was not refused (CAND-C) ' + MARK)

    def test_sidecar_without_a_store_is_refused(self):
        for names in ((STORE + '-wal',), (STORE + '-shm',), (STORE + '-wal', STORE + '-shm')):
            with self.subTest(names=names):
                for name in os.listdir(self.dir):
                    os.unlink(self.dir / name)
                for name in names:
                    (self.dir / name).write_bytes(b'\0' * 64)
                self.assertEqual(self.reason(), 'sidecar-without-store',
                                 'a sidecar without its store was not refused (CAND-D) ' + MARK)


def load_tests(loader, standard_tests, pattern):
    """F15, B5: on Linux x86_64 a skip anywhere in this module is a failure."""
    suite = SkipGuard()
    suite.addTests(standard_tests)
    return suite


class SkipGuard(unittest.TestSuite):
    def run(self, result, debug=False):
        before = len(result.skipped)
        outcome = super().run(result, debug)
        if LIVE and len(result.skipped) > before:
            skipped = result.skipped[before:]
            names = ', '.join(str(test) for test, _reason in skipped)
            message = 'the k750 module recorded %d skips on Linux x86_64 (F15): %s' % (len(skipped), names)

            def skips_on_linux():
                raise AssertionError(message)
            case = unittest.FunctionTestCase(skips_on_linux, description='k750 probe skip guard (F15)')
            try:
                skips_on_linux()
            except AssertionError:
                result.addFailure(case, sys.exc_info())
        return outcome


if __name__ == '__main__':
    unittest.main()
