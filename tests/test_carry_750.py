"""Slice 1 of kittrial-5bb.750. Real fixture bundles, with only the review transport faked."""
import contextlib
import hashlib
import io
import json
import os
import stat
import subprocess
import sys
import tempfile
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
        self.prior()
        def stale(payload):
            raise rw.StaleReviewPrevious('task-1', payload['previous'], 'later', 'changes-requested')
        self.write_effect = stale
        code, _, err = self.carry()
        self.assertEqual(1, len(self.writes), 'stale previous must make exactly one write attempt')
        self.assertEqual(1, len(self.reads))
        self.assertNotEqual(0, code)
        self.assertIn('later', err)
        self.assertIn('review task-1', err)
        self.assertIn('relation', err)

    def test_endpoint_stale_response(self):
        ex = rw.StaleReviewPrevious('task-1', None, 'another', 'awaiting-review')
        self.write_effect = lambda payload: dict(returncode=2, stdout='', stderr=f'StaleReviewPrevious: {ex}\n')
        code, _, err = self.carry()
        self.assertNotEqual(0, code)
        self.assertIn('review task-1', err)
        self.assertEqual(1, len(self.writes))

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
            env = kwargs['env']
            self.assertNotIn('GIT_DIR', env)
            self.assertEqual(('1', os.devnull, '', '1'),
                             tuple(env[k] for k in ('GIT_CONFIG_NOSYSTEM', 'GIT_CONFIG_GLOBAL',
                                                     'GIT_ALLOW_PROTOCOL', 'GIT_NO_LAZY_FETCH')))
            self.assertGreater(kwargs['timeout'], 0)
            return run(argv, **kwargs)
        with patch.dict(os.environ, GIT_DIR='inherited-bogus'), patch.object(subprocess, 'run', side_effect=inspect):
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
                 '[' * (n + 1), 'not json', '', json.dumps(nested(n)), json.dumps(nested(n + 1))]
        def outcome(parse, text):
            try:
                return 'value', parse(text)
            except ValueError as ex:
                return 'refused', str(ex) if isinstance(ex, record_json.NestingError) or 'nested' in str(ex) else ''
        for text in texts:
            with self.subTest(text=text[:40]):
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
        def record(argv, **kwargs):
            # Only the GIT_* part of the environment, so a failure names no unrelated host setting.
            calls.append((list(argv), {k: v for k, v in (kwargs.get('env') or {}).items() if k.startswith('GIT_')}))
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
