"""kittrial-5bb.750 slice 2: the head at merge-acquire (PLAN-k750-r11 §5 "Slice 2", 2a-2d).

The gate (``merge_gate.decide``) runs once, under the project lock, before any slot or
context read; its refusals answer through the host's rc 2 marker or the web's 409, and
every replay boundary judges it again. The probe counter of §5 (tests/k750_support.py)
tells task exports from slot probes, native takes and context opens.

Fail first (F15): every new symbol is looked up with getattr or a guarded import, and
each test's setUp asserts it is present with a message naming kittrial-5bb.750, so the
tests-only commit FAILS rather than ERRORS.
"""
import contextlib
import copy
import importlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock
from unittest.mock import patch

sys.path[:0] = [str(Path(__file__).resolve().parents[1]), str(Path(__file__).resolve().parent)]
import coordination  # noqa: E402
import http_authority  # noqa: E402
import review_workflow  # noqa: E402
import web_merge_slot  # noqa: E402
import k750_support as k  # noqa: E402
from k750_support import TASK, COMMIT_1, COMMIT_2, OPERATOR, CONTEXT, GATE, MARK  # noqa: E402

try:
    merge_gate = importlib.import_module('merge_gate')
except ImportError:
    merge_gate = None
endpoint = k.endpoint
NEEDS_ENDPOINT = unittest.skipIf(endpoint is None, 'endpoint imports fcntl (POSIX-only)')
CoordinatorRuleRefusal = review_workflow.CoordinatorRuleRefusal


def present(test, *names):
    """F15: assert each new symbol exists, so the tests-only commit fails, not errors."""
    test.assertIsNotNone(merge_gate, 'merge_gate module is missing ' + MARK)
    for owner, name in names:
        test.assertIsNotNone(getattr(owner, name, None), '%s.%s is missing %s' % (owner.__name__, name, MARK))


class GateCase(unittest.TestCase):
    """A fresh installation root with project ``pp``, the fake bd and the context spy."""

    rules = {}

    def setUp(self):
        present(self, (http_authority, 'journal_request_conflict'), (coordination, 'context_identity'),
                (review_workflow, 'approved_contribution'), (review_workflow, 'MergeApprovalRefusal'))
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root, self.project = k.make_root(directory.name, operators=['ops', OPERATOR], **self.rules)
        self.review = k.Review()
        self.contribution = self.review.contribute(COMMIT_1)
        self.approval = self.review.approve(self.contribution)
        self.native = k.Native(self.review.rows)
        self.spy = k.ContextSpy()
        installed = self.spy.installed()
        installed.__enter__()
        self.addCleanup(installed.__exit__, None, None, None)

    # -- helpers -------------------------------------------------------------
    def host(self, actor='ops', operation_id=None, **payload):
        return k.host(self.root, self.native, actor, k.acquire_payload(**payload), operation_id=operation_id)

    def context_bytes(self):
        path = self.project / CONTEXT
        return path.read_bytes() if path.exists() else None

    def assert_no_slot_io(self, before=None, label=''):
        self.assertEqual(self.native.slot_probes(), 0, 'slot probes on a refusal %s %s' % (label, MARK))
        self.assertEqual(self.native.takes(), 0, 'native takes on a refusal %s %s' % (label, MARK))
        self.assertEqual(self.spy.opens, [], 'context opens on a refusal %s %s' % (label, MARK))
        self.assertEqual(self.context_bytes(), before, 'the context changed on a refusal %s %s' % (label, MARK))

    def assert_marked(self, answer, code, sentence_part=None, label=''):
        """``label`` names the mutant the caller's test is for, in every message (kittrial-5bb.750)."""
        tag = (label + ' ' if label else '') + MARK
        self.assertEqual(answer.get('returncode'), 2, 'not refused with rc 2 %s %r' % (tag, answer))
        self.assertEqual(answer.get('refused'), 'coordinator-rule', 'the host marker is missing (M56) %s %r' % (tag, answer))
        self.assertEqual(answer.get('merge_gate_refusal'), code, 'wrong merge_gate_refusal (M56) %s %r' % (tag, answer))
        if sentence_part is not None:
            self.assertIn(sentence_part, answer['stderr'], tag)


@NEEDS_ENDPOINT
class HostGateTests(GateCase):
    """2a, 2d on the host: the head, the refusals, the marker and the counter."""

    def test_approved_head_acquires_and_pins_the_head_lowercased(self):
        answer = self.host(head=COMMIT_1.upper())
        self.assertEqual(answer['returncode'], 0, 'a mixed-case approved head was refused (M21) %s %r' % (MARK, answer))
        result = json.loads(answer['stdout'])
        self.assertTrue(result['acquired'])
        context = json.loads((self.project / CONTEXT).read_text())
        self.assertEqual(context, dict(holder='ops', task=TASK, target='main', head=COMMIT_1),
                         'mixed case must match and be pinned lowercased (M21) ' + MARK)
        self.assertEqual(self.native.takes(), 1)

    def test_headless_acquire_with_setting_off_writes_the_legacy_context(self):
        answer = self.host()
        self.assertEqual(answer['returncode'], 0, answer)
        self.assertEqual(json.loads((self.project / CONTEXT).read_text()),
                         dict(holder='ops', task=TASK, target='main'))

    def test_head_formats(self):
        """M21: full hex only; 40 and 64 pass the format, a short, spaced or non-hex head is invalid."""
        for head in (COMMIT_1[:39], ' ' + COMMIT_1, COMMIT_1 + ' ', 'g' * 40, '', None, 5):
            with self.subTest(head=head):
                payload = k.acquire_payload(head='x')
                payload['head'] = head
                self.native.calls.clear()
                with self.assertRaises(ValueError, msg='a malformed head was accepted (M21) ' + MARK) as caught:
                    k.host(self.root, self.native, 'ops', payload)
                self.assertNotIsInstance(caught.exception, CoordinatorRuleRefusal)
                self.assertIn('Invalid head', str(caught.exception), 'a malformed head was accepted (M21) ' + MARK)
                self.assert_no_slot_io()
        # A 64-hex head is a valid FORMAT: it is judged by the gate (not-approved here).
        answer = self.host(head='a' * 64)
        self.assert_marked(answer, 'not-approved')
        # A last-digit difference is refused.
        answer = self.host(head=COMMIT_1[:-1] + 'b')
        self.assert_marked(answer, 'not-approved', 'is not the approved head')
        self.assert_no_slot_io()

    def test_override_reason_is_an_unknown_field(self):
        payload = dict(k.acquire_payload(head=COMMIT_1), override_reason='urgent')
        with self.assertRaises(ValueError) as caught:
            k.host(self.root, self.native, 'ops', payload)
        self.assertIn('unexpected field', str(caught.exception))
        self.assertNotIn('refused', str(caught.exception))
        self.assert_no_slot_io()

    def test_two_separately_approved_revisions(self):
        """M4: the old head refuses and the current one passes."""
        second = self.review.contribute(COMMIT_2, supersedes=self.contribution)
        self.review.approve(second)
        answer = self.host(head=COMMIT_1)
        self.assert_marked(answer, 'not-approved', label='(M4)')
        self.assertIn(COMMIT_2, answer['stderr'], 'the old head was compared, not the current (M4) ' + MARK)
        self.assert_no_slot_io()
        answer = self.host(head=COMMIT_2)
        self.assertEqual(answer['returncode'], 0, 'the current approved head was refused (M4) %r' % answer)

    def test_current_commit_unapproved_with_head_equal_to_it(self):
        """M5: the head equal to the current commit must also be approved."""
        self.review.contribute(COMMIT_2, supersedes=self.contribution)
        answer = self.host(head=COMMIT_2)
        self.assert_marked(answer, 'not-approved', 'no head is approved', label='(M5)')
        self.assert_no_slot_io(label='(M5)')

    def test_refusals_answer_marked_rc2_before_any_slot_io(self):
        """M6, M56: every gate code on the host answers rc 2 with the marker, zero slot I/O."""
        cases = []

        def held():
            self.review.hold(self.contribution)

        def unreadable():
            self.review.issue['comments'].append(dict(id='broken', text=review_workflow.PREFIX + '{not json',
                                                      author='worker', created_at='2026-12-23T02:00:00Z'))

        def closed():
            self.review.issue['status'] = 'closed'

        def required():
            k.write_gate(self.project, True)

        def unapproved():
            self.review.contribute(COMMIT_2, supersedes=self.contribution)

        cases = [('held', held, dict(head=COMMIT_1)), ('chain-unreadable', unreadable, dict(head=COMMIT_1)),
                 ('task-closed', closed, dict(head=COMMIT_1)), ('head-required', required, {}),
                 ('not-approved', unapproved, dict(head=COMMIT_1))]
        for code, change, payload in cases:
            with self.subTest(code=code):
                self.setUp()
                change()
                for populated in (False, True):
                    self.native.calls.clear()
                    self.spy.opens.clear()
                    before = None
                    if populated:
                        (self.project / CONTEXT).write_text('{"holder":"x","task":"y","target":"z"}')
                        before = self.context_bytes()
                    answer = self.host(**payload)
                    self.assert_marked(answer, code)
                    self.assert_no_slot_io(before, code)
                    self.assertGreaterEqual(self.native.exports(), 1, 'the export is allowed (M57)')

    def test_task_row_refusals_answer_marked(self):
        """2a, M24, M56: missing, substring and duplicate rows give task-row, rc 2, zero slot I/O."""
        for label, rows, task in (('missing', [], TASK), ('substring', None, 'pp-ta'),
                                  ('duplicate', 'dup', TASK)):
            with self.subTest(row=label):
                self.native.calls.clear()
                self.native.rows = (self.review.rows if rows is None else
                                    [self.review.issue, copy.deepcopy(self.review.issue)] if rows == 'dup'
                                    else rows)
                answer = self.host(task=task, head=COMMIT_1)
                self.assert_marked(answer, 'task-row', 'must be exact')
                self.assert_no_slot_io(label=label)

    def test_masking_missing_slot_and_damaged_context_give_the_approval_refusal(self):
        """M6: a wrong head is refused by the gate, never by the slot's 503 or missing-slot answer."""
        self.native.slot_exists = False
        answer = self.host(head=COMMIT_2)
        self.assert_marked(answer, 'not-approved', label='(M6)')
        self.assertEqual(self.native.slot_probes(), 0, 'the slot was read before the gate (M6) ' + MARK)
        self.native.slot_exists = True
        (self.project / CONTEXT).write_text('{damaged')
        answer = self.host(head=COMMIT_2)
        self.assert_marked(answer, 'not-approved', label='(M6)')
        self.assertEqual(self.native.slot_probes(), 0, 'the slot was read before the gate (M6) ' + MARK)

    def test_closure(self):
        """M45: closed with a standing approval refuses task-closed; reopening acquires."""
        self.review.issue['status'] = 'closed'
        answer = self.host(head=COMMIT_1)
        self.assert_marked(answer, 'task-closed', 'the task is closed', label='(M45)')
        self.assert_no_slot_io(label='(M45)')
        # Headless with the setting off behaves as at base: closure is not judged.
        answer = self.host()
        self.assertEqual(answer['returncode'], 0, answer)
        k.host(self.root, self.native, 'ops', {'operation': 'merge-release'})
        self.review.issue['status'] = 'in_progress'
        answer = self.host(head=COMMIT_1)
        self.assertEqual(answer['returncode'], 0, answer)

    def test_closed_and_held_gives_the_hold(self):
        self.review.hold(self.contribution)
        self.review.issue['status'] = 'closed'
        self.assert_marked(self.host(head=COMMIT_1), 'held')

    def test_reacquisition_pins_the_head(self):
        """M11: a newly approved different head passes the gate, then fails the context comparison."""
        self.assertEqual(self.host(head=COMMIT_1)['returncode'], 0)
        original = self.context_bytes()
        second = self.review.contribute(COMMIT_2, supersedes=self.contribution)
        self.review.approve(second)
        with self.assertRaises(ValueError, msg='reacquisition ignored the head (M11) ' + MARK) as caught:
            self.host(head=COMMIT_2)
        self.assertIn('Already held with different or missing context', str(caught.exception),
                      'reacquisition ignored the head (M11) ' + MARK)
        self.assertEqual(self.context_bytes(), original)
        # An exact retry of the current approved head with the original context still differs.
        self.native.rows = self.review.rows

    def test_same_holder_identity(self):
        """2b: a legacy headless context reconciles a headless retry; head vs no head refuses."""
        self.assertEqual(self.host()['returncode'], 0)
        legacy = self.context_bytes()
        again = self.host()
        self.assertTrue(json.loads(again['stdout'])['reconciled'])
        with self.assertRaises(ValueError):
            self.host(head=COMMIT_1)
        self.assertEqual(self.context_bytes(), legacy)
        k.host(self.root, self.native, 'ops', {'operation': 'merge-release'})
        (self.project / CONTEXT).unlink()
        self.assertEqual(self.host(head=COMMIT_1)['returncode'], 0)
        headed = self.context_bytes()
        self.assertTrue(json.loads(self.host(head=COMMIT_1.upper())['stdout'])['reconciled'])
        with self.assertRaises(ValueError):
            self.host()
        self.assertEqual(self.context_bytes(), headed)

    def test_headless_with_setting_off_and_independent_approval(self):
        """Q3: a headless acquire is judged as at base; held and not independent gets the hold."""
        k.deployment(self.root, ['ops', OPERATOR], independent_approval=True)
        review = k.Review()
        contribution = review.contribute(COMMIT_1)
        review.approve(contribution, actor=k.review_fixture.AUTHOR)   # the author's own party
        self.native.rows = review.rows
        with self.assertRaises(CoordinatorRuleRefusal) as caught:
            self.host()
        self.assertIn('independent_approval', str(caught.exception))
        self.assertEqual(getattr(caught.exception, 'merge_gate_code', None), 'installation-rule',
                         'an installation-rule raise is untagged (M63) ' + MARK)
        review.hold(contribution)
        answer = self.host()
        self.assert_marked(answer, 'held')

    def test_plain_validation_errors_are_never_marked(self):
        for payload in (dict(k.acquire_payload(), extra=1), k.acquire_payload(target=''),
                        k.acquire_payload(head=COMMIT_1[:39])):
            with self.subTest(payload=payload):
                with self.assertRaises(ValueError) as caught:
                    k.host(self.root, self.native, 'ops', payload)
                self.assertNotIsInstance(caught.exception, CoordinatorRuleRefusal)

    def test_other_operations_still_raise(self):
        """M56: the rc 2 catch is scoped to coordinate merge-acquire; another operation's refusal raises."""
        marked = merge_gate.approval_refusal('refused for a check', 'not-approved')
        with patch.object(coordination, 'apply_native', side_effect=marked):
            with self.assertRaises(CoordinatorRuleRefusal, msg='the catch is not scoped to merge-acquire (M56)'):
                k.host(self.root, self.native, 'ops', {'operation': 'merge-check'})

    def test_effect_path_marks_coded_and_uncoded_holds_and_raises_installation_rules(self):
        """Path 2 (M56): the effect raising through the seam of §3.3.2."""
        hold = review_workflow.MergeHoldRefusal('merge-acquire refused for %s: held.' % TASK)
        coded = merge_gate.approval_refusal('merge-acquire refused for %s: closed.' % TASK, 'task-closed')
        rule = CoordinatorRuleRefusal('installation setting independent_approval is on')
        rule.merge_gate_code = 'installation-rule'
        for error, code in ((coded, 'task-closed'), (hold, None), (rule, 'raise')):
            with self.subTest(code=code):
                with patch.object(coordination, 'apply_native', side_effect=error):
                    if code == 'raise':
                        with self.assertRaises(CoordinatorRuleRefusal):
                            self.host(head=COMMIT_1)
                        continue
                    try:
                        answer = self.host(head=COMMIT_1)
                    except Exception as error:  # noqa: BLE001 - the mutant raises instead of answering
                        self.fail('the effect path raised %r instead of answering marked (M56) %s' % (error, MARK))
                self.assertEqual(answer.get('refused'), 'coordinator-rule', 'effect path unmarked (M56) %r' % answer)
                if code is None:
                    self.assertNotIn('merge_gate_refusal', answer)
                else:
                    self.assertEqual(answer.get('merge_gate_refusal'), code)

    def test_effect_path_task_row_through_the_direct_decision(self):
        """2a on the direct path (decision=None): jszp's task-row, rc 2 with the marker."""
        real = coordination.apply_native

        def direct(payload, actor, run, project, **options):
            options.pop('decision', None)
            return real(payload, actor, run, project, **options)

        self.native.rows = []
        # Drive it plainly: the identity check is bypassed by patching its decision only once.
        calls = []
        real_decide = merge_gate.decide

        def first_allows(*args, **kwargs):
            calls.append(1)
            if len(calls) == 1:
                return merge_gate.Decision(TASK, COMMIT_1, COMMIT_1, kwargs['inputs'])
            return real_decide(*args, **kwargs)

        with patch.object(coordination, 'apply_native', direct), patch.object(merge_gate, 'decide', first_allows):
            answer = self.host(head=COMMIT_1)
        self.assertEqual(len(calls), 2)
        self.assert_marked(answer, 'task-row', 'must be exact')
        self.assert_no_slot_io()


@NEEDS_ENDPOINT
class SettingTests(GateCase):
    """Q11, M47, M10: the setting reader fails closed; only a missing file reads off."""

    def test_damaged_settings_read_on_with_a_warning(self):
        valid = {'schema_version': 1, 'premerge_requires_head': False, 'set_by': 'ops',
                 'set_at': '2026-12-23T00:00:00Z', 'set_via': 'host', 'previous': None}
        path = self.project / GATE
        cases = {
            'unparseable': b'{not json', 'non-object': b'[1]',
            'missing key': json.dumps({k_: v for k_, v in valid.items() if k_ != 'previous'}).encode(),
            'extra key': json.dumps(dict(valid, extra=1)).encode(),
            'string false': json.dumps(dict(valid, premerge_requires_head='false')).encode(),
            'zero': json.dumps(dict(valid, premerge_requires_head=0)).encode(),
            'null': json.dumps(dict(valid, premerge_requires_head=None)).encode(),
            'schema string': json.dumps(dict(valid, schema_version='1')).encode(),
            '5000 bytes': json.dumps(valid).encode() + b' ' * 5000,
        }
        for label, data in cases.items():
            with self.subTest(case=label):
                path.write_bytes(data)
                read = merge_gate.settings(self.project)
                self.assertIs(read['premerge_requires_head'], True, 'damage read as off (M47) %s %s' % (label, MARK))
                self.assertEqual(read['source'], 'damaged')
                self.assertIn(GATE, read['warning'])
        target = self.project / 'real.json'
        target.write_text(json.dumps(valid))
        for label in ('symlink', 'dangling', 'fifo'):
            with self.subTest(case=label):
                path.unlink(missing_ok=True)
                if label == 'symlink':
                    os.symlink(target, path)
                elif label == 'dangling':
                    os.symlink(self.project / 'missing.json', path)
                else:
                    os.mkfifo(path)
                read = merge_gate.settings(self.project)
                self.assertIs(read['premerge_requires_head'], True, 'a %s read as off (M47) %s' % (label, MARK))
        path.unlink()
        self.assertEqual(merge_gate.settings(self.project), {'premerge_requires_head': False, 'source': 'default'})
        path.write_text(json.dumps(valid))
        self.assertEqual(merge_gate.settings(self.project), {'premerge_requires_head': False, 'source': 'record'})

    def test_two_projects_on_and_off(self):
        """M10: the setting is per project."""
        k.write_gate(self.project, True)
        answer = self.host()
        self.assert_marked(answer, 'head-required', 'requires the head', label='(M10)')
        self.assert_no_slot_io(label='(M10)')
        other = self.root / 'projects' / 'qq'
        (other / '.beads').mkdir(parents=True)
        (other / '.beads' / 'metadata.json').write_text('{}')
        request = {'project': 'qq', 'actor': 'ops', 'action': 'coordinate',
                   'args': [json.dumps(k.acquire_payload())], 'attachments': {}}
        with k.native_patched(self.native):
            answer = endpoint.execute(self.root, request)
        self.assertEqual(answer['returncode'], 0, 'the setting leaked across projects (M10) %r' % answer)

    def test_merge_check_shows_the_value_and_source(self):
        k.write_gate(self.project, True)
        answer = k.host(self.root, self.native, 'ops', {'operation': 'merge-check'})
        state = json.loads(answer['stdout'])
        self.assertIs(state['premerge_requires_head'], True)
        self.assertEqual(state['premerge_requires_head_source'], 'record')
        (self.project / GATE).write_text('{bad')
        state = json.loads(k.host(self.root, self.native, 'ops', {'operation': 'merge-check'})['stdout'])
        self.assertEqual(state['premerge_requires_head_source'], 'damaged')
        self.assertIn(GATE, state['premerge_requires_head_warning'])


class ContextReaderTests(unittest.TestCase):
    """2b, M28: the web snapshot reads a host-written extended context."""

    def setUp(self):
        present(self)
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.project = Path(directory.name)

    def snapshot(self, context, holder='ops'):
        (self.project / CONTEXT).write_text(json.dumps(context))

        def run(argv):
            slot = self.project.name + '-merge-slot'
            if argv[:2] == ['merge-slot', 'check']:
                return json.dumps(dict(available=False, holder=holder, waiters=[]))
            if argv == ['show', slot, '--json']:
                return json.dumps([dict(id=slot, status='in_progress', assignee='', labels=['gt:slot'])])
            raise AssertionError(argv)
        return web_merge_slot.snapshot(run, self.project)

    def test_extended_context_is_read_and_head_projected(self):
        try:
            state = self.snapshot(dict(holder='ops', task=TASK, target='main', head=COMMIT_1))
        except web_merge_slot.SlotError as error:
            self.fail('a context with head was rejected (%s) (M28) %s' % (error, MARK))
        self.assertEqual((state.get('context') or {}).get('head'), COMMIT_1, 'the head context was not read (M28) ' + MARK)

    def test_legacy_context_still_reads(self):
        state = self.snapshot(dict(holder='ops', task=TASK, target='main'))
        self.assertEqual(state['context'], dict(holder='ops', task=TASK, target='main'))

    def test_unknown_key_or_bad_head_is_503(self):
        for context in (dict(holder='ops', task=TASK, target='main', override='x'),
                        dict(holder='ops', task=TASK, target='main', head='G' * 40),
                        dict(holder='ops', task=TASK, target='main', head=COMMIT_1.upper())):
            with self.subTest(context=context):
                with self.assertRaises(web_merge_slot.SlotError) as caught:
                    self.snapshot(context)
                self.assertEqual(caught.exception.status, 503)


class ReadBlockTests(unittest.TestCase):
    """2c: the F04 table on task_gate, and M23's direct core test."""

    def setUp(self):
        present(self, (review_workflow, 'approved_contribution'))

    def gate(self, review):
        return merge_gate.task_gate(review.issue, [OPERATOR], None, independent_approval=False, owners=None)

    def assert_row(self, review, approved, code):
        gate = self.gate(review)
        self.assertEqual(gate['approved_head'], approved)
        self.assertEqual((gate['refusal'] or {}).get('code'), code)
        block = merge_gate.read_block(review.issue, [OPERATOR], None)
        self.assertEqual((block['approved_head'], (block['refusal'] or {}).get('code')), (approved, code),
                         'the read block is not task_gate (M49) ' + MARK)

    def test_f04_rows(self):
        r = k.Review(); c = r.contribute(COMMIT_1); r.approve(c)
        c2 = r.contribute(COMMIT_2, supersedes=c); r.approve(c2)
        self.assert_row(r, COMMIT_2, None)                                    # two approved revisions (M4)
        r = k.Review(); c = r.contribute(COMMIT_1); r.approve(c); r.contribute(COMMIT_2, supersedes=c)
        self.assert_row(r, None, 'not-approved')                              # supersedes
        r = k.Review(); c = r.contribute(COMMIT_1); r.approve(c); r.void_after_approval(c)
        gate = self.gate(r)
        self.assertIsNone(gate['approved_head'], 'a voided approval still stands (M22) ' + MARK)
        r = k.Review(); c = r.contribute(COMMIT_1); r.request_changes(c)
        self.assert_row(r, None, 'not-approved')                              # a blocking request
        r = k.Review(); c = r.contribute(COMMIT_1); r.approve(c); r.invite(c)
        self.assert_row(r, COMMIT_1, None)                                    # an invitation only
        r = k.Review(); c = r.contribute(COMMIT_1); r.approve(c); r.withdraw(c)
        self.assert_row(r, None, 'not-approved')                              # withdrawal
        r = k.Review(); c = r.contribute(COMMIT_1); r.approve(c); r.hold(c)
        self.assert_row(r, None, 'held')                                      # a hold
        r = k.Review(); c = r.contribute(COMMIT_1); r.approve(c); r.attest_failed(c, COMMIT_1)
        self.assert_row(r, None, 'held')                                      # failed verification
        r = k.Review(); c = r.contribute(COMMIT_1); r.approve(c); r.issue['status'] = 'closed'
        self.assert_row(r, COMMIT_1, 'task-closed')                           # closed, standing approval (M45)
        r = k.Review(); c = r.contribute(COMMIT_1); r.approve(c); r.hold(c); r.issue['status'] = 'closed'
        self.assert_row(r, None, 'held')                                      # closed and held

    def test_pending_requests_boundary_on_the_core(self):
        """M23: an awaiting-integration projection that carries pending_requests is not approved."""
        r = k.Review(); c = r.contribute(COMMIT_1); r.approve(c)
        ordered, state = review_workflow.approval_projection(r.issue, [OPERATOR])
        self.assertEqual(state['review_state'], 'awaiting-integration')
        found, _ = review_workflow.approved_contribution(ordered, state)
        self.assertIsNotNone(found)
        state = dict(state, pending_requests=[{'request': 'x'}])
        found, reason = review_workflow.approved_contribution(ordered, state)
        self.assertIsNone(found, 'pending_requests dropped from the core (M23) ' + MARK)
        self.assertTrue(reason)

    def test_independent_approval_state_is_unchanged(self):
        r = k.Review(); c = r.contribute(COMMIT_1); r.approve(c)
        self.assertEqual(review_workflow.independent_approval_state(r.issue, [OPERATOR]), (True, None))
        r = k.Review(); c = r.contribute(COMMIT_1)
        allowed, reason = review_workflow.independent_approval_state(r.issue, [OPERATOR])
        self.assertFalse(allowed)
        self.assertIn('no standing approval', reason)

    def test_fail_closed_reader(self):
        for block in (None, [], 'x', {'approved_head': COMMIT_1, 'refusal': {'code': 'held'}},
                      {'approved_head': COMMIT_2, 'refusal': None}, {}):
            self.assertFalse(merge_gate.block_approves(block, COMMIT_1), block)
        self.assertTrue(merge_gate.block_approves({'approved_head': COMMIT_1, 'refusal': None}, COMMIT_1.upper()))


class WebCase(GateCase):
    """The HTTP service with its endpoint in process (k750_support.web_harness)."""

    def setUp(self):
        super().setUp()
        self.answers = []
        self.harness, self.token = k.web_harness(self, self.root, self.native, capture=self.answers)
        self.principal = self.harness.service.authenticate(self.token)

    def acquire(self, key, **body):
        return k.web_acquire(self.harness, self.token, key, **body)

    def events(self, action='merge-slot.acquire'):
        return [e for e in self.harness.service.state['audit']
                if e['action'] == action and e['outcome'] == 'committed']

    def last_endpoint(self, operation=None):
        for request, answer in reversed(self.answers):
            if request.get('action') == 'web-merge-slot':
                body = json.loads(request['args'][0])
                if operation is None or body.get('operation') == operation:
                    return request, answer
        return None, None

    def reset_counters(self):
        self.native.calls.clear()
        self.spy.opens.clear()


@NEEDS_ENDPOINT
class WebGateTests(WebCase):
    def test_round_trip_of_the_head(self):
        """2d: the head sent on the route reaches apply_native, and the context holds it lowercased."""
        reply = self.acquire('rt-1', head=COMMIT_1.upper())
        self.assertEqual(reply.status, 200, reply.data)
        request, answer = self.last_endpoint('acquire')
        self.assertEqual(json.loads(request['args'][0]).get('head'), COMMIT_1.upper())
        context = json.loads((self.project / CONTEXT).read_text())
        self.assertEqual(context.get('head'), COMMIT_1)
        events = self.events()
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].get('head'), COMMIT_1, 'the audit event lacks the head ' + MARK)

    def test_web_refusals_have_one_shape_and_no_slot_io(self):
        """M60, M6: a refusal in slot_identity answers 409 with refused and the code, zero slot I/O."""
        cases = (('not-approved', dict(head=COMMIT_2), None),
                 ('task-row', dict(task='pp-ta', head=COMMIT_1), None),
                 ('head-required', {}, 'on'))
        for code, body, setting in cases:
            with self.subTest(code=code):
                if setting:
                    k.write_gate(self.project, True)
                self.reset_counters()
                reply = self.acquire('shape-' + code, **body)
                self.assertEqual(reply.status, 409, reply.data)
                _request, answer = self.last_endpoint('acquire')
                self.assertEqual(answer.get('merge_slot_status'), 409)
                self.assertEqual(answer.get('refused'), 'coordinator-rule', 'the web shape lost refused (M60) ' + MARK)
                self.assertEqual(answer.get('merge_gate_refusal'), code)
                self.assertEqual(reply.data['error']['message'], answer['stderr'].strip())
                self.assert_no_slot_io(label=code)
                (self.project / GATE).unlink(missing_ok=True)

    def test_web_independent_approval_refusal_is_installation_rule(self):
        """M63 on the web: the independent_approval refusal answers 409 with installation-rule."""
        k.deployment(self.root, ['ops', OPERATOR], independent_approval=True)
        review = k.Review()
        contribution = review.contribute(COMMIT_1)
        review.approve(contribution, actor=k.review_fixture.AUTHOR)
        self.native.rows = review.rows
        for body in ({}, dict(head=COMMIT_1)):
            with self.subTest(headed=bool(body)):
                self.reset_counters()
                reply = self.acquire('ia-%d' % len(body), **body)
                self.assertEqual(reply.status, 409, reply.data)
                _request, answer = self.last_endpoint('acquire')
                self.assertEqual(answer.get('merge_gate_refusal'), 'installation-rule',
                                 'an installation-rule refusal is untagged on the web (M63) ' + MARK)
                self.assertIn('independent_approval', answer['stderr'])
                self.assert_no_slot_io()

    def test_merge_slot_read_shows_the_setting(self):
        k.write_gate(self.project, True)
        reply = self.harness.request('GET', '/v1/projects/pp/merge-slot', token=self.token)
        self.assertEqual(reply.status, 200, reply.data)
        self.assertIs(reply.data.get('premerge_requires_head'), True)
        self.assertEqual(reply.data.get('premerge_requires_head_source'), 'record')

    def test_override_reason_is_refused_on_the_route_and_by_validate(self):
        reply = self.acquire('ovr', head=COMMIT_1)
        self.assertEqual(reply.status, 200)
        body = {'task_id': TASK, 'target': 'main', 'override_reason': 'urgent'}
        reply = self.harness.request('POST', '/v1/projects/pp/merge-slot/acquire', body, token=self.token,
                                     key='k750-ovr-2')
        self.assertEqual(reply.status, 422, reply.data)
        with self.assertRaises(web_merge_slot.SlotError) as caught:
            web_merge_slot.validate({'operation': 'acquire', 'task': TASK, 'target': 'main',
                                     'override_reason': 'x'})
        self.assertEqual(caught.exception.status, 422)
        for head in (COMMIT_1[:39], ' ' + COMMIT_1, 'g' * 40):
            with self.assertRaises(web_merge_slot.SlotError) as caught:
                web_merge_slot.validate({'operation': 'acquire', 'task': TASK, 'target': 'main', 'head': head})
            self.assertEqual(caught.exception.status, 422)

    def test_http_client_sends_the_head(self):
        """2d: http_client's acquire carries ``head`` only when given, and that body reaches the context."""
        import http_client
        sent = []
        client = http_client.Client('http://127.0.0.1:9')

        def capture(method, path, body=None, *, key=None, **_kwargs):
            sent.append((method, path, body, key))
            return {}
        with patch.object(client, 'request', capture):
            client.acquire_merge_slot('pp', TASK, 'main', key='k750-hc-1', head=COMMIT_1)
            client.acquire_merge_slot('pp', TASK, 'main', key='k750-hc-2')
        self.assertEqual(sent[0][2], {'task_id': TASK, 'target': 'main', 'head': COMMIT_1})
        self.assertEqual(sent[1][2], {'task_id': TASK, 'target': 'main'})
        reply = self.harness.request('POST', sent[0][1], sent[0][2], token=self.token, key=sent[0][3])
        self.assertEqual(reply.status, 200, reply.data)
        self.assertEqual(json.loads((self.project / CONTEXT).read_text()).get('head'), COMMIT_1)


@NEEDS_ENDPOINT
class ReplayTests(WebCase):
    """M29, M48: every cache and journal hit re-decides, with zero slot probes."""

    def world_changes(self):
        def revision():
            self.review.contribute(COMMIT_2, supersedes=self.contribution)

        def hold():
            self.review.hold(self.contribution)

        def close():
            self.review.issue['status'] = 'closed'

        def independence():
            k.deployment(self.root, ['ops', OPERATOR], independent_approval=True)
            review = k.Review()
            contribution = review.contribute(COMMIT_1)
            review.approve(contribution, actor=k.review_fixture.AUTHOR)
            self.native.rows = review.rows

        return (('not-approved', revision), ('held', hold), ('task-closed', close),
                ('installation-rule', independence))

    def fresh(self):
        self.tearDown_parts = None
        self.setUp()

    def test_http_receipt_replay(self):
        """(i): 409 with the sentence on a world change; the original answer otherwise, one event."""
        first = self.acquire('rcpt', head=COMMIT_1)
        self.assertEqual(first.status, 200, first.data)
        self.reset_counters()
        again = self.acquire('rcpt', head=COMMIT_1)
        self.assertEqual(again.status, 200, again.data)
        self.assertEqual(again.data, first.data)
        self.assertEqual(len(self.events()), 1)
        self.assertEqual((self.native.slot_probes(), self.native.takes(), self.spy.opens), (0, 0, []),
                         'an allowed receipt replay read the slot (M29) ' + MARK)
        for code, change in self.world_changes():
            with self.subTest(change=code):
                self.fresh()
                first = self.acquire('rcpt', head=COMMIT_1)
                self.assertEqual(first.status, 200, first.data)
                change()
                self.reset_counters()
                replay = self.acquire('rcpt', head=COMMIT_1)
                self.assertEqual(replay.status, 409, 'a receipt replay skipped the gate (M29/M48) %s %r'
                                 % (MARK, replay.data))
                self.assertEqual(len(self.events()), 1)
                self.assertEqual((self.native.slot_probes(), self.native.takes(), self.spy.opens), (0, 0, []),
                                 'a receipt replay read the slot (M29) ' + MARK)

    def test_backend_result_replay(self):
        """(ii): the receipt is unknown, so the retry reaches the backend result row."""
        service = self.harness.service

        def unknown():
            reserve = service.idempotency_reserve

            def reconcile(principal, project, route, key, body_hash, **options):
                result = reserve(principal, project, route, key, body_hash, **options)
                if result[0] == 'replay':
                    return 'reconcile', service._idempotency_key(principal, project, route, key), None
                return result
            return patch.object(service, 'idempotency_reserve', side_effect=reconcile)

        first = self.acquire('res', head=COMMIT_1)
        self.assertEqual(first.status, 200, first.data)
        self.reset_counters()
        with unknown():
            again = self.acquire('res', head=COMMIT_1)
        self.assertEqual(again.status, 200, again.data)
        self.assertEqual(len(self.events()), 1)
        self.assertEqual((self.native.slot_probes(), self.native.takes()), (0, 0))
        for code, change in self.world_changes() + (('head-required', None),):
            with self.subTest(change=code):
                self.fresh()
                service = self.harness.service
                headless = code == 'head-required'
                first = self.acquire('res', **({} if headless else dict(head=COMMIT_1)))
                self.assertEqual(first.status, 200, first.data)
                if headless:
                    k.write_gate(self.project, True)
                else:
                    change()
                self.reset_counters()
                with unknown():
                    replay = self.acquire('res', **({} if headless else dict(head=COMMIT_1)))
                self.assertEqual(replay.status, 409, 'a backend result replay skipped the gate (M29/M48) %s %r'
                                 % (MARK, replay.data))
                self.assertEqual(len(self.events()), 1)
                self.assertEqual((self.native.slot_probes(), self.native.takes(), self.spy.opens), (0, 0, []),
                                 'a backend replay read the slot (M29) ' + MARK)

    def test_web_endpoint_journal_replay(self):
        """(iii): the canonical answer, rc 2 with 409 and the marker; the stored envelope otherwise."""
        first = self.acquire('jr', head=COMMIT_1)
        self.assertEqual(first.status, 200, first.data)
        request, answer = self.last_endpoint('acquire')
        self.reset_counters()
        again = k.replay_direct(self.root, self.native, request, self.harness)
        self.assertEqual(again['returncode'], 0, again)
        self.assertIs(again.get('replayed'), True)
        self.assertEqual((self.native.slot_probes(), self.native.takes()), (0, 0))
        for code, change in self.world_changes():
            with self.subTest(change=code):
                self.fresh()
                self.assertEqual(self.acquire('jr', head=COMMIT_1).status, 200)
                request, answer = self.last_endpoint('acquire')
                change()
                self.reset_counters()
                replay = k.replay_direct(self.root, self.native, request, self.harness)
                self.assertEqual(replay['returncode'], 2, 'a journal replay skipped the gate (M29/M48) %s %r'
                                 % (MARK, replay))
                self.assertEqual(replay.get('merge_slot_status'), 409)
                self.assertEqual(replay.get('refused'), 'coordinator-rule')
                self.assertEqual(replay.get('merge_gate_refusal'), code if code != 'not-independent' else
                                 'installation-rule')
                self.assertEqual((self.native.slot_probes(), self.native.takes(), self.spy.opens), (0, 0, []))

    def test_host_endpoint_journal_replay(self):
        """(iv): rc 2 with the marker, or the Q13 raise for the installation rules."""
        changes = self.world_changes() + (('coordinator_writes', None),)
        for code, change in changes:
            with self.subTest(change=code):
                self.fresh()
                actor = 'w1' if code == 'coordinator_writes' else 'ops'
                first = self.host(actor=actor, operation_id='host-op', head=COMMIT_1)
                self.assertEqual(first['returncode'], 0, first)
                if code == 'coordinator_writes':
                    k.deployment(self.root, ['ops', OPERATOR], coordinator_writes=True)
                else:
                    change()
                self.reset_counters()
                if code in ('installation-rule', 'coordinator_writes'):
                    with self.assertRaises(CoordinatorRuleRefusal, msg='the host replay did not raise (M48)') as caught:
                        self.host(actor=actor, operation_id='host-op', head=COMMIT_1)
                    self.assertEqual(getattr(caught.exception, 'merge_gate_code', None), 'installation-rule')
                else:
                    replay = self.host(actor=actor, operation_id='host-op', head=COMMIT_1)
                    self.assertEqual(replay.get('returncode'), 2, 'a host journal replay skipped the gate (M29) %s %r'
                                     % (MARK, replay))
                    self.assert_marked(replay, code)
                self.assertEqual((self.native.slot_probes(), self.native.takes(), self.spy.opens), (0, 0, []))
        self.fresh()
        first = self.host(operation_id='host-ok', head=COMMIT_1)
        self.reset_counters()
        again = self.host(operation_id='host-ok', head=COMMIT_1)
        self.assertIs(again.get('replayed'), True, again)
        self.assertEqual(again['stdout'], first['stdout'])
        self.assertEqual((self.native.slot_probes(), self.native.takes()), (0, 0))


@NEEDS_ENDPOINT
class BindingTests(WebCase):
    """M58, M67: a backend result answers only its own acquire, read as one row."""

    def invoke(self, key, **body):
        payload = {'task_id': TASK, 'target': 'main'}
        payload.update(body)
        payload['actor'] = self.harness.service.bind_actor(self.principal, None)
        from http_authority import CAP_COORDINATE
        return self.harness.backend.invoke('merge-slot.acquire', self.principal, 'pp', payload, key,
                                           capability=CAP_COORDINATE)

    def gate_checks(self):
        return [r for r, _a in self.answers if r.get('action') == 'web-merge-slot'
                and json.loads(r['args'][0]).get('operation') == 'gate-check']

    def test_exact_replay_and_different_bodies(self):
        first = self.invoke('bind', head=COMMIT_1)
        self.assertTrue(first['holder_after'])
        context = self.context_bytes()
        self.answers.clear()
        again = self.invoke('bind', head=COMMIT_1)
        self.assertEqual(again, first)
        self.assertEqual(len(self.gate_checks()), 1)
        from http_auth import HttpError
        for label, body in (('task', dict(task_id='other-task', head=COMMIT_1)),
                            ('target', dict(target='release', head=COMMIT_1)),
                            ('head dropped', {}), ('head changed', dict(head=COMMIT_2)),
                            ('case only', dict(head=COMMIT_1.upper()))):
            with self.subTest(body=label):
                self.answers.clear()
                self.reset_counters()
                with self.assertRaises(HttpError, msg='a changed body replayed the stored result (M58) ' + MARK) as caught:
                    self.invoke('bind', **body)
                self.assertEqual(caught.exception.status, 409, 'a changed body was not a 409 (M58) ' + MARK)
                self.assertIn('Idempotency key reused with a different request payload', str(caught.exception.message
                              if hasattr(caught.exception, 'message') else caught.exception),
                              'a backend result answered another acquire (M58) ' + MARK)
                self.assertEqual(self.gate_checks(), [], 'gate-check before the binding (M58) ' + MARK)
                self.assertEqual(self.native.calls, [])
                self.assertEqual(self.context_bytes(), context)

    def test_head_added_and_mixed_case_identical(self):
        self.assertTrue(self.invoke('bind2')['holder_after'])
        from http_auth import HttpError
        with self.assertRaises(HttpError) as caught:
            self.invoke('bind2', head=COMMIT_1)
        self.assertEqual(caught.exception.status, 409)
        self.native.holder = None   # the web actor holds it; free the fake's slot

    def test_identical_mixed_case_retry_matches(self):
        first = self.invoke('bind3', head=COMMIT_1.upper())
        self.answers.clear()
        self.assertEqual(self.invoke('bind3', head=COMMIT_1.upper()), first)
        checks = self.gate_checks()
        self.assertEqual(len(checks), 1)
        self.assertEqual(json.loads(checks[0]['args'][0])['head'], COMMIT_1.upper())
        self.assertEqual(json.loads((self.project / CONTEXT).read_text())['head'], COMMIT_1)

    def test_lowercase_first_then_mixed_case_conflicts(self):
        self.invoke('bind4', head=COMMIT_1)
        from http_auth import HttpError
        with self.assertRaises(HttpError) as caught:
            self.invoke('bind4', head=COMMIT_1.upper())
        self.assertEqual(caught.exception.status, 409, 'the binding lowercased the head (M58) ' + MARK)

    def test_unbound_row_is_refused(self):
        service = self.harness.service
        result_key = self.harness.backend._result_key(self.principal, 'pp', 'merge-slot.acquire', 'old', None)
        with service.store.lock:
            service.result_put(result_key, {'acquired': True, 'holder': 'ops'})
            service.store.save()
        from http_auth import HttpError
        try:
            self.invoke('old', head=COMMIT_1)
        except HttpError as error:
            caught = mock.Mock(exception=error)
        except Exception as error:  # noqa: BLE001 - the mutant reaches the binding comparison
            self.fail('an unbound row reached the binding comparison: %r (M58) %s' % (error, MARK))
        else:
            self.fail('an unbound row was replayed (M58) ' + MARK)
        self.assertEqual(caught.exception.status, 409, 'an unbound row was not a 409 (M58) ' + MARK)
        self.assertIn('stored before its request was recorded', str(getattr(caught.exception, 'message', caught.exception)),
                      'an unbound row was replayed (M58) ' + MARK)
        self.assertEqual(self.gate_checks(), [])

    def test_world_change_after_a_matching_binding(self):
        self.invoke('bind5', head=COMMIT_1)
        self.review.hold(self.contribution)
        from http_auth import HttpError
        with self.assertRaises(HttpError) as caught:
            self.invoke('bind5', head=COMMIT_1)
        self.assertEqual(caught.exception.status, 409)

    def test_one_read_of_the_row(self):
        """M67: one records.get on a hit, none of the separate accessors."""
        self.invoke('one', head=COMMIT_1)
        service = self.harness.service
        counts = {'has_result': 0, 'result_get': 0, 'result_written_at': 0, 'result_record': 0}
        originals = {name: getattr(service, name) for name in counts}

        def counter(name):
            def wrapper(*args, **kwargs):
                counts[name] += 1
                return originals[name](*args, **kwargs)
            return wrapper

        with contextlib.ExitStack() as stack:
            for name in counts:
                stack.enter_context(patch.object(service, name, counter(name)))
            self.invoke('one', head=COMMIT_1)
        self.assertEqual(counts['result_record'], 1, 'the hit did not read one row (M67) ' + MARK)
        self.assertEqual((counts['has_result'], counts['result_get'], counts['result_written_at']), (0, 0, 0),
                         'the hit read the row through separate accessors (M67) ' + MARK)

    def test_expiry_between_samples_is_a_miss_or_a_hit(self):
        """M67: with the clock stepping past expiry, never the unbound 409."""
        self.invoke('exp', head=COMMIT_1)
        self.native.holder = None
        (self.project / CONTEXT).unlink()
        service = self.harness.service
        from http_auth import HttpError
        result_key = self.harness.backend._result_key(self.principal, 'pp', 'merge-slot.acquire', 'exp', None)
        for script in ('before', 'after'):
            with self.subTest(expiry=script):
                real_get = service.store.records.get
                calls = []

                def get(kind, key, *args, **kwargs):
                    # The row expires just before the one read ('before'), or just after it
                    # ('after'): any second read of the row sees it gone.
                    if kind == 'result' and key == result_key:
                        calls.append(kind)
                        if script == 'before' or len(calls) > 1:
                            return None
                    return real_get(kind, key, *args, **kwargs)

                with patch.object(service.store.records, 'get', side_effect=get):
                    try:
                        self.invoke('exp', head=COMMIT_1)
                    except HttpError as error:
                        self.assertNotIn('stored before its request was recorded',
                                         str(getattr(error, 'message', error)),
                                         'an expiry between reads was taken for an unbound row (M67) ' + MARK)


def lock_held(project):
    """Whether any open file description holds ``.coordination.lock`` (flock conflicts per OFD)."""
    import fcntl
    with open(Path(project) / '.coordination.lock', 'a') as probe:
        try:
            fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        fcntl.flock(probe, fcntl.LOCK_UN)
        return False


@NEEDS_ENDPOINT
class RuleLoadingTests(WebCase):
    """M59, M62, M63, M64, M65: the gate's inputs, where and how they are read."""

    def spies(self):
        """Spy every gate-input load (the whole call): records (name, lock held)."""
        calls = []
        stack = contextlib.ExitStack()
        for owner, name in ((endpoint, 'configured_coordinator_rules'), (endpoint, 'configured_operators'),
                            (merge_gate, 'locked_inputs')):
            original = getattr(owner, name)

            def make(original, name):
                def wrapper(*args, **kwargs):
                    calls.append((name, lock_held(self.project)))
                    return original(*args, **kwargs)
                return wrapper
            stack.enter_context(patch.object(owner, name, make(original, name)))
        return stack, calls

    def queued(self, start, change):
        """Hold the project lock, start ``start`` in a thread, wait until it waits, ``change``, release."""
        import fcntl
        waiting = threading.Event()
        tester = threading.current_thread()
        real_flock = fcntl.flock
        worker = {}

        def flock(handle, operation):
            # Any thread but the test's own: the web request is served on the harness's thread.
            if threading.current_thread() is not tester and operation in (fcntl.LOCK_EX, fcntl.LOCK_SH) \
                    and Path(getattr(handle, 'name', '')).name == '.coordination.lock':
                waiting.set()
            return real_flock(handle, operation)

        outcome = {}

        def run():
            try:
                outcome['answer'] = start()
            except BaseException as error:  # noqa: BLE001 - reported to the test thread
                outcome['error'] = error

        with open(self.project / '.coordination.lock', 'a') as held, patch.object(fcntl, 'flock', flock):
            real_flock(held, fcntl.LOCK_EX)
            thread = threading.Thread(target=run)
            worker['thread'] = thread
            thread.start()
            self.assertTrue(waiting.wait(30), 'the request never waited for the project lock')
            change()
            real_flock(held, fcntl.LOCK_UN)
        thread.join(60)
        return outcome

    def test_host_queued_acquire_judges_the_rule_on_file(self):
        """M59 host: coordinator_writes turned on while the acquire queues is judged (Q13 raise)."""
        outcome = self.queued(lambda: self.host(actor='w1', head=COMMIT_1),
                              lambda: k.deployment(self.root, ['ops', OPERATOR], coordinator_writes=True))
        self.assertIsInstance(outcome.get('error'), CoordinatorRuleRefusal,
                              'a queued acquire judged rules read before the lock (M59) %s %r' % (MARK, outcome))
        self.assertIsNone(self.native.holder)
        self.assertEqual(self.native.takes(), 0)

    def test_web_queued_acquire_judges_the_rule_on_file(self):
        """M59 web: independent_approval turned on while the acquire queues: 409, installation-rule."""
        review = k.Review()
        contribution = review.contribute(COMMIT_1)
        review.approve(contribution, actor=k.review_fixture.AUTHOR)
        self.native.rows = review.rows
        outcome = self.queued(lambda: self.acquire('queued', head=COMMIT_1),
                              lambda: k.deployment(self.root, ['ops', OPERATOR], independent_approval=True))
        reply = outcome.get('answer')
        self.assertIsNotNone(reply, outcome)
        self.assertEqual(reply.status, 409, 'a queued web acquire judged rules read before the lock (M59) %s %r'
                         % (MARK, reply.data))
        _request, answer = self.last_endpoint('acquire')
        self.assertEqual((answer['returncode'], answer.get('merge_slot_status'), answer.get('refused'),
                          answer.get('merge_gate_refusal')), (2, 409, 'coordinator-rule', 'installation-rule'))
        self.assertIn('independent_approval', answer['stderr'])
        self.assertEqual(self.native.takes(), 0)

    def test_read_arm_judges_the_rule_on_file(self):
        """M59 read arm: a gate-check queued behind the lock answers the tightened rule."""
        review = k.Review()
        contribution = review.contribute(COMMIT_1)
        review.approve(contribution, actor=k.review_fixture.AUTHOR)
        self.native.rows = review.rows
        from http_auth import HttpError
        outcome = self.queued(lambda: self.harness.backend.merge_acquire_replay_guard(self.principal, 'pp', TASK,
                                                                                       COMMIT_1),
                              lambda: k.deployment(self.root, ['ops', OPERATOR], independent_approval=True))
        self.assertIsInstance(outcome.get('error'), HttpError,
                              'the read arm judged rules read before the lock (M59) %s %r' % (MARK, outcome))
        self.assertEqual(outcome['error'].status, 409)

    def test_every_gate_input_load_is_under_the_lock_once(self):
        """M59's guard: zero loads before the lock, each exactly once under it; one warning."""
        k.deployment(self.root, 5)
        for label, call in (('host', lambda: self.host(head=COMMIT_1)),
                            ('web', lambda: self.acquire('spy-web', head=COMMIT_1)),
                            ('gate-check', lambda: self.harness.backend.merge_acquire_replay_guard(
                                self.principal, 'pp', TASK, COMMIT_1))):
            with self.subTest(path=label):
                if label == 'web':
                    k.host(self.root, self.native, 'ops', {'operation': 'merge-release'})
                    (self.project / CONTEXT).unlink(missing_ok=True)
                self.answers.clear()
                stack, calls = self.spies()
                with stack:
                    answer = call()
                before = [name for name, held in calls if not held]
                self.assertEqual(before, [], 'a gate input was loaded before the lock (M59) %s %r' % (MARK, calls))
                for name in ('configured_coordinator_rules', 'configured_operators', 'locked_inputs'):
                    self.assertEqual(sum(1 for n, _ in calls if n == name), 1, '%s %r' % (name, calls))
                if label == 'host':
                    self.assertEqual(answer['returncode'], 0, answer)
                    self.assertEqual(answer['stderr'].count('deployment operators unreadable'), 1,
                                     'the operator warning is not given exactly once (M64) ' + MARK)
                elif label == 'web':
                    self.assertEqual(answer.status, 200, answer.data)
                    _request, envelope = self.last_endpoint('acquire')
                    self.assertEqual(envelope['stderr'].count('deployment operators unreadable'), 1,
                                     'the operator warning is not given exactly once (M64) ' + MARK)

    def test_malformed_operator_list_never_refuses(self):
        """M64: operators is 5, every rule off; host headless, headed and web acquires succeed."""
        k.deployment(self.root, 5)
        for label in ('headless', 'headed'):
            with self.subTest(acquire=label):
                answer = self.host(**({} if label == 'headless' else dict(head=COMMIT_1)))
                self.assertEqual(answer['returncode'], 0, 'a malformed operator list refused (M64) %s %r'
                                 % (MARK, answer))
                self.assertEqual(answer['stderr'].count('deployment operators unreadable'), 1)
                k.host(self.root, self.native, 'ops', {'operation': 'merge-release'})
                (self.project / CONTEXT).unlink()
        reply = self.acquire('m64', head=COMMIT_1)
        self.assertEqual(reply.status, 200, 'a malformed operator list refused the web (M64) %s %r'
                         % (MARK, reply.data))

    def test_damaged_registry_listed_operator_headed_and_gate_check(self):
        """M62: a listed operator acquires with a damaged registry; sessions.owners is never read."""
        import sessions
        k.deployment(self.root, ['ops', OPERATOR], coordinator_writes=True)
        (self.project / '.sessions.json').write_text('{ this is not JSON', encoding='utf-8')
        reads = []
        real_owners = sessions.owners

        def owners(path, *args, **kwargs):
            reads.append(path)
            return real_owners(path, *args, **kwargs)

        with patch.object(sessions, 'owners', owners):
            try:
                answer = self.host(actor='ops', head=COMMIT_1)
            except (CoordinatorRuleRefusal, ValueError) as error:
                self.fail('listed operator refused with a damaged registry (M62): %r' % (error,))
            self.assertEqual(len(reads), 0, 'listed operator refused with a damaged registry (M62): '
                                            'sessions.owners was read %d times' % len(reads))
            self.assertEqual(answer['returncode'], 0, 'listed operator refused with a damaged registry (M62): %s'
                             % answer['stderr'])
            self.assertTrue(json.loads(answer['stdout'])['acquired'])
            # The gate-check replay arm, as the same listed operator's web principal is not 'ops':
            # judged with verified web authority, so coordinator_writes is skipped and nothing is read.
            try:
                self.harness.backend.merge_acquire_replay_guard(self.principal, 'pp', TASK, COMMIT_1)
            except Exception as error:  # noqa: BLE001
                self.fail('listed operator refused with a damaged registry (M62): %r' % (error,))
            self.assertEqual(len(reads), 0, 'listed operator refused with a damaged registry (M62): gate-check read it')

    def test_damaged_registry_with_independent_approval_raises_base_sentence(self):
        k.deployment(self.root, ['ops', OPERATOR], independent_approval=True)
        (self.project / '.sessions.json').write_text('{ this is not JSON', encoding='utf-8')
        for body in ({}, dict(head=COMMIT_1)):
            with self.subTest(headed=bool(body)):
                with self.assertRaises(CoordinatorRuleRefusal) as caught:
                    self.host(actor='ops', **body)
                self.assertIn('session registry cannot be read', str(caught.exception))
                self.assertEqual(getattr(caught.exception, 'merge_gate_code', None), 'installation-rule',
                                 'the registry raise is untagged (M63) ' + MARK)

    def test_every_installation_rule_raise_is_tagged(self):
        """M63 on the host, and the read block for the independence fixtures."""
        k.deployment(self.root, ['ops', OPERATOR], coordinator_writes=True)
        with self.assertRaises(CoordinatorRuleRefusal) as caught:
            self.host(actor='w1', head=COMMIT_1)
        self.assertEqual(getattr(caught.exception, 'merge_gate_code', None), 'installation-rule',
                         'coordinator_writes raise untagged (M63) ' + MARK)
        (self.project / '.sessions.json').write_text('{ bad', encoding='utf-8')
        with self.assertRaises(CoordinatorRuleRefusal) as caught:
            self.host(actor='w1', head=COMMIT_1)
        self.assertEqual(getattr(caught.exception, 'merge_gate_code', None), 'installation-rule',
                         'the loader raise inside listed_operator_actor is untagged (M63) ' + MARK)
        # The coordinator_writes-only control: the read block judges no actor.
        read = k.host_read(self.root, self.native, 'w1', 'review', [TASK])
        block = json.loads(read['stdout'])['merge_gate']
        self.assertEqual((block['approved_head'], block['refusal']), (COMMIT_1, None))
        (self.project / '.sessions.json').unlink()
        k.deployment(self.root, ['ops', OPERATOR], independent_approval=True)
        review = k.Review()
        contribution = review.contribute(COMMIT_1)
        review.approve(contribution, actor=k.review_fixture.AUTHOR)
        self.native.rows = review.rows
        for body in ({}, dict(head=COMMIT_1)):
            with self.subTest(headed=bool(body)):
                with self.assertRaises(CoordinatorRuleRefusal) as caught:
                    self.host(actor='ops', **body)
                self.assertEqual(getattr(caught.exception, 'merge_gate_code', None), 'installation-rule',
                                 'independent_approval raise untagged (M63) ' + MARK)
        read = k.host_read(self.root, self.native, 'ops', 'review', [TASK])
        self.assertEqual(json.loads(read['stdout'])['merge_gate']['refusal']['code'], 'not-independent')


class DirectCallerTests(unittest.TestCase):
    """M65: a direct library caller's explicit inputs decide; no installation file is read."""

    def setUp(self):
        present(self)
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.project = Path(directory.name)
        review = k.Review()
        contribution = review.contribute(COMMIT_1)
        review.approve(contribution, actor=k.review_fixture.AUTHOR)   # self-approved
        self.native = k.Native(review.rows)
        self.loads = []
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        if endpoint is not None:
            for name in ('configured_coordinator_rules', 'configured_operators'):
                stack.enter_context(patch.object(endpoint, name, side_effect=lambda *a, _n=name, **kw:
                                                 self.loads.append(_n)))

    def test_apply_native_judges_its_arguments(self):
        with self.assertRaises(CoordinatorRuleRefusal) as caught:
            coordination.apply_native(k.acquire_payload(head=COMMIT_1), 'ops', self.native, self.project,
                                      independent_approval=True, operators=[OPERATOR])
        self.assertIn('independent_approval', str(caught.exception),
                      'a direct caller judged the root instead of its arguments (M65) ' + MARK)
        self.assertEqual(self.native.takes(), 0)
        result = coordination.apply_native(k.acquire_payload(head=COMMIT_1), 'ops', self.native, self.project,
                                           independent_approval=False, operators=[OPERATOR])
        self.assertTrue(result['acquired'], 'explicit False was not judged off (M65) ' + MARK)
        self.assertEqual(self.loads, [], 'a direct caller read the installation (M65) ' + MARK)

    def test_web_apply_three_error_forms(self):
        with self.assertRaises(CoordinatorRuleRefusal) as caught:
            web_merge_slot.apply({'operation': 'acquire', 'task': TASK, 'target': 'main', 'head': COMMIT_1},
                                 'ops', self.native, self.project, 'op-1', independent_approval=True,
                                 operators=[OPERATOR])
        self.assertNotIsInstance(caught.exception, web_merge_slot.SlotError,
                                 'a rule refusal was wrapped as SlotError (M65) ' + MARK)
        self.assertEqual(getattr(caught.exception, 'merge_gate_code', None), 'installation-rule')
        for payload in ({'operation': 'acquire', 'task': TASK, 'target': 'main', 'extra': 1},
                        {'operation': 'acquire', 'task': 'bad id!', 'target': 'main'},
                        {'operation': 'acquire', 'task': TASK, 'target': ''},
                        {'operation': 'acquire', 'task': TASK, 'target': 'main', 'head': COMMIT_1[:39]}):
            with self.subTest(payload=payload):
                self.native.calls.clear()
                with self.assertRaises(web_merge_slot.SlotError) as caught:
                    web_merge_slot.apply(payload, 'ops', self.native, self.project, 'op-2')
                self.assertEqual(caught.exception.status, 422, 'a validation error was not 422 (M65) ' + MARK)
                self.assertEqual(self.native.calls, [])
        with patch.object(coordination, 'apply_native', side_effect=ValueError('native said no')):
            with self.assertRaises(web_merge_slot.SlotError) as caught:
                web_merge_slot.apply({'operation': 'acquire', 'task': TASK, 'target': 'main'}, 'ops', self.native,
                                     self.project, 'op-3', operators=[OPERATOR])
        self.assertEqual((caught.exception.status, str(caught.exception)), (409, 'native said no'))


class WebFormTests(unittest.TestCase):
    """D05: with premerge_requires_head on the head input is required; head is sent only when non-empty."""

    def test_take_slot_form_and_api_body(self):
        present(self)
        import shutil
        from test_http_web import run_node_module
        node = shutil.which('node')
        self.assertIsNotNone(node, 'node is required for the web form test ' + MARK)
        kit = Path(__file__).resolve().parents[1]
        done = run_node_module(self, node, 'await import(process.argv[1])',
                               (kit / 'tests' / 'web_merge_gate_form_750.mjs').as_uri(),
                               (kit / 'tests' / 'web_dom_shim.mjs').as_uri(),
                               (kit / 'web' / 'js' / 'views' / 'merge_slot.js').as_uri(),
                               (kit / 'web' / 'js' / 'api.js').as_uri())
        self.assertEqual(done.returncode, 0, done.stderr[-3000:])
        seen = json.loads(done.stdout.strip().splitlines()[-1])
        self.assertIs(seen['onRequired'], True, 'the head input is not required with the setting on ' + MARK)
        self.assertIs(seen['offRequired'], False)
        self.assertEqual(seen['onSent'], ['A' * 40])
        self.assertEqual(seen['offSent'], [None])
        self.assertEqual(seen['blankSent'], [None])
        self.assertEqual(seen['bodies'], [{'task_id': 'pp-task', 'target': 'main', 'head': 'a' * 40},
                                          {'task_id': 'pp-task', 'target': 'main'},
                                          {'task_id': 'pp-task', 'target': 'main'}])


if __name__ == '__main__':
    unittest.main()
