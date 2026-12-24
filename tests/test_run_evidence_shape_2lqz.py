"""The shapes of run evidence, and the readers that understand them (kittrial-2lqz slice S2).

Slice S2 only READS the new fields: a stored record that carries them is understood, however its
values look, and nothing yet checks a sent one, so a write is refused. The write tests here use only
requests that stay refused once the later slices check evidence: with the write switch off, or with a
value that is not valid. What a valid one gets after that is those slices' own test.
"""
import hashlib
import importlib
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import lifecycle
import review_workflow as rw
from requirements import canonical_bytes, content_hash

TASK = 'p-1'
COMMIT, BASE = 'a1' * 20, 'b2' * 20
DIGEST = 'c3' * 32
WORKER, REVIEWER = 'worker', 'reviewer'
EVIDENCE = {'run_id': 'ci:123', 'tested_sha': COMMIT, 'file_sha256': DIGEST}
OVERRIDE = {'record': 'OVERRIDE', 'reason': 'The engine host is down; checked by hand.'}
NEW_FIELDS = ('accepted_tests', 'run_evidence', 'run_evidence_override', 'acceptance_stamp')
#: ``content_hash`` of what 2bf223b4, the kit before this item, reads from ``chain()`` and ``fact()``.
OLD_CHAIN = '646625a18fe7288c7fa2c13d7f8a9bf2d643d71c63294b210bf3c6a84ef5f338'
OLD_FACT = '88de60ce43d1d11fec316f328a1fa4a0e1d829c1308041022fde17c7bc6af72c'


def contribute(**extra):
    return dict(schema_version=1, operation='contribute', operation_id='op-1', task=TASK, previous=None,
                repository='owner/name', commit=COMMIT, base_commit=BASE, summary='Delivered.', supersedes=None,
                delivery={'kind': 'remote', 'remote': 'origin', 'branch': 'topic'}, **extra)


def approve(**extra):
    return dict(schema_version=1, operation='approve', operation_id='op-2', task=TASK, previous='c-1',
                contribution='c-1', summary='Fine.', **extra)


def comment(cid, author, payload):
    return {'id': cid, 'author': author, 'created_at': '2026-01-02T03:04:0%sZ' % cid[-1],
            'text': rw.PREFIX + canonical_bytes(payload).decode()}


def issue(*payloads):
    return {'id': TASK, 'issue_type': 'task', 'status': 'open', 'assignee': WORKER, 'title': 'T',
            'comments': [comment('c-%d' % n, REVIEWER if p['operation'] == 'approve' else WORKER, p)
                         for n, p in enumerate(payloads, 1)]}


def read(row):
    ordered, voids, invalid, refused, positions, reverts, invalid_reverts = rw.history(row, [])
    return rw.projection(ordered, voids, invalid, refused, positions, reverts, invalid_reverts)


def fact(dimension='tested', value='passed', **extra):
    return dict(schema_version=1, operation_id='fact-1', task=TASK, dimension=dimension, value=value, actor=WORKER,
                scope={'source_commit': COMMIT, 'integration_commit': '', 'release_id': '', 'environment': ''},
                evidence=['log'], provenance='performed', **extra)


def event(payload):
    return {'id': TASK + '.1', 'issue_type': 'event', 'created_by': payload['actor'],
            'description': 'Set %s to %s\n\nReason: %s%s' % (payload['dimension'], payload['value'], lifecycle.PREFIX,
                                                            canonical_bytes(payload).decode()),
            'dependencies': [{'depends_on_id': TASK, 'type': 'parent-child'}]}


def results(**changes):
    document = {'schema_version': 1, 'kind': 'test-results-v1', 'run_id': 'ci:123', 'tested_sha': COMMIT,
                'tree_clean': True, 'platform': 'x', 'python': '3.10', 'started_at': 'a', 'finished_at': 'b',
                'tests': {'m.C.t': {'outcome': 'passed'}}, 'modules': {}}
    document.update(changes)
    return document


class Base(unittest.TestCase):
    def module(self):
        if not (ROOT / 'run_evidence.py').is_file():
            self.fail('run_evidence.py does not exist')
        return importlib.import_module('run_evidence')

    def refused(self, call, *arguments, words=(), **options):
        try:
            call(*arguments, **options)
        except ValueError as error:
            for word in words:
                self.assertIn(word, str(error))
            return str(error)
        self.fail('not refused: %r %r' % (arguments, options))


    def understood(self, call, *arguments):
        """The answer of a reader that must accept; a refusal is this test's failure, not an error in it."""
        try:
            return call(*arguments)
        except ValueError as error:
            self.fail('refused: %s (%s)' % (error, error.__cause__))


class AcceptedTestsShape(Base):
    def test_what_is_accepted(self):
        check = self.module().check_accepted_tests
        for value in (['m.C.t'], ['t%d' % n for n in range(50)], ['x' * 200], ['m.t[a b]', 'm.t'], ['Pkg/M.T \u00e9']):
            with self.subTest(value=value[:2]):
                self.assertEqual(check(value), value)

    def test_what_is_refused(self):
        check = self.module().check_accepted_tests
        for value in (None, 'm.C.t', {'m.C.t': 1}, [], ['t%d' % n for n in range(51)], ['x' * 201], [''], ['  '], [7],
                      [None], ['a\nb'], ['a\tb'], ['a\x1bb'], ['a\u202eb'], ['m.t', 'm.t']):
            with self.subTest(value=str(value)[:30]):
                self.refused(check, value, words=['accepted_tests'])
        self.assertIn('accepted_tests[1]', self.refused(check, ['ok', '']))


class RunEvidenceShape(Base):
    def test_what_is_accepted(self):
        module = self.module()
        for value in (EVIDENCE, dict(EVIDENCE, run_id='log:' + DIGEST), dict(EVIDENCE, tested_sha=COMMIT.upper()),
                      dict(EVIDENCE, tested_sha='d' * 64), dict(EVIDENCE, add_paths=['docs/a.md'])):
            with self.subTest(value=value):
                self.assertEqual(module.check_run_evidence(value, 'approve'), value)
        self.assertEqual(module.check_run_evidence(EVIDENCE, 'tested=passed'), EVIDENCE)

    def test_a_missing_field_is_named(self):
        check = self.module().check_run_evidence
        for operation in ('approve', 'tested=passed'):
            self.assertEqual(self.refused(check, None, operation),
                             operation + ' refused: run_evidence is missing: run_id, tested_sha, file_sha256')
            for key in EVIDENCE:
                for value in ({k: v for k, v in EVIDENCE.items() if k != key}, dict(EVIDENCE, **{key: ''}),
                              dict(EVIDENCE, **{key: None})):
                    with self.subTest(operation=operation, key=key, value=value):
                        self.assertEqual(self.refused(check, value, operation),
                                         '%s refused: run_evidence.%s is missing' % (operation, key))

    def test_a_malformed_field_is_named(self):
        check = self.module().check_run_evidence
        for key, wrong in (('run_id', ('123', 123, 'ci:', 'ci:0', 'ci:01', 'ci:x', 'ci:1\n', 'ci:' + '9' * 20, 'log:abc',
                                       'log:' + DIGEST.upper(), 'CI:1')),
                           ('tested_sha', ('abc1234', COMMIT + '\n', 'g' * 40, 7)),
                           ('file_sha256', (COMMIT, DIGEST.upper(), 'sha256:' + DIGEST, 7))):
            for value in wrong:
                with self.subTest(key=key, value=value):
                    self.refused(check, dict(EVIDENCE, **{key: value}), 'approve', words=['run_evidence.' + key])

    def test_other_shapes_are_refused(self):
        check = self.module().check_run_evidence
        for value in ([], 'ci:1', True):
            with self.subTest(value=value):
                self.refused(check, value, 'approve', words=['run_evidence'])
        self.refused(check, dict(EVIDENCE, extra=1), 'approve', words=['extra'])
        # A fact stores no scope, so it takes no paths.
        self.refused(check, dict(EVIDENCE, add_paths=['a']), 'tested=passed', words=['add_paths'])


class OverrideShape(Base):
    def test_the_shape(self):
        check = self.module().check_override
        for value in (OVERRIDE, dict(OVERRIDE, reason='x' * 1000)):
            self.assertEqual(check(value, 'approve'), value)
        for value in (None, {}, 'OVERRIDE', {'reason': 'r'}, {'record': 'OVERRIDE'}, dict(OVERRIDE, record='override'),
                      dict(OVERRIDE, reason=''), dict(OVERRIDE, reason=' \n'), dict(OVERRIDE, reason='x' * 1001),
                      dict(OVERRIDE, reason=5), dict(OVERRIDE, reason='a\x1b[31m'), dict(OVERRIDE, by='me')):
            with self.subTest(value=str(value)[:50]):
                self.refused(check, value, 'approve', words=['approve refused', 'run_evidence_override'])

    def test_evidence_and_an_override_exclude_each_other(self):
        check = self.module().check_sent_fields
        for operation in ('approve', 'tested=passed'):
            self.assertIsNone(check({'run_evidence': EVIDENCE}, operation))
            self.assertIsNone(check({'run_evidence_override': OVERRIDE}, operation))
            self.assertIsNone(check({'operation': 'approve'}, operation))
            self.refused(check, {'run_evidence': EVIDENCE, 'run_evidence_override': OVERRIDE}, operation,
                         words=[operation + ' refused', 'run_evidence', 'run_evidence_override', 'both'])
            # Sent as null is sent: it is refused, never taken for absent.
            self.refused(check, {'run_evidence': None}, operation, words=['run_evidence'])
            self.refused(check, {'run_evidence_override': None}, operation, words=['run_evidence_override'])


class AddPaths(Base):
    def test_what_is_accepted(self):
        check = self.module().check_add_paths
        for value in ([], ['a'], ['.github/workflows/tests.yml'], ['a/..b/c...'], ['a b/\u00e9.md'], ['x' * 300],
                      ['f%d' % n for n in range(50)], ['C/a'], ['ab:c']):
            with self.subTest(value=value[:1]):
                self.assertEqual(check(value), value)

    def test_each_refusal_names_the_entry(self):
        check = self.module().check_add_paths
        for wrong in ('', '/a', 'C:\\a', 'C:a', 'c:/a', 'a:b', '\\\\host\\a', 'a\\b', '..', '../a', 'a/..', 'a/../b', '.', './a',
                      'a/./b', 'a/.', 'a//b', 'a/', 'a\x00b', 'a\nb', 'a\x1fb', 'a\x7fb', 'x' * 301, 7, None):
            with self.subTest(path=str(wrong)[:20]):
                self.refused(check, ['fine', wrong], words=['add_paths[1]'])

    def test_the_list_itself(self):
        check = self.module().check_add_paths
        for value in (None, 'a', {'a': 1}, ['f%d' % n for n in range(51)], ['a', 'b', 'a']):
            with self.subTest(value=str(value)[:20]):
                self.refused(check, value, words=['add_paths'])


class PathsDigest(Base):
    def test_vectors(self):
        """Fixed values: every writer and the release check must agree on them for good."""
        digest = self.module().paths_sha256
        self.assertEqual(digest([]), hashlib.sha256(b'').hexdigest())
        self.assertEqual(digest(['b', 'a']), hashlib.sha256(b'a\nb').hexdigest())
        self.assertEqual(digest(['a'], ['b']), digest(['b', 'a']))
        self.assertEqual(digest(['a', 'b'], ['b']), digest(['a', 'b']))
        # Code point order, not the locale's, and UTF-8.
        self.assertEqual(digest(['\u00e9', 'z', 'Z']), hashlib.sha256('Z\nz\n\u00e9'.encode('utf-8')).hexdigest())
        self.assertEqual(digest(['docs/a.md', 'run_evidence.py']),
                         '870f7c0b0985204698f64593f6f987ef285ca98cb253b39933d90521ac06ec63')


class ResultFile(Base):
    def parse(self, value):
        data = value if isinstance(value, bytes) else json.dumps(value).encode('utf-8')
        return self.module().read_results(data, hashlib.sha256(data).hexdigest())

    def refused_file(self, value, *words):
        data = value if isinstance(value, bytes) else json.dumps(value).encode('utf-8')
        return self.refused(self.parse, data, words=('file_sha256 ' + hashlib.sha256(data).hexdigest(),) + words)

    def test_a_good_file_is_read(self):
        self.assertEqual(self.parse(results())['tests'], {'m.C.t': {'outcome': 'passed'}})
        document = self.parse(results(run_id=None, platform=None, python=None, started_at=None, finished_at=None,
                                      tree_clean=False))
        self.assertEqual((document['run_id'], document['tree_clean']), (None, False))

    def test_a_repeated_key_is_refused_wherever_it_stands(self):
        """The last of two would win in a plain parse: a skip written before a pass would read as a pass."""
        text = json.dumps(results())
        twice = '{"outcome": "skipped", "reason": "no engine", "outcome": "passed"}'
        self.refused_file(text.replace('{"outcome": "passed"}', twice).encode(), 'outcome')
        self.refused_file(text.replace('"m.C.t": {', '"m.C.t": {"outcome": "failed"}, "m.C.t": {').encode(), 'm.C.t')
        self.refused_file(text.replace('"tree_clean": true', '"tree_clean": false, "tree_clean": true').encode(), 'tree_clean')

    def test_damaged_files_are_refused(self):
        for data, word in ((b'', 'JSON'), (b'{', 'JSON'), (b'\xff\xfe', 'UTF-8'), (b'[]', 'object'), (b'[' * 5000, 'nested')):
            with self.subTest(data=data[:4]):
                self.refused_file(data, word)

    def test_each_field_is_checked(self):
        for key, wrong in (('schema_version', (2, True, '1', None)), ('kind', ('other', None)),
                           ('run_id', ('123', 'ci:0', 5, 'log:' + DIGEST)), ('tested_sha', (None, 'abc', 5)),
                           ('tree_clean', ('true', 1, None)), ('tests', ([], None)), ('modules', ([], None)),
                           ('platform', (5,)), ('started_at', ([],))):
            for value in wrong:
                with self.subTest(key=key, value=value):
                    self.refused_file(results(**{key: value}), key)
        for key in ('schema_version', 'kind', 'run_id', 'tested_sha', 'tree_clean', 'tests', 'modules'):
            with self.subTest(missing=key):
                document = results()
                del document[key]
                self.refused_file(document, key)
        self.refused_file(results(extra=1), 'extra')

    def test_each_entry_is_checked(self):
        for table in ('tests', 'modules'):
            for entry in ('passed', {}, {'outcome': 'ok'}, {'outcome': None}, {'outcome': 'passed', 'more': 1},
                          {'outcome': 'skipped', 'reason': 5}):
                with self.subTest(table=table, entry=entry):
                    self.refused_file(results(**{table: {'m.x': entry}}), 'm.x')

    def test_r3_a_skip_without_a_reason_is_still_a_skip(self):
        for entry in ({'outcome': 'skipped'}, {'outcome': 'skipped', 'reason': ''}, {'outcome': 'skipped', 'reason': ' '}):
            with self.subTest(entry=entry):
                self.assertEqual(self.parse(results(tests={'m.x': entry}))['tests']['m.x'],
                                 {'outcome': 'skipped', 'reason': '(no reason given)'})

    def test_the_size_limit(self):
        module = self.module()
        self.assertEqual(module.RESULT_MAX_BYTES, 16 * 1024 * 1024)
        self.refused_file(b' ' * (module.RESULT_MAX_BYTES + 1), 'larger than 16 MiB')

    def test_a_file_the_writers_made_is_read(self):
        from tools import junit_results
        outcomes = junit_results.Outcomes()
        for name, outcome in zip('abcde', junit_results.WORST_FIRST):
            outcomes.test(name, outcome)
        outcomes.module('m', 'skipped', 'no engine')
        document = junit_results.document(outcomes, run_id='ci:1', tested_sha=COMMIT, tree_clean=True)
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'r.json'
            junit_results.write(path, document)
            self.assertEqual(self.parse(path.read_bytes()), document)
        # Two files hold the order; they must hold the same one.
        self.assertEqual(self.module().WORST_FIRST, junit_results.WORST_FIRST)
        self.assertEqual(self.module().NO_REASON, junit_results.NO_REASON)


class NamedTests(Base):
    TESTS = {'m.C.ok': {'outcome': 'passed'}, 'm.C.skip': {'outcome': 'skipped', 'reason': 'no engine'},
             'm.C.p[a]': {'outcome': 'passed'}, 'm.C.p[b]': {'outcome': 'failed', 'reason': 'b broke'},
             'm.C.q[a]': {'outcome': 'passed'}, 'm.C.q[b]': {'outcome': 'passed'},
             'm.C.r': {'outcome': 'passed'}, 'm.C.r[a]': {'outcome': 'skipped', 'reason': 'no a'},
             'm.C.late': {'outcome': 'not-run'}, 'm.C.known': {'outcome': 'expected-failure', 'reason': 'bug'}}
    MODULES = {'gone': {'outcome': 'skipped', 'reason': 'engine wheel missing'},
               'gone.sub': {'outcome': 'failed', 'reason': 'ImportError: x'}, 'odd': {'outcome': 'passed'}}

    def outcome(self, name):
        document = results(tests=self.TESTS, modules=self.MODULES)
        answer = self.module().named_outcomes(document, [name])
        self.assertEqual([row[0] for row in answer], [name])
        _, outcome, reason = answer[0]
        return outcome, reason

    def test_an_id_matches_exactly(self):
        self.assertEqual(self.outcome('m.C.ok'), ('passed', ''))
        self.assertEqual(self.outcome('m.C.skip'), ('skipped', 'no engine'))
        self.assertEqual(self.outcome('m.C.late'), ('not-run', ''))
        self.assertEqual(self.outcome('m.C.known'), ('expected-failure', 'bug'))
        for near in ('M.C.ok', 'm/C.ok', 'C.ok', 'm.C.o', 'm.C.okay', 'm.C', ' m.C.ok'):
            with self.subTest(near=near):
                self.assertEqual(self.outcome(near), ('missing', ''))

    def test_r4_a_plain_id_needs_every_parametrized_one(self):
        self.assertEqual(self.outcome('m.C.p'), ('failed', 'b broke'))
        self.assertEqual(self.outcome('m.C.p[a]'), ('passed', ''))
        self.assertEqual(self.outcome('m.C.q'), ('passed', ''))
        self.assertEqual(self.outcome('m.C.r'), ('skipped', 'no a'))
        self.assertEqual(self.outcome('m.C.p[c]'), ('missing', ''))

    def test_r5_a_test_of_a_module_that_never_loaded_reads_as_the_module(self):
        self.assertEqual(self.outcome('gone.C.t'), ('skipped', 'engine wheel missing'))
        self.assertEqual(self.outcome('gone.sub.C.t'), ('failed', 'ImportError: x'))
        self.assertEqual(self.outcome('goner.C.t'), ('missing', ''))
        # Nothing about a module can show that a test in it passed.
        self.assertEqual(self.outcome('odd.C.t'), ('missing', ''))

    def test_every_named_test_is_answered_in_order(self):
        document = results(tests=self.TESTS, modules=self.MODULES)
        answer = self.module().named_outcomes(document, ['m.C.skip', 'none', 'm.C.ok'])
        self.assertEqual([row[:2] for row in answer], [('m.C.skip', 'skipped'), ('none', 'missing'), ('m.C.ok', 'passed')])


class ReviewRecords(Base):
    def test_a_chain_written_before_the_fields_reads_as_it_did(self):
        state = read(issue(contribute(), approve()))
        self.assertEqual(content_hash(state), OLD_CHAIN)
        for name in NEW_FIELDS:
            self.assertNotIn(name, json.dumps(state))

    def test_a_stored_record_with_the_fields_is_understood(self):
        for extra in ({}, {'run_evidence': EVIDENCE}, {'run_evidence_override': OVERRIDE},
                      {'run_evidence': EVIDENCE, 'acceptance_stamp': {'schema_version': 1, 'accepted_sha': COMMIT}}):
            with self.subTest(extra=extra):
                state = self.understood(read, issue(contribute(accepted_tests=['m.C.t']), approve(**extra)))
                self.assertEqual(state['review_state'], 'awaiting-integration')
                self.assertEqual(state['contribution']['accepted_tests'], ['m.C.t'])

    def test_a_damaged_value_does_not_hide_the_chain(self):
        """It is for the acceptance reader to call such a value invalid. Refusing the record would make the
        whole review history of the task unreadable for one bad field."""
        for value in (None, [], 'x', 7, {'run_id': 5}):
            with self.subTest(value=value):
                state = self.understood(read, issue(contribute(accepted_tests=value), approve(
                    run_evidence=value, run_evidence_override=value, acceptance_stamp=value)))
                self.assertEqual(state['review_state'], 'awaiting-integration')

    def test_the_fields_belong_to_their_operations(self):
        self.understood(rw.validate, contribute(accepted_tests=['a']), TASK)
        for payload in (contribute(run_evidence=EVIDENCE), contribute(acceptance_stamp={}), approve(accepted_tests=['a']),
                        contribute(run_evidence_override=OVERRIDE), approve(unknown=1),
                        dict(contribute(), operation='request-changes', run_evidence=EVIDENCE)):
            with self.subTest(payload=sorted(payload)):
                self.refused(rw.validate, payload, TASK)

    def test_a_write_that_is_not_checked_is_refused_and_writes_nothing(self):
        """Valid values with the write switch off; malformed ones with it on. The stamp, always."""
        stamp = {'schema_version': 1, 'accepted_sha': COMMIT}
        cases = [((), contribute(accepted_tests=['m.C.t']), False), ((), contribute(accepted_tests=[]), True),
                 ((), contribute(accepted_tests=None), True)]
        for extra, on in (({'run_evidence': EVIDENCE}, False), ({'run_evidence_override': OVERRIDE}, False),
                          ({'run_evidence': None}, True), ({'run_evidence': {}}, True), ({'run_evidence_override': {}}, True),
                          ({'acceptance_stamp': stamp}, True), ({'acceptance_stamp': stamp}, False),
                          ({'acceptance_stamp': None}, True)):
            cases.append(((contribute(),), approve(**extra), on))
        for before, payload, on in cases:
            field = next(name for name in NEW_FIELDS if name in payload)
            with self.subTest(field=field, value=payload[field], on=on):
                writes = []
                def run(argv):
                    writes.append(argv)
                    return '{"id": "c-9"}'
                self.refused(rw.execute, [issue(*before)], TASK, REVIEWER if before else WORKER, payload, run,
                             operators=[REVIEWER], review_writes=on, ci_gate={'mode': 'off'}, words=[field])
                self.assertEqual(writes, [])

    def test_the_stamp_is_the_servers(self):
        """Not even the web service, which may write ``approval_basis``, may send it."""
        for by_service in (False, True):
            self.assertEqual(self.refused(rw.check_write_fields, approve(acceptance_stamp={}), by_service=by_service),
                             'acceptance_stamp is set by the server and cannot be written here')


class LifecycleRecords(Base):
    def test_a_fact_written_before_the_fields_reads_as_it_did(self):
        self.assertEqual(content_hash(lifecycle.native_event(event(fact()))), OLD_FACT)

    def test_a_stored_fact_with_the_fields_is_understood(self):
        for extra in ({'run_evidence': EVIDENCE}, {'run_evidence_override': OVERRIDE}, {'run_evidence': None},
                      {'run_evidence': EVIDENCE, 'run_evidence_override': OVERRIDE}, {'run_evidence': 'x'}):
            with self.subTest(extra=extra):
                payload = fact(**extra)
                self.assertEqual(lifecycle.native_event(event(payload))['payload'], payload)

    def test_only_a_passed_test_carries_them(self):
        for name, value in (('run_evidence', EVIDENCE), ('run_evidence_override', OVERRIDE)):
            for dimension, state in (('tested', 'failed'), ('tested', 'pending'), ('implemented', 'passed'), ('reviewed', 'passed')):
                with self.subTest(name=name, dimension=dimension, state=state):
                    payload = fact(dimension, state, **{name: value})
                    self.refused(lifecycle.validate_payload, payload, words=[name, 'tested=passed'])
                    self.assertIsNone(lifecycle.native_event(event(payload))['payload'])
        for name in ('accepted_tests', 'acceptance_stamp', 'unknown'):
            self.refused(lifecycle.validate_payload, fact(**{name: ['x']}))

    def test_a_caller_that_passes_no_gate_cannot_write_them(self):
        for extra in ({'run_evidence': EVIDENCE}, {'run_evidence_override': OVERRIDE}, {'run_evidence': None}):
            with self.subTest(extra=extra):
                calls = []
                def run(argv):
                    calls.append(argv)
                    return json.dumps({'id': TASK, 'issue_type': 'task', 'labels': [], 'assignee': WORKER}) + '\n'
                self.refused(lifecycle.apply_native, fact(**extra), WORKER, run, words=[next(iter(extra))])
                self.assertFalse([argv for argv in calls if argv[0] == 'set-state'])


class ServiceBase(Base):
    """The web service as it runs, and a caller inside its own process."""

    def service(self, canonical=False):
        """A running web service over the in-process backend, or over the strict endpoint; kept for this test."""
        sys.path.insert(0, str(ROOT / 'tests'))
        self.addCleanup(sys.path.remove, str(ROOT / 'tests'))
        import test_http_review_fixes as fixes
        class Running(fixes.EndpointCase if canonical else fixes.Harness):
            def runTest(self):
                pass
        running = Running()
        self.addCleanup(running.doCleanups)
        running.setUp()
        running.token = running.admin_token()
        running.project = running.create_project(running.token, 'Alpha')
        running.task = running.create_task(running.token, running.project, 'Evidence').data['id']
        path = '/v1/projects/%s/tasks/%s' % (running.project, running.task)
        running.review = lambda body: running.request('POST', path + '/reviews', body, token=running.token)
        claimed = running.request('POST', path + '/claim', {}, token=running.token)
        self.assertEqual(claimed.status, 200, claimed.data)
        def stored():
            rows = running.canonical_rows() if canonical else running.service.state['canonical']
            return json.dumps(rows, sort_keys=True, default=repr)
        running.stored = stored
        return running

    def direct(self, running, route, payload, key):
        """A caller in the service's own process: no HTTP handler stands before the backend."""
        from http_auth import HttpError
        try:
            running.backend.invoke(route, running.service.authenticate(running.token), running.project, payload, key)
        except HttpError as error:
            return error.status, str(error.message)
        return 201, ''

    def refused_direct(self, running, route, payload, key, *words):
        task = running.backend.state['tasks'][running.task]
        before, version = running.stored(), task['version']
        status, said = self.direct(running, route, payload, key)
        self.assertEqual((status, task['version']), (422, version), said)
        for word in words:
            self.assertIn(word, said)
        self.assertEqual(running.stored(), before)


class HttpWriters(ServiceBase):
    """The web service's own writers. A field they do not know they used to drop, and write the rest.

    ``SENT`` are requests that stay refused when the later slices check evidence: null, a malformed
    value, or a good value on an operation that does not take the field. The stamp, always.
    """
    STAMP = {'schema_version': 1, 'accepted_sha': COMMIT}
    SENT = (('contribute', {'accepted_tests': None}), ('contribute', {'accepted_tests': []}),
            ('approve', {'accepted_tests': ['m.C.t']}), ('approve', {'accepted_tests': None}),
            ('approve', {'run_evidence': None}), ('approve', {'run_evidence': {}}),
            ('contribute', {'run_evidence': EVIDENCE}), ('contribute', {'run_evidence': None}),
            ('approve', {'run_evidence_override': None}), ('approve', {'run_evidence_override': {}}),
            ('contribute', {'run_evidence_override': OVERRIDE}), ('contribute', {'run_evidence_override': None}),
            ('approve', {'acceptance_stamp': None}), ('approve', {'acceptance_stamp': STAMP}),
            ('contribute', {'acceptance_stamp': None}), ('contribute', {'acceptance_stamp': STAMP}))
    #: Optional fields the released clients send as null; those nulls stay absent (kittrial-5bb.110).
    LEGACY_NULLS = {'contribute': {'follows': None, 'declared_tool': None, 'checks': None},
                    'approve': {'ci': None, 'checks': None, 'declared_model': None, 'follows': None}}

    def body(self, operation, contribution, number, **extra):
        body = {'schema_version': 1, 'operation': operation, 'operation_id': 'op-%d' % number, 'previous': contribution}
        if operation == 'approve':
            body.update(contribution=contribution, summary='Fine.')
        else:
            body.update(repository='https://example.invalid/r.git', commit=COMMIT, base_commit=BASE, summary='Delivered.',
                        supersedes=contribution, delivery={'kind': 'bundle', 'path': 'host:/x.bundle', 'sha256': DIGEST})
        return dict(body, **extra)

    def test_the_http_route_refuses_each_field_that_is_present(self):
        """W3, on both backends: null is present, and nothing of the request is written."""
        for canonical in (False, True):
            running = self.service(canonical)
            made = running.review(self.body('contribute', None, 0, **self.LEGACY_NULLS['contribute']))
            self.assertEqual(made.status, 201, made.data)
            contribution = self.contribution_of(running, canonical)
            for number, (operation, extra) in enumerate(self.SENT, 1):
                with self.subTest(canonical=canonical, operation=operation, extra=extra):
                    before = running.stored()
                    answer = running.review(self.body(operation, contribution, number, **extra))
                    self.assertEqual(answer.status, 422, answer.data)
                    self.assertIn(next(iter(extra)), answer.data['error']['message'])
                    self.assertEqual(running.stored(), before)
            # The same request with only the nulls it always could carry is written.
            legacy = running.review(self.body('approve', contribution, 90, **self.LEGACY_NULLS['approve']))
            with self.subTest(canonical=canonical, legacy=True):
                self.assertEqual(legacy.status, 201, legacy.data)

    def contribution_of(self, running, canonical):
        if not canonical:
            return running.backend.state['contributions'][running.task][-1]['id']
        row = next(row for row in running.canonical_rows() if row['id'] == running.task)
        return row['comments'][-1]['id']

    def test_the_in_process_review_writer_refuses_each_field_that_is_present(self):
        """W5: it dropped the field and advanced the task."""
        running = self.service()
        first = dict(self.body('contribute', None, 0), task_id=running.task)
        self.assertEqual(self.direct(running, 'reviews.add', first, 'key-0'), (201, ''))
        contribution = self.contribution_of(running, False)
        for number, (operation, extra) in enumerate(self.SENT, 1):
            with self.subTest(operation=operation, extra=extra):
                payload = dict(self.body(operation, contribution, number, **extra), task_id=running.task)
                self.refused_direct(running, 'reviews.add', payload, 'key-%d' % number, next(iter(extra)))
        last = dict(self.body('approve', contribution, 90, **self.LEGACY_NULLS['approve']), task_id=running.task)
        with self.subTest(legacy=True):
            self.assertEqual(self.direct(running, 'reviews.add', last, 'key-90'), (201, ''))

    def test_the_in_process_lifecycle_writer_refuses_each_field_that_is_present(self):
        running = self.service()
        scope = {'source_commit': COMMIT, 'integration_commit': '', 'release_id': '', 'environment': ''}
        common = dict(scope=scope, evidence=['log'], provenance='performed', task_id=running.task, actor=running.admin_user['id'])
        def sent(operation, **extra):
            if operation == 'scope':
                return dict(common, expected_scope_token=None, **extra)
            return dict(common, dimension='tested', value=operation, **extra)
        self.assertEqual(self.direct(running, 'lifecycle.scope', sent('scope'), 'key-scope'), (201, ''))
        cases = [(operation, {name: None}) for name in NEW_FIELDS for operation in ('scope', 'passed', 'failed')]
        cases += [('passed', {'run_evidence': {}}), ('passed', {'run_evidence_override': {}}),
                  ('failed', {'run_evidence': EVIDENCE}), ('failed', {'run_evidence_override': OVERRIDE}),
                  ('scope', {'run_evidence': EVIDENCE}), ('passed', {'accepted_tests': ['m.C.t']}),
                  ('passed', {'acceptance_stamp': self.STAMP})]
        for number, (operation, extra) in enumerate(cases):
            with self.subTest(operation=operation, extra=extra):
                self.refused_direct(running, 'lifecycle.scope' if operation == 'scope' else 'lifecycle.fact',
                                    sent(operation, **extra), 'key-%d' % number, next(iter(extra)))
        with self.subTest(plain=True):
            self.assertEqual(self.direct(running, 'lifecycle.fact', sent('passed'), 'key-plain'), (201, ''))


class RawComments(ServiceBase):
    """W6 and W8: a review record typed as a plain comment reaches no reader of review records."""
    MARKERS = ('Kind: contribution-review-v1\n{"operation": "contribute", "accep', 'Kind: contribution-review-v9\n{}',
               '\ufeffKind: contribution-review-v1\r\n{}', rw.PREFIX + canonical_bytes(contribute(accepted_tests=['a'])).decode(),
               lifecycle.PREFIX + '{"dimension": "tested"')

    def production_endpoint(self, args, attachments):
        """The refusal of endpoint.py's own ``bd`` path, before its first native command; None where it cannot
        run (it imports fcntl). The strict endpoint's dispatcher is another one, and has no such guard."""
        try:
            import endpoint
        except ModuleNotFoundError as error:
            if error.name != 'fcntl':
                raise
            return None
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / 'projects' / 'pp' / '.beads').mkdir(parents=True)
            (root / 'projects' / 'pp' / '.beads' / 'metadata.json').write_text('{}', encoding='utf-8')
            (root / 'deployment.private.json').write_text('{"password": "x"}', encoding='utf-8')
            with mock.patch.object(endpoint.subprocess, 'run', side_effect=AssertionError('a native command ran')) as native:
                said = self.refused(endpoint.execute, root, {'project': 'pp', 'actor': WORKER, 'action': 'bd', 'args': args,
                                                             'attachments': attachments})
                native.assert_not_called()
            return said

    def test_only_a_host_without_fcntl_leaves_the_endpoint_out(self):
        """Any other failure to import it is a fault, and must not pass as "this is Windows"."""
        import types
        for blocked in ('fcntl', 'record_json'):
            with self.subTest(blocked=blocked), mock.patch.dict(sys.modules):
                sys.modules.pop('endpoint', None)
                sys.modules.setdefault('fcntl', types.ModuleType('fcntl'))
                sys.modules[blocked] = None                      # importing it now fails, as where it is absent
                try:
                    answer = self.production_endpoint([], {})
                except ImportError as error:
                    answer = error.name
                self.assertEqual(answer, None if blocked == 'fcntl' else blocked)

    def test_a_reserved_marker_is_refused_as_a_comment_on_every_path(self):
        import agent_scores
        from http_service import EndpointBackend
        from reserved_comments import check_raw_request
        running = self.service()
        for number, text in enumerate(self.MARKERS):
            kind = 'lifecycle evidence record' if text.startswith(lifecycle.PREFIX) else 'contribution/review record'
            _, _, args, attachments = object.__new__(EndpointBackend)._command(
                'tasks.comment', None, 'pp', {'task_id': TASK, 'text': text}, None)
            with self.subTest(text=text[:40], path='W6'):
                self.refused(check_raw_request, args, attachments, actor=WORKER, task=TASK, words=['Refusing raw', kind])
                said = self.production_endpoint(args, attachments)
                if said is not None:
                    self.assertIn(kind, said)
            with self.subTest(text=text[:40], path='W8'):
                self.refused_direct(running, 'tasks.comment', {'task_id': running.task, 'text': text}, 'key-%d' % number,
                                    'Refusing raw', kind)
        said = 'Kind words: contribution-review-v1 is a record.'
        self.assertEqual(self.direct(running, 'tasks.comment', {'task_id': running.task, 'text': said}, 'key-prose'), (201, ''))
        rows = running.backend._score_rows(running.project)
        texts = [each['text'] for row in rows for each in row.get('comments') or ()]
        self.assertEqual(texts, [said])
        self.assertEqual([agent_scores._classify(text) for text in texts], [(None, None)])


class AnnotateShow(Base):
    ROW = {'id': TASK, 'title': 'Caf\u00e9 <b>', 'priority': 2, 'labels': ['tested:passed'], 'estimate': 1.5}
    BLOCK = {'acceptance': {'state': 'NO-LOG', 'accepted': False}}

    def annotate(self, stdout, blocks=None):
        self.seen = []
        def found(row):
            self.seen.append(row)
            return self.BLOCK if blocks is None else blocks
        return self.module().annotate_show(stdout, found)

    def test_the_array_bd_prints_gains_the_block(self):
        for stdout in (json.dumps([self.ROW], indent=2, ensure_ascii=False) + '\n', json.dumps([self.ROW])):
            answer = json.loads(self.annotate(stdout))
            self.assertEqual(answer, [dict(self.ROW, **self.BLOCK)])
            self.assertEqual(self.seen, [self.ROW])

    def test_nothing_to_add_leaves_the_bytes_alone(self):
        stdout = json.dumps([self.ROW], indent=3, ensure_ascii=False) + '\n\n'
        for nothing in ({}, ()):
            self.assertEqual(self.annotate(stdout, nothing), stdout)
        self.assertEqual(self.module().annotate_show(stdout, lambda row: None), stdout)

    def test_any_other_shape_is_handed_on_unchanged_and_unread(self):
        deep = '[' + '{"id": "p-1", "a": ' + '[' * 2000 + ']' * 2000 + '}]'
        for stdout in ('', 'null', '[]', '{"id": "p-1"}', '{"error": "no issue found"}', '[1]', '["p-1"]', 'p-1: a title\n',
                       json.dumps([self.ROW, self.ROW]), '[{"id": "p-1"}', '[{"id": "p-1"}] trailing', deep):
            with self.subTest(stdout=stdout[:30]):
                self.assertEqual(self.annotate(stdout), stdout)
                self.assertEqual(self.seen, [])


class ModuleTests(Base):
    def test_it_imports_without_the_posix_modules(self):
        self.module()
        done = subprocess.run([sys.executable, '-c', 'import sys\nsys.modules["fcntl"] = sys.modules["pwd"] = None\n'
                               'sys.path.insert(0, sys.argv[1])\nimport run_evidence\n'
                               'run_evidence.check_accepted_tests(["a"])\n', str(ROOT)],
                              capture_output=True, text=True, timeout=60)
        self.assertEqual((done.returncode, done.stderr), (0, ''))


if __name__ == '__main__':
    unittest.main()
