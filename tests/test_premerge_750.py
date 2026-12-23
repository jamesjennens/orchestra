"""kittrial-5bb.750 slice 2f: ``client.py premerge TASK --head COMMIT``, the approval step (M12, M45).

``premerge`` reads ``review TASK`` and uses only its ``merge_gate`` block; every refusal
exits 3 before any git runs (the git runner is instrumented: ``subprocess.run`` and
``Popen`` in the client count every call). Fail closed: a missing, null or non-object
block never approves, which is what an older server and the in-process backend give.

Fail first: ``client.premerge`` and ``client.premerge_decision`` are read with getattr and
asserted in setUp.
"""
import argparse
import io
import json
import sys
import tempfile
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
        code, _out, _err = self.run_block({'approved_head': COMMIT_1, 'refusal': None})
        self.assertEqual(code, 0, 'the explicit-null control must approve')
        self.assertEqual(self.git, [])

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
                block = {'approved_head': approved, 'refusal': None}
                server = merge_gate.block_approves(block, head)
                code, out, err = self.run_block(block, head)
                self.assertEqual(code == 0, server, 'premerge and block_approves disagree on %r: premerge exit '
                                 '%d, block_approves %r (C-R750S2-20) %s' % (label, code, server, MARK))
                self.assertEqual(server, approves, 'block_approves is wrong on %r (C-R750S2-20) %s' % (label, MARK))
                self.assertEqual(code, 0 if approves else 3, 'premerge is wrong on %r (C-R750S2-20) %s'
                                 % (label, MARK))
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


if __name__ == '__main__':
    unittest.main()
