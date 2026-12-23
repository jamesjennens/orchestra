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


if __name__ == '__main__':
    unittest.main()
