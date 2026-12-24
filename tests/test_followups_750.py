"""Follow-ups of kittrial-5bb.750: kittrial-7tht (slice 1, review carry) and kittrial-dt23 (slice 2).

Each test names the item or the surviving mutant it is for. The carry tests use the fixture of
test_carry_750 (real Git bundles, only the review transport faked).
"""
import argparse
import contextlib
import io
import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

KIT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(KIT), str(KIT / 'tests')]
import client  # noqa: E402
import http_authority  # noqa: E402
import test_carry_750 as carry_tests  # noqa: E402

POSIX = os.name == 'posix'
#: What a buffered reader may read ahead of what the observer asked for (R3-01).
READ_AHEAD = 64 * 1024


class CarryFixture(unittest.TestCase):
    """test_carry_750's fixture without inheriting (and so repeating) its tests."""

    setUp = carry_tests.Carry.setUp
    git = carry_tests.Carry.git
    bundle = carry_tests.Carry.bundle
    transport = carry_tests.Carry.transport
    carry = carry_tests.Carry.carry
    alive = staticmethod(carry_tests.Carry.alive)
    kill_quietly = staticmethod(carry_tests.Carry.kill_quietly)

    def receipt(self, **fields):
        self.write_effect = lambda payload: dict(returncode=0, stdout=json.dumps(fields), stderr='')

    @contextlib.contextmanager
    def measured(self):
        """Yield ``{'read': [...], 'written': [...]}``, measured by the operating system.

        ``read``: the source descriptor's file offset just before it is closed. The observer reads
        front to back, so this is every raw byte read, the header line and any read-ahead included.
        ``written``: the bytes on disk in the private directory just before it is removed.
        """
        seen = {'read': [], 'written': []}
        source = self.path.stat()
        real_close, real_directory = os.close, tempfile.TemporaryDirectory

        def close(fd):
            info = os.fstat(fd)
            if (info.st_dev, info.st_ino) == (source.st_dev, source.st_ino):
                seen['read'].append(os.lseek(fd, 0, os.SEEK_CUR))
            return real_close(fd)

        class Directory(real_directory):
            def __exit__(self, *exc):
                seen['written'].append(sum(p.stat().st_size for p in Path(self.name).iterdir()))
                return super().__exit__(*exc)
        with patch.object(os, 'close', close), patch.object(tempfile, 'TemporaryDirectory', Directory):
            yield seen


class CarryBoundsTests(CarryFixture):
    """R3-01 and MISS-READLINE-CAP: what is really read and written, not what the code counted."""

    def test_bytes_read_and_written_stay_within_the_cap_when_the_source_grows(self):
        limit = self.path.stat().st_size
        growth = 3 * client.BUNDLE_BLOCK_BYTES + 7
        real_fstat = os.fstat
        grown = []

        def grow(fd):
            info = real_fstat(fd)
            if not grown:
                grown.append(growth)
                with self.path.open('ab') as stream:
                    stream.write(b'x' * growth)
            return info
        with self.measured() as seen, patch.object(client, 'BUNDLE_MAX_BYTES', limit), \
                patch.object(os, 'fstat', side_effect=grow):
            with self.assertRaisesRegex(ValueError, 'limit'):
                client.observe_bundle_private(self.path, lambda argv: '')
        self.assertEqual([growth], grown)
        self.assertEqual((1, 1), (len(seen['read']), len(seen['written'])), 'the measurement did not happen (R3-01)')
        self.assertGreater(seen['read'][0], 0)
        self.assertLessEqual(seen['written'][0], limit + 1, 'more than cap+1 bytes were written (R3-01)')
        self.assertLessEqual(seen['read'][0], limit + READ_AHEAD,
                             'more than cap + 64 KiB were read, the header line included (R3-01)')

    def test_the_measurement_sees_a_whole_copy(self):
        """Control: an accepted bundle is read and written exactly once, whole."""
        size = self.path.stat().st_size
        with self.measured() as seen:
            client.observe_bundle_private(self.path, lambda argv: '')
        self.assertEqual({'read': [size], 'written': [size]}, seen)

    def test_a_long_first_line_is_refused_without_being_read_whole(self):
        size = 8 * 1024 * 1024
        self.path.write_bytes(b'x' * size)
        with self.measured() as seen:
            with self.assertRaisesRegex(ValueError, 'no git bundle signature'):
                client.observe_bundle_private(self.path, lambda argv: '')
        self.assertEqual(1, len(seen['read']))
        self.assertLessEqual(seen['read'][0], 200 + READ_AHEAD,
                             'a first line with no newline was read whole (MISS-READLINE-CAP)')
        self.assertEqual([0], seen['written'], 'nothing may be copied from a file with no signature')


@unittest.skipUnless(POSIX, 'POSIX signals and a shell-script git are needed')
class CarrySignalOwnershipTests(CarryFixture):
    """R3-02: a signal is held back until subprocess.run owns the git child, so git never outlives carry."""

    def setUp(self):
        super().setUp()
        self.addCleanup(signal.signal, signal.SIGTERM, signal.signal(signal.SIGTERM, signal.SIG_DFL))
        self.profile = sys.getprofile()
        self.addCleanup(sys.setprofile, self.profile)
        fake = self.root / 'fakebin'
        fake.mkdir()
        self.fake_git = fake / 'git'
        self.running = self.root / 'git-is-running'
        self.script('exec sleep 30')
        path = patch.dict(os.environ, PATH=str(fake) + os.pathsep + os.environ.get('PATH', ''))
        path.start()
        self.addCleanup(path.stop)
        self.scratch = self.root / 'scratch'
        self.scratch.mkdir()
        where = patch.object(tempfile, 'tempdir', str(self.scratch))
        where.start()
        self.addCleanup(where.stop)
        self.children = []

    def script(self, body):
        self.fake_git.write_text('#!/bin/sh\n: > "%s"\n%s\n' % (self.running, body))
        self.fake_git.chmod(0o755)

    def signal_carry(self, process):
        """SIGTERM to this process once the fake git runs: before that, a git whose directory and pipes
        are gone can die of its own, and a leak would not show."""
        self.children.append(process.pid)
        deadline = time.monotonic() + 15
        while not self.running.exists():
            self.assertLess(time.monotonic(), deadline, 'the fake git never started')
            time.sleep(0.01)
        os.kill(os.getpid(), signal.SIGTERM)

    def signalled(self, name, before=False):
        """Patch ``subprocess.Popen.<name>`` to send SIGTERM to this process once it ran (or before it)."""
        real = getattr(subprocess.Popen, name)

        def wrapper(process, *args, **kwargs):
            if before:
                self.signal_carry(process)
            result = real(process, *args, **kwargs)
            if not before:
                self.signal_carry(process)
            return result
        return patch.object(subprocess.Popen, name, wrapper)

    def stopped(self, window):
        """Run carry in ``window``; assert it stopped with 143, no git, no copy and nothing sent."""
        started = time.monotonic()
        with window:
            code, out, err = self.carry()
        elapsed = time.monotonic() - started
        self.assertEqual(1, len(self.children), 'the signal was not sent in the window')
        pid = self.children[0]
        self.addCleanup(self.kill_quietly, pid)
        self.assertFalse(self.alive(pid), 'git outlived a carry signalled before subprocess.run owned it (R3-02)')
        self.assertLess(elapsed, 15, 'the signal waited for git (sleep 30) to end by itself (R3-02)')
        self.assertEqual(128 + signal.SIGTERM, code, err)
        self.assertEqual('', out)
        self.assertIn('stopped by signal %d' % signal.SIGTERM, err)
        self.assertEqual([], os.listdir(self.scratch), 'the private copy must be removed')
        self.assertEqual(([], []), (self.reads, self.writes))
        self.assert_restored()

    def assert_restored(self):
        self.assertEqual(signal.SIG_DFL, signal.getsignal(signal.SIGTERM), 'SIGTERM must be restored')
        self.assertIs(self.profile, sys.getprofile(), "the caller's profile function must be restored (R3-02)")

    def test_signal_while_popen_starts_git(self):
        self.stopped(self.signalled('_execute_child'))

    def test_signal_between_popen_and_communicate(self):
        self.stopped(self.signalled('__enter__', before=True))

    def test_signal_after_git_ended_still_stops_carry(self):
        """A signal held back after communicate has returned is not lost."""
        self.script('echo %s refs/heads/first' % self.first)
        self.stopped(self.signalled('communicate'))

    def test_signal_before_a_git_that_cannot_start_still_stops_carry(self):
        def fail(process, *args, **kwargs):
            os.kill(os.getpid(), signal.SIGTERM)
            raise FileNotFoundError('fixture: no git')
        with patch.object(subprocess.Popen, '_execute_child', fail):
            code, _, err = self.carry()
        self.assertEqual(128 + signal.SIGTERM, code, 'a held-back signal was lost when git did not start (R3-02)')
        self.assertIn('stopped by signal', err)
        self.assertEqual([], os.listdir(self.scratch))
        self.assert_restored()

    def test_signal_during_the_copy_stops_at_once(self):
        """Control: only the start of git holds a signal back."""
        real_fsync, started = os.fsync, []

        def fsync(fd):
            real_fsync(fd)
            os.kill(os.getpid(), signal.SIGTERM)
        real_child = subprocess.Popen._execute_child

        def child(process, *args, **kwargs):
            started.append(args)
            return real_child(process, *args, **kwargs)
        with patch.object(os, 'fsync', fsync), patch.object(subprocess.Popen, '_execute_child', child):
            code, _, err = self.carry()
        self.assertEqual(128 + signal.SIGTERM, code, err)
        self.assertEqual([], started, 'a signal during the copy must stop carry before git starts')
        self.assertEqual([], os.listdir(self.scratch))
        self.assert_restored()


class CarryMutantPinTests(CarryFixture):
    """R3-04 and the mutants that survived the slice 1 review."""

    def test_a_long_ref_name_is_cut_at_200_characters(self):
        """MISS-REF-LEN."""
        name = 'refs/tags/' + 'n' * 500
        observation = dict(heads=[{'commit': self.first, 'ref': name}], heads_error=None)
        with self.assertRaises(ValueError) as caught:
            client._carry_head(observation, None)
        text = str(caught.exception)
        self.assertIn(name[:200], text)
        self.assertNotIn(name[:201], text, 'a ref name in a refusal must be cut at 200 characters (MISS-REF-LEN)')

    def test_a_receipt_id_with_a_terminal_escape_is_neutralised(self):
        """MISS-COMMENT-ESC."""
        self.receipt(comment_id='written-\x1b[31m1\u202e')
        code, out, err = self.carry()
        self.assertEqual(0, code, err)
        self.assertNotIn('\x1b', out, 'a receipt id reached the terminal unescaped (MISS-COMMENT-ESC)')
        self.assertEqual('written-\\x1b[31m1\\u202e %s\n' % self.first, out)

    def test_a_warning_that_is_not_a_string_is_skipped(self):
        """MISS-WARN-NONSTR."""
        self.receipt(comment_id='written-1', warnings=[5, None, {'text': 'x'}, ['x'], 'one real warning'])
        try:
            code, out, err = self.carry()
        except (TypeError, AttributeError) as error:
            self.fail('a non-string warning crashed carry after a successful write (MISS-WARN-NONSTR): %r' % error)
        self.assertEqual(0, code, err)
        self.assertEqual('written-1 %s\n' % self.first, out)
        self.assertEqual('warning: one real warning\n', err)
        self.assertEqual(1, len(self.writes))

    def test_the_observer_works_from_a_worker_thread(self):
        """MISS-MAIN-THREAD: signal.signal is refused outside the main thread, so no handler is installed."""
        # The default action is what makes the observer install a handler at all.
        self.addCleanup(signal.signal, signal.SIGTERM, signal.signal(signal.SIGTERM, signal.SIG_DFL))
        answers, errors = [], []

        def observe():
            try:
                answers.append(client._observe_with_signals(str(self.path)))
            except BaseException as error:  # noqa: BLE001 - reported by the assertion below
                errors.append(repr(error))
        worker = threading.Thread(target=observe)
        worker.start()
        worker.join(60)
        self.assertFalse(worker.is_alive())
        self.assertEqual([], errors, 'the observer failed on a worker thread (MISS-MAIN-THREAD)')
        self.assertEqual([{'commit': self.first, 'ref': 'refs/heads/first'}], answers[0]['heads'])


class PremergeFailedReadTests(unittest.TestCase):
    """C-R750S2-31: docs/CLI_CONTRACT.md, "A failed read prints a fixed sentence and at most the first
    line of its error, cut to 200 characters and escaped", for every kind of failed read."""

    FIXED = 'the review read failed, so premerge cannot approve'

    def premerge(self, *extra, config=None, **request):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'client.json'
            path.write_text('{}' if config is None else config)
            cli = argparse.Namespace(config=str(path), project='pp', actor='coordinator/s', out=None)
            with patch.object(client, 'request', **request), \
                    contextlib.redirect_stdout(io.StringIO()) as out, \
                    contextlib.redirect_stderr(io.StringIO()) as err:
                code = client.premerge(['pp-task', '--head', 'a' * 40, *extra], cli)
        return code, out.getvalue(), err.getvalue()

    def test_every_failed_read_prints_the_fixed_sentence_and_one_bounded_line(self):
        error = 'down \x1b[2J' + 'y' * 400 + '\nPRIVATE second line'
        shown = client._one_line(error, 200)
        self.assertNotIn('y' * 200, shown)
        nonzero = {'returncode': 1, 'stdout': '', 'stderr': error}
        cases = [('transport %s' % kind.__name__, dict(side_effect=kind(error)), ': ' + shown)
                 for kind in (RuntimeError, ValueError, OSError, client.UncertainResponse)]
        cases += [('nonzero read status', dict(return_value=nonzero), ': ' + shown),
                  ('transport error without text', dict(side_effect=RuntimeError()), ''),
                  ('nonzero status without text', dict(return_value=dict(nonzero, stderr='')), ''),
                  ('malformed answer', dict(return_value=['no', 'envelope']), '')]
        for label, request, detail in cases:
            for extra in ((), ('--json',)):
                with self.subTest(read=label, extra=extra):
                    code, out, err = self.premerge(*extra, **request)
                    self.assertEqual(3, code)
                    self.assertEqual(self.FIXED + detail + '\n', err,
                                     'stderr of a failed read is not what the contract says (C-R750S2-31)')
                    if extra:
                        self.assertEqual(self.FIXED, json.loads(out)['message'])
                    else:
                        self.assertEqual('', out)

    def test_an_unreadable_client_configuration_is_a_failed_read_too(self):
        code, _, err = self.premerge(config='{', side_effect=AssertionError('nothing may be read'))
        self.assertEqual(3, code)
        self.assertTrue(err.startswith(self.FIXED + ': '), 'C-R750S2-31: %r' % err)
        self.assertEqual(1, len(err.splitlines()))

    def test_the_contract_states_this_wording(self):
        contract = (KIT / 'docs' / 'CLI_CONTRACT.md').read_text(encoding='utf-8')
        self.assertIn('A failed read prints a fixed sentence and at most the first line of its error, '
                      'cut to 200 characters and escaped.', contract)


class ConfiguredReviewHelpTests(unittest.TestCase):
    """R3-03: `review --help` with a configuration is the server's JSON help; it names `review carry` too."""

    def test_configured_review_help_names_carry_and_keeps_its_contract(self):
        import work

        def answer(config, project, actor, args, action, path=None):
            self.assertEqual(('review', ['--help']), (action, args))
            payload = work.execute(Path('.'), 'alice/session', action, args, {},
                                   lambda argv: self.fail('help ran a native command'))
            return {'returncode': 0, 'stdout': json.dumps(payload) + '\n', 'stderr': ''}
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / 'client.json'
            config.write_text('{}')
            argv = ['client.py', '--config', str(config), '--project', 'pp', '--actor', 'alice/session', 'review', '--help']
            with patch.object(sys, 'argv', argv), patch.object(client, 'request', side_effect=answer), \
                    contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()) as err:
                self.assertEqual(0, client.main())
        self.assertEqual('', err.getvalue())
        payload = json.loads(out.getvalue())
        self.assertEqual({'schema_version', 'contract', 'command', 'usage', 'options', 'exit_codes', 'operations',
                          'notes', 'limits', 'optional_fields', 'rounds_limits'}, set(payload))
        self.assertEqual(('review', 'review TASK [--rounds | --file payload.json]'),
                         (payload['command'], payload['usage']))
        self.assertEqual(1, len([note for note in payload['notes'] if note.startswith('review carry TASK --bundle ')]),
                         'the configured `review --help` must name `review carry` (R3-03)')


class MalformedLegacyRootTests(unittest.TestCase):
    """A-R750S2-01: the behaviour AS IT IS, for the coordinator to decide on. Not an endorsement.

    A legacy journal whose JSON root is not a journal is answered as a miss, by the read-only probe
    exactly as by the importer. (A journal with one good and one bad container, and text that is not
    JSON, are refused: test_journal_probe_750.)
    """

    OP = 'op-malformed-root'
    ROOTS = (('a list', []), ('a list of records', [{'principal': 'actor:ops', 'request_hash': 'hX'}]),
             ('null', None), ('a string', 'journal'), ('a number', 7), ('true', True), ('an empty object', {}),
             ('an object with no record', {'high_water': 5}),
             ('both containers malformed', {'high_water': 5, 'entries': [], 'tombstones': None}))

    def test_a_malformed_root_is_a_miss_and_is_left_alone(self):
        request = {'operation_id': self.OP, 'project': 'pp', 'action': 'coordination', 'actor': 'ops', 'args': []}
        for label, root in self.ROOTS:
            with self.subTest(root=label), tempfile.TemporaryDirectory() as directory:
                store = Path(directory) / http_authority.JOURNAL_FILENAME
                legacy = Path(directory) / http_authority.LEGACY_JOURNAL_FILENAME
                text = json.dumps(root)
                legacy.write_text(text)
                self.assertIsNone(http_authority.read_legacy_journal(legacy), 'the importer reads no journal here')
                try:
                    row = http_authority.OperationJournal(store).peek(self.OP)
                    conflict = http_authority.journal_request_conflict(request, store, None)
                except http_authority.OperationJournalUnknown as error:
                    self.fail('a malformed legacy root is no longer a miss (A-R750S2-01): %s' % error.reason)
                self.assertIsNone(row, 'a malformed legacy root is a miss (A-R750S2-01)')
                self.assertIsNone(conflict, 'a malformed legacy root is no conflict (A-R750S2-01)')
                self.assertEqual([legacy.name], os.listdir(directory), 'the probe writes nothing')
                self.assertEqual(text, legacy.read_text())


if __name__ == '__main__':
    unittest.main()
