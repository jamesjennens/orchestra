"""Slice 1 of kittrial-5bb.750. Real fixture bundles, with only the review transport faked."""
import contextlib
import hashlib
import io
import json
import os
import signal
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import client
import record_json
import review_workflow as rw

# r2 (S1-02): the tests that assume a POSIX host branch on this flag, not on os.name directly,
# so a gate run can set it False and exercise the branch a Windows runner takes.
POSIX = os.name == 'posix'


def nested(levels):
    value = 'leaf'
    for _ in range(levels):
        value = [value]
    return value


class Carry(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(getattr(client, 'review_carry', None), 'review carry (kittrial-5bb.750)')
        self.assertIsNotNone(getattr(client, 'observe_bundle_private', None), 'private observer (kittrial-5bb.750)')
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.root = Path(self.folder.name)
        self.config = self.root / 'config.json'
        self.config.write_text('{}')
        self.path = self.root / 'delivery with spaces.bundle'
        self.git('init', '-q', '-b', 'first')
        self.git('commit', '-q', '--allow-empty', '-m', 'first')
        self.first = self.git('rev-parse', 'HEAD')
        self.git('switch', '-q', '-c', 'second')
        self.git('commit', '-q', '--allow-empty', '-m', 'second')
        self.second = self.git('rev-parse', 'HEAD')
        self.bundle('first')
        self.state = dict(latest_comment_id=None, contribution=None, workflow_state='none', review_state='none')
        self.writes = []
        self.reads = []
        self.write_effect = None

    def git(self, *args):
        return subprocess.check_output(
            ['git', '-C', str(self.root), '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid',
             '-c', 'commit.gpgsign=false', *args], text=True).strip()

    def bundle(self, *refs):
        self.git('bundle', 'create', str(self.path), *refs)

    def transport(self, config, wire):
        envelope = json.loads(wire)
        self.assertEqual(('review', 'proj', 'ops'), tuple(envelope[k] for k in ('action', 'project', 'actor')))
        if envelope['args'] == ['task-1']:
            self.reads.append(envelope)
            result = self.state
        else:
            self.assertEqual(['task-1', '@attachment:0'], envelope['args'])
            attachment = envelope['attachments']['0']
            self.assertEqual('--file', attachment['flag'])
            payload = json.loads(attachment['text'])
            self.writes.append(payload)
            if self.write_effect:
                override = self.write_effect(payload)
                if override is not None:
                    return override
            result = {'comment_id': 'written-1'}
        return dict(returncode=0, stdout=json.dumps(result), stderr='')

    def carry(self, *extra, repository=True, base=None, path=None):
        args = ['client.py', '--config', str(self.config), '--project', 'proj', '--actor', 'ops', 'review', 'carry',
                'task-1', '--bundle', str(path or self.path), '--base', self.first if base is None else base,
                '--summary', 'fixture change']
        if repository:
            args.extend(['--repository', 'fixture/repo'])
        args.extend(extra)
        out, err = io.StringIO(), io.StringIO()
        with patch.object(sys, 'argv', args), patch.object(client, '_send', side_effect=self.transport), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                code = client.main()
            except SystemExit as ex:
                code = ex.code
        return code, out.getvalue(), err.getvalue()

    def prior(self, state='awaiting-review'):
        self.state.update(contribution=dict(comment_id='contrib-07', repository='earlier/repo'),
                          workflow_state=state, review_state=state, latest_comment_id='record-008')

    def test_single_head_receipt_and_delivery(self):
        # Preserve the caller's spelling even though pathlib normalizes '/./'.
        spelling = str(self.root) + '/./' + self.path.name
        data = self.path.read_bytes()
        code, out, err = self.carry(path=spelling)
        self.assertEqual(0, code, err)
        self.assertIn('written-1', out)
        self.assertIn(self.first, out)
        self.assertEqual(1, len(self.reads))
        self.assertEqual(1, len(self.writes))
        p = self.writes[0]
        self.assertEqual((1, 'contribute', 'task-1', self.first, self.first, 'fixture change'),
                         tuple(p[k] for k in ('schema_version', 'operation', 'task', 'commit', 'base_commit', 'summary')))
        self.assertEqual(dict(kind='bundle', path=spelling, sha256=hashlib.sha256(data).hexdigest()),
                         p['delivery'])
        self.assertTrue(p['operation_id'])
        self.assertIsNone(p['previous'])
        self.assertIsNone(p['supersedes'])
        self.assertNotIn('follows', p)

    def test_record_passes_canonical_validator(self):
        code, _, err = self.carry()
        self.assertEqual(0, code, err)
        try:
            rw.validate(self.writes[0], 'task-1')
        except ValueError as ex:
            self.fail('carry record must pass the existing review route validator: %s' % ex)

    def test_same_commit_under_two_refs(self):
        self.git('branch', 'also-first', self.first)
        self.bundle('also-first', 'first')
        code, _, err = self.carry()
        self.assertEqual(0, code, err)
        self.assertEqual(self.first, self.writes[0]['commit'], 'two branch names for one commit select it')

    def test_distinct_heads_require_a_choice(self):
        self.bundle('first', 'second')
        code, _, err = self.carry()
        self.assertNotEqual(0, code, 'ambiguous heads must be refused')
        self.assertIn(self.first, err)
        self.assertIn(self.second, err)
        self.assertEqual([], self.writes)

    def test_explicit_second_head_and_mixed_case(self):
        self.bundle('first', 'second')
        code, _, err = self.carry('--head', self.second.upper(), base='Ab' * 32)
        self.assertEqual(0, code, err)
        self.assertEqual((self.second, 'ab' * 32), (self.writes[0]['commit'], self.writes[0]['base_commit']))

    def test_nonmember_refused(self):
        code, _, _ = self.carry('--head', self.second)
        self.assertNotEqual(0, code, 'a nonmember head must be refused')
        self.assertEqual([], self.writes)

    def test_HEAD_is_a_candidate(self):
        self.bundle('HEAD')
        code, _, err = self.carry()
        self.assertEqual(0, code, err)
        self.assertEqual(self.second, self.writes[0]['commit'])

    def test_tags_are_excluded_even_for_an_explicit_head(self):
        self.git('tag', 'fixture-tag', self.second)
        self.bundle('refs/tags/fixture-tag')
        code, _, err = self.carry()
        self.assertNotEqual(0, code)
        self.assertIn('refs/tags/fixture-tag', err)
        self.bundle('first', 'refs/tags/fixture-tag')
        self.assertNotEqual(0, self.carry('--head', self.second)[0])
        self.assertEqual([], self.writes)

    def test_empty_unreadable_and_no_candidate(self):
        for data in (b'', b'not a bundle', b'# v2 git bundle\ninvalid\n', b'# v2 git bundle\n\n'):
            with self.subTest(data=data):
                self.path.write_bytes(data)
                self.assertNotEqual(0, self.carry()[0])
        self.path.unlink()
        self.assertNotEqual(0, self.carry()[0])
        self.assertEqual([], self.reads)
        self.assertEqual([], self.writes)

    def test_lane(self):
        code, _, err = self.carry('--lane', 'builder')
        self.assertEqual(0, code, err)
        self.assertEqual({'lane': 'builder'}, self.writes[0].get('carried_for'), 'lane form must send carried_for')

    def test_no_lane(self):
        code, _, err = self.carry()
        self.assertEqual(0, code, err)
        self.assertNotIn('carried_for', self.writes[0], 'plain form must omit carried_for')

    def test_server_lane_refusal(self):
        self.prior()
        self.state['contribution']['carried_for'] = {'lane': 'builder'}
        def apply_rules(payload):
            try:
                rw.carried_rules(payload, 'ops', {}, self.state, ['ops'], {}, True, True, {})
            except rw.CoordinatorRuleRefusal as ex:
                return dict(returncode=2, stderr=str(ex), stdout='')
        self.write_effect = apply_rules
        code, _, err = self.carry()
        self.assertNotEqual(0, code)
        self.assertIn('this task is carried for lane builder', err)
        self.assertEqual(1, len(self.writes))

    def test_integrated_follows(self):
        self.prior('awaiting-integration')
        self.state.update(review_state='integrated', approval_move={'source': 'approval'})
        code, _, err = self.carry()
        self.assertEqual(0, code, err)
        p = self.writes[0]
        self.assertEqual((None, 'contrib-07'), (p['supersedes'], p.get('follows')),
                         'integrated prior must be followed with null supersedes')
        self.assertEqual('record-008', p['previous'])

    def test_ordinary_prior_and_repository(self):
        self.prior()
        for explicit, expected in ((False, 'earlier/repo'), (True, 'fixture/repo')):
            code, _, err = self.carry(repository=explicit)
            self.assertEqual(0, code, err)
            p = self.writes[-1]
            self.assertEqual(('contrib-07', 'record-008', expected), (p['supersedes'], p['previous'], p['repository']))
            self.assertNotIn('follows', p)
        self.assertNotEqual(self.writes[0]['operation_id'], self.writes[1]['operation_id'])

    def test_missing_repository(self):
        code, _, err = self.carry(repository=False)
        self.assertNotEqual(0, code)
        self.assertIn('supply --repository', err)
        self.assertEqual([], self.writes)

    def test_approval_requires_explicit_supersession(self):
        for state in ('awaiting-integration', 'held'):
            with self.subTest(state=state):
                self.prior(state)
                self.state['approval_move'] = {'source': 'approval'}
                self.writes.clear()
                code, _, err = self.carry()
                self.assertNotEqual(0, code, 'standing approval must be refused without the flag')
                self.assertIn('reset', err)
                self.assertEqual([], self.writes)
                code, _, err = self.carry('--supersede-approved')
                self.assertEqual(0, code, err)
                self.assertEqual('contrib-07', self.writes[0]['supersedes'])
                self.assertNotIn('follows', self.writes[0])

    def test_stale_previous_is_reported_once(self):
        # r3 (OR-5): a real transport carries the endpoint's refusal as text, return code 2
        # (endpoint.py serializes the exception), never as a raised StaleReviewPrevious.
        self.prior()
        def stale(payload):
            ex = rw.StaleReviewPrevious('task-1', payload['previous'], 'later', 'changes-requested')
            return dict(returncode=2, stdout='', stderr=f'StaleReviewPrevious: {ex}\n')
        self.write_effect = stale
        code, _, err = self.carry()
        self.assertEqual(1, len(self.writes), 'a stale previous must make exactly one write attempt, never a retry')
        self.assertEqual(1, len(self.reads), 'a stale previous must not re-read on its own')
        self.assertNotEqual(0, code, 'a stale previous must fail the command')
        self.assertIn('later', err)
        self.assertIn('"code":"stale-previous"', err, "the endpoint's detail line must be shown")
        self.assertIn('Read review task-1 again and decide the relation afresh.', err)

    def test_endpoint_stale_response(self):
        ex = rw.StaleReviewPrevious('task-1', None, 'another', 'awaiting-review')
        self.write_effect = lambda payload: dict(returncode=2, stdout='', stderr=f'StaleReviewPrevious: {ex}\n')
        code, _, err = self.carry()
        self.assertNotEqual(0, code)
        self.assertIn('review task-1', err)
        self.assertEqual(1, len(self.writes), "the endpoint's stale answer must make exactly one write attempt")

    def test_uncertain_write_replays_identical_payload_once(self):
        def first_receipt_lost(payload):
            if len(self.writes) == 1:
                raise client.UncertainResponse('lost receipt')
        self.write_effect = first_receipt_lost
        code, _, err = self.carry()
        self.assertEqual(0, code, err)
        self.assertEqual(2, len(self.writes))
        self.assertEqual(self.writes[0], self.writes[1])
        self.assertEqual(1, len(self.reads))

    def test_second_uncertain_receipt_stops(self):
        self.write_effect = lambda payload: dict(returncode=124, stdout='', stderr='mutation outcome may be uncertain')
        code, _, err = self.carry()
        self.assertNotEqual(0, code)
        self.assertIn('uncertain', err)
        self.assertEqual(2, len(self.writes))
        self.assertEqual(self.writes[0], self.writes[1])

    def test_invalid_ids_before_any_read(self):
        with patch.object(os, 'open', side_effect=AssertionError('invalid id opened the bundle')), \
                patch.object(Path, 'read_text', side_effect=AssertionError('invalid id read the config')):
            for bad in (self.first[:12], self.first + '\n', ' ' + self.first, 'x' * 40):
                for field in ('--head', '--base'):
                    with self.subTest(field=field, bad=bad):
                        args = (field, bad) if field == '--head' else ()
                        code, _, _ = self.carry(*args, base=bad if field == '--base' else None)
                        self.assertEqual(2, code)
        self.assertEqual([], self.reads)
        self.assertEqual([], self.writes)

    def test_private_copy_survives_path_swap(self):
        original = self.path.read_bytes()
        other = self.root / 'replacement.bundle'
        self.git('bundle', 'create', str(other), 'second')
        real_run = subprocess.run
        def swap(argv, **kwargs):
            if POSIX:
                other.replace(self.path)
            else:
                # Windows refuses a rename over a file the observer still holds open (WinError 5).
                # It allows a rewrite in place, which changes PATH's bytes just the same.
                self.path.write_bytes(other.read_bytes())
            return real_run(argv, **kwargs)
        with patch.object(subprocess, 'run', side_effect=swap):
            code, _, err = self.carry()
        self.assertEqual(0, code, err)
        p = self.writes[0]
        self.assertEqual(self.first, p['commit'], 'head must come from the hashed private copy after path replacement')
        self.assertEqual(hashlib.sha256(original).hexdigest(), p['delivery']['sha256'])
        self.assertNotEqual(original, self.path.read_bytes())

    def test_git_is_offline_private_and_option_terminated(self):
        run = subprocess.run
        copies = []
        def inspect(argv, **kwargs):
            i = argv.index('list-heads')
            self.assertEqual(['--'], argv[i+1:-1], 'list-heads needs -- before the private path')
            copy = Path(argv[-1])
            copies.append(copy)
            self.assertNotEqual(self.path, copy)
            if POSIX:  # r2 (S1-02): Windows reports no POSIX permission bits.
                self.assertEqual(0o700, stat.S_IMODE(copy.parent.stat().st_mode))
            self.assertEqual(self.path.read_bytes(), copy.read_bytes())
            self.assertIn('--no-optional-locks', argv[:i])
            self.assertIn('env', kwargs, 'list-heads must run with its own environment')
            # Only the GIT_* part of the environment, so a failure names no unrelated host setting.
            env = {k: v for k, v in (kwargs['env'] or {}).items() if k.startswith('GIT_')}
            # r3 (OR-11, X6): every inherited GIT_* name is scrubbed, not GIT_DIR alone.
            for name in sorted(inherited):
                self.assertNotIn(name, env, 'inherited %s must be scrubbed' % name)
            # r3 (OR-11, X8): membership before lookup, so a missing setting FAILs rather than ERRORs.
            for key, expected in (('GIT_CONFIG_NOSYSTEM', '1'), ('GIT_CONFIG_GLOBAL', os.devnull),
                                  ('GIT_ALLOW_PROTOCOL', ''), ('GIT_NO_LAZY_FETCH', '1')):
                self.assertIn(key, env, 'list-heads must run with %s set' % key)
                self.assertEqual(expected, env[key], 'list-heads must run with %s=%s' % (key, expected))
            # r3 (OR-11, X9).
            self.assertIn('timeout', sorted(kwargs), 'list-heads must run with a timeout')
            self.assertGreater(kwargs['timeout'], 0)
            return run(argv, **kwargs)
        inherited = dict(GIT_DIR='inherited-bogus', GIT_WORK_TREE='inherited-bogus', GIT_INDEX_FILE='inherited-bogus',
                         GIT_OBJECT_DIRECTORY='inherited-bogus', GIT_ALTERNATE_OBJECT_DIRECTORIES='inherited-bogus',
                         GIT_NAMESPACE='inherited', GIT_CONFIG_COUNT='1', GIT_CONFIG_KEY_0='core.hooksPath',
                         GIT_CONFIG_VALUE_0='hooks')
        with patch.dict(os.environ, inherited), patch.object(subprocess, 'run', side_effect=inspect):
            code, _, err = self.carry()
        self.assertEqual(0, code, err)
        self.assertEqual(1, len(copies))
        self.assertFalse(copies[0].parent.exists())

    def test_fifo_refused_within_five_seconds(self):
        if not hasattr(os, 'mkfifo'):  # r2 (S1-02): no FIFOs on Windows.
            self.skipTest('this platform has no FIFOs (os.mkfifo)')
        self.path.unlink()
        os.mkfifo(self.path)
        program = ('import client, sys\n'
                   'try: client.observe_bundle_private(sys.argv[1], None)\n'
                   'except ValueError as ex: print(ex); sys.exit(2)\n')
        try:
            done = subprocess.run([sys.executable, '-c', program, str(self.path)], timeout=5,
                                  text=True, capture_output=True)
        except subprocess.TimeoutExpired:
            self.fail('opening a FIFO must return within five seconds')
        self.assertEqual(2, done.returncode, done.stderr)
        self.assertIn('regular file', done.stdout)

    def test_local_count_at_the_cap(self):
        size = self.path.stat().st_size
        with patch.object(client, 'BUNDLE_MAX_BYTES', size):
            observed = client.observe_bundle_private(self.path)
        self.assertEqual(size, observed['bytes'], 'local byte count must equal the exact size of the copied bundle')

    def test_growth_beyond_cap_during_copy(self):
        limit = self.path.stat().st_size
        real_fstat = os.fstat
        def grow(fd):
            info = real_fstat(fd)
            with self.path.open('ab') as stream:
                stream.write(b'extra')
            return info
        with patch.object(client, 'BUNDLE_MAX_BYTES', limit), patch.object(os, 'fstat', side_effect=grow):
            with self.assertRaisesRegex(ValueError, 'limit', msg='growth beyond the byte cap must be refused'):
                client.observe_bundle_private(self.path, lambda argv: '')

    def test_failed_listing_cleans_private_directory(self):
        copies = []
        def fail(argv):
            copies.append(Path(argv[-1]))
            raise ValueError('fixture git refused')
        try:
            obs = client.observe_bundle_private(self.path, fail)
        except ValueError as ex:
            self.assertIn('fixture git refused', str(ex))
        else:
            self.assertIn('fixture git refused', obs['heads_error'])
        self.assertEqual(1, len(copies))
        self.assertFalse(copies[0].parent.exists(), 'failed listing must remove the private copy and directory')

    def test_fsync_failure_cleans_partial_copy(self):
        with tempfile.TemporaryDirectory() as scratch, patch.object(tempfile, 'tempdir', scratch), \
                patch.object(os, 'fsync', side_effect=OSError('fixture disk error')):
            with self.assertRaises((OSError, ValueError)):
                client.observe_bundle_private(self.path, lambda argv: '')
            self.assertEqual([], os.listdir(scratch), 'copy failure must remove the partial private copy and directory')

    # --- r2 (kittrial-5bb.750 slice 1). S1-01: server output that can carry record or comment text is parsed through the guard.

    def test_inlined_guard_agrees_with_record_json(self):
        guard = getattr(client, 'guarded_json_loads', None)
        self.assertIsNotNone(guard, 'client nesting guard (kittrial-5bb.750 r2)')
        n = record_json.NESTING_MAX
        texts = ['{"a": [1, {"b": null}]}', '[' * n + ']' * n, '[' * (n + 1) + ']' * (n + 1),
                 '{"a":' * (n + 1) + '1' + '}' * (n + 1), '"' + '[' * 200 + '"',
                 '["\\"' + '[' * 200 + '"]', '["\\\\", ' + '[' * (n + 1) + ']' * (n + 1) + ']',
                 '[' * (n + 1), 'not json', '', json.dumps(nested(n)), json.dumps(nested(n + 1)),
                 # r3 (Codex F1): 80 sibling empty arrays, 81 openers but depth 2.
                 '[' + ', '.join(['[]'] * 80) + ']',
                 # r3 (agy S1R2-01, MISS-BYTES): bytes and bytearray are scanned too.
                 b'[' * n + b']' * n, b'[' * (n + 1) + b']' * (n + 1),
                 bytearray(b'[' * (n + 1) + b']' * (n + 1)), json.dumps(nested(n + 1)).encode('utf-8')]
        def outcome(parse, text):
            try:
                return 'value', parse(text)
            except ValueError as ex:
                return 'refused', str(ex) if isinstance(ex, record_json.NestingError) or 'nested' in str(ex) else ''
        for text in texts:
            with self.subTest(kind=type(text).__name__, text=text[:40]):
                self.assertEqual(outcome(record_json.loads, text), outcome(guard, text),
                                 'the inlined guard must answer as record_json.loads does')
        with patch.object(json, 'loads', side_effect=RecursionError('deep')):
            with self.assertRaisesRegex(ValueError, 'nested too deeply',
                                        msg='a RecursionError from the parser must be the same refusal'):
                guard('[]')

    def test_review_read_is_parsed_through_the_guard(self):
        self.state['note'] = nested(record_json.NESTING_MAX + 1)
        code, _, err = self.carry()
        self.assertNotEqual(0, code, 'a review read nested past the guard must be refused')
        self.assertIn('nested too deeply', err)
        self.assertEqual(1, len(self.reads))
        self.assertEqual([], self.writes)

    def test_receipt_is_parsed_through_the_guard(self):
        receipt = json.dumps({'comment_id': 'written-1', 'note': nested(record_json.NESTING_MAX + 1)})
        self.write_effect = lambda payload: dict(returncode=0, stdout=receipt, stderr='')
        code, out, err = self.carry()
        self.assertNotEqual(0, code, 'a receipt nested past the guard must not be taken as success')
        self.assertNotIn('written-1', out)
        self.assertIn('no comment id', err)
        # A receipt that does not parse is an uncertain outcome: one replay, same payload.
        self.assertEqual(2, len(self.writes))
        self.assertEqual(self.writes[0], self.writes[1])

    # --- S1-03: each safety check is pinned by an assertion (agy F1).

    def symlink_or_skip(self, link, target):
        try:
            os.symlink(target, link)
        except (OSError, NotImplementedError, AttributeError) as ex:
            self.skipTest('cannot create a symlink here: %s' % ex)

    def test_symlinked_bundle_is_refused(self):
        link = self.root / 'link.bundle'
        self.symlink_or_skip(link, self.path)
        code, _, err = self.carry(path=link)
        self.assertNotEqual(0, code, 'a symlinked bundle path must be refused')
        self.assertIn('must not be a symlink', err)
        self.assertEqual([], self.reads)
        self.assertEqual([], self.writes)

    def test_link_that_appears_after_the_check_is_not_followed(self):
        if not getattr(os, 'O_NOFOLLOW', 0):
            self.skipTest('this platform has no O_NOFOLLOW')
        link = self.root / 'link.bundle'
        self.symlink_or_skip(link, self.path)
        listed = []
        # The race: PATH was not a link when checked, and is one when opened.
        with patch.object(os.path, 'islink', return_value=False):
            with self.assertRaisesRegex(ValueError, 'not a readable file',
                                        msg='O_NOFOLLOW must refuse a link that appears after the check'):
                client.observe_bundle_private(str(link), lambda argv: listed.append(argv) or '')
        self.assertEqual([], listed, 'a link target must never be copied or listed')

    def test_list_heads_argv_and_environment_are_hardened(self):
        run = subprocess.run
        calls = []
        cwds = []
        def record(argv, **kwargs):
            # Only the GIT_* part of the environment, so a failure names no unrelated host setting.
            calls.append((list(argv), {k: v for k, v in (kwargs.get('env') or {}).items() if k.startswith('GIT_')}))
            cwds.append(kwargs.get('cwd'))
            return run(argv, **kwargs)
        hostile = dict(GIT_CONFIG_PARAMETERS="'core.hookspath'='hooks'", GIT_TERMINAL_PROMPT='1',
                       GIT_CEILING_DIRECTORIES='', GIT_PROTOCOL_FROM_USER='1')
        with patch.dict(os.environ, hostile), patch.object(subprocess, 'run', side_effect=record):
            code, _, err = self.carry()
        self.assertEqual(0, code, err)
        self.assertEqual(1, len(calls))
        argv, env = calls[0]
        self.assertIn('bundle', argv)
        options = argv[:argv.index('bundle')]
        self.assertIn('--literal-pathspecs', options, 'list-heads must run with --literal-pathspecs')
        for setting in ('core.fsmonitor=false', 'core.hooksPath=' + os.devnull, 'protocol.allow=never',
                        'diff.external='):
            with self.subTest(setting=setting):
                self.assertIn(setting, options, 'list-heads must run with -c %s' % setting)
                self.assertEqual('-c', options[options.index(setting) - 1], 'list-heads must run with -c %s' % setting)
        private = Path(argv[-1]).parent
        for key, expected in (('GIT_TERMINAL_PROMPT', '0'), ('GIT_PROTOCOL_FROM_USER', '0'),
                              ('GIT_CEILING_DIRECTORIES', str(private.parent))):
            with self.subTest(key=key):
                self.assertIn(key, env, 'list-heads must run with %s set' % key)
                self.assertEqual(expected, env[key], 'list-heads must run with %s=%s' % (key, expected))
        self.assertNotIn('GIT_CONFIG_PARAMETERS', env, 'inherited git configuration must be scrubbed')
        # r3 (agy S1R2-01, MISS-CWD): git runs inside the private directory, not the caller's.
        self.assertIsNotNone(cwds[0], 'list-heads must run with cwd set to the private directory')
        self.assertEqual(private, Path(cwds[0]), 'list-heads must run with cwd set to the private directory')

    def test_copy_whose_size_differs_from_the_count_is_refused(self):
        real_fsync = os.fsync
        def lose_the_copy(fd):
            os.ftruncate(fd, 0)
            real_fsync(fd)
        listed = []
        with patch.object(os, 'fsync', side_effect=lose_the_copy):
            with self.assertRaisesRegex(ValueError, 'differs from the byte count',
                                        msg='a copy whose size differs from the count must be refused'):
                client.observe_bundle_private(self.path, lambda argv: listed.append(argv) or '')
        self.assertEqual([], listed, 'git must not list a copy whose size differs from the count')

    def test_oversize_file_is_refused_before_any_copy(self):
        made = []
        real = tempfile.TemporaryDirectory
        def counted(*args, **kwargs):
            made.append(args)
            return real(*args, **kwargs)
        with patch.object(client, 'BUNDLE_MAX_BYTES', self.path.stat().st_size - 1), \
                patch.object(tempfile, 'TemporaryDirectory', side_effect=counted):
            with self.assertRaisesRegex(ValueError, 'limit'):
                client.observe_bundle_private(self.path, lambda argv: '')
        self.assertEqual(0, len(made), 'an oversize file must be refused before a private directory is made')

    # --- r3 (kittrial-5bb.750 slice 1, 750s1-rc-r2).

    def test_growth_of_several_blocks_stops_reading_at_the_cap(self):
        # MUST 1 (OR-3, X15): the cap holds during the copy. The file gains several whole blocks
        # after the size check, so a cap checked only after the copy would read all of them.
        limit = self.path.stat().st_size
        growth = 3 * client.BUNDLE_BLOCK_BYTES + 7
        real_fstat, real_fdopen, real_sha256 = os.fstat, os.fdopen, hashlib.sha256
        grown, read, hashed = [], [], []
        def grow(fd):
            info = real_fstat(fd)
            if not grown:
                with self.path.open('ab') as stream:
                    stream.write(b'x' * growth)
                grown.append(growth)
            return info
        class CountedSource:
            def __init__(self, stream):
                self.stream = stream
            def __enter__(self):
                self.stream.__enter__()
                return self
            def __exit__(self, *exc):
                return self.stream.__exit__(*exc)
            def readline(self, *args):
                data = self.stream.readline(*args)
                read.append(len(data))
                return data
            def read(self, *args):
                data = self.stream.read(*args)
                read.append(len(data))
                return data
        class CountedDigest:
            def __init__(self, *args):
                self.inner = real_sha256(*args)
            def update(self, data):
                hashed.append(len(data))
                self.inner.update(data)
            def hexdigest(self):
                return self.inner.hexdigest()
        with patch.object(client, 'BUNDLE_MAX_BYTES', limit), patch.object(os, 'fstat', side_effect=grow), \
                patch.object(os, 'fdopen', side_effect=lambda *a, **k: CountedSource(real_fdopen(*a, **k))), \
                patch.object(hashlib, 'sha256', CountedDigest):
            with self.assertRaisesRegex(ValueError, 'limit', msg='growth beyond the byte cap must be refused'):
                client.observe_bundle_private(self.path, lambda argv: '')
        self.assertEqual([growth], grown)
        self.assertLessEqual(sum(read), limit + 1, 'at most cap+1 bytes may be read from a growing source')
        self.assertLessEqual(sum(hashed), limit, 'no byte past the cap may be hashed or written to the copy')

    def test_remote_tracking_refs_are_not_candidates(self):
        # OR-11 (X10): the candidates are HEAD and refs/heads/* only.
        self.git('update-ref', 'refs/remotes/origin/other', self.second)
        self.bundle('refs/remotes/origin/other')
        code, _, err = self.carry()
        self.assertNotEqual(0, code, 'a bundle with only a remote-tracking ref has no candidate')
        self.assertIn('refs/remotes/origin/other', err)
        self.bundle('first', 'refs/remotes/origin/other')
        code, _, err = self.carry()
        self.assertEqual(0, code, 'a remote-tracking ref must not make the one branch head ambiguous: ' + err)
        self.assertEqual(self.first, self.writes[0]['commit'])
        self.assertNotEqual(0, self.carry('--head', self.second)[0], 'a remote-tracking ref is not a choosable head')
        self.assertEqual(1, len(self.writes))

    def test_private_copy_is_made_under_tmpdir(self):
        # OR-11 (X14): the private directory is made under TMPDIR, not beside the delivered file.
        copies = []
        with tempfile.TemporaryDirectory() as scratch, patch.object(tempfile, 'tempdir', scratch):
            client.observe_bundle_private(self.path, lambda argv: copies.append(Path(argv[-1])) or '')
            expected = Path(scratch).resolve()
        self.assertEqual(1, len(copies))
        self.assertEqual(expected, copies[0].parent.parent.resolve(), 'the private copy must be made under TMPDIR')

    def test_signal_handlers_are_installed_only_for_the_observation(self):
        # SHOULD 3 (OR-6): SIGTERM (and SIGHUP where it exists) become an exception while the copy
        # and git run, a signal the caller ignores stays ignored, and both are restored afterwards.
        hup = getattr(signal, 'SIGHUP', None)
        # Start from the default action, as a shell-started client does, and restore the runner's own.
        self.addCleanup(signal.signal, signal.SIGTERM, signal.signal(signal.SIGTERM, signal.SIG_DFL))
        before_term = signal.SIG_DFL
        if hup is not None:
            previous_hup = signal.signal(hup, signal.SIG_IGN)
            self.addCleanup(signal.signal, hup, previous_hup)
        seen = []
        def record(argv):
            seen.append((signal.getsignal(signal.SIGTERM), signal.getsignal(hup) if hup is not None else None))
            return client._private_bundle_git(argv)
        real = client.observe_bundle_private
        with patch.object(client, 'observe_bundle_private', side_effect=lambda path: real(path, record)):
            code, _, err = self.carry()
        self.assertEqual(0, code, err)
        self.assertEqual(1, len(seen))
        term, hup_during = seen[0]
        self.assertTrue(callable(term), 'SIGTERM must raise an exception during the observation')
        if hup is not None:
            self.assertEqual(signal.SIG_IGN, hup_during, 'an ignored SIGHUP (nohup) must stay ignored')
            self.assertEqual(signal.SIG_IGN, signal.getsignal(hup), 'SIGHUP must be restored after the observation')
        self.assertEqual(before_term, signal.getsignal(signal.SIGTERM), 'SIGTERM must be restored after the observation')

    def test_sigterm_and_sighup_remove_the_private_copy_and_the_git_child(self):
        # SHOULD 3 (OR-6): a held fake git; the real client is signalled while its copy exists.
        if not POSIX or not hasattr(signal, 'SIGHUP'):
            self.skipTest('POSIX signals and a shell-script git are needed')
        fake = self.root / 'fakebin'
        fake.mkdir()
        for signum in (signal.SIGTERM, signal.SIGHUP):
            with self.subTest(signal=signum.name):
                scratch = self.root / ('tmp-' + signum.name)
                scratch.mkdir()
                marker = self.root / ('git-' + signum.name)
                git = fake / 'git'
                git.write_text('#!/bin/sh\nprintf "%%s\\n" "$$" "$@" > "%s.part"\nmv "%s.part" "%s"\nexec sleep 30\n'
                               % (marker, marker, marker))
                git.chmod(0o755)
                env = dict(os.environ, PATH=str(fake) + os.pathsep + os.environ.get('PATH', ''), TMPDIR=str(scratch))
                proc = subprocess.Popen(
                    [sys.executable, client.__file__, '--config', str(self.config), '--project', 'proj', '--actor',
                     'ops', 'review', 'carry', 'task-1', '--bundle', str(self.path), '--base', self.first,
                     '--summary', 'fixture change', '--repository', 'fixture/repo'],
                    env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                self.addCleanup(lambda p=proc: p.poll() is None and (p.kill(), p.wait()))
                deadline = time.monotonic() + 15
                while not marker.exists():
                    if proc.poll() is not None:
                        self.fail('carry ended before git listed the copy: %s' % proc.communicate()[1])
                    if time.monotonic() > deadline:
                        self.fail('the fake git never started')
                    time.sleep(0.02)
                lines = marker.read_text().splitlines()
                pid, copy = int(lines[0]), Path(lines[-1])
                self.addCleanup(self.kill_quietly, pid)
                self.assertTrue(copy.exists(), 'the private copy exists while git runs')
                proc.send_signal(signum)
                try:
                    out, err = proc.communicate(timeout=15)
                except subprocess.TimeoutExpired:
                    self.fail('carry must stop promptly on %s' % signum.name)
                self.assertEqual([], os.listdir(scratch), '%s must remove the private copy and directory' % signum.name)
                self.assertFalse(self.alive(pid), 'the git child must not outlive carry after %s' % signum.name)
                self.assertEqual(128 + signum, proc.returncode, '%s must end carry with status 128+N' % signum.name)
                self.assertEqual('', out)
                self.assertIn('signal', err)

    @staticmethod
    def alive(pid):
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return False
            time.sleep(0.05)
        return True

    @staticmethod
    def kill_quietly(pid):
        try:
            os.kill(pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass

    def test_receipt_warnings_are_printed_on_stderr(self):
        # SHOULD 4 (QB = YES): the receipt's warnings reach the caller on stderr; stdout stays `id head`.
        warnings = ['1 item of request r-1 is still open (i1): a new revision does not answer them',
                    'second \x1b[31mwarning']
        receipt = json.dumps({'comment_id': 'written-1', 'open_items_total': 1, 'warnings': warnings})
        self.write_effect = lambda payload: dict(returncode=0, stdout=receipt, stderr='')
        code, out, err = self.carry()
        self.assertEqual(0, code, err)
        self.assertEqual('written-1 %s\n' % self.first, out, 'stdout must stay `id head`')
        self.assertIn('warning: ' + warnings[0], err, "the receipt's warnings must be printed on stderr")
        self.assertIn('warning: second \\x1b[31mwarning', err, 'a warning is server text and is escaped')
        self.assertNotIn('\x1b', err)
        self.assertEqual(1, len(self.writes))

    def test_receipt_without_warnings_prints_nothing_on_stderr(self):
        for receipt in ({'comment_id': 'written-1'}, {'comment_id': 'written-1', 'warnings': []},
                        {'comment_id': 'written-1', 'warnings': 'not a list'}):
            with self.subTest(receipt=receipt):
                self.write_effect = lambda payload, r=receipt: dict(returncode=0, stdout=json.dumps(r), stderr='')
                code, out, err = self.carry()
                self.assertEqual(0, code, err)
                self.assertEqual('written-1 %s\n' % self.first, out)
                self.assertEqual('', err)

    def test_refusal_names_only_the_first_refs_and_the_count(self):
        # NIT 7 (OR-10): the ref and candidate lists in a refusal are bounded.
        shown = getattr(client, 'CARRY_REFS_SHOWN', 10)
        tags = [{'commit': self.first, 'ref': 'refs/tags/t%04d' % i} for i in range(1000)]
        observation = dict(heads=tags, heads_error=None)
        with self.assertRaises(ValueError) as caught:
            client._carry_head(observation, None)
        text = str(caught.exception)
        self.assertIn('refs/tags/t0000', text)
        self.assertIn('refs/tags/t%04d' % (shown - 1), text)
        self.assertNotIn('refs/tags/t%04d' % shown, text, 'only the first %d refs are named' % shown)
        self.assertIn('1000', text, 'the refusal must give the number of refs')
        self.assertLess(len(text), 2000, 'the refusal text must be bounded')
        heads = [{'commit': '%040x' % i, 'ref': 'refs/heads/b%04d' % i} for i in range(1, 1001)]
        with self.assertRaises(ValueError) as caught:
            client._carry_head(dict(heads=heads, heads_error=None), None)
        text = str(caught.exception)
        self.assertIn('--head', text)
        self.assertIn('1000', text, 'the ambiguity refusal must give the number of candidates')
        self.assertLess(len(text), 2000, 'the ambiguity refusal must be bounded')

    def test_invalid_actor_is_refused_before_the_copy(self):
        # NIT 8 (OR-13).
        args = ['client.py', '--config', str(self.config), '--project', 'proj', '--actor', 'not an actor', 'review',
                'carry', 'task-1', '--bundle', str(self.path), '--base', self.first, '--summary', 'x']
        opened = []
        def observe(*a):
            opened.append(a)
            raise ValueError('fixture: the bundle was copied')
        out, err = io.StringIO(), io.StringIO()
        with patch.object(sys, 'argv', args), patch.object(client, '_send', side_effect=self.transport), \
                patch.object(client, 'observe_bundle_private', side_effect=observe), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = client.main()
        self.assertEqual([], opened, 'an invalid --actor must be refused before the bundle is copied')
        self.assertEqual(1, code)
        self.assertIn('actor', err.getvalue())
        self.assertEqual([], self.reads)

    def test_review_help_names_review_carry(self):
        # NIT 9 (OR-14): the usage line stays the endpoint's; the help also names `review carry`.
        text = client.contributor_command_help('review')
        self.assertEqual('usage: review TASK [--rounds | --file payload.json]', text.splitlines()[0])
        self.assertIn('review carry TASK --bundle', text, '`review --help` must name `review carry`')

    def test_docs_name_the_follow_on_base_and_an_absolute_bundle_path(self):
        # NIT 9 (OR-14) and QC: docs/REVIEWS.md's carry section.
        docs = (Path(client.__file__).resolve().parent / 'docs' / 'REVIEWS.md').read_text(encoding='utf-8')
        start = docs.index('## Structured contribution delivery')
        section = docs[start:docs.index('Read `b review example-task`', start)]
        self.assertIn('absolute', section, 'the docs must ask for an absolute --bundle path')
        self.assertIn('prior integration commit', section, 'the docs must give the --base rule for follows')
