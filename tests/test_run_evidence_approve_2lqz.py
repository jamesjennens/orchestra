"""The approve gate for run evidence (kittrial-2lqz slice S3): the checks A1, A2 and A6, the override A4,
the server's stamp and its size rule, and the contribution that must name its tests.

Everything here goes through a writer the kit has: ``review_workflow.execute``, ``work.execute``,
``endpoint.execute``, and the web service over the strict endpoint. A refusal writes nothing.
"""
import contextlib
import hashlib
import importlib
import inspect
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
for folder in (str(ROOT), str(ROOT / 'tests')):
    if folder not in sys.path:
        sys.path.insert(0, folder)

import admin
import review_workflow as rw
import run_evidence
import task_files
import work
from requirements import canonical_bytes

TASK = 'p-1'
COMMIT, OTHER, BASE = 'a1' * 20, 'd4' * 20, 'b2' * 20
WORKER, REVIEWER, OPERATOR, ATTACHER = 'worker', 'reviewer', 'operator-main', 'attacher'
NAMES = ['m.C.one', 'm.C.two']
REPO = 'owner/name'
OVERRIDE = {'record': 'OVERRIDE', 'reason': 'The engine host is down; checked by hand.'}
OFF = {'mode': 'off'}
REQUIRED = {'schema_version': 1, 'mode': 'required', 'repository': REPO, 'workflow': 'Tests', 'required_jobs': ['unit'],
            'set_by': OPERATOR, 'set_at': '2026-12-07T12:00:00Z'}
#: The one ``ci`` summary these tests send with an approve under a required gate.
CI = {'run_id': 123, 'head_sha': COMMIT, 'workflow': 'Tests', 'url': 'https://github.com/owner/name/actions/runs/123',
      'jobs': {'unit': 'success'}}


def contribute(**extra):
    return dict(dict(schema_version=1, operation='contribute', operation_id='op-1', task=TASK, previous=None,
                     repository=REPO, commit=COMMIT, base_commit=BASE, summary='Delivered.', supersedes=None,
                     delivery={'kind': 'remote', 'remote': 'origin', 'branch': 'topic'}), **extra)


def approve(**extra):
    return dict(dict(schema_version=1, operation='approve', operation_id='op-2', task=TASK, previous='c-1',
                     contribution='c-1', summary='Fine.'), **extra)


def document(**changes):
    """A result file in which every named test passed, on the accepted commit and a clean tree."""
    made = {'schema_version': 1, 'kind': 'test-results-v1', 'run_id': 'ci:123', 'tested_sha': COMMIT, 'tree_clean': True,
            'platform': 'x', 'python': '3.10', 'started_at': 'a', 'finished_at': 'b',
            'tests': {name: {'outcome': 'passed'} for name in NAMES}, 'modules': {}}
    made.update(changes)
    return made


def attach(project, data, task=TASK, **changes):
    """A live file of the task, put where the kit's own writer puts it. Answers its digest."""
    data = data if isinstance(data, bytes) else json.dumps(data).encode()
    digest = hashlib.sha256(data).hexdigest()
    task_files.blob_path(project, digest, create=True).write_bytes(data)
    task_files._write_entry(project, dict({
        'schema_version': 1, 'task': task, 'sha256': digest, 'name': 'test-results.json', 'bytes': len(data),
        'media_type': task_files.OPAQUE, 'direction': 'from-worker', 'note': None, 'by': ATTACHER,
        'at': '2026-12-08T00:00:00Z', 'record_comment': 'f-1', 'withdrawn': None}, **changes))
    return digest


def evidence(digest, **changes):
    return dict({'run_id': 'ci:123', 'tested_sha': COMMIT, 'file_sha256': digest}, **changes)


class Tracker:
    """A native runner over one task row; it keeps every write."""

    def __init__(self, *payloads):
        self.row = {'id': TASK, 'issue_type': 'task', 'status': 'open', 'assignee': WORKER, 'title': 'T', 'labels': [],
                    'description': '', 'comments': []}
        self.writes = []
        for payload in payloads:
            self.add(REVIEWER if payload['operation'] == 'approve' else WORKER, rw.PREFIX + canonical_bytes(payload).decode())

    def add(self, author, text):
        number = len(self.row['comments']) + 1
        self.row['comments'].append({'id': 'c-%d' % number, 'author': author, 'text': text,
                                     'created_at': '2026-12-07T12:00:%02dZ' % number})
        return 'c-%d' % number

    def __call__(self, argv):
        if argv[:2] == ['export', '--all']:
            return json.dumps(self.row) + '\n'
        if argv[:2] == ['comments', 'add']:
            self.writes.append(argv)
            return json.dumps({'id': self.add(self.author, argv[3])})
        if argv[:1] == ['show']:
            return json.dumps([self.row])
        if argv[:1] == ['update']:
            self.writes.append(argv)
            return json.dumps(self.row)
        raise AssertionError('unexpected native command %r' % (argv,))

    def record(self):
        return json.loads(self.row['comments'][-1]['text'].partition('\n')[2])


class Base(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.project = self.root / 'projects' / 'pp'
        self.project.mkdir(parents=True)
        self.tracker = Tracker(contribute(accepted_tests=NAMES))

    def write(self, payload, actor=None, gate=REQUIRED, tracker=None, **options):
        actor = actor or (WORKER if payload['operation'] == 'contribute' else REVIEWER)
        tracker = tracker or self.tracker
        tracker.author = actor
        options = dict(dict(operators=[OPERATOR], review_writes=True, owners={}, journal=self.project), **options)
        if gate != 'left out':
            options['ci_gate'] = gate
        return rw.execute([tracker.row], TASK, actor, payload, tracker, **options)

    def accepted(self, payload, *arguments, **options):
        """The stored record. A refusal is this test's failure, not an error in it."""
        tracker = options.get('tracker') or self.tracker
        try:
            self.write(payload, *arguments, **options)
        except ValueError as error:
            self.fail('refused: %s' % error)
        return tracker.record()

    def refused(self, payload, *arguments, said=None, words=(), **options):
        tracker = options.get('tracker') or self.tracker
        before = len(tracker.writes)
        try:
            self.write(payload, *arguments, **options)
        except ValueError as error:
            self.assertEqual(len(tracker.writes), before)
            if said is not None:
                self.assertEqual(str(error), said)
            for word in words:
                self.assertIn(word, str(error))
            return str(error)
        self.fail('not refused')

    def fresh(self, **extra):
        self.tracker = Tracker(contribute(**dict({'accepted_tests': NAMES}, **extra)))
        return self.tracker


class Evidence(Base):
    """A1, A2 and A6, one row each, under a required gate and, for evidence that was sent, with the gate off."""

    def both(self, payload, **expected):
        for gate, ci in ((REQUIRED, {'ci': CI}), (OFF, {})):
            with self.subTest(gate=gate['mode'], sent=payload.get('run_evidence')):
                self.refused(dict(payload, **ci), gate=gate, **expected)

    def test_a_run_that_shows_every_named_test_passed_is_accepted(self):
        for gate, ci in ((REQUIRED, {'ci': CI}), (OFF, {})):
            for changes in ({}, {'tested_sha': COMMIT.upper()}):
                with self.subTest(gate=gate['mode'], changes=changes):
                    self.fresh()
                    sent = evidence(attach(self.project, document()), **changes)
                    stored = self.accepted(approve(run_evidence=sent, **ci), gate=gate)
                    self.assertEqual(stored['run_evidence'], sent)

    def test_a1_missing_evidence_is_refused(self):
        self.refused(approve(ci=CI), said='approve refused: run_evidence is missing: run_id, tested_sha, file_sha256')

    def test_a1_with_the_gate_off_it_is_not_asked_for(self):
        self.assertNotIn('run_evidence', self.accepted(approve(), gate=OFF))

    def test_a1_each_missing_field_is_named(self):
        digest = attach(self.project, document())
        for name in ('run_id', 'tested_sha', 'file_sha256'):
            for change in ('absent', ''):
                sent = evidence(digest)
                if change == 'absent':
                    del sent[name]
                else:
                    sent[name] = change
                self.both(approve(run_evidence=sent), said='approve refused: run_evidence.%s is missing' % name)

    def test_a1_the_run_is_the_files_run(self):
        digest = attach(self.project, document())
        self.both(approve(run_evidence=evidence(digest, run_id='ci:124')),
                  said='approve refused: run_id ci:124 does not match the result file ci:123')
        outside = attach(self.project, document(run_id=None))
        self.both(approve(run_evidence=evidence(outside)), words=['approve refused: run_id ci:123 does not match the result file'])

    def test_a1_the_run_is_the_run_of_the_ci_summary(self):
        digest = attach(self.project, document(run_id='ci:124'))
        self.refused(approve(run_evidence=evidence(digest, run_id='ci:124'), ci=CI),
                     said='approve refused: run_id ci:124 does not match ci.run_id 123')

    def test_a1_a_log_names_the_file_itself(self):
        digest = attach(self.project, document(run_id=None))
        other = 'c3' * 32
        self.both(approve(run_evidence=evidence(digest, run_id='log:' + other)),
                  said='approve refused: run_id log:%s does not match the result file log:%s' % (other, digest))
        sent = evidence(digest, run_id='log:' + digest)
        self.assertEqual(self.accepted(approve(run_evidence=sent, ci=CI))['run_evidence'], sent)

    def test_a1_a_ci_file_is_not_a_log(self):
        """Passed off as a log it would escape the comparison with the CI summary's run."""
        digest = attach(self.project, document(run_id='ci:999'))
        self.both(approve(run_evidence=evidence(digest, run_id='log:' + digest)),
                  said='approve refused: run_id log:%s does not match the result file ci:999' % digest)

    def test_a2_the_tested_commit_is_the_accepted_one(self):
        digest = attach(self.project, document(tested_sha=OTHER))
        self.both(approve(run_evidence=evidence(digest, tested_sha=OTHER)),
                  said='approve refused: tested_sha %s is not the accepted commit %s' % (OTHER, COMMIT))

    def test_a2_the_file_is_of_the_tested_commit(self):
        digest = attach(self.project, document(tested_sha=OTHER))
        self.both(approve(run_evidence=evidence(digest)), words=['approve refused: tested_sha', COMMIT, OTHER])

    def test_a2_the_tree_was_clean(self):
        digest = attach(self.project, document(tree_clean=False))
        self.both(approve(run_evidence=evidence(digest)),
                  said='approve refused: the result file says tree_clean is false; run the tests on a clean checkout of ' + COMMIT)

    def test_a6_the_file_is_a_live_undamaged_file_of_this_task(self):
        good = json.dumps(document()).encode()
        digest = hashlib.sha256(good).hexdigest()
        def absent():
            pass
        def of_another_task():
            attach(self.project, good, task='p-2')
        def withdrawn():
            attach(self.project, good, withdrawn={'by': ATTACHER, 'at': 'x', 'reason': 'y', 'record_comment': None})
        def purged():
            attach(self.project, good, purged={'by': OPERATOR, 'at': 'x'})
        def without_bytes():
            attach(self.project, good)
            task_files.blob_path(self.project, digest).unlink()
        def other_bytes():
            attach(self.project, good)
            task_files.blob_path(self.project, digest).write_bytes(good.replace(b'"a"', b'"z"'))
        for state in (absent, of_another_task, withdrawn, purged, without_bytes, other_bytes):
            with self.subTest(state=state.__name__):
                state()
                self.both(approve(run_evidence=evidence(digest)), words=['approve refused: ', 'file_sha256', digest])
                entry = task_files._entry_path(self.project, TASK, digest)
                if entry is not None and entry.exists():
                    entry.unlink()

    def test_a6_a_file_that_is_no_result_file(self):
        repeated = json.dumps(document()).replace('{"outcome": "passed"}', '{"outcome": "failed", "outcome": "passed"}', 1)
        self.assertIn('"failed", "outcome"', repeated)
        for text in (repeated, 'not json', '[]', json.dumps(document(kind='other'))):
            digest = attach(self.project, text.encode())
            self.both(approve(run_evidence=evidence(digest)), words=['approve refused: ', 'file_sha256'])

    def test_a6_a_file_that_is_too_large_is_not_read(self):
        digest = attach(self.project, document())
        with mock.patch.object(run_evidence, 'RESULT_MAX_BYTES', 100):
            self.both(approve(run_evidence=evidence(digest)), words=['file_sha256', digest, 'larger than'])

    def test_a6_every_named_test_that_did_not_pass_is_listed(self):
        names = ['m.C.%s' % each for each in ('passes', 'fails', 'skips', 'xfails', 'unrun', 'gone')] + ['lost.C.t']
        tests = {'m.C.passes': {'outcome': 'passed'}, 'm.C.fails': {'outcome': 'failed'},
                 'm.C.skips': {'outcome': 'skipped', 'reason': 'needs a\n\x1b[31mhost'},
                 'm.C.xfails': {'outcome': 'expected-failure', 'reason': 'known'},
                 'm.C.unrun': {'outcome': 'not-run', 'reason': 'the class was skipped'}}
        digest = attach(self.project, document(tests=tests, modules={'lost': {'outcome': 'skipped', 'reason': 'no bd here'}}))
        for gate, ci in ((REQUIRED, {'ci': CI}), (OFF, {})):
            with self.subTest(gate=gate['mode']):
                self.fresh(accepted_tests=names)
                said = self.refused(approve(run_evidence=evidence(digest), **ci), gate=gate)
                self.assertTrue(said.startswith('approve refused: 6 of 7 accepted_tests did not pass in the result file: '), said)
                for part in ('m.C.fails (failed', 'm.C.skips (skipped: needs a ?[31mhost)', 'm.C.xfails (expected-failure: known)',
                             'm.C.unrun (not-run: the class was skipped)', 'm.C.gone (', 'lost.C.t (', 'no bd here'):
                    self.assertIn(part, said)
                self.assertNotIn('m.C.passes', said)

    def test_a6_the_contribution_must_name_tests(self):
        digest = attach(self.project, document())
        for gate, ci in ((REQUIRED, {'ci': CI}), (OFF, {})):
            with self.subTest(gate=gate['mode']):
                self.tracker = Tracker(contribute())
                self.refused(approve(run_evidence=evidence(digest), **ci), gate=gate,
                             said='approve refused: contribution c-1 names no accepted_tests')
        for value in ([], None, ['a', 'a'], 'm.C.one'):
            with self.subTest(stored=value):
                self.fresh(accepted_tests=value)
                self.refused(approve(run_evidence=evidence(digest), ci=CI), words=['contribution c-1 names no valid accepted_tests'])

    def test_a_writer_without_the_files_refuses_evidence(self):
        self.both(approve(run_evidence=evidence('c3' * 32)), journal=None, words=['approve refused: run_evidence cannot be checked'])

    def test_a_retry_of_a_written_approve_is_not_checked_again(self):
        digest = attach(self.project, document())
        payload = approve(run_evidence=evidence(digest), ci=CI)
        self.accepted(payload)
        written = len(self.tracker.writes)
        task_files.blob_path(self.project, digest).unlink()
        answer = self.write(payload)
        self.assertEqual((len(self.tracker.writes), answer['comment_id']), (written, 'c-2'))
        self.refused(dict(payload, run_evidence=evidence(digest, run_id='ci:9')), words=['already used'])


class Contributions(Base):
    """B-1, the ruling on Q-16: a required gate asks a NEW contribution for its tests, and an approve for a run
    only where the contribution names some. B-4: a gate that cannot be read refuses a contribution as well."""

    def empty(self):
        self.tracker = Tracker()

    def test_a_required_gate_asks_for_accepted_tests(self):
        self.empty()
        said = self.refused(contribute())
        self.assertTrue(said.startswith('contribute refused: this project requires accepted_tests'), said)
        self.assertEqual(self.accepted(contribute(accepted_tests=NAMES))['accepted_tests'], NAMES)

    def test_with_the_gate_off_they_may_be_left_out_or_sent(self):
        for extra in ({}, {'accepted_tests': NAMES}):
            with self.subTest(extra=extra):
                self.empty()
                self.assertEqual(self.accepted(contribute(**extra), gate=OFF).get('accepted_tests'), extra.get('accepted_tests'))

    def test_a_malformed_list_is_refused_whatever_the_gate_says(self):
        for gate in (REQUIRED, OFF, 'left out'):
            for value in (None, [], ['a', 'a'], 'm.C.one'):
                with self.subTest(gate=gate, value=value):
                    self.empty()
                    self.refused(contribute(accepted_tests=value), gate=gate, words=['accepted_tests'])

    def test_a_gate_that_cannot_be_read_refuses_a_contribution(self):
        for gate in (None, {'mode': 'damaged', 'reason': 'x'}, {}, 'off'):
            with self.subTest(gate=gate):
                self.empty()
                self.refused(contribute(accepted_tests=NAMES), gate=gate,
                             words=['contribute refused: ', 'an operator must repair it'])

    def test_a_caller_that_leaves_the_gate_out_writes_as_before(self):
        self.empty()
        self.assertNotIn('accepted_tests', self.accepted(contribute(), gate='left out'))

    def test_the_work_command_tells_a_missing_gate_from_an_unreadable_one(self):
        """The published default of ``ci_gate`` is None, which a caller also passes for a gate it could not read."""
        self.assertIsNone(inspect.signature(work.execute).parameters['ci_gate'].default)
        def sent(payload, **options):
            self.tracker.author = WORKER
            before = len(self.tracker.writes)
            files = {'0': {'flag': '--file', 'text': json.dumps(payload)}}
            try:
                work.execute(self.project, WORKER, 'review', [TASK, '@attachment:0'], files, self.tracker,
                             review_writes=True, operators=[OPERATOR], **options)
            except ValueError as error:
                self.assertEqual(len(self.tracker.writes), before)
                return str(error)
            return None
        self.empty()
        self.assertIn('contribute refused: project CI gate configuration was not supplied', str(sent(contribute(), ci_gate=None)))
        self.assertIn('requires accepted_tests', str(sent(contribute(), ci_gate=REQUIRED)))
        self.assertIsNone(sent(contribute()))
        for options in ({}, {'ci_gate': None}):
            with self.subTest(options=options):
                self.assertIn('approve refused: project CI gate configuration was not supplied', str(sent(approve(), **options)))

    def test_a_contribution_without_them_can_still_be_approved(self):
        """It is stored without evidence, so a reader cannot take it for accepted; it never names a run."""
        self.tracker = Tracker(contribute())
        stored = self.accepted(approve(ci=CI))
        self.assertNotIn('run_evidence', stored)
        self.assertNotIn('tests', stored.get('acceptance_stamp', {}))
        self.assertEqual(stored.get('acceptance_stamp', {}).get('gate'), {'mode': 'required', 'source': 'file'})

    def test_a_present_but_empty_list_is_no_exemption(self):
        for value in ([], None):
            with self.subTest(value=value):
                self.fresh(accepted_tests=value)
                self.refused(approve(ci=CI), words=['approve refused: run_evidence is missing'])

    def test_the_new_field_needs_the_write_switch(self):
        self.empty()
        self.refused(contribute(accepted_tests=NAMES), gate=OFF, review_writes=False, words=['accepted_tests'])
        self.tracker = Tracker(contribute(accepted_tests=NAMES))
        digest = attach(self.project, document())
        for extra in ({'run_evidence': evidence(digest)}, {'run_evidence_override': OVERRIDE}):
            self.refused(approve(**extra), OPERATOR, gate=OFF, review_writes=False, words=[next(iter(extra))])


class Override(Base):
    """A4, with the gate on and off alike."""
    GATES = ((REQUIRED, {'ci': CI}), (OFF, {}))

    def each_gate(self):
        # No subTest here: one held open by a generator turns a failed assertion into an error as well.
        for gate, ci in self.GATES:
            self.fresh()
            yield gate, approve(run_evidence_override=OVERRIDE, **ci)

    def test_an_operator_who_is_no_party_may(self):
        for gate, payload in self.each_gate():
            stored = self.accepted(payload, OPERATOR, gate=gate)
            self.assertEqual(stored.get('run_evidence_override'), OVERRIDE)
            self.assertNotIn('run_evidence', stored)

    def test_an_actor_of_a_listed_principal_may(self):
        owners = {'laptop': 'owner-1', OPERATOR: 'owner-1', WORKER: 'owner-2'}
        for gate, payload in self.each_gate():
            self.assertEqual(self.accepted(payload, 'laptop', gate=gate, owners=owners)['run_evidence_override'], OVERRIDE)

    def test_anyone_else_may_not(self):
        for gate, payload in self.each_gate():
            self.refused(payload, REVIEWER, gate=gate, words=['approve refused: only a listed operator may use run_evidence_override'])

    def test_the_author_and_the_assignee_may_not(self):
        """Listed, and named through the registry only: neither name equals the other's."""
        owners = {OPERATOR: 'owner-1', WORKER: 'owner-1', 'holder': 'owner-2', 'second-operator': 'owner-2'}
        for gate, payload in self.each_gate():
            self.refused(payload, OPERATOR, gate=gate, owners=owners, words=['approve refused: nobody overrides for their own work',
                                                                         "the contribution's author"])
            self.tracker.row['assignee'] = 'holder'
            self.refused(payload, 'second-operator', gate=gate, owners=owners, operators=[OPERATOR, 'second-operator'],
                         words=['approve refused: nobody overrides for their own work', "the task's assignee"])

    def test_what_cannot_be_read_refuses(self):
        def unreadable():
            raise ValueError('damaged')
        for gate, payload in self.each_gate():
            self.refused(payload, OPERATOR, gate=gate, owners=unreadable, words=['approve refused: ', 'session registry'])
            with mock.patch.dict('os.environ', {'ORCHESTRA_OPERATORS': OPERATOR}):
                self.refused(payload, OPERATOR, gate=gate, operators=None, words=['approve refused: ', 'operator list'])

    def test_a_malformed_override_is_refused(self):
        for value in (None, {}, dict(OVERRIDE, reason=''), dict(OVERRIDE, reason='x' * 1001), dict(OVERRIDE, record='override')):
            for gate, payload in self.each_gate():
                self.refused(dict(payload, run_evidence_override=value), OPERATOR, gate=gate, words=['run_evidence_override'])

    def test_it_excludes_evidence(self):
        digest = attach(self.project, document())
        for gate, payload in self.each_gate():
            self.refused(dict(payload, run_evidence=evidence(digest)), OPERATOR, gate=gate, words=['run_evidence_override'])

    def test_it_does_not_lift_the_ci_gate(self):
        self.refused(approve(run_evidence_override=OVERRIDE), OPERATOR, words=['requires a green CI record'])


class Stamp(Base):
    """``acceptance_stamp``: the server's, measured last, and never in the way of a retry."""
    UNKNOWN = {'state': 'UNKNOWN', 'reason': 'this kit does not compute the scoped files yet'}

    def test_what_it_holds_with_evidence(self):
        stored = self.accepted(approve(run_evidence=evidence(attach(self.project, document())), ci=CI))
        self.assertEqual(stored.get('acceptance_stamp'), {
            'schema_version': 1, 'accepted_sha': COMMIT, 'gate': {'mode': 'required', 'source': 'file'},
            'tests': {'named': 2, 'passed': 2}, 'file': {'attached_by': ATTACHER, 'attached_at': '2026-12-08T00:00:00Z'},
            'attested': 'client', 'scope': self.UNKNOWN})

    def test_an_override_and_a_bare_approve_describe_no_file(self):
        for actor, payload in ((OPERATOR, approve(run_evidence_override=OVERRIDE)), (REVIEWER, approve())):
            with self.subTest(actor=actor):
                self.fresh()
                self.assertEqual(self.accepted(payload, actor, gate=OFF).get('acceptance_stamp'),
                                 {'schema_version': 1, 'accepted_sha': COMMIT, 'gate': {'mode': 'off', 'source': 'file'},
                                  'scope': self.UNKNOWN})

    def test_without_the_write_switch_there_is_none(self):
        self.tracker = Tracker(contribute())
        stored = self.accepted(approve(), gate=OFF, review_writes=False)
        self.assertNotIn('acceptance_stamp', stored)

    def test_nobody_may_send_it(self):
        for value in ({'schema_version': 1, 'accepted_sha': COMMIT}, {}, None):
            with self.subTest(value=value):
                self.refused(approve(acceptance_stamp=value), gate=OFF,
                             said='acceptance_stamp is set by the server and cannot be written here')
                self.refused(contribute(operation_id='op-3', acceptance_stamp=value), gate=OFF, words=['acceptance_stamp'])

    def test_a_retry_without_it_is_the_same_operation(self):
        payload = approve(run_evidence=evidence(attach(self.project, document())), ci=CI)
        self.assertIn('acceptance_stamp', self.accepted(payload))
        written = len(self.tracker.writes)
        self.write(payload)
        self.assertEqual(len(self.tracker.writes), written)

    def stamped(self, payload, scope, limit, found=None):
        if not hasattr(run_evidence, 'stamped'):
            self.fail('run_evidence.stamped does not exist')
        return run_evidence.stamped(payload, accepted_sha=COMMIT, gate=OFF, found=found, scope=scope, limit=limit)

    def test_the_size_rule_gives_way_in_order(self):
        """The paths, then the scope, then the stamp; an approve with evidence is refused rather than unstamped."""
        scope = {'state': 'KNOWN', 'count': 40, 'paths': ['src/file_%03d.py' % n for n in range(40)]}
        for extra in ({}, {'run_evidence': evidence('c3' * 32)}, {'run_evidence_override': OVERRIDE}):
            payload = approve(**extra)
            whole = self.stamped(payload, scope, 10 ** 6)
            self.assertEqual(whole['acceptance_stamp']['scope'], scope)
            sizes = [len(canonical_bytes(whole))]
            counted = self.stamped(payload, scope, sizes[0] - 1)
            self.assertEqual(counted['acceptance_stamp']['scope'], {'state': 'KNOWN', 'count': 40})
            sizes.append(len(canonical_bytes(counted)))
            scopeless = {'state': 'UNKNOWN', 'reason': 'record too large to hold the scope'}
            fallback = len(canonical_bytes(dict(payload, acceptance_stamp=dict(whole['acceptance_stamp'], scope=scopeless))))
            with self.subTest(extra=sorted(extra)):
                self.assertEqual(self.stamped(payload, scope, sizes[0])['acceptance_stamp']['scope'], scope)
                bare = max(fallback, sizes[1]) - 1
                if fallback < sizes[1]:
                    self.assertEqual(self.stamped(payload, scope, bare)['acceptance_stamp']['scope'], scopeless)
                limit = min(fallback, sizes[1]) - 1
                if not extra:
                    self.assertNotIn('acceptance_stamp', self.stamped(payload, scope, limit))
                    continue
                try:
                    self.stamped(payload, scope, limit)
                except ValueError as error:
                    self.assertIn('the limit is %d' % limit, str(error))
                else:
                    self.fail('not refused')

    def test_the_record_that_is_written_is_the_one_that_was_measured(self):
        """The limit is applied to the whole record, the server's other fields included."""
        self.fresh()
        size = len(canonical_bytes(self.accepted(approve(), gate=OFF)))
        for limit, stamped in ((size, True), (size - 1, False)):
            with self.subTest(limit=limit - size), mock.patch.object(rw, 'PAYLOAD_MAX_BYTES', limit):
                self.fresh()
                stored = self.accepted(approve(), gate=OFF)
                self.assertEqual(stored.get('acceptance_stamp', {}).get('scope') == self.UNKNOWN, stamped)
                self.assertLessEqual(len(canonical_bytes(stored)), limit)


class Endpoint(Base):
    """W2: the SSH endpoint reads the project's gate, hands over its files, and marks the refusal."""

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

    def gate(self, text=None):
        (self.project / admin.CI_GATE_FILE).write_text(json.dumps(REQUIRED) if text is None else text, encoding='utf-8')
        if text is None:
            self.assertEqual(admin.ci_gate_config(self.project)['mode'], 'required')

    def call(self, payload, actor):
        native = importlib.import_module('native')
        self.tracker.author = actor
        def run(argv, env):
            return subprocess.CompletedProcess(argv, 0, self.tracker(list(argv)[1:]), '')
        request = {'project': 'pp', 'actor': actor, 'action': 'review', 'args': [TASK, '@attachment:0'],
                   'attachments': {'0': {'flag': '--file', 'text': json.dumps(payload)}}}
        with mock.patch.object(native, 'run', side_effect=run), \
                mock.patch.object(native, 'argv', side_effect=lambda r, p, a, sub: ['bd'] + list(sub)), \
                mock.patch.object(self.endpoint, 'environment', return_value={}):
            return self.endpoint.execute(self.root, request)

    def said(self, payload, actor=REVIEWER):
        before = len(self.tracker.writes)
        try:
            self.call(payload, actor)
        except ValueError as error:
            self.assertEqual(len(self.tracker.writes), before)
            return str(error)
        return None

    def test_a_contribution_under_each_state_of_the_gate_file(self):
        self.tracker = Tracker()
        self.gate()
        self.assertIn('requires accepted_tests', str(self.said(contribute(), WORKER)))
        self.gate('{not json')
        self.assertIn('contribute refused: ', str(self.said(contribute(accepted_tests=NAMES), WORKER)))
        self.gate()
        self.assertIsNone(self.said(contribute(accepted_tests=NAMES), WORKER))
        self.assertEqual(self.tracker.record()['accepted_tests'], NAMES)

    def test_an_approve_needs_the_run(self):
        self.gate()
        self.assertIn('approve refused: run_evidence is missing', str(self.said(approve(ci=CI))))
        self.assertIsNone(self.said(approve(run_evidence=evidence(attach(self.project, document())), ci=CI)))
        self.assertEqual(self.tracker.record().get('acceptance_stamp', {}).get('tests'), {'named': 2, 'passed': 2})

    def test_the_override_is_judged_against_the_deployment(self):
        self.gate()
        payload = approve(run_evidence_override=OVERRIDE, ci=CI)
        self.assertIn('only a listed operator', str(self.said(payload)))
        self.assertIsNone(self.said(payload, OPERATOR))

    def test_the_refusal_is_marked_and_keeps_every_name(self):
        """What the program prints: fifty long names, each with a reason, and the mark the web service reads."""
        # main() hands --root to admin.root_path, which by design takes only an absolute Linux path ('/...'):
        # a Windows temporary folder (C:\...) is refused there, before the mocked execute (C-2LQZ-S34-02).
        # Only that refusal, and only on Windows, skips; anywhere else it is this test's error.
        try:
            self.endpoint.root_path(str(self.root))
        except ValueError as error:
            if os.name != 'nt':
                raise
            self.skipTest('endpoint.main() takes --root only as an absolute Linux path, and this host refuses '
                          'the temporary folder: %s' % error)
        kind = getattr(run_evidence, 'RunEvidenceRefusal')
        text = 'approve refused: ' + '; '.join('%s (skipped: %s)' % ('n' * 200, 'r' * 160) for _ in range(50))
        out = []
        with mock.patch.object(self.endpoint, 'execute', side_effect=kind(text)), \
                mock.patch.object(sys, 'argv', ['endpoint.py', '--root', str(self.root)]), \
                mock.patch.object(sys, 'stdin', _Stdin({'project': 'pp', 'actor': REVIEWER, 'action': 'review', 'args': [TASK]})), \
                mock.patch('builtins.print', side_effect=lambda *words, **_: out.append(' '.join(map(str, words)))), \
                contextlib.suppress(SystemExit):
            self.endpoint.main()
        answer = json.loads(next(line for line in out if line.startswith('{')))
        self.assertEqual((answer['returncode'], answer.get('refused')), (2, 'run-evidence'), msg=answer.get('stderr'))
        self.assertIn(text, answer['stderr'])


class _Stdin:
    """Standard input holding one request, as text and as bytes."""

    def __init__(self, request):
        import io
        self.buffer = io.BytesIO(json.dumps(request).encode())
        self._text = io.StringIO(json.dumps(request))

    def read(self, *size):
        return self._text.read(*size)

    def readline(self, *size):
        return self._text.readline(*size)


class Http(unittest.TestCase):
    """W3 and W4, end to end: the web route, its backend, and the strict endpoint in a child process."""

    def setUp(self):
        import test_http_review_fixes as fixes
        class Running(fixes.EndpointCase):
            def runTest(self):
                pass
        self.running = running = Running()
        self.addCleanup(running.doCleanups)
        running.setUp()
        self.token = running.admin_token()
        self.name = running.create_project(self.token, 'Alpha')
        self.task = running.create_task(self.token, self.name, 'Evidence').data['id']
        self.path = '/v1/projects/%s/tasks/%s' % (self.name, self.task)
        claimed = running.request('POST', self.path + '/claim', {}, token=self.token)
        self.assertEqual(claimed.status, 200, claimed.data)
        self.project = running.canonical_root / self.name
        self.project.mkdir(parents=True, exist_ok=True)
        (running.canonical_root / 'deployment.private.json').write_text(
            json.dumps({'review_workflow_writes': True, 'operators': [OPERATOR]}), encoding='utf-8')
        self.number = 0

    def comments(self):
        row = next(row for row in self.running.canonical_rows() if row['id'] == self.task)
        return [each for each in row.get('comments') or [] if each['text'].startswith(rw.PREFIX)]

    def send(self, payload, **extra):
        self.number += 1
        body = dict({key: value for key, value in payload.items() if key != 'task'}, operation_id='op-%d' % self.number,
                    repository='https://github.com/owner/name', **extra)
        if body['operation'] == 'approve':
            del body['repository']
            body.update(contribution=self.comments()[0]['id'], previous=self.comments()[-1]['id'])
        else:
            body['delivery'] = {'kind': 'bundle', 'path': 'host:/x.bundle', 'sha256': 'c3' * 32}
        before = len(self.comments())
        answer = self.running.request('POST', self.path + '/reviews', body, token=self.token)
        if answer.status != 201:
            self.assertEqual(len(self.comments()), before)
        return answer

    def gate(self, mode=None):
        where = self.project / admin.CI_GATE_FILE
        where.write_text(json.dumps(REQUIRED), encoding='utf-8') if mode is None else where.write_text(mode, encoding='utf-8')

    def message(self, answer, status=422):
        self.assertEqual(answer.status, status, answer.data)
        return json.dumps(answer.data['error'], ensure_ascii=False)

    def test_the_whole_path_under_a_required_gate(self):
        self.gate()
        self.assertIn('requires accepted_tests', self.message(self.send(contribute())))
        self.gate('{not json')
        self.assertIn('contribute refused', self.message(self.send(contribute(accepted_tests=NAMES))))
        self.gate()
        made = self.send(contribute(accepted_tests=NAMES))
        self.assertEqual(made.status, 201, made.data)
        self.assertEqual(json.loads(self.comments()[-1]['text'].partition('\n')[2])['accepted_tests'], NAMES)
        self.assertIn('run_evidence is missing', self.message(self.send(approve(), ci=CI)))
        digest = attach(self.project, document(), task=self.task)
        wrong = self.send(approve(), ci=CI, run_evidence=evidence(digest, tested_sha=OTHER))
        self.assertIn('is not the accepted commit', self.message(wrong))
        good = self.send(approve(), ci=CI, run_evidence=evidence(digest))
        self.assertEqual(good.status, 201, good.data)
        stored = json.loads(self.comments()[-1]['text'].partition('\n')[2])
        self.assertEqual((stored['run_evidence'], stored['acceptance_stamp']['tests']), (evidence(digest), {'named': 2, 'passed': 2}))

    def test_a_long_list_reaches_the_caller_whole(self):
        names = ['pkg.module_%02d.Class.test_%s' % (n, 'x' * 150) for n in range(50)]
        self.assertEqual(self.send(contribute(accepted_tests=names)).status, 201)
        digest = attach(self.project, document(tests={name: {'outcome': 'skipped', 'reason': 'r' * 200} for name in names}),
                        task=self.task)
        said = self.message(self.send(approve(), run_evidence=evidence(digest)))
        self.assertEqual([name for name in names if name not in said], [])
        self.assertIn('50 of 50 accepted_tests did not pass', said)

    def test_the_override_and_the_stamp_are_not_taken_here(self):
        self.assertEqual(self.send(contribute(accepted_tests=NAMES)).status, 201)
        self.assertIn('run_evidence_override', self.message(self.send(approve(), run_evidence_override=OVERRIDE)))
        self.assertIn('acceptance_stamp', self.message(self.send(approve(), acceptance_stamp={'schema_version': 1})))

    def test_the_backend_drops_none_of_them_for_a_caller_in_its_process(self):
        """The builder of the canonical payload keeps the fields it knows; these it must keep or refuse."""
        import http_service
        def built(payload):
            try:
                return json.loads(self.running.backend._command('reviews.add', None, self.name,
                                                                dict(payload, task_id=self.task), 'key')[3]['0']['text'])
            except http_service.HttpError as error:
                return str(error.message)
        self.assertEqual(built(contribute(accepted_tests=NAMES)).get('accepted_tests'), NAMES)
        sent = evidence('c3' * 32)
        self.assertEqual(built(approve(run_evidence=sent)).get('run_evidence'), sent)
        for name, payload in (('run_evidence_override', approve(run_evidence_override=OVERRIDE)),
                              ('acceptance_stamp', approve(acceptance_stamp={})), ('run_evidence', approve(run_evidence=None)),
                              ('accepted_tests', contribute(accepted_tests=None))):
            with self.subTest(name=name):
                answer = built(payload)
                self.assertIsInstance(answer, str, answer)
                self.assertIn(name, answer)


class Advertised(unittest.TestCase):
    def test_the_review_help_names_the_fields_beside_the_optional_ones(self):
        """The list per operation is pinned elsewhere and stays as it is; the server's stamp is not offered."""
        payload = work.help_payload('review')
        lines = [line for line in payload['notes'] if 'contribute takes accepted_tests' in line]
        self.assertEqual(len(lines), 1, payload['notes'][:2])
        self.assertIn('approve takes run_evidence, run_evidence_override', lines[0])
        self.assertNotIn('acceptance_stamp', json.dumps(payload))
        self.assertNotIn('run_evidence', payload['optional_fields']['approve'])

    def test_the_converter_is_a_program(self):
        done = subprocess.run([sys.executable, str(ROOT / 'tools' / 'junit_results.py'), '--help'], capture_output=True,
                              text=True, timeout=120)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn('usage', done.stdout)
        with tempfile.TemporaryDirectory() as folder:
            missing = str(Path(folder) / 'none.xml')
            done = subprocess.run([sys.executable, str(ROOT / 'tools' / 'junit_results.py'), '--report', missing, '--tested-sha',
                                   'x', '--output', str(Path(folder) / 'out.json')], capture_output=True, text=True, timeout=120)
            self.assertEqual((done.returncode, (Path(folder) / 'out.json').exists()), (1, False), done.stderr)
            self.assertIn('Nothing was written', done.stdout)


if __name__ == '__main__':
    unittest.main()
