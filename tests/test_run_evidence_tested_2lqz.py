"""``tested=passed`` and its run evidence (kittrial-2lqz slice S4): the check at the write, the live contribution
(Q-7a), the threading of the gate through every route, and the check of a stored record on every read.
"""
import copy
import importlib
import json
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
for folder in (str(ROOT), str(ROOT / 'tests')):
    if folder not in sys.path:
        sys.path.insert(0, folder)

import admin
import lifecycle
import recovery
import review_workflow as rw
import run_evidence
import task_files
import test_run_evidence_approve_2lqz as s3
from requirements import canonical_bytes, content_hash
from test_run_evidence_approve_2lqz import (BASE, CI, COMMIT, NAMES, OFF, OPERATOR, OTHER, OVERRIDE, REQUIRED, REVIEWER, TASK,
                                            WORKER, attach, contribute, document, evidence)

THIRD = 'e5' * 20
#: What the three ``tested=passed`` events of 2026-12-22 gave as evidence, in the form
#: ``native_event`` reads. The ids, commits and names here are made up; the evidence text is theirs.
EVENTS_1222 = [dict(schema_version=1, operation_id='switch-%d-tested' % number, task=TASK, dimension='tested', value='passed',
                    actor=WORKER, scope={'source_commit': COMMIT, 'integration_commit': '', 'release_id': '', 'environment': ''},
                    evidence=["reviewer gates recorded in this task's approval summary"], provenance=provenance)
               for number, provenance in ((1, 'performed'), (2, 'performed'), (3, 'reported'))]


def scope(commit=COMMIT):
    return {'source_commit': commit, 'integration_commit': '', 'release_id': '', 'environment': ''}


def fact(value='passed', dimension='tested', commit=COMMIT, **extra):
    return dict(dict(schema_version=1, operation_id='fact-1', task=TASK, dimension=dimension, value=value, actor=WORKER,
                     scope=scope(commit), evidence=['log'], provenance='performed'), **extra)


def withdraw(disposition=None):
    return dict(schema_version=1, operation='withdraw', operation_id='op-w', task=TASK, previous='c-1', contribution='c-1',
                reason='Not ready.', **({'disposition': disposition} if disposition else {}))


def second(**extra):
    return contribute(operation_id='op-9', previous='c-1', supersedes='c-1', commit=OTHER, accepted_tests=NAMES, **extra)


class Tracker(s3.Tracker):
    """The task row and its event rows; ``set-state`` writes an event as bd does."""

    def __init__(self, *payloads, commit=COMMIT):
        super().__init__(*payloads)
        self.events = []
        self.event(fact(content_hash(scope(commit)), 'lifecycle-scope', commit, operation_id='scope-1'))

    def event(self, payload, author=None):
        kept = [each for each in self.row['labels'] if not each.startswith(payload['dimension'] + ':')]
        self.row['labels'] = kept + ['%s:%s' % (payload['dimension'], payload['value'])]
        self.events.append({
            'id': '%s.%d' % (TASK, len(self.events) + 1), 'issue_type': 'event', 'created_by': author or payload['actor'],
            'created_at': '2026-12-09T12:00:%02dZ' % len(self.events), 'status': 'closed', 'title': 'State change',
            'description': 'Set %s to %s\n\nReason: %s%s' % (payload['dimension'], payload['value'], lifecycle.PREFIX,
                                                            canonical_bytes(payload).decode()),
            'dependencies': [{'depends_on_id': TASK, 'type': 'parent-child'}]})
        return self.events[-1]['id']

    def __call__(self, argv):
        if argv[:1] == ['set-state']:
            self.writes.append(argv)
            payload = json.loads(argv[argv.index('--reason') + 1][len(lifecycle.PREFIX):])
            return json.dumps({'event_id': self.event(payload, self.author)})
        if argv[:2] == ['export', '--all']:
            return ''.join(json.dumps(row) + '\n' for row in [self.row] + self.events)
        if argv[:1] == ['list']:
            return json.dumps(self.events)
        return super().__call__(argv)


class Base(s3.Base):
    def setUp(self):
        super().setUp()
        self.tracker = Tracker(contribute(accepted_tests=NAMES))

    def write(self, payload, actor=None, gate=REQUIRED, tracker=None, **options):
        tracker = tracker or self.tracker
        tracker.author = actor = actor or payload['actor']
        options = dict(dict(operators=[OPERATOR], owners={}, journal=self.project, review_writes=True), **options)
        if gate == 'left out':
            del options['review_writes']
        else:
            if 'ci_gate' not in lifecycle.apply_native.__code__.co_varnames:
                self.fail('apply_native takes no ci_gate')
            options['ci_gate'] = gate
        return lifecycle.apply_native(dict(payload, actor=actor), actor, tracker, **options)

    def accepted(self, payload, *arguments, **options):
        tracker = options.get('tracker') or self.tracker
        before = len(tracker.writes)
        try:
            self.write(payload, *arguments, **options)
        except ValueError as error:
            self.fail('refused: %s' % error)
        self.assertEqual(len(tracker.writes), before + 1)
        return lifecycle.native_event(tracker.events[-1])['payload']

    def good(self, **changes):
        return evidence(attach(self.project, document()), **changes)


GATES = (REQUIRED, OFF)


class Evidence(Base):
    def both(self, payload, *arguments, **expected):
        for gate in GATES:
            with self.subTest(gate=gate['mode']):
                self.refused(payload, *arguments, gate=gate, **expected)

    def test_the_events_of_1222_are_refused_now(self):
        for payload in EVENTS_1222:
            with self.subTest(event=payload['operation_id']):
                self.refused(payload, said='tested=passed refused: run_evidence is missing: run_id, tested_sha, file_sha256')

    def test_a_run_that_shows_every_named_test_passed_is_recorded(self):
        for gate in GATES:
            with self.subTest(gate=gate['mode']):
                self.tracker = Tracker(contribute(accepted_tests=NAMES))
                sent = self.good()
                self.assertEqual(self.accepted(fact(run_evidence=sent), gate=gate)['run_evidence'], sent)

    def test_a1(self):
        for name in ('run_id', 'tested_sha', 'file_sha256'):
            sent = self.good()
            del sent[name]
            self.both(fact(run_evidence=sent), said='tested=passed refused: run_evidence.%s is missing' % name)
        self.both(fact(run_evidence=self.good(run_id='ci:124')),
                  said='tested=passed refused: run_id ci:124 does not match the result file ci:123')

    def test_a2(self):
        self.both(fact(run_evidence=self.good(tested_sha=OTHER)),
                  said='tested=passed refused: tested_sha %s is not the accepted commit %s' % (OTHER, COMMIT))
        dirty = attach(self.project, document(tree_clean=False))
        self.both(fact(run_evidence=evidence(dirty)), words=['tested=passed refused: the result file says tree_clean is false'])

    def test_a6(self):
        self.both(fact(run_evidence=evidence('c3' * 32)), words=['tested=passed refused: ', 'file_sha256', 'not attached'])
        skipped = attach(self.project, document(tests={NAMES[0]: {'outcome': 'passed'}, NAMES[1]: {
            'outcome': 'skipped', 'reason': 'No module named engine'}}))
        self.both(fact(run_evidence=evidence(skipped)), words=['1 of 2 accepted_tests did not pass',
                                                              'm.C.two (skipped: No module named engine)'])
        lone = attach(self.project, document(tests={NAMES[0]: {'outcome': 'passed'}}))
        self.both(fact(run_evidence=evidence(lone)), words=['m.C.two (missing)'])
        twice = json.dumps(document()).replace('{"outcome": "passed"}', '{"outcome": "failed", "outcome": "passed"}', 1)
        self.both(fact(run_evidence=evidence(attach(self.project, twice.encode()))), words=['file_sha256'])
        self.tracker = Tracker(contribute())
        self.both(fact(run_evidence=self.good()), said='tested=passed refused: contribution c-1 names no accepted_tests')
        self.refused(fact(), words=['run_evidence is missing'])

    def test_without_the_gate_it_is_not_asked_for(self):
        self.assertNotIn('run_evidence', self.accepted(fact(), gate=OFF))

    def test_other_facts_are_not_judged(self):
        for payload in (fact('failed'), fact('pending'), fact(dimension='implemented')):
            for gate in (REQUIRED, None, {'mode': 'damaged'}):
                self.tracker = Tracker(contribute(), commit=THIRD)
                self.accepted(dict(payload, scope=scope(THIRD)), gate=gate)

    def test_a_gate_that_cannot_be_read_refuses(self):
        for gate in (None, {'mode': 'damaged', 'reason': 'x'}, {}, 'off'):
            for payload in (fact(), fact(run_evidence=self.good())):
                with self.subTest(gate=gate):
                    self.refused(payload, gate=gate, words=['tested=passed refused: project CI gate configuration is unreadable'])

    def test_a_caller_that_leaves_the_gate_out_writes_as_before(self):
        """Compatibility: with a contribution at the commit, and with none; and it reads NO-LOG."""
        for payloads in ((contribute(accepted_tests=NAMES),), ()):
            self.tracker = Tracker(*payloads)
            stored = self.accepted(fact(), gate='left out')
            self.assertEqual(stored, fact())
            state = state_of(self, stored, getattr(run_evidence, '_NOT_PASSED', None))
            self.assertEqual((state['state'], state['reason'], state['accepted']), ('NO-LOG', 'recorded without a gate', True))

    def test_the_write_switch(self):
        for extra in ({'run_evidence': self.good()}, {'run_evidence_override': OVERRIDE}):
            self.refused(fact(**extra), OPERATOR, review_writes=False, gate=OFF, words=[next(iter(extra)), 'review-writes on'])
        self.accepted(fact(), gate=OFF, review_writes=False)

    def test_a_null_field_is_refused(self):
        for name in ('run_evidence', 'run_evidence_override'):
            self.both(fact(**{name: None}), words=[name])

    def test_an_exact_retry_is_not_judged_again(self):
        """Not by the gate, the files, the contribution, or the write switch."""
        payload = fact(run_evidence=self.good())
        self.accepted(payload)
        written = len(self.tracker.writes)
        task_files.blob_path(self.project, payload['run_evidence']['file_sha256']).unlink()
        self.tracker.add(WORKER, rw.PREFIX + canonical_bytes(second()).decode())
        for options in ({}, {'review_writes': False}, {'gate': None}):
            self.assertTrue(self.write(payload, **options).get('reconciled'))
        self.assertEqual(len(self.tracker.writes), written)
        self.refused(dict(payload, run_evidence=dict(payload['run_evidence'], run_id='ci:9')), words=['already used'])

    def test_an_unknown_task_and_an_old_scope_keep_their_sentences(self):
        self.refused(fact(task='p-9'), words=['unknown lifecycle task'])
        self.refused(fact(commit=OTHER), words=['set matching lifecycle scope before recording facts'])


class LiveContribution(Base):
    """Q-7a: the commit is the live contribution's, once a gate, a field or a contribution says so."""

    def test_no_contribution(self):
        self.tracker = Tracker()
        said = 'tested=passed refused: this task has no live contribution'
        self.refused(fact(), said=said)
        self.refused(fact(run_evidence=self.good()), gate=OFF, said=said)
        self.refused(fact(run_evidence_override=OVERRIDE), OPERATOR, gate=OFF, said=said)
        self.accepted(fact(), gate=OFF)

    def test_an_older_and_an_unknown_commit(self):
        self.tracker = Tracker(contribute(accepted_tests=NAMES), second())
        older = ('tested=passed refused: source_commit %s is the commit of contribution c-1, which is superseded; '
                 'the live contribution is c-2 at %s' % (COMMIT, OTHER))
        for gate in (REQUIRED, OFF, 'left out'):
            with self.subTest(gate=gate):
                self.refused(fact(), gate=gate, said=older)
        self.refused(fact(run_evidence=self.good()), gate=OFF, said=older)
        self.tracker = Tracker(contribute(accepted_tests=NAMES), second(), commit=THIRD)
        self.refused(fact(commit=THIRD), gate=OFF,
                     said='tested=passed refused: source_commit %s matches no contribution on this task; the live contribution '
                          'is c-2 at %s' % (THIRD, OTHER))

    def test_the_live_commit_in_other_letters(self):
        self.tracker = Tracker(contribute(accepted_tests=NAMES), commit=COMMIT.upper())
        self.accepted(fact(commit=COMMIT.upper(), run_evidence=self.good()))

    def test_a_withdrawn_one(self):
        for disposition in (None, 'superseded'):
            self.tracker = Tracker(contribute(accepted_tests=NAMES), withdraw(disposition))
            self.refused(fact(), gate=OFF, said='tested=passed refused: this task has no live contribution')
        self.tracker = Tracker(contribute(accepted_tests=NAMES), withdraw(),
                               dict(second(), previous='c-2'))
        self.refused(fact(), gate=OFF, words=['contribution c-1, which is withdrawn; the live contribution is c-3'])

    def test_a_voided_one_never_was(self):
        """A conflicting contribution stops the read; once an operator voided it, the first one is live again."""
        self.tracker.add(WORKER, rw.PREFIX + canonical_bytes(contribute(operation_id='op-8', commit=OTHER)).decode())
        text = self.tracker.row['comments'][-1]['text']
        self.refused(fact(run_evidence=self.good()), words=['the review history cannot be read'])
        self.tracker.add(OPERATOR, recovery.PREFIX + canonical_bytes(dict(
            schema_version=1, operation='void-record', operation_id='v1', task=TASK, target='c-2', disposition='void',
            target_kind='contribution-review', target_sha256=recovery.digest(text), original=text, reason='Sent twice.',
            operator=OPERATOR)).decode())
        self.accepted(fact(run_evidence=self.good()))

    def test_a_chain_that_cannot_be_read(self):
        self.tracker = Tracker(contribute(accepted_tests=NAMES))
        self.tracker.add(WORKER, rw.PREFIX + canonical_bytes(contribute(operation_id='op-8')).decode())
        self.refused(fact(), gate=OFF, words=['tested=passed refused: the review history cannot be read: '])


class Override(Base):
    def test_who_may(self):
        for gate in GATES:
            with self.subTest(gate=gate['mode']):
                self.tracker = Tracker(contribute(accepted_tests=NAMES))
                payload = fact(run_evidence_override=OVERRIDE)
                self.refused(payload, REVIEWER, gate=gate, words=['only a listed operator may use run_evidence_override'])
                self.refused(payload, WORKER, gate=gate, operators=[OPERATOR, WORKER], words=['nobody overrides for their own work'])
                owners = {OPERATOR: 'o-1', 'holder': 'o-1'}
                self.tracker.row['assignee'] = 'holder'
                self.refused(payload, OPERATOR, gate=gate, owners=owners, words=["the task's assignee"])
                def unreadable():
                    raise ValueError('damaged')
                self.refused(payload, OPERATOR, gate=gate, owners=unreadable, words=['session registry is unreadable'])
                self.tracker.row['assignee'] = WORKER
                self.assertEqual(self.accepted(payload, OPERATOR, gate=gate)['run_evidence_override'], OVERRIDE)

    def test_it_excludes_evidence_and_lifts_nothing_else(self):
        self.refused(fact(run_evidence_override=OVERRIDE, run_evidence=self.good()), OPERATOR, words=['send one'])
        self.tracker = Tracker(contribute(accepted_tests=NAMES), second())
        self.refused(fact(run_evidence_override=OVERRIDE), OPERATOR, words=['which is superseded'])


def state_of(case, record, gate=OFF, approve=False, author=None, **context):
    """``acceptance_state`` as a reader calls it, over the tracker's row."""
    if not hasattr(run_evidence, 'acceptance_state'):
        case.fail('run_evidence.acceptance_state does not exist')
    operators = context.pop('operators', [OPERATOR])
    given = dict({'operators': operators, 'owners': {}, 'files': case.project, 'task': TASK,
                  'assignee': case.tracker.row['assignee'],
                  'chain': lambda: run_evidence.review_chain(case.tracker.row, operators, case.project)}, **context)
    return run_evidence.acceptance_state(dict(record, author=author or record.get('actor')), gate, given)


def unreadable():
    raise ValueError('damaged')


class OnRead(Base):
    """R-a to R-p of plan 3.3, each with the gate off and required. The records are written raw, around the kit.

    What is judged here is the one function every reader uses. ``review``, ``show``, ``acceptance-audit`` and
    ``release-check`` get it in later slices; the in-process backend's readers have it now.
    """

    def reads(self, record, state, reason=None, **options):
        found = {}
        for gate in GATES:
            with self.subTest(gate=gate['mode'], state=state, reason=reason):
                found = state_of(self, record, gate, **options)
                self.assertEqual(found['state'], state, found)
                self.assertEqual(found['accepted'], gate is OFF or state != 'NO-LOG')
                if reason is None:
                    self.assertNotIn('reason', found)
                else:
                    self.assertIn(reason, found['reason'])
        return found

    def raw(self, **extra):
        """A well-formed event that no writer of the kit judged, as a reader gets it."""
        self.tracker.event(fact(**extra))
        payload = lifecycle.native_event(self.tracker.events[-1])['payload']
        self.assertEqual(payload['value'], 'passed')
        return payload

    def approval(self, actor=REVIEWER, **extra):
        return dict(s3.approve(**extra), actor=actor)

    def test_r_a_no_evidence(self):
        for payload in EVENTS_1222:
            self.tracker.event(payload)
            self.reads(lifecycle.native_event(self.tracker.events[-1])['payload'], 'NO-LOG', 'no run evidence')

    def test_r_b_the_file_is_absent(self):
        self.reads(self.raw(run_evidence=evidence('c3' * 32)), 'NO-LOG', 'run evidence does not verify: the file of file_sha256')

    def test_r_c_it_verifies(self):
        sent = self.good()
        found = self.reads(self.raw(run_evidence=sent), 'LOGGED')
        self.assertEqual({key: found.get(key) for key in ('run_id', 'tested_sha', 'file_sha256', 'accepted_sha')},
                         dict(sent, accepted_sha=COMMIT))
        self.assertEqual(found.get('attested'), 'client-attested test results (unverified by server)')

    def test_r_c_each_claim_is_checked_again(self):
        for changes, reason in (({'run_id': 'ci:9'}, 'run_id ci:9'), ({'tested_sha': OTHER}, 'tested_sha'), ({'run_id': 7}, 'run_id')):
            self.reads(self.raw(run_evidence=self.good(**changes)), 'NO-LOG', 'run evidence does not verify: ')
            self.assertIn(reason, state_of(self, self.raw(run_evidence=self.good(**changes))).get('reason', ''))
        for made in (document(tree_clean=False), document(tests={NAMES[0]: {'outcome': 'passed'}})):
            self.reads(self.raw(run_evidence=evidence(attach(self.project, made))), 'NO-LOG', 'run evidence does not verify: ')

    def test_r_d_of_a_superseded_contribution(self):
        self.tracker = Tracker(contribute(accepted_tests=NAMES), second())
        self.reads(self.raw(run_evidence=self.good()), 'NO-LOG',
                   'source_commit %s is contribution c-1, replaced by c-2 at %s' % (COMMIT, OTHER))

    def test_r_e_of_a_withdrawn_contribution(self):
        self.tracker = Tracker(contribute(accepted_tests=NAMES), withdraw())
        self.reads(self.raw(run_evidence=self.good()), 'NO-LOG', 'the current contribution c-1 is withdrawn')

    def test_r_f_without_a_contribution(self):
        self.tracker = Tracker()
        self.reads(self.raw(run_evidence=self.good()), 'NO-LOG', 'no contribution on this task')

    def test_r_g_the_contribution_names_no_valid_tests(self):
        for extra in ({}, {'accepted_tests': []}, {'accepted_tests': ['a', 'a']}):
            self.tracker = Tracker(contribute(**extra))
            for record in (self.raw(run_evidence=self.good()), self.approval(run_evidence=self.good())):
                self.reads(record, 'NO-LOG', 'contribution c-1 names no valid accepted_tests')

    def test_r_h_both_fields(self):
        self.reads(self.raw(actor=OPERATOR, run_evidence=self.good(), run_evidence_override=OVERRIDE), 'NO-LOG',
                   'run_evidence and run_evidence_override are both present')

    def test_r_i_and_r_j_what_cannot_be_read(self):
        with mock.patch.dict('os.environ', {'ORCHESTRA_OPERATORS': OPERATOR}):
            for extra in ({'run_evidence': self.good()}, {'actor': OPERATOR, 'run_evidence_override': OVERRIDE}):
                self.reads(self.raw(**extra), 'NO-LOG', 'the operator list is unreadable', operators=None)
                self.reads(self.raw(**extra), 'NO-LOG', 'the session registry is unreadable', owners=unreadable)

    def test_r_k_an_override(self):
        found = self.reads(self.raw(actor=OPERATOR, run_evidence_override=OVERRIDE), 'OVERRIDE')
        self.assertEqual((found.get('override_reason'), found.get('override_by')), (OVERRIDE['reason'], OPERATOR))

    def test_r_k_by_someone_who_may_not_or_without_a_reason(self):
        for actor in (REVIEWER, WORKER):
            self.reads(self.raw(actor=actor, run_evidence_override=OVERRIDE), 'NO-LOG',
                       'override by an actor who may not override', operators=[OPERATOR, WORKER])
        for value in ({}, dict(OVERRIDE, reason=''), 'OVERRIDE'):
            self.reads(self.raw(actor=OPERATOR, run_evidence_override=value), 'NO-LOG', 'override has no valid reason')

    def test_r_l_an_approve_overridden_by_someone_who_may_not(self):
        owners = {OPERATOR: 'o-1', WORKER: 'o-1', 'holder': 'o-2', 'op-2': 'o-2'}
        reason = 'override by an actor who may not override'
        record = self.approval(OPERATOR, run_evidence_override=OVERRIDE)
        self.reads(record, 'NO-LOG', reason, approve=True, owners=owners)
        by_other = self.approval('op-2', run_evidence_override=OVERRIDE)
        listed = [OPERATOR, 'op-2']
        self.reads(by_other, 'NO-LOG', reason, owners=owners, operators=listed, assignee='holder')
        # The assignee at the time of the approval counts as well, whoever holds the task now.
        self.reads(dict(by_other, assignee_at_approval='holder'), 'NO-LOG', reason, owners=owners, operators=listed)
        self.reads(self.approval(REVIEWER, run_evidence_override=OVERRIDE), 'NO-LOG', reason)

    def test_r_m_an_approve_when_a_list_cannot_be_read(self):
        record = self.approval(OPERATOR, run_evidence_override=OVERRIDE)
        with mock.patch.dict('os.environ', {'ORCHESTRA_OPERATORS': OPERATOR}):
            self.reads(record, 'NO-LOG', 'the operator list is unreadable', operators=None)
        self.reads(record, 'NO-LOG', 'the session registry is unreadable', owners=unreadable)

    def test_r_n_an_approve_with_a_valid_override(self):
        self.reads(self.approval(OPERATOR, run_evidence_override=OVERRIDE), 'OVERRIDE')

    def test_r_o_a_forged_stamp(self):
        stamp = {'schema_version': 1, 'accepted_sha': COMMIT, 'gate': {'mode': 'required', 'source': 'file'},
                 'tests': {'named': 2, 'passed': 2}, 'attested': 'client'}
        self.reads(self.approval(acceptance_stamp=stamp), 'NO-LOG', 'no run evidence')
        self.reads(self.approval(acceptance_stamp=stamp, ci=CI), 'NO-LOG', 'CI summary only, no per-test result')
        good = self.good()
        self.reads(self.approval(acceptance_stamp=stamp, run_evidence=good), 'LOGGED')
        for forged in (dict(stamp, accepted_sha=OTHER), dict(stamp, tests={'named': 3, 'passed': 3}), 'x', None):
            self.reads(self.approval(acceptance_stamp=forged, run_evidence=good), 'NO-LOG', 'acceptance_stamp does not match')

    def test_r_p_the_chain_cannot_be_read(self):
        self.tracker.add(WORKER, rw.PREFIX + canonical_bytes(contribute(operation_id='op-8')).decode())
        self.reads(self.raw(run_evidence=self.good()), 'NO-LOG', 'the review history cannot be read')

    def test_an_approve_is_judged_by_the_contribution_it_names(self):
        self.tracker = Tracker(contribute(accepted_tests=NAMES), second())
        self.reads(self.approval(run_evidence=self.good()), 'LOGGED')
        self.reads(self.approval(contribution='c-7', run_evidence=self.good()), 'NO-LOG', 'c-7 is not on this task')

    def test_q16_an_approval_without_named_tests_is_never_accepted_under_the_gate(self):
        self.tracker = Tracker(contribute())
        self.reads(self.approval(ci=CI), 'NO-LOG', 'CI summary only, no per-test result')

    def test_a_gate_that_cannot_be_read_accepts_nothing_without_evidence(self):
        for gate in (None, {'mode': 'damaged'}):
            self.assertIs(state_of(self, self.raw(), gate)['accepted'], False)
            self.assertIs(state_of(self, self.raw(run_evidence=self.good()), gate)['accepted'], True)

    def test_nothing_in_a_record_makes_a_reader_fail(self):
        for value in (None, 7, 'x', [], {}, {'run_id': []}, evidence('c3' * 32, add_paths=7)):
            for name in ('run_evidence', 'run_evidence_override'):
                for record in (fact(**{name: value}), self.approval(**{name: value}), dict(fact(**{name: value}), scope=None)):
                    self.assertEqual(state_of(self, record)['state'], 'NO-LOG')
        self.assertEqual(state_of(self, self.raw(run_evidence=self.good()), files=None)['state'], 'NO-LOG')

    def test_a_file_is_read_once_for_one_command(self):
        record = self.raw(run_evidence=self.good())
        shared = {'verified': {}}
        with mock.patch.object(task_files, 'open_blob', wraps=task_files.open_blob) as opened:
            for _ in range(3):
                self.assertEqual(state_of(self, record, **shared)['state'], 'LOGGED')
            self.assertEqual(opened.call_count, 1)
            other = dict(record, run_evidence=dict(record['run_evidence'], run_id='ci:9'))
            self.assertEqual(state_of(self, other, **shared)['state'], 'NO-LOG')


class Endpoint(Base):
    """P3 and the web route, through endpoint.py with the project's own gate file."""

    def setUp(self):
        super().setUp()
        try:
            self.endpoint = importlib.import_module('endpoint')
        except ModuleNotFoundError as error:
            if error.name != 'fcntl':
                raise
            self.skipTest('endpoint.py imports fcntl (POSIX only)')
        (self.project / '.beads').mkdir()
        (self.project / '.beads' / 'metadata.json').write_text('{}', encoding='utf-8')
        config = self.root / 'deployment.private.json'
        config.write_text(json.dumps({'password': 'x', 'review_workflow_writes': True, 'operators': [OPERATOR]}), encoding='utf-8')
        config.chmod(0o600)
        self.gate()

    gate = s3.Endpoint.gate

    def said(self, payload, actor=WORKER):
        native = importlib.import_module('native')
        self.tracker.author = actor
        before = len(self.tracker.writes)
        with mock.patch.object(native, 'run', side_effect=lambda argv, env: subprocess.CompletedProcess(
                argv, 0, self.tracker(list(argv)[1:]), '')), \
                mock.patch.object(native, 'argv', side_effect=lambda r, p, a, sub: ['bd'] + list(sub)), \
                mock.patch.object(self.endpoint, 'environment', return_value={}):
            try:
                self.endpoint.execute(self.root, {'project': 'pp', 'actor': actor, 'action': 'lifecycle',
                                                  'args': [json.dumps(dict(payload, actor=actor))]})
            except ValueError as error:
                self.assertEqual(len(self.tracker.writes), before)
                return str(error)
        return None

    def test_the_lifecycle_action(self):
        self.assertIn('run_evidence is missing', str(self.said(fact())))
        self.gate('{not json')
        self.assertIn('configuration is unreadable', str(self.said(fact())))
        self.gate()
        self.assertIn('only a listed operator', str(self.said(fact(run_evidence_override=OVERRIDE))))
        self.assertIsNone(self.said(fact(run_evidence=self.good())))

    def test_the_web_writer_types_its_refusal(self):
        import web_lifecycle
        long = [name + 'x' * 180 for name in ('%02d.' % n for n in range(50))]
        self.tracker = Tracker(contribute(accepted_tests=long))
        digest = attach(self.project, document(tests={each: {'outcome': 'skipped', 'reason': 'r' * 160} for each in long}))
        self.tracker.author = WORKER
        class Run:
            attempted_write = False
            def __call__(_, argv):
                return self.tracker(argv)
        body = {'operation': 'fact', 'task': TASK, 'dimension': 'tested', 'value': 'passed', 'scope': scope(), 'evidence': ['log'],
                'provenance': 'performed'}
        def said(**changes):
            try:
                web_lifecycle.apply(dict(body, **changes), WORKER, Run(), self.project, 'pp', 'op-web', authority=lambda: True,
                                    parties=lambda actor: set(), operators=[OPERATOR], owners={}, ci_gate=REQUIRED, review_writes=True)
            except TypeError as error:
                self.fail(error)
            except web_lifecycle.LifecycleError as error:
                return error.status, getattr(error, 'refused', None), str(error)
            return 201, None, 'written'
        self.assertEqual(said()[:2], (409, 'run-evidence'))
        status, refused, text = said(run_evidence=evidence(digest))
        self.assertEqual((status, refused), (409, 'run-evidence'))
        self.assertEqual([each for each in long if each not in text], [])
        self.assertEqual(said(run_evidence=None)[0], 422)
        self.assertEqual(said(run_evidence_override=OVERRIDE)[0], 422)
        self.assertEqual(said(value='failed', run_evidence=evidence(digest))[0], 422)


class Strict(unittest.TestCase):
    """P14: the strict endpoint's ``lifecycle`` action, called as its own ``main`` calls it."""

    def test_the_lifecycle_action(self):
        from tools import strict_canonical_endpoint as strict
        case = Base('run')
        case.setUp()
        self.addCleanup(case.doCleanups)
        (case.root / 'deployment.private.json').write_text(
            json.dumps({'review_workflow_writes': True, 'operators': [OPERATOR]}), encoding='utf-8')
        class Canonical:
            root, path, run = case.root, case.project, case.tracker
        case.tracker.author = WORKER
        def said(payload):
            try:
                strict.dispatch(Canonical, {'project': 'pp', 'actor': payload['actor'], 'action': 'lifecycle',
                                            'args': [json.dumps(payload)], 'attachments': {}}, str(case.root))
            except ValueError as error:
                return str(error)
            return None
        (case.project / admin.CI_GATE_FILE).write_text(json.dumps(REQUIRED), encoding='utf-8')
        self.assertIn('run_evidence is missing', str(said(fact())))
        self.assertIsNone(said(fact(run_evidence=case.good())))
        self.assertEqual(len(case.tracker.writes), 1)


class WebReply(unittest.TestCase):
    """What the web service makes of the endpoint's typed refusal: its status, its words whole, and its type."""

    def test_the_stamp_is_no_field_the_web_takes(self):
        """It is refused before the field list is read; the list must not take it either."""
        import http_service
        for operation, fields in http_service.EndpointBackend.REVIEW_OPTIONAL_FIELDS.items():
            self.assertNotIn('acceptance_stamp', fields, operation)

    def test_both_routes(self):
        import http_service
        text = 'tested=passed refused: ' + '; '.join('%s (skipped: %s)' % ('n' * 200, 'r' * 160) for _ in range(50))
        backend = object.__new__(http_service.EndpointBackend)
        for action, reply, status in (
                ('web-lifecycle', {'returncode': 2, 'stdout': '', 'stderr': text + '\n', 'lifecycle_status': 409,
                                   'refused': 'run-evidence'}, 409),
                ('review', {'returncode': 2, 'stdout': '', 'stderr': 'ValueError: ' + text + '\n', 'refused': 'run-evidence'}, 422),
                ('bd', {'returncode': 2, 'stdout': '', 'stderr': 'ValueError: ' + text + '\n', 'refused': 'run-evidence'}, 422)):
            with self.subTest(action=action):
                failure = self.failure(http_service, backend, action, copy.deepcopy(reply))
                self.assertEqual(failure.status, status)
                self.assertIn(text, json.dumps([failure.message, failure.detail]))
                if action == 'web-lifecycle':
                    self.assertEqual(failure.detail, {'refused': 'run-evidence'})

    def failure(self, http_service, backend, action, reply):
        with mock.patch.object(http_service.EndpointBackend, '_ask', return_value=reply):
            try:
                backend._run(action, 'pp', WORKER, ['{}'], {})
            except http_service.HttpError as error:
                return error
        self.fail('no refusal')


if __name__ == '__main__':
    unittest.main()
