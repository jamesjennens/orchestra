"""kittrial-5bb.750 slice 2f: ``client.py premerge TASK --head COMMIT``, the approval step (M12, M45).

``premerge`` reads ``review TASK`` and uses only its ``merge_gate`` block; every refusal
exits 3 before any git runs (the git runner is instrumented: ``subprocess.run`` and
``Popen`` in the client count every call). Fail closed: a missing, null or non-object
block never approves, which is what an older server and the in-process backend give.

Slice 3 (from ``TestsWarningBase`` on): the ``tests/`` warning after an approval, on temporary
git repositories (M13-M15, M31, M38-M40, M51, M52). No test uses a network.

Fail first: ``client.premerge`` and ``client.premerge_decision`` are read with getattr and
asserted in setUp.
"""
import argparse
import errno
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

KIT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(KIT), str(KIT / 'tests')]
import client  # noqa: E402
import k750_support as k  # noqa: E402

MARK = '(kittrial-5bb.750)'
COMMIT_1, COMMIT_2 = k.COMMIT_1, k.COMMIT_2


class PremergeTests(unittest.TestCase):
    def setUp(self):
        self.premerge = getattr(client, 'premerge', None)
        self.decision = getattr(client, 'premerge_decision', None)
        self.assertIsNotNone(self.premerge, 'client.premerge is missing ' + MARK)
        self.assertIsNotNone(self.decision, 'client.premerge_decision is missing ' + MARK)
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.config = Path(directory.name) / 'client.json'
        self.config.write_text('{}')
        self.git = []

    def run_premerge(self, document, head, *extra, raw=None):
        """``(exit, stdout, stderr)`` with the review read answering ``document``."""
        stdout = raw if raw is not None else json.dumps(document)
        reply = {'returncode': 0, 'stdout': stdout, 'stderr': ''}
        cli = argparse.Namespace(config=str(self.config), project='pp', actor='coordinator/s', out=None)

        def count(*args, **kwargs):
            self.git.append(args)
            raise AssertionError('premerge ran a subprocess: %r' % (args,))
        with patch.object(client, 'request', return_value=reply) as read, \
                patch.object(client.subprocess, 'run', count), patch.object(client.subprocess, 'Popen', count), \
                patch('sys.stdout', new_callable=io.StringIO) as out, patch('sys.stderr', new_callable=io.StringIO) as err:
            code = self.premerge(['pp-task', '--head', head, *extra], cli)
        self.read = read
        return code, out.getvalue(), err.getvalue()

    def block(self, review):
        import merge_gate
        return merge_gate.read_block(review.issue, [k.OPERATOR], None)

    def approved(self):
        review = k.Review()
        contribution = review.contribute(COMMIT_1)
        review.approve(contribution)
        return review, contribution

    def test_approved_head_exits_zero(self):
        review, _ = self.approved()
        code, out, _ = self.run_premerge({'merge_gate': self.block(review)}, COMMIT_1)
        self.assertEqual(code, 0)
        self.assertIn(COMMIT_1, out)
        self.read.assert_called_once()
        self.assertEqual(self.read.call_args[0][3:5], (['pp-task'], 'review'))

    def test_mixed_case_head_of_the_approved_commit_exits_zero(self):
        review, _ = self.approved()
        self.assertEqual(self.run_premerge({'merge_gate': self.block(review)}, COMMIT_1.upper())[0], 0)

    def test_unapproved_head_exits_3_with_zero_git_calls(self):
        review, contribution = self.approved()
        review.contribute(COMMIT_2, supersedes=contribution)
        code, _out, err = self.run_premerge({'merge_gate': self.block(review)}, COMMIT_2)
        self.assertEqual(code, 3, 'premerge approved a refusal (M12) ' + MARK)
        self.assertIn('not-approved', err)
        self.assertEqual(self.git, [], 'premerge ran git before refusing (M12) ' + MARK)
        review, _ = self.approved()
        code, _out, err = self.run_premerge({'merge_gate': self.block(review)}, COMMIT_2)
        self.assertEqual(code, 3, 'premerge approved a wrong head (M12) ' + MARK)
        self.assertIn('is not the approved head', err)
        self.assertEqual(self.git, [])

    def test_closed_task_exits_3(self):
        """M45: a closed task with its approved head: task-closed, exit 3, no git."""
        review, _ = self.approved()
        review.issue['status'] = 'closed'
        block = self.block(review)
        self.assertEqual(block['approved_head'], COMMIT_1)
        code, _out, err = self.run_premerge({'merge_gate': block}, COMMIT_1)
        self.assertEqual(code, 3, 'premerge approved a closed task (M45) ' + MARK)
        self.assertIn('task-closed', err)
        self.assertEqual(self.git, [])

    def test_held_task_exits_3(self):
        review, contribution = self.approved()
        review.hold(contribution)
        code, _out, err = self.run_premerge({'merge_gate': self.block(review)}, COMMIT_1)
        self.assertEqual(code, 3)
        self.assertIn('held', err)

    def test_missing_null_or_non_object_block_exits_3(self):
        for label, document in (('older server', {'task': 'pp-task'}), ('null', {'merge_gate': None}),
                                ('list', {'merge_gate': [COMMIT_1]}), ('string', {'merge_gate': COMMIT_1})):
            with self.subTest(block=label):
                code, _out, err = self.run_premerge(document, COMMIT_1)
                self.assertEqual(code, 3, 'a missing block approved (M12) ' + MARK)
                self.assertIn('the server does not expose its merge-gate answer', err)
        self.assertEqual(self.git, [])

    def test_in_process_brief_through_the_reader_helper(self):
        """The in-process backend's brief carries merge_gate: null; the reader helper refuses it."""
        import http_service
        source = Path(http_service.__file__).read_text(encoding='utf-8')
        self.assertIn("review_block['merge_gate'] = None", source)
        self.assertEqual(self.decision(None, COMMIT_1)[0], 3)
        self.assertEqual(self.decision({'approved_head': COMMIT_1, 'refusal': None}, COMMIT_1)[0], 0)

    def test_bad_head_is_a_usage_error_with_no_read(self):
        for head in (COMMIT_1[:39], ' ' + COMMIT_1, 'g' * 40):
            with self.subTest(head=head):
                with patch('sys.stderr', new_callable=io.StringIO), \
                        patch.object(client, 'request', side_effect=AssertionError('read')):
                    with self.assertRaises(SystemExit) as caught:
                        self.premerge(['pp-task', '--head', head],
                                      argparse.Namespace(config=str(self.config), project='pp', actor='a', out=None))
                self.assertEqual(caught.exception.code, 2)

    def test_json_output(self):
        review, _ = self.approved()
        review.issue['status'] = 'closed'
        code, out, _ = self.run_premerge({'merge_gate': self.block(review)}, COMMIT_1, '--json')
        self.assertEqual(code, 3)
        answer = json.loads(out)
        self.assertEqual((answer['approved'], answer['refusal']['code']), (False, 'task-closed'))

    def test_each_f04_row_agrees_with_the_host_gate(self):
        import merge_gate
        rows = []
        r, c = self.approved(); c2 = r.contribute(COMMIT_2, supersedes=c); r.approve(c2); rows.append((r, COMMIT_2))
        r, c = self.approved(); rows.append((r, COMMIT_1))
        r, c = self.approved(); r.contribute(COMMIT_2, supersedes=c); rows.append((r, COMMIT_2))
        r, c = self.approved(); r.void_after_approval(c); rows.append((r, COMMIT_1))
        r, c = self.approved(); r.invite(c); rows.append((r, COMMIT_1))
        r, c = self.approved(); r.withdraw(c); rows.append((r, COMMIT_1))
        r, c = self.approved(); r.hold(c); rows.append((r, COMMIT_1))
        r, c = self.approved(); r.issue['status'] = 'closed'; rows.append((r, COMMIT_1))
        for index, (review, head) in enumerate(rows):
            with self.subTest(row=index):
                native = k.Native(review.rows)
                try:
                    merge_gate.decide(k.acquire_payload(head=head), 'ops', native, Path(tempfile.mkdtemp()),
                                      inputs=merge_gate.GateInputs(False, False, [k.OPERATOR], None))
                    gate = 0
                except Exception:  # noqa: BLE001 - any refusal
                    gate = 3
                self.assertEqual(self.run_premerge({'merge_gate': self.block(review)}, head)[0], gate)


class DispatchTests(unittest.TestCase):
    def test_main_dispatches_premerge_without_the_native_table(self):
        self.assertIsNotNone(getattr(client, 'premerge', None), 'client.premerge is missing ' + MARK)
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / 'c.json'
            config.write_text('{}')
            with patch.object(sys, 'argv', ['client.py', '--config', str(config), '--project', 'pp', '--actor', 'a/s',
                                            'premerge', 'pp-task', '--head', COMMIT_1]), \
                    patch.object(client, 'request', return_value={'returncode': 0, 'stdout': '{}', 'stderr': ''}), \
                    patch('sys.stderr', new_callable=io.StringIO) as err:
                self.assertEqual(client.main(), 3)
        self.assertIn('does not expose its merge-gate answer', err.getvalue())


# ============================================================================ slice 2 r2 (RC-750s2-r1)
CANARY = 'PRIVATE-CANARY-7f3e'


class PremergeR2Tests(unittest.TestCase):
    """RC items 2, 6, 7 and 12: fail-closed reading, the F04 client matrix, and no private echo."""

    def setUp(self):
        self.premerge = getattr(client, 'premerge', None)
        self.assertIsNotNone(self.premerge, 'client.premerge is missing ' + MARK)
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.config = Path(directory.name) / 'client.json'
        self.config.write_text('{}')
        self.git = []

    def run_reply(self, reply, head=COMMIT_1, *extra):
        """``(exit, stdout, stderr)`` for one raw review-read reply; a KeyError is a FAIL, not an error."""
        cli = argparse.Namespace(config=str(self.config), project='pp', actor='coordinator/s', out=None)

        def count(*args, **kwargs):
            self.git.append(args)
            raise AssertionError('premerge ran a subprocess: %r' % (args,))
        with patch.object(client, 'request', return_value=reply), \
                patch.object(client.subprocess, 'run', count), patch.object(client.subprocess, 'Popen', count), \
                patch('sys.stdout', new_callable=io.StringIO) as out, patch('sys.stderr', new_callable=io.StringIO) as err:
            try:
                code = self.premerge(['pp-task', '--head', head, *extra], cli)
            except (KeyError, TypeError, AttributeError) as error:
                self.fail('premerge raised %r instead of refusing with exit 3 %s' % (error, MARK))
        return code, out.getvalue(), err.getvalue()

    def run_block(self, block, head=COMMIT_1, *extra):
        return self.run_reply({'returncode': 0, 'stdout': json.dumps({'merge_gate': block}), 'stderr': ''},
                              head, *extra)

    # -- RC item 2 (C-R750S2-02) -------------------------------------------------------
    def test_incomplete_block_with_the_head_and_no_refusal_member_exits_3(self):
        for label, block in (('head only', {'approved_head': COMMIT_1}),
                             ('every member but refusal', {'approved_head': COMMIT_1, 'contribution': 'c1',
                                                           'premerge_requires_head': False})):
            for extra in ((), ('--json',)):
                with self.subTest(block=label, extra=extra):
                    code, out, err = self.run_block(block, COMMIT_1, *extra)
                    self.assertEqual(code, 3, 'an omitted refusal was read as clearance (C-R750S2-02) ' + MARK)
                    self.assertIn('the server does not expose its merge-gate answer', out + err)
        self.assertEqual(self.git, [])
        # Slice 3 (PM ruling 2026-12-24): zero git calls is asserted for the refusals above; an approval runs git.
        code, _out, _err = self.run_block({'approved_head': COMMIT_1, 'refusal': None})
        self.assertEqual(code, 0, 'the explicit-null control must approve')

    # -- RC item 12 -----------------------------------------------------------------
    def test_success_envelope_without_stdout_exits_3(self):
        for label, reply in (('no stdout', {'returncode': 0, 'stderr': ''}),
                             ('null stdout', {'returncode': 0, 'stdout': None, 'stderr': ''}),
                             ('number stdout', {'returncode': 0, 'stdout': 5, 'stderr': ''})):
            with self.subTest(reply=label):
                code, out, err = self.run_reply(reply)
                self.assertEqual(code, 3, 'a success envelope without stdout did not refuse (RC 12) ' + MARK)
                self.assertIn('the server does not expose its merge-gate answer', err)
                self.assertEqual(out, '')

    # -- RC item 7 (C-R750S2-07) -------------------------------------------------------
    def assert_clean(self, out, err, label):
        both = out + err
        self.assertNotIn(CANARY, both, 'premerge echoed private text (%s, C-R750S2-07) %s' % (label, MARK))
        self.assertNotIn('\x1b', both, 'premerge passed a raw terminal control (%s) %s' % (label, MARK))
        self.assertNotIn('\u202e', both, 'premerge passed a raw bidi control (%s) %s' % (label, MARK))

    def test_hostile_refusal_dict_is_never_echoed(self):
        hostile = (
            ('unknown code and its sentence', {'approved_head': None,
                                              'refusal': {'code': 'evil-' + CANARY, 'sentence': CANARY + ' sentence'}}),
            ('code not a string', {'approved_head': None, 'refusal': {'code': [CANARY], 'sentence': CANARY}}),
            ('known code, extra members', {'approved_head': None,
                                          'refusal': {'code': 'held', 'sentence': 'held: on hold', 'private': CANARY,
                                                      'nested': {'x': CANARY}}}),
            ('known code, sentence not a string', {'approved_head': None,
                                                  'refusal': {'code': 'held', 'sentence': {'x': CANARY}}}),
            ('refusal not an object', {'approved_head': None, 'refusal': CANARY}),
            ('approved head not hex', {'approved_head': CANARY, 'refusal': None}),
            ('approved head hex but wrong length', {'approved_head': 'a' * 39 + CANARY, 'refusal': None}),
            ('approved head with a control', {'approved_head': '\x1b[2J' + CANARY, 'refusal': None}),
        )
        for label, block in hostile:
            for extra in ((), ('--json',)):
                with self.subTest(block=label, extra=extra):
                    code, out, err = self.run_block(block, COMMIT_1, *extra)
                    self.assertEqual(code, 3)
                    self.assert_clean(out, err, label)
                    if extra:
                        answer = json.loads(out)
                        self.assertEqual(set(answer) - {'refusal'}, {'task', 'head', 'approved', 'message'})
                        if 'refusal' in answer:
                            self.assertEqual(set(answer['refusal']) - {'sentence'}, {'code'},
                                             'undocumented refusal members were emitted (C-R750S2-07) ' + MARK)
                            self.assertIn(answer['refusal']['code'], getattr(client, 'PREMERGE_REFUSAL_CODES', ()))
        self.assertEqual(self.git, [])

    def test_known_refusal_keeps_its_code_and_sentence(self):
        sentence = 'merge-acquire refused for pp-task: the task is closed (task-closed).'
        code, out, _err = self.run_block({'approved_head': COMMIT_1,
                                          'refusal': {'code': 'task-closed', 'sentence': sentence}}, COMMIT_1, '--json')
        self.assertEqual(code, 3)
        self.assertEqual(json.loads(out)['refusal'], {'code': 'task-closed', 'sentence': sentence})
        code, _out, err = self.run_block({'approved_head': COMMIT_1,
                                          'refusal': {'code': 'task-closed', 'sentence': sentence}})
        self.assertIn(sentence, err)
        self.assertIn('(task-closed)', err)

    def test_mismatching_hex_head_is_named(self):
        code, _out, err = self.run_block({'approved_head': COMMIT_2, 'refusal': None})
        self.assertEqual(code, 3)
        self.assertIn('approved: ' + COMMIT_2, err)

    def test_hostile_stderr_is_cut_and_escaped(self):
        stderr = ('Review read failed: not permitted\n' + CANARY + ' second line\n'
                  + '\x1b]0;' + CANARY + '\x07' + 'x' * 5000 + CANARY)
        for returncode in (1, 2):
            with self.subTest(returncode=returncode):
                code, out, err = self.run_reply({'returncode': returncode, 'stdout': '', 'stderr': stderr})
                self.assertEqual(code, 3)
                self.assert_clean(out, err, 'stderr')
                self.assertIn('Review read failed: not permitted', err)
                self.assertLessEqual(len(err), 400, 'the forwarded stderr is not cut (C-R750S2-07) ' + MARK)
        long_line = 'y' * 3000 + CANARY
        code, out, err = self.run_reply({'returncode': 1, 'stdout': '', 'stderr': long_line})
        self.assertEqual(code, 3)
        self.assert_clean(out, err, 'one long line')
        controls = 'denied \x1b[31m' + '\u202e' + 'tail'
        code, out, err = self.run_reply({'returncode': 1, 'stdout': '', 'stderr': controls})
        self.assert_clean(out, err, 'controls in the first line')
        self.assertIn('denied', err)

    def test_non_string_stderr_prints_the_fixed_message(self):
        code, out, err = self.run_reply({'returncode': 1, 'stdout': '', 'stderr': {'private': CANARY}})
        self.assertEqual(code, 3)
        self.assert_clean(out, err, 'non-string stderr')
        self.assertIn('review read failed', err.lower())

    # -- r3, RC r2 MUST 1 (C-R750S2-20): the two readers, one table -----------------------
    def test_both_readers_agree_on_every_approved_head(self):
        """Both readers accept only a canonical (lower-case 40/64 hex) approved_head, on one table."""
        import merge_gate
        import test_merge_gate_750 as gate_tests
        for label, approved, head, approves in gate_tests.APPROVED_HEAD_ROWS:
            with self.subTest(approved_head=label):
                self.git.clear()   # first, so that a row that failed leaves nothing to the next (A-R750S34-06)
                block = {'approved_head': approved, 'refusal': None}
                server = merge_gate.block_approves(block, head)
                code, out, err = self.run_block(block, head)
                self.assertEqual(code == 0, server, 'premerge and block_approves disagree on %r: premerge exit '
                                 '%d, block_approves %r (C-R750S2-20) %s' % (label, code, server, MARK))
                self.assertEqual(server, approves, 'block_approves is wrong on %r (C-R750S2-20) %s' % (label, MARK))
                self.assertEqual(code, 0 if approves else 3, 'premerge is wrong on %r (C-R750S2-20) %s'
                                 % (label, MARK))
                # Slice 3 (PM ruling 2026-12-24): a refusal runs no git; an approval does.
                if not approves:
                    self.assertEqual(self.git, [])

    # -- r3, RC r2 SHOULD 3 (C-R750S2-22): --json answers on stdout on every refusal ------------
    def test_json_answer_on_failed_reads(self):
        """With --json, a failed read still answers {task, head, approved: false, message} on stdout."""
        def raises(*args, **kwargs):
            raise RuntimeError('transport down\n' + CANARY)   # only the first line may be shown
        cases = (('transport error', dict(side_effect=raises)),
                 ('malformed envelope', dict(return_value=['not', 'an', 'envelope'])),
                 ('returncode not an int', dict(return_value={'returncode': '0', 'stdout': '{}'})),
                 ('nonzero read status', dict(return_value={'returncode': 1, 'stdout': '', 'stderr': 'no\n' + CANARY})))
        cli = argparse.Namespace(config=str(self.config), project='pp', actor='coordinator/s', out=None)
        for label, how in cases:
            with self.subTest(read=label):
                with patch.object(client, 'request', **how), patch('sys.stdout', new_callable=io.StringIO) as out, \
                        patch('sys.stderr', new_callable=io.StringIO) as err:
                    code = self.premerge(['pp-task', '--head', COMMIT_1.upper(), '--json'], cli)
                self.assertEqual(code, 3)
                try:
                    answer = json.loads(out.getvalue())
                except ValueError:
                    self.fail('--json gave no JSON answer on stdout for a failed read (%s, C-R750S2-22) %s: %r'
                              % (label, MARK, out.getvalue()))
                self.assertEqual(set(answer), {'task', 'head', 'approved', 'message'},
                                 'the failed-read answer is not the documented object (C-R750S2-22) ' + MARK)
                self.assertEqual((answer['task'], answer['head'], answer['approved']), ('pp-task', COMMIT_1, False))
                self.assertEqual(answer['message'], 'the review read failed, so premerge cannot approve')
                self.assert_clean(out.getvalue(), err.getvalue(), label)

    # -- r3a, RC-750s2-r3 MUST 1 (C-R750S2-30): --out is never written on a nonzero exit -------
    def out_case(self, how, existing, *, head=COMMIT_1):
        """``(exit, stdout, stderr, path)`` for one premerge --json --out run; ``existing`` seeds the file."""
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / 'capture.json'
        if existing is not None:
            path.write_bytes(existing)
        cli = argparse.Namespace(config=str(self.config), project='pp', actor='coordinator/s', out=str(path))
        with patch.object(client, 'request', **how), patch('sys.stdout', new_callable=io.StringIO) as out, \
                patch('sys.stderr', new_callable=io.StringIO) as err:
            code = self.premerge(['pp-task', '--head', head, '--json'], cli)
        return code, out.getvalue(), err.getvalue(), path

    def test_out_is_not_written_on_a_nonzero_exit(self):
        """A failed read and a refusal, with --json --out FILE: no file is created or truncated."""
        def raises(*args, **kwargs):
            raise RuntimeError('transport down')
        refusing = {'approved_head': None, 'refusal': {'code': 'not-approved', 'sentence': 'No head is approved.'}}
        cases = (('transport error', dict(side_effect=raises), 'the review read failed, so premerge cannot approve'),
                 ('malformed envelope', dict(return_value=['not', 'an', 'envelope']),
                  'the review read failed, so premerge cannot approve'),
                 ('returncode not an int', dict(return_value={'returncode': True, 'stdout': '{}'}),
                  'the review read failed, so premerge cannot approve'),
                 ('nonzero read status', dict(return_value={'returncode': 1, 'stdout': '', 'stderr': 'no'}),
                  'the review read failed, so premerge cannot approve'),
                 ('a refusing block', dict(return_value={'returncode': 0, 'stderr': '',
                                                         'stdout': json.dumps({'merge_gate': refusing})}),
                  'No head is approved. (not-approved)'))
        capture = b'{"earlier": "capture"}\r\n\xef\xbb\xbf kept byte for byte\n'
        for label, how, message in cases:
            for existing in (None, capture):
                with self.subTest(case=label, file='existing' if existing else 'fresh'):
                    code, out, err, path = self.out_case(how, existing)
                    self.assertEqual(code, 3)
                    if existing is None:
                        self.assertFalse(path.exists(), '--out created a file on exit 3 (%s, C-R750S2-30) %s'
                                         % (label, MARK))
                    else:
                        self.assertEqual(path.read_bytes(), existing, '--out truncated or rewrote an existing '
                                         'capture on exit 3 (%s, C-R750S2-30) %s' % (label, MARK))
                    try:
                        answer = json.loads(out)
                    except ValueError:
                        self.fail('the --json answer is not on stdout on exit 3 (%s, C-R750S2-30) %s: %r'
                                  % (label, MARK, out))
                    self.assertIs(answer['approved'], False)
                    self.assertEqual(answer['message'], message)
                    self.assertTrue(err.strip() or label == 'a refusing block', 'no stderr diagnostic for ' + label)

    def test_out_is_written_on_approval(self):
        """Control: exit 0 with --json --out writes the answer to FILE (replacing it) and nothing to stdout."""
        approving = {'approved_head': COMMIT_1, 'refusal': None}
        how = dict(return_value={'returncode': 0, 'stderr': '', 'stdout': json.dumps({'merge_gate': approving})})
        for existing in (None, b'old capture'):
            with self.subTest(file='existing' if existing else 'fresh'):
                code, out, err, path = self.out_case(how, existing, head=COMMIT_1.upper())
                self.assertEqual(code, 0)
                self.assertEqual(out, '')
                answer = json.loads(path.read_bytes().decode('utf-8'))
                self.assertEqual((answer['approved'], answer['head']), (True, COMMIT_1))

    # -- RC item 6 (C-R750S2-06): the client matrix over every F04 row ---------------------------
    def test_every_f04_row_on_the_client(self):
        import merge_gate
        import test_merge_gate_750 as gate_tests  # the shared F04 rows (RC item 6)
        for label, build, head, approved, code in gate_tests.F04_ROWS:
            with self.subTest(row=label):
                journal = Path(tempfile.mkdtemp())
                self.addCleanup(__import__('shutil').rmtree, journal, True)
                review = build(journal)
                block = merge_gate.read_block(review.issue, [k.OPERATOR], journal)
                self.assertEqual((block['approved_head'], (block['refusal'] or {}).get('code')), (approved, code),
                                 'the F04 row %r reads wrong %s' % (label, MARK))
                native = k.Native(review.rows)
                try:
                    merge_gate.decide(k.acquire_payload(head=head), 'ops', native, journal,
                                      inputs=merge_gate.GateInputs(False, False, [k.OPERATOR], None))
                    gate = 0
                except Exception:  # noqa: BLE001 - any refusal
                    gate = 3
                self.assertEqual(gate, 0 if gate_tests.f04_allowed(approved, code, head) else 3, label)
                self.assertEqual(self.run_block(block, head)[0], gate,
                                 'premerge disagrees with the host gate on %r (C-R750S2-06) %s' % (label, MARK))


# ============================================================================ slice 3: the tests/ warning
REAL_POPEN = subprocess.Popen
REAL_GIT = shutil.which('git')
POSIX = os.name == 'posix'   # RULING-k750s34-add1: False skips the nine tests whose fixture Windows cannot make
SHA = re.compile(r'[0-9a-f]{40}\Z')
#: PLAN-k750-r11 §3.4 step 2: the argv prefix and the GIT_* environment of EVERY premerge git call.
GIT_PREFIX = ['git', '--no-pager', '--no-replace-objects', '--no-optional-locks', '--literal-pathspecs',
              '-c', 'core.fsmonitor=false', '-c', 'core.hooksPath=' + os.devnull, '-c', 'protocol.allow=never',
              '-c', 'diff.external=', '-c', 'gc.auto=0', '-C']
GIT_VARIABLES = {'GIT_CONFIG_NOSYSTEM': '1', 'GIT_CONFIG_GLOBAL': os.devnull, 'GIT_ALLOW_PROTOCOL': '',
                 'GIT_PROTOCOL_FROM_USER': '0', 'GIT_NO_LAZY_FETCH': '1', 'GIT_TERMINAL_PROMPT': '0',
                 'GIT_OPTIONAL_LOCKS': '0',
                 'GIT_GRAFT_FILE': os.devnull}   # an addition to §3.4 (PM ruling 2026-12-25)


def fixture_git(*argv, cwd=None, check=True, **variables):
    """git for building a fixture and for controls: isolated from the caller's configuration, never premerge's runner."""
    env = {name: value for name, value in os.environ.items() if not name.startswith('GIT_')}
    env.update(GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL=os.devnull, GIT_TERMINAL_PROMPT='0',
               GIT_AUTHOR_NAME='a', GIT_AUTHOR_EMAIL='a@example.invalid', GIT_AUTHOR_DATE='2026-01-01T00:00:00Z',
               GIT_COMMITTER_NAME='a', GIT_COMMITTER_EMAIL='a@example.invalid',
               GIT_COMMITTER_DATE='2026-01-01T00:00:00Z', **variables)
    process = REAL_POPEN([REAL_GIT, *argv], cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                         stderr=subprocess.PIPE)
    out, err = process.communicate()
    if check and process.returncode:
        raise RuntimeError('fixture git %r failed: %s' % (argv, err.decode('utf-8', 'replace')))
    return out.decode('utf-8', 'surrogateescape').strip() if check else (process.returncode, out, err)


class Checkout:
    """A temporary git repository built one commit at a time."""

    def __init__(self, path):
        self.path = Path(path)
        fixture_git('init', '-q', '-b', 'main', str(self.path))

    def git(self, *argv, **kwargs):
        return fixture_git('-C', str(self.path), *argv, **kwargs)

    def commit(self, **files):
        """Write ``files`` (``__`` stands for ``/``, ``_py`` for ``.py``) and commit them; the full id."""
        return self.commit_paths({name.replace('__', '/').replace('_py', '.py'): text for name, text in files.items()})

    def commit_paths(self, files):
        for name, text in files.items():
            target = self.path / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text)
        self.git('add', '-A')
        self.git('commit', '-q', '--allow-empty', '-m', 'c')
        return self.git('rev-parse', 'HEAD')

    def branch(self, name, start):
        self.git('checkout', '-q', '-B', name, start)


def listing(root):
    """``{path: (kind, size, sha256)}`` of everything under ``root``, ``.git`` included."""
    found = {}
    for path in sorted(Path(root).rglob('*')):
        name = path.relative_to(root).as_posix()
        if path.is_symlink():
            found[name] = ('link', os.readlink(path))
        elif path.is_dir():
            found[name] = ('dir',)
        else:
            data = path.read_bytes()
            found[name] = ('file', len(data), hashlib.sha256(data).hexdigest())
    return found


@unittest.skipIf(REAL_GIT is None, 'the fixtures need git')
class TestsWarningBase(unittest.TestCase):
    """The harness of slice 3: every run first passes approval through a faked review read."""

    def setUp(self):
        self.assertIsNotNone(getattr(client, 'premerge_tests_check', None),
                             'client.premerge_tests_check is missing ' + MARK)
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.tmp = Path(directory.name).resolve()
        self.config = self.tmp / 'client.json'
        self.config.write_text('{}')
        self.calls = []

    def record(self, argv, *args, before=None, **kwargs):
        """subprocess.Popen as premerge sees it: log argv, environment and the real answer, then run it."""
        self.assertFalse(kwargs.get('shell'), 'premerge used a shell (M31) ' + MARK)
        if before is not None:
            before(argv)
        call = {'argv': list(argv), 'env': dict(kwargs['env'] if kwargs.get('env') is not None else os.environ)}
        try:
            twin = REAL_POPEN(argv, env=kwargs.get('env'), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL)
            call['stdout'] = twin.communicate()[0]
        except OSError:
            call['stdout'] = None
        self.calls.append(call)
        return REAL_POPEN(argv, *args, **kwargs)

    def premerge(self, head, *extra, repo=None, before=None, path=None, environ=None, twin=True):
        """``(exit, stdout, stderr)`` of one approved run; ``path`` replaces PATH, ``environ`` adds variables."""
        reply = {'returncode': 0, 'stderr': '',
                 'stdout': json.dumps({'merge_gate': {'approved_head': head.lower(), 'refusal': None}})}
        cli = argparse.Namespace(config=str(self.config), project='pp', actor='coordinator/s', out=None)
        self.calls = []
        added = dict(environ or {}, **({'PATH': path} if path is not None else {}))

        def spy(argv, *args, **kwargs):
            return self.record(argv, *args, before=before, **kwargs)

        def log(argv, *args, **kwargs):
            self.calls.append({'argv': list(argv)})
            return REAL_POPEN(argv, *args, **kwargs)
        where = [] if repo is False else ['--repo', str(repo if repo is not None else self.repo.path)]
        with patch.dict(os.environ, added), patch.object(client, 'request', return_value=reply), \
                patch.object(client.subprocess, 'Popen', spy if twin else log), \
                patch('sys.stdout', new_callable=io.StringIO) as out, patch('sys.stderr', new_callable=io.StringIO) as err:
            code = client.premerge(['pp-task', '--head', head, *where, *extra], cli)
        return code, out.getvalue(), err.getvalue()

    @staticmethod
    def warned(out):
        return [each for each in out.splitlines() if each.startswith('WARNING: ')]

    def both(self, head, *extra, **options):
        """``(answer, warnings)``: the JSON answer and the text run's warnings, which must be the same texts."""
        code, out, err = self.premerge(head, '--json', *extra, **options)
        self.assertEqual((code, err), (0, ''), 'a warning changed the exit status (M14) ' + MARK)
        answer = json.loads(out)
        code, text, err = self.premerge(head, *extra, **options)
        self.assertEqual((code, err), (0, ''), 'a warning changed the exit status (M14) ' + MARK)
        self.assertEqual(self.warned(text), [each['text'] for each in answer['warnings']],
                         'the JSON warnings are not the text warnings ' + MARK)
        self.assertIs(answer['approved'], True)
        for each in answer['warnings']:
            self.assertEqual(set(each), {'comparison', 'stage', 'text'})
        return answer, self.warned(text)

    def single(self, head, *extra, wanted='exactly one warning', **options):
        """``(answer, text)`` of a run that must give exactly one warning."""
        answer, texts = self.both(head, *extra, **options)
        self.assertEqual(len(texts), 1, '%s %s: %r' % (wanted, MARK, texts))
        return answer, texts[0]

    def uncheckable(self, answer, stage, comparison='head', reason=''):
        """The one warning of ``comparison`` says that it could not check, at ``stage``."""
        entries = [each for each in answer['warnings'] if each['comparison'] == comparison]
        self.assertEqual(len(entries), 1, 'no line for a check that could not run, %s (M14) %s: %r'
                         % (stage, MARK, answer))
        [entry] = entries
        self.assertEqual(entry['stage'], stage, 'the wrong stage (M14) %s: %r' % (MARK, entry))
        start = 'WARNING: could not check tests/ against main%s: %s: ' % (
            '' if comparison == 'head' else ' for release ' + self.release, stage)
        self.assertTrue(entry['text'].startswith(start), '%r does not start with %r (M14) %s'
                        % (entry['text'], start, MARK))
        self.assertGreater(len(entry['text']), len(start), 'no reason is given (M14) ' + MARK)
        self.assertLessEqual(len(entry['text']) - len(start), 200)
        self.assertIn(reason, entry['text'])
        self.assertIs(answer['checked'][comparison], False)

    def stub(self, body):
        """A PATH whose ``git`` runs the shell ``body`` and then, unless that exited, the real git."""
        if not POSIX:
            self.skipTest('the fake git is a shell script, which this system does not run')
        folder = Path(tempfile.mkdtemp(dir=self.tmp))
        script = folder / 'git'
        script.write_text('#!/bin/sh\n%s\nexec %s "$@"\n' % (body, REAL_GIT))
        script.chmod(0o755)
        return str(folder) + os.pathsep + os.environ.get('PATH', os.defpath)

    def diverged(self):
        """``A``; main ``A -> M1`` (tests/x.py), feature ``A -> H1``, release ``A -> R0 -> R1``."""
        self.repo = Checkout(self.tmp / 'repo')
        self.a = self.repo.commit(tests__x_py='1\n', src__y_py='1\n')
        self.m1 = self.repo.commit(tests__x_py='2\n')
        self.repo.branch('feature', self.a)
        self.h1 = self.repo.commit(src__y_py='2\n')
        self.repo.branch('release', self.a)
        self.r0 = self.repo.commit(src__r_py='1\n')
        self.r1 = self.repo.commit(src__r_py='2\n')
        self.repo.git('checkout', '-q', 'main')
        self.release = 'refs/heads/release'
        return self.repo


class TestsWarningTests(TestsWarningBase):
    """§3.4: what warns, what does not, and the texts."""

    def test_a_test_changed_on_main_after_the_branch_warns_and_names_it(self):
        self.diverged()
        answer, text = self.single(self.h1)
        self.assertEqual(text, 'WARNING: the merge base %s is behind refs/heads/main (%s) on tests/: 1 file(s) changed '
                         'on main since (first 10: tests/x.py). Rebase or merge main and rerun the tests before '
                         'merging.' % (self.a[:12], self.m1[:12]))
        self.assertEqual({name: answer[name] for name in ('head', 'main', 'release', 'checked')},
                         {'head': self.h1, 'main': self.m1, 'release': None, 'checked': {'head': True, 'release': None}})
        self.assertEqual([each['comparison'] for each in answer['warnings']], ['head'])

    def test_a_head_given_in_upper_or_mixed_case_is_compared_all_the_same(self):
        """A-R750S34-01 (agy-M5): the comparison gets the lower-case head, so it is made and it warns."""
        self.diverged()
        half = len(self.h1) // 2
        for label, given in (('upper', self.h1.upper()), ('mixed', self.h1[:half].upper() + self.h1[half:])):
            with self.subTest(case=label):
                self.assertNotEqual(given, self.h1, 'the fixture head must have a letter to change')
                answer, _text = self.single(given)
                self.assertEqual(answer['warnings'][0]['stage'], 'behind',
                                 'a head in %s case was not compared (agy-M5) %s' % (label, MARK))
                self.assertIs(answer['checked']['head'], True)
                self.assertEqual(answer['head'], self.h1)

    def test_a_test_changed_only_on_the_feature_branch_does_not_warn(self):
        """M13: base -> main, never head -> main."""
        self.repo = Checkout(self.tmp / 'repo')
        base = self.repo.commit(tests__x_py='1\n', src__y_py='1\n')
        main = self.repo.commit(src__y_py='2\n')
        self.repo.branch('feature', base)
        head = self.repo.commit(tests__x_py='feature\n', tests__new_py='1\n')
        self.repo.git('checkout', '-q', 'main')
        answer, texts = self.both(head)
        self.assertEqual(texts, [], 'the feature branch\'s own test change warned (M13) ' + MARK)
        self.assertEqual((answer['checked'], answer['main']), ({'head': True, 'release': None}, main))

    def test_only_src_changed_on_main_does_not_warn(self):
        self.repo = Checkout(self.tmp / 'repo')
        base = self.repo.commit(tests__x_py='1\n', src__y_py='1\n')
        self.repo.commit(src__y_py='2\n', tests_not_this_py='1\n')
        self.repo.branch('feature', base)
        head = self.repo.commit(src__z_py='1\n')
        answer, texts = self.both(head)
        self.assertEqual((texts, answer['checked']['head']), ([], True))

    def test_the_resolved_main_id_is_printed_with_and_without_a_warning(self):
        self.diverged()
        for head in (self.h1, self.m1):
            code, out, _ = self.premerge(head)
            self.assertEqual(code, 0)
            [line] = [each for each in out.splitlines() if not each.startswith(('WARNING', 'head '))]
            self.assertIn('refs/heads/main', line)
            self.assertIn(self.m1, line, 'the resolved main id is not printed (aF3) ' + MARK)

    def test_only_the_release_base_is_behind(self):
        """M15: the head is current with main; one release warning and no head warning."""
        self.diverged()
        answer, text = self.single(self.m1, '--release', self.release, wanted='only the release base is behind (M15)')
        self.assertEqual([(each['comparison'], each['stage']) for each in answer['warnings']], [('release', 'behind')],
                         'only the release base is behind (M15) ' + MARK)
        self.assertIn('release ' + self.release, text)
        self.assertIn(self.a[:12], text)
        self.assertIn('tests/x.py', text)
        self.assertEqual((answer['release'], answer['checked']), (self.r1, {'head': True, 'release': True}))

    def test_a_deleted_and_a_renamed_test_on_main_are_named(self):
        self.repo = Checkout(self.tmp / 'repo')
        base = self.repo.commit(tests__a_py='same content\n' * 9, tests__b_py='2\n')
        self.repo.git('mv', 'tests/a.py', 'tests/c.py')
        self.repo.git('rm', '-q', 'tests/b.py')
        self.repo.commit()
        _, text = self.single(base)
        self.assertIn('3 file(s) changed on main since (first 10: tests/a.py, tests/b.py, tests/c.py)', text)

    def test_bounded_listing(self):
        self.repo = Checkout(self.tmp / 'repo')
        base = self.repo.commit(src__y_py='1\n')
        self.repo.commit_paths({'tests/f%02d.py' % index: '1\n' for index in range(25)})
        _, text = self.single(base)
        self.assertIn('25 file(s)', text)
        self.assertIn('first 10: ' + ', '.join('tests/f%02d.py' % index for index in range(10)) + ')', text)
        self.assertNotIn('f10.py', text)

    @unittest.skipIf(not POSIX, 'git on this system cannot stat the 300-character path')
    def test_a_long_name_is_bounded(self):
        self.repo = Checkout(self.tmp / 'repo')
        base = self.repo.commit(src__y_py='1\n')
        name = 'tests/' + 'd' * 150 + '/' + 'e' * 143
        self.assertEqual(len(name), 300)
        self.repo.commit_paths({name: '1\n'})
        _, text = self.single(base)
        shown = text.split('first 10: ', 1)[1].split(')', 1)[0]
        self.assertTrue(shown.startswith(name[:150]))
        self.assertLessEqual(len(shown), 200, 'a file name is not bounded ' + MARK)

    @unittest.skipIf(not POSIX, 'this system cannot hold the file names: the bytes ff fe, a newline')
    def test_a_hostile_file_name_cannot_write_to_the_terminal_or_forge_a_line(self):
        self.repo = Checkout(self.tmp / 'repo')
        base = self.repo.commit(src__y_py='1\n')
        self.repo.commit_paths({'tests/a\nWARNING: forged\x1b[2J\u202e.py': '1\n',
                                os.fsdecode(b'tests/\xff\xfe.py'): '1\n'})
        answer, texts = self.both(base)
        self.assertEqual(len(texts), 1, 'a file name forged a warning line ' + MARK)
        self.assertIn('2 file(s)', texts[0])
        for raw in ('\x1b', '\u202e', '\n'):
            self.assertNotIn(raw, answer['warnings'][0]['text'])
        texts[0].encode('utf-8')

    @unittest.skipIf(not POSIX, 'this system cannot hold a file name with a colon')
    def test_paths_are_literal(self):
        """M40: ``:(exclude)x`` names one path of that very name; repeated paths are each honoured."""
        self.repo = Checkout(self.tmp / 'repo')
        base = self.repo.commit(src__y_py='1\n')
        self.repo.commit_paths({':(exclude)x': '1\n', 'tests/x.py': '1\n', 'spec/y.py': '1\n', '-dash/z.py': '1\n'})
        _, texts = self.both(base, '--tests-path', ':(exclude)x')
        self.assertEqual(len(texts), 1, 'a literal path was read as pathspec magic (M40) ' + MARK)
        self.assertIn(': 1 file(s) changed on main since (first 10: :(exclude)x).', texts[0],
                      'a literal path was read as pathspec magic (M40) ' + MARK)
        _, texts = self.both(base, '--tests-path', 'tests/', '--tests-path', 'spec/', '--tests-path=-dash/')
        self.assertIn(': 3 file(s) changed on main since (first 10: -dash/z.py, spec/y.py, tests/x.py).', texts[0])
        self.assertEqual(self.both(base, '--tests-path', ':(glob)**')[1], [],
                         'a literal path was read as pathspec magic (M40) ' + MARK)

    def test_a_submodule_change_cannot_be_ignored_by_the_repository(self):
        """PM ruling 2026-12-25: neither the committed .gitmodules nor the local configuration silences it."""
        for label in ('.gitmodules', 'local configuration'):
            with self.subTest(ignored_by=label):
                self.repo = Checkout(self.tmp / label.strip('.').replace(' ', '-'))
                rule = '\tignore = all\n' if label == '.gitmodules' else ''
                (self.repo.path / '.gitmodules').write_text(
                    '[submodule "v"]\n\tpath = tests/v\n\turl = ./v\n' + rule)
                self.repo.git('add', '.gitmodules')
                for commit in ('1' * 40, '2' * 40):
                    self.repo.git('update-index', '--add', '--cacheinfo', '160000,%s,tests/v' % commit)
                    self.repo.git('commit', '-q', '-m', 'c')
                if not rule:
                    self.repo.git('config', 'diff.ignoreSubmodules', 'all')
                _, text = self.single(self.repo.git('rev-parse', 'HEAD~1'),
                                      wanted='an ignore setting hid a submodule change (X-sub)')
                self.assertIn('tests/v', text)

    def test_a_tests_path_that_is_a_link(self):
        """PM ruling 2026-12-25: ``tests/`` also covers a ``tests`` that is a symbolic link."""
        self.repo = Checkout(self.tmp / 'repo')
        (self.repo.path / 'tests').symlink_to('old')
        base = self.repo.commit(src__y_py='1\n')
        (self.repo.path / 'tests').unlink()
        (self.repo.path / 'tests').symlink_to('new')
        self.repo.commit()
        _, text = self.single(base, wanted='a retargeted tests link is silent (X-slash)')
        self.assertIn('on tests/: 1 file(s) changed on main since (first 10: tests)', text)

    def test_a_graft_cannot_hide_that_the_head_is_behind(self):
        """PM ruling 2026-12-25: info/grafts is not read; replace refs never were."""
        self.diverged()
        (self.repo.path / '.git/info/grafts').write_text('%s %s\n' % (self.h1, self.m1))
        self.single(self.h1, wanted='a graft hid that the head is behind (X-graft)')
        (self.repo.path / '.git/info/grafts').unlink()
        self.repo.git('replace', '--graft', self.h1, self.m1)
        self.single(self.h1, wanted='a replace ref hid that the head is behind (M31)')

    def test_the_default_repository_is_the_working_directory(self):
        self.diverged()
        before = os.getcwd()
        self.addCleanup(os.chdir, before)
        os.chdir(self.repo.path)
        self.assertEqual(len(self.both(self.h1, repo=False)[1]), 1)

    def test_a_repository_named_relatively_or_with_a_dash(self):
        self.diverged()
        before = os.getcwd()
        self.addCleanup(os.chdir, before)
        self.repo.path.rename(self.tmp / '-dash')
        os.chdir(self.tmp)
        code, out, _ = self.premerge(self.h1, '--repo=-dash', repo=False)
        self.assertEqual((code, len(self.warned(out))), (0, 1))

    def test_a_subdirectory_is_uncheckable_and_never_silent(self):
        """PM ruling 2026-12-24: git reads a literal path relative to --repo, so only the top can be compared."""
        self.diverged()
        answer, _ = self.both(self.h1, '--release', self.release, repo=self.repo.path / 'src')
        for comparison in ('head', 'release'):
            self.uncheckable(answer, 'top-level', comparison, 'src/')
        bare = self.tmp / 'bare.git'
        fixture_git('clone', '-q', '--bare', str(self.repo.path), str(bare))
        self.assertEqual(len(self.both(self.h1, repo=bare)[1]), 1, 'a bare repository has no subdirectory')

    def test_nothing_is_added_to_a_refusal(self):
        """A refusal still runs no git, whatever check 3 was asked for (M12 with the new options)."""
        self.diverged()
        refusing = {'approved_head': None, 'refusal': {'code': 'not-approved', 'sentence': 'No.'}}
        cli = argparse.Namespace(config=str(self.config), project='pp', actor='coordinator/s', out=None)
        ran = []
        with patch.object(client, 'request', return_value={'returncode': 0, 'stderr': '', 'stdout': json.dumps(
                {'merge_gate': refusing})}), patch.object(client.subprocess, 'Popen', lambda *a, **k: ran.append(a)), \
                patch('sys.stdout', new_callable=io.StringIO) as out, patch('sys.stderr', new_callable=io.StringIO):
            code = client.premerge(['pp-task', '--head', self.h1, '--json', '--repo', str(self.repo.path),
                                    '--release', self.release], cli)
        self.assertEqual((code, ran), (3, []), 'premerge ran git before refusing (M12) ' + MARK)
        self.assertEqual(set(json.loads(out.getvalue())), {'task', 'head', 'approved', 'message', 'refusal'})


class HostileInputTests(TestsWarningBase):
    """§3.4 step 1: refused before the review read and before any git."""

    def usage(self, *extra, field):
        ran = []
        cli = argparse.Namespace(config=str(self.config), project='pp', actor='coordinator/s', out=None)
        with patch.object(client, 'request', side_effect=AssertionError(
                'a hostile %s passed the usage check (M31) %s' % (field, MARK))), \
                patch.object(client.subprocess, 'Popen', lambda *a, **k: ran.append(a)), \
                patch('sys.stdout', new_callable=io.StringIO), patch('sys.stderr', new_callable=io.StringIO) as err:
            with self.assertRaises(SystemExit) as caught:
                client.premerge(['pp-task', '--head', COMMIT_1, *extra], cli)
        self.assertEqual(caught.exception.code, 2)
        self.assertEqual(ran, [], 'git ran on a hostile input ' + MARK)
        self.assertIn(field, err.getvalue().splitlines()[-1], 'the usage error does not name the field ' + MARK)

    def test_option_like_refs(self):
        self.diverged()
        planted = self.tmp / 'PWNED'
        with patch.object(os, 'getcwd', return_value=str(self.repo.path)):
            self.usage('--repo', str(self.repo.path), '--main-ref=--output=%s' % planted, field='--main-ref')
            self.usage('--repo', str(self.repo.path), '--release=--output=%s' % planted, field='--release')
        self.usage('--release=-x', field='--release')
        self.assertFalse(planted.exists(), 'an option-like ref wrote a file (M31) ' + MARK)

    def test_nul_and_newline(self):
        for field in ('--main-ref', '--release', '--tests-path'):
            for bad in ('a\0b', 'a\nb', '\n'):
                with self.subTest(field=field, value=bad):
                    self.usage('%s=%s' % (field, bad), field=field)
        self.usage('--tests-path', 'tests/', '--tests-path', 'a\0b', field='--tests-path')
        self.usage('--repo', 'a\0b', field='--repo')


class PerStageArgvTests(TestsWarningBase):
    """M31, M38: the data followed from one git call to the next, with a distinct common ancestor."""

    def stage(self, call):
        """``(subcommand, its arguments)`` after the common prefix, which every call must carry."""
        argv = call['argv']
        size = len(GIT_PREFIX)
        self.assertEqual(argv[:size], GIT_PREFIX, 'a hardening flag is missing at %r (M31) %s' % (argv, MARK))
        self.assertEqual(argv[size], str(self.repo.path))
        found = {name: value for name, value in call['env'].items() if name.startswith('GIT_')}
        self.assertEqual(found, GIT_VARIABLES, 'the git environment is wrong at %r (M31, M51) %s'
                         % (argv[size + 1:], MARK))
        return argv[size + 1], argv[size + 2:]

    def follow(self, head, release=None):
        """Check every stage of the recorded run; ``{'head': base, 'release': base}`` from git's own answers."""
        stages = [(self.stage(call), call['stdout'].decode()) for call in self.calls]
        self.assertEqual(stages[0][0], ('config', ['--local', '--includes', '--get-regexp',
                                                   r'^(extensions\.partialclone|remote\..*\.promisor)$']),
                         'the partial-clone precheck does not come first (M51) ' + MARK)
        self.assertEqual(stages[1][0], ('rev-parse', ['--show-prefix']), 'the top-level check, which self.stage held '
                         'to the full flag prefix and environment like every other call, is not second ' + MARK)
        ids = {}
        bases = {}
        diffs = 0
        wanted = {head + '^{commit}': 'head', 'refs/heads/main^{commit}': 'main'}
        if release:
            wanted[release + '^{commit}'] = 'release'
        for (command, arguments), out in stages[2:]:
            if command == 'rev-parse':
                self.assertEqual(arguments[:2], ['--verify', '--end-of-options'])
                name = wanted[arguments[2]]
                self.assertNotIn(name, ids, '%s was resolved twice (M38) %s' % (name, MARK))
                ids[name] = out.rstrip('\n')
                self.assertRegex(ids[name], SHA)
            elif command == 'merge-base':
                for operand in arguments:
                    self.assertRegex(operand, SHA, 'a ref name reached merge-base (M31, M38) ' + MARK)
                name = next((name for name in ('head', 'release')
                             if name in ids and set(arguments) == {ids['main'], ids[name]}), None)
                self.assertIsNotNone(name, 'merge-base operands %r are not the resolved tips (M31) %s' % (arguments, MARK))
                bases[name] = out.rstrip('\n')
            else:
                self.assertEqual(command, 'diff', arguments)
                # --ignore-submodules=none, and the path without its slash: PM ruling 2026-12-25.
                self.assertEqual(arguments[:5], ['--name-only', '-z', '--no-renames', '--no-ext-diff',
                                                 '--ignore-submodules=none'], 'a diff flag is missing (M31) ' + MARK)
                left, right = arguments[5:7]
                self.assertEqual(arguments[7:], ['--', 'tests'], 'the paths do not come after -- (M31) ' + MARK)
                self.assertEqual(right, ids['main'], 'a diff does not end at the resolved main (M31, M38) ' + MARK)
                name = list(bases)[-1]
                self.assertEqual(left, bases[name], 'the %s diff does not start at its own merge base (M13, M31) %s'
                                 % (name, MARK))
                diffs += 1
        self.assertEqual(diffs, len(bases))
        self.assertEqual(set(bases), {'head', 'release'} if release else {'head'},
                         'a comparison is missing (M15) ' + MARK)
        return bases

    def test_every_stage_from_one_common_ancestor(self):
        self.diverged()
        self.assertNotIn(self.a, (self.m1, self.h1, self.r0, self.r1))
        dirty = {'GIT_AUTHOR_NAME': 'x', 'GIT_CONFIG_COUNT': '1', 'GIT_CONFIG_KEY_0': 'core.pager',
                 'GIT_CONFIG_VALUE_0': 'false', 'GIT_NO_LAZY_FETCH': '0', 'GIT_ALLOW_PROTOCOL': 'ext:file'}
        code, out, _ = self.premerge(self.h1, '--release', self.release, environ=dirty)
        self.assertEqual(code, 0)
        self.assertEqual(self.follow(self.h1, self.release), {'head': self.a, 'release': self.a})
        head, release = self.warned(out)
        for text in (head, release):
            self.assertIn('merge base ' + self.a[:12], text, 'the warning does not name its merge base (M31) ' + MARK)

    def test_the_release_and_the_head_have_different_merge_bases(self):
        self.repo = Checkout(self.tmp / 'repo')
        a = self.repo.commit(tests__x_py='1\n')
        m0 = self.repo.commit(tests__x_py='2\n')
        m1 = self.repo.commit(tests__y_py='1\n')
        self.repo.branch('feature', a)
        h1 = self.repo.commit(src__h_py='1\n')
        self.repo.branch('release', m0)
        self.repo.commit(src__r_py='1\n')
        r1 = self.repo.commit(src__r_py='2\n')
        self.assertEqual(len({a, m0, m1, h1, r1}), 5)
        self.release = 'refs/heads/release'
        answer, _ = self.both(h1, '--release', self.release)
        self.assertEqual(self.follow(h1, self.release), {'head': a, 'release': m0})
        texts = {each['comparison']: each['text'] for each in answer['warnings']}
        self.assertIn('merge base ' + a[:12], texts['head'])
        self.assertIn('2 file(s)', texts['head'])
        self.assertIn('merge base ' + m0[:12], texts['release'], 'the release names another base (M31) ' + MARK)
        self.assertIn('1 file(s) changed on main since (first 10: tests/y.py)', texts['release'])

    def test_main_moving_during_the_run_changes_nothing(self):
        """M38: a hook moves refs/heads/main as merge-base starts; the first resolved id is used throughout."""
        self.diverged()
        moved = []

        def before(argv):
            if 'merge-base' in argv and not moved:
                self.repo.git('checkout', '-q', '--detach', self.m1)
                moved.append(self.repo.commit(tests__later_py='1\n'))
                self.repo.git('update-ref', 'refs/heads/main', moved[0])
        code, out, _ = self.premerge(self.h1, '--release', self.release, '--json', before=before)
        self.assertEqual((code, len(moved)), (0, 1))
        self.assertEqual(self.repo.git('rev-parse', 'refs/heads/main'), moved[0])
        self.follow(self.h1, self.release)
        answer = json.loads(out)
        self.assertEqual(answer['main'], self.m1)
        for each in answer['warnings']:
            self.assertIn(self.m1[:12], each['text'], 'the moved main was read (M38) ' + MARK)
            self.assertNotIn('later.py', each['text'], 'the moved main was read (M38) ' + MARK)

    def test_the_callers_git_variables_neither_redirect_nor_trace(self):
        self.diverged()
        other = Checkout(self.tmp / 'other')
        other.commit(src__q_py='1\n')
        trace = self.tmp / 'trace'
        planted = {'GIT_DIR': str(other.path / '.git'), 'GIT_WORK_TREE': str(other.path), 'GIT_TRACE': str(trace),
                   'GIT_TRACE_SETUP': str(trace), 'GIT_TRACE2_EVENT': str(trace), 'GIT_INDEX_FILE': str(self.tmp / 'i')}
        answer, texts = self.both(self.h1, environ=planted)
        self.assertEqual((answer['main'], len(texts)), (self.m1, 1), 'GIT_DIR redirected premerge (M31) ' + MARK)
        self.assertFalse(trace.exists(), 'an inherited GIT_TRACE wrote a file (M31) ' + MARK)

    def test_the_repositorys_own_configuration_runs_nothing(self):
        self.diverged()
        ran = self.tmp / 'RAN'
        hook = self.tmp / 'hook'
        hook.write_text('#!/bin/sh\ntouch %s\n' % ran)
        hook.chmod(0o755)
        for name in ('core.fsmonitor', 'diff.external', 'core.pager', 'core.sshCommand'):
            self.repo.git('config', name, str(hook))
        self.assertEqual(len(self.both(self.h1)[1]), 1)
        self.assertFalse(ran.exists(), 'premerge ran a program named by the repository (M31) ' + MARK)


class CouldNotCheckTests(TestsWarningBase):
    """M14: each stage that cannot run says so, in the text and in the JSON, and exits 0."""

    def test_a_head_absent_from_the_checkout(self):
        self.diverged()
        answer, _ = self.both('d' * 40)
        self.uncheckable(answer, 'resolve-head', reason='fatal:')
        self.assertEqual(answer['main'], self.m1)

    def test_a_head_that_names_another_commit(self):
        """A branch whose name looks like the approved id, or an abbreviation, never stands in for it."""
        self.diverged()
        name = 'e' * 64
        self.repo.git('update-ref', 'refs/heads/' + name, self.m1)
        answer, texts = self.both(name)
        self.assertEqual(len(texts), 1, 'another commit was compared in place of the head (X-tip) ' + MARK)
        self.uncheckable(answer, 'resolve-head', reason='names another commit')

    def test_a_missing_main(self):
        self.diverged()
        answer, _ = self.both(self.h1, '--main-ref', 'refs/heads/nowhere', '--release', self.release)
        self.uncheckable(answer, 'resolve-main', reason='fatal:')
        self.uncheckable(answer, 'resolve-main', 'release')
        self.assertIsNone(answer['main'])

    def test_a_missing_release_does_not_hide_the_head_warning(self):
        """M39: each comparison reports its own failure."""
        self.diverged()
        self.release = 'refs/heads/nowhere'
        answer, texts = self.both(self.h1, '--release', self.release)
        self.assertEqual(len(texts), 2, 'the release failure is hidden (M39, M14) ' + MARK)
        self.assertEqual((answer['warnings'][0]['comparison'], answer['warnings'][0]['stage']), ('head', 'behind'))
        self.assertIn('tests/x.py', texts[0])
        self.uncheckable(answer, 'resolve-release', 'release', 'fatal:')
        self.assertEqual((answer['release'], answer['checked']), (None, {'head': True, 'release': False}))

    def test_not_a_repository(self):
        self.diverged()
        plain = self.tmp / 'plain'
        plain.mkdir()
        for where in (plain, self.tmp / 'missing'):
            answer, _ = self.both(self.h1, repo=where)
            self.uncheckable(answer, 'partial-clone', reason='not a repository, or one owned by another account: ')
            self.assertIn('fatal:', answer['warnings'][0]['text'])
            self.assertNotIn('on demand', answer['warnings'][0]['text'])
            self.assertEqual(len(self.calls), 1, 'git ran after a failed precheck ' + MARK)

    def test_unrelated_histories(self):
        self.diverged()
        self.repo.git('checkout', '-q', '--orphan', 'alone')
        head = self.repo.commit(src__y_py='9\n')
        answer, _ = self.both(head)
        self.uncheckable(answer, 'merge-base', reason='no common ancestor')

    def test_a_failing_diff(self):
        self.diverged()
        path = self.stub('case " $* " in *" diff "*) echo "fatal: planted" >&2; exit 128;; esac')
        answer, _ = self.both(self.h1, path=path)
        self.uncheckable(answer, 'diff', reason='fatal: planted')

    def test_malformed_successful_output(self):
        """M52 (the diff forms) and §3.4 steps 3 and 4 (one full id and a newline)."""
        self.diverged()
        good = 'c' * 40
        for label, command, printed in (
                ('diff without the final NUL', ' diff ', r'tests/a.py\0tests/b.py'),
                ('diff with an empty name', ' diff ', r'a\0\0'),
                ('diff of one lone NUL', ' diff ', r'\0'),
                ('merge-base of two lines', ' merge-base ', good + r'\n' + good + r'\n'),
                ('merge-base without its newline', ' merge-base ', good),
                ('merge-base of nothing', ' merge-base ', ''),
                ('a short id', ' rev-parse --verify ', r'abc1234\n'),
                ('an upper-case id', ' rev-parse --verify ', 'C' * 40 + r'\n'),
                ('a 41-character id', ' rev-parse --verify ', 'c' * 41 + r'\n')):
            with self.subTest(output=label):
                path = self.stub('case " $* " in *"%s"*) printf \'%s\'; exit 0;; esac' % (command, printed))
                answer, _ = self.both(self.h1, path=path)
                self.assertEqual([each['stage'] for each in answer['warnings']], ['malformed-output'],
                                 'malformed output was accepted, %s (M52, M14) %s' % (label, MARK))
                self.uncheckable(answer, 'malformed-output')

    def test_output_over_the_bound(self):
        self.diverged()
        path = self.stub('case " $* " in *" diff "*) head -c 4194400 /dev/zero | tr "\\0" a; exit 0;; esac')
        answer, _ = self.both(self.h1, path=path)
        self.uncheckable(answer, 'output-bound', reason='4194304')
        path = self.stub('case " $* " in *" merge-base "*) head -c 5000 /dev/zero | tr "\\0" a; exit 0;; esac')
        answer, _ = self.both(self.h1, path=path)
        self.uncheckable(answer, 'output-bound', reason='4096')

    def test_an_endless_output_is_killed_at_the_bound(self):
        self.diverged()
        path = self.stub('case " $* " in *" diff "*) exec cat /dev/zero;; esac')
        began = time.monotonic()
        code, out, _ = self.premerge(self.h1, '--json', path=path, twin=False)
        self.assertLess(time.monotonic() - began, 30)
        self.assertEqual(code, 0)
        self.uncheckable(json.loads(out), 'output-bound')

    def test_a_large_stderr_neither_blocks_nor_is_printed_whole(self):
        self.diverged()
        path = self.stub('case " $* " in *" diff "*) echo "fatal: big" >&2; '
                         'head -c 3000000 /dev/zero | tr "\\0" e >&2; exit 128;; esac')
        answer, _ = self.both(self.h1, path=path)
        self.uncheckable(answer, 'diff', reason='fatal: big')

    def test_git_missing(self):
        self.diverged()
        empty = self.tmp / 'empty'
        empty.mkdir()
        answer, _ = self.both(self.h1, '--release', self.release, path=str(empty))
        for comparison in ('head', 'release'):
            self.uncheckable(answer, 'git-missing', comparison)

    def test_a_timeout(self):
        self.diverged()
        child = self.tmp / 'child'
        path = self.stub('case " $* " in *" merge-base "*) sleep 60 & echo $! >%s; wait; exit 0;; esac' % child)
        with patch.object(client, 'PREMERGE_GIT_TIMEOUT', 1):
            began = time.monotonic()
            code, out, _ = self.premerge(self.h1, '--json', path=path, twin=False)
            spent = time.monotonic() - began
        self.assertEqual(code, 0)
        self.assertLess(spent, 20, 'a git that hangs was not stopped ' + MARK)
        self.uncheckable(json.loads(out), 'timeout')
        pid = int(child.read_text())
        limit = time.monotonic() + 10
        alive = True
        while alive and time.monotonic() < limit:
            state = Path('/proc/%d/stat' % pid)
            try:
                os.kill(pid, 0)
                # Dead but not yet reaped by its new parent counts as ended.
                alive = not (state.exists() and state.read_text().rsplit(')', 1)[1].split()[0] == 'Z')
            except (ProcessLookupError, FileNotFoundError):
                alive = False
            time.sleep(0.05)
        self.assertFalse(alive, 'a child of the stopped git still runs (X-kill) ' + MARK)

    def test_the_default_timeout_is_sixty_seconds(self):
        self.assertEqual(getattr(client, 'PREMERGE_GIT_TIMEOUT', None), 60)

    def test_an_unexpected_failure_to_run_git_still_exits_0_with_a_line(self):
        self.diverged()

        def broken(argv):
            raise RuntimeError('no thread')
        answer, _ = self.both(self.h1, before=broken)
        self.assertEqual(len(answer['warnings']), 1, 'a failure gave no line (M14) ' + MARK)
        self.assertIn('could not check tests/ against main', answer['warnings'][0]['text'])


class PartialCloneTests(TestsWarningBase):
    """M51 (D07): premerge never fetches. The only transport is an ``ext::`` command that creates a local canary."""

    def setUp(self):
        super().setUp()
        self.diverged()
        self.repo.git('config', 'uploadpack.allowFilter', 'true')
        self.repo.git('config', 'uploadpack.allowAnySHA1InWant', 'true')
        self.clone = self.tmp / 'partial'
        fixture_git('clone', '-q', '--no-checkout', '--filter=tree:0', 'file://' + str(self.repo.path), str(self.clone))
        self.canary = self.tmp / 'CANARY'
        # git-remote-ext splits the command at spaces and knows no quotes; '% ' is a space within a word.
        fixture_git('-C', str(self.clone), 'config', 'remote.origin.url',
                    'ext::touch ' + str(self.canary).replace('%', '%%').replace(' ', '% '))

    def test_the_fixture_control_would_create_the_canary(self):
        """Control: with ext:: allowed and lazy fetch on, this very comparison does run the planted transport."""
        twin = self.tmp / 'twin'
        shutil.copytree(self.clone, twin)
        status, _, _ = fixture_git('-c', 'protocol.ext.allow=always', '-C', str(twin), 'diff', '--name-only',
                                   self.a, self.m1, '--', 'tests/', check=False)
        self.assertNotEqual(status, 0)
        self.assertTrue(self.canary.exists(), 'the fixture proves nothing: no lazy fetch was attempted')

    def test_a_partial_clone_is_uncheckable_after_one_call(self):
        self.release = 'refs/remotes/origin/release'
        before = listing(self.clone)
        answer, _ = self.both(self.h1, '--release', self.release, repo=self.clone)
        self.assertEqual([each['stage'] for each in answer['warnings']], ['partial-clone'] * 2,
                         'the partial clone was not refused before comparing (M51) ' + MARK)
        for comparison in ('head', 'release'):
            self.uncheckable(answer, 'partial-clone', comparison, 'this checkout fetches missing objects on demand, '
                                                                  'and premerge runs offline')
        self.assertEqual(['config' in call['argv'] for call in self.calls], [True],
                         'git ran after the partial-clone precheck (M51) ' + MARK)
        self.assertFalse(self.canary.exists(), 'premerge ran the planted transport (M51) ' + MARK)
        self.assertEqual(listing(self.clone), before, 'premerge wrote in the partial clone (M51) ' + MARK)

    def test_the_comparison_itself_is_offline(self):
        """Without the precheck: with the full environment, and with GIT_NO_LAZY_FETCH alone removed."""
        compare = getattr(client, '_premerge_compare', None)
        failure = getattr(client, 'PremergeUncheckable', None)
        self.assertIsNotNone(compare, 'client._premerge_compare is missing ' + MARK)
        environment = client._premerge_git_env
        before = listing(self.clone)
        for label, dropped in (('full', ()), ('GIT_NO_LAZY_FETCH removed', ('GIT_NO_LAZY_FETCH',))):
            with self.subTest(environment=label):
                def reduced():
                    return {name: value for name, value in environment().items() if name not in dropped}
                with patch.object(client, '_premerge_git_env', reduced):
                    with self.assertRaises(failure) as caught:
                        compare(str(self.clone), self.m1, self.h1, ['tests/'])
                self.assertEqual(caught.exception.stage, 'diff')
                self.assertFalse(self.canary.exists(), 'a comparison ran the planted transport (M51) ' + MARK)
                self.assertEqual(listing(self.clone), before, 'a comparison wrote in the clone (M51) ' + MARK)

    def test_each_promisor_setting_is_found(self):
        """Each of the two settings alone, and one that an included file gives."""
        for label, name in (('extension', 'extensions.partialClone'), ('promisor', 'remote.elsewhere.promisor')):
            with self.subTest(setting=label):
                twin = self.tmp / label
                shutil.copytree(self.repo.path, twin)
                fixture_git('-C', str(twin), 'config', 'core.repositoryFormatVersion', '1')
                fixture_git('-C', str(twin), 'config', name, 'true')
                self.uncheckable(self.both(self.h1, repo=twin)[0], 'partial-clone', reason='on demand')
        included = self.tmp / 'included'
        shutil.copytree(self.repo.path, included)
        (self.tmp / 'more').write_text('[remote "origin"]\n\tpromisor = true\n')
        fixture_git('-C', str(included), 'config', 'include.path', str(self.tmp / 'more'))
        self.uncheckable(self.both(self.h1, repo=included)[0], 'partial-clone', reason='on demand')


class ReadOnlyTests(TestsWarningBase):
    def test_a_normal_run_writes_nothing(self):
        """§3.4 step 8: refs, index, worktree and object store are byte for byte what they were."""
        self.diverged()
        self.repo.git('config', 'gc.auto', '1')
        (self.repo.path / 'tests/x.py').write_text('uncommitted\n')
        os.utime(self.repo.path / 'src/y.py', (1, 1))   # a stale index entry, which git would like to refresh
        before = listing(self.repo.path)
        self.assertIn('.git/index', before)
        _, texts = self.both(self.h1, '--release', self.release)
        self.assertEqual(len(texts), 2)
        self.both('d' * 40)
        self.assertEqual(listing(self.repo.path), before, 'premerge wrote in the repository ' + MARK)


class OutNotWrittenTests(TestsWarningBase):
    """ANSWER-k750s34 point 2: an approval whose --out FILE cannot be written is still shown, with every warning."""
    WRITE_FAILED = 2   # as `client.py wait --out` answers a file it cannot write

    def run_out(self, target, *extra):
        """``(exit, stdout, stderr)`` of the approved run with ``--out target``; an escaping OSError is a failure."""
        reply = {'returncode': 0, 'stderr': '',
                 'stdout': json.dumps({'merge_gate': {'approved_head': self.h1, 'refusal': None}})}
        cli = argparse.Namespace(config=str(self.config), project='pp', actor='coordinator/s', out=str(target))
        with patch.object(client, 'request', return_value=reply), \
                patch('sys.stdout', new_callable=io.StringIO) as out, patch('sys.stderr', new_callable=io.StringIO) as err:
            try:
                code = client.premerge(['pp-task', '--head', self.h1, '--repo', str(self.repo.path), *extra], cli)
            except OSError as exc:
                self.fail('the approval was lost to an --out that cannot be written %s: %r; stdout %r'
                          % (MARK, exc, out.getvalue()))
        return code, out.getvalue(), err.getvalue()

    def check(self, target, number, shown=None):
        """Text and --json: stdout is the whole answer of the run without --out; stderr is the one line."""
        for extra in ((), ('--json',)):
            with self.subTest(extra=extra):
                code, wanted, err = self.premerge(self.h1, '--release', self.release, *extra)
                self.assertEqual((code, err), (0, ''))
                self.assertEqual(wanted.count('WARNING: '), 2, 'the fixture must give both warnings')
                code, out, err = self.run_out(target, '--release', self.release, *extra)
                self.assertEqual(out, wanted, 'the approval or a warning was not printed ' + MARK)
                self.assertEqual(code, self.WRITE_FAILED, 'the wrong exit for a failed --out ' + MARK)
                self.assertEqual((err.count('\n'), err[-1:]), (1, '\n'), 'not exactly one line %s: %r' % (MARK, err))
                self.assertIn('could not write', err)
                self.assertIn(shown or str(target), err, 'the line does not name the path ' + MARK)
                self.assertIn(os.strerror(number), err, 'the line does not give the OSError ' + MARK)

    def test_a_folder(self):
        self.diverged()
        self.check(self.tmp, errno.EISDIR if os.name == 'posix' else errno.EACCES)

    def test_a_missing_parent(self):
        self.diverged()
        self.check(self.tmp / 'missing' / 'answer.json', errno.ENOENT)
        self.assertFalse((self.tmp / 'missing').exists())

    @unittest.skipIf(hasattr(os, 'geteuid') and os.geteuid() == 0, 'root may write everywhere')
    def test_no_rights(self):
        self.diverged()
        kept = self.tmp / 'kept.json'
        kept.write_text('earlier')
        kept.chmod(0o400)
        self.addCleanup(kept.chmod, 0o600)
        self.check(kept, errno.EACCES)
        if POSIX:   # a folder's mode keeps nobody out on Windows
            locked = self.tmp / 'locked'
            locked.mkdir()
            locked.chmod(0o500)
            self.addCleanup(locked.chmod, 0o700)
            self.check(locked / 'answer.json', errno.EACCES)
        self.assertEqual(kept.read_text(), 'earlier')

    def test_a_full_disk(self):
        """Faked at the write: the file opens and takes a part, then ENOSPC, whose text names no path."""
        self.diverged()

        def full(path, data, *args, **kwargs):
            with open(path, 'w', encoding='utf-8') as stream:
                stream.write(data[:10])
            raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))
        with patch.object(client.Path, 'write_text', full):
            self.check(self.tmp / 'answer.json', errno.ENOSPC)

    def test_a_hostile_path_stays_on_the_one_line(self):
        """The failure is faked, because each system has its own error for a name with controls."""
        self.diverged()

        def missing(path, *args, **kwargs):
            raise OSError(errno.ENOENT, os.strerror(errno.ENOENT), str(path))
        with patch.object(client.Path, 'write_text', missing):
            self.check(self.tmp / 'missing\n\x1b[2J' / 'answer.json', errno.ENOENT,
                       shown=str(self.tmp / 'missing') + '\\n\\x1b[2J')


if __name__ == '__main__':
    unittest.main()
