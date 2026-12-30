"""The five notes on kittrial-2lqz S3+S4, A-2LQZ-S34-01 to -05 (kittrial-x6yr).

P14 is ``tools/strict_canonical_endpoint.py``, the stand-in the HTTP tests run instead of ``endpoint.py``.
Three notes ask it to judge as the endpoint judges, so those tests put one request to both programs.
"""
import contextlib
import functools
import importlib
import importlib.util
import json
import os
import subprocess
import sys
import types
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
import test_run_evidence_approve_2lqz as s3
import test_run_evidence_inprocess_2lqz as inprocess
import test_run_evidence_tested_2lqz as s4
import work
import worker_gate
from requirements import canonical_bytes
from test_run_evidence_approve_2lqz import (CI, NAMES, OPERATOR, OTHER, OVERRIDE, REQUIRED, REVIEWER, TASK, WORKER, approve, attach,
                                            contribute, document, evidence)
from tools import strict_canonical_endpoint as strict

#: Another name of the person who is the listed operator.
ALIAS = 'operator-other'
TYPED = {'refused': 'run-evidence'}


@contextlib.contextmanager
def locks():
    """``fcntl`` for one block, where the platform has none. One process holds no lock against itself."""
    if importlib.util.find_spec('fcntl') is not None:
        yield
        return
    stand_in = types.ModuleType('fcntl')
    stand_in.LOCK_SH, stand_in.LOCK_EX, stand_in.LOCK_NB, stand_in.LOCK_UN = 1, 2, 4, 8
    stand_in.flock = lambda *_: None
    sys.modules['fcntl'] = stand_in
    try:
        yield
    finally:
        del sys.modules['fcntl']


@functools.lru_cache(maxsize=None)
def real_endpoint():
    """The kit's ``endpoint.py``, on Windows too. There it is loaded under a name of its own: a module that
    another test skips on, because the endpoint does not import, must go on finding that it does not."""
    try:
        return importlib.import_module('endpoint')
    except ImportError as error:
        if error.name != 'fcntl':
            raise unittest.SkipTest('endpoint cannot be imported: %s' % error) from None
    # These two keep what they find under the name fcntl when they are first imported.
    importlib.import_module('capability_misses')
    importlib.import_module('review_standards')
    spec = importlib.util.spec_from_file_location('_x6yr_endpoint', ROOT / 'endpoint.py')
    module = importlib.util.module_from_spec(spec)
    with locks():
        spec.loader.exec_module(module)
    return module


class Both(s4.Base):
    """One project on disk and one task row, asked through P14 and through ``endpoint.py``."""

    def setUp(self):
        super().setUp()
        (self.project / '.beads').mkdir()
        (self.project / '.beads' / 'metadata.json').write_text('{}', encoding='utf-8')
        self.configure([OPERATOR])
        self.registry({OPERATOR: 'person:ann', ALIAS: 'person:ann', WORKER: 'lane:one'})

    def configure(self, operators, text=None):
        config = self.root / 'deployment.private.json'
        config.write_text(text if text is not None else json.dumps(
            {'password': 'x', 'review_workflow_writes': True, 'operators': operators}), encoding='utf-8')
        config.chmod(0o600)

    def registry(self, owners, text=None):
        (self.project / '.sessions.json').write_text(text if text is not None else json.dumps(
            {'schema_version': 1, 'records': {}, 'owners': owners}), encoding='utf-8')

    def gate(self):
        (self.project / admin.CI_GATE_FILE).write_text(json.dumps(REQUIRED), encoding='utf-8')

    @staticmethod
    def request(action, payload, actor):
        if action == 'lifecycle':
            return {'project': 'pp', 'actor': actor, 'action': action, 'args': [json.dumps(dict(payload, actor=actor))]}
        if action == 'review':
            return {'project': 'pp', 'actor': actor, 'action': action, 'args': [TASK, '@attachment:0'],
                    'attachments': {'0': {'flag': '--file', 'text': json.dumps(payload)}}}
        return {'project': 'pp', 'actor': actor, 'action': action, 'args': payload}

    def stand_in(self, request):
        self.tracker.author = request['actor']
        canonical = types.SimpleNamespace(root=self.root, path=self.project, run=self.tracker, authority_config=None,
                                          require_authority=False)
        folder = self.root / 'attachments'
        folder.mkdir(exist_ok=True)
        return strict.dispatch(canonical, request, str(folder))

    def real(self, request):
        endpoint = real_endpoint()
        native = importlib.import_module('native')
        self.tracker.author = request['actor']
        with mock.patch.object(native, 'run', side_effect=lambda argv, env: subprocess.CompletedProcess(
                argv, 0, self.tracker(list(argv)[1:]), '')), \
                mock.patch.object(native, 'argv', side_effect=lambda r, p, a, sub: ['bd'] + list(sub)), \
                mock.patch.object(endpoint, 'environment', return_value={}), locks():
            return endpoint.execute(self.root, request)

    def said(self, program, action, payload, actor):
        """The program's refusal of one request, as its class and its words, or None. A refusal writes nothing."""
        before = len(self.tracker.writes)
        try:
            program(self.request(action, payload, actor))
        except unittest.SkipTest:
            raise
        except Exception as error:  # noqa: BLE001 - a crash is this test's failure, not an error in it
            self.assertEqual(len(self.tracker.writes), before)
            return type(error).__name__, str(error)
        return None


class Readers(Both):
    """A-2LQZ-S34-01: P14 reads the operators and the owners as the endpoint reads them."""

    def handed(self, program, action):
        """What the program gives the kit's own writer: ``(operators, a reader of the owners)``."""
        seen = {}
        def writer(kits_own):
            @functools.wraps(kits_own)              # P14 asks for the signature before it passes an argument
            def take(*_, **options):
                seen.update(options)
                return {}
            return take
        patches = [mock.patch.object(work, 'execute', writer(work.execute)),
                   mock.patch.object(lifecycle, 'apply_native', writer(lifecycle.apply_native))]
        if program == self.real:
            patches.append(mock.patch.object(real_endpoint(), 'apply_native', writer(lifecycle.apply_native)))
        payload, actor = {'lifecycle': (s4.fact(), WORKER), 'review': (approve(), REVIEWER),
                          'work': (['all'], REVIEWER)}[action]
        with contextlib.ExitStack() as stack:
            for each in patches:
                stack.enter_context(each)
            program(self.request(action, payload, actor))
        owners = seen.get('owners')
        return seen.get('operators'), owners if callable(owners) else (lambda: owners)

    def cases(self):
        """Each shape the reader of the file takes, and what it reads."""
        for configured, expected in (([OPERATOR, ALIAS], {OPERATOR, ALIAS}), ([' %s ' % OPERATOR, '', 7, None], {OPERATOR}),
                                     # A text is one name; it was never a list of them.
                                     (OPERATOR, {OPERATOR}), ('%s, %s' % (OPERATOR, ALIAS), set()), ([], set()), (None, set())):
            self.configure(configured)
            yield configured, expected

    def test_what_p14_hands_over(self):
        for action in ('lifecycle', 'review'):
            for configured, expected in self.cases():
                with self.subTest(action=action, configured=configured):
                    operators, owners = self.handed(self.stand_in, action)
                    self.assertEqual(operators, frozenset(expected))
                    self.assertEqual(owners(), {OPERATOR: 'person:ann', ALIAS: 'person:ann', WORKER: 'lane:one'})

    def test_it_is_what_the_endpoint_hands_over(self):
        for action in ('lifecycle', 'review'):
            for configured, _ in self.cases():
                with self.subTest(action=action, configured=configured):
                    ours, theirs = self.handed(self.stand_in, action), self.handed(self.real, action)
                    self.assertEqual(ours[0], theirs[0])
                    self.assertEqual(ours[1](), theirs[1]())

    def test_without_the_file_nobody_is_listed(self):
        """Both read an empty list from no file. The endpoint then refuses, because what goes through its journal asks
        that file for the password of the tracker (``guarded_write``); P14 has no tracker, and goes on."""
        (self.root / 'deployment.private.json').unlink()
        self.assertEqual(admin.operators(self.root), frozenset())
        for action in ('lifecycle', 'review', 'work'):
            with self.subTest(action=action):
                self.assertEqual(self.handed(self.stand_in, action)[0], frozenset())
                with self.assertRaises(FileNotFoundError):
                    self.handed(self.real, action)

    def test_work_gets_the_list_too(self):
        """With none passed the kit would take it from the environment."""
        for configured, expected in self.cases():
            with self.subTest(configured=configured):
                self.assertEqual(self.handed(self.stand_in, 'work')[0], frozenset(expected))
                self.assertEqual(self.handed(self.real, 'work')[0], frozenset(expected))

    def test_the_brief_reads_the_same_operators(self):
        import briefing
        for configured, expected in self.cases():
            with self.subTest(configured=configured), mock.patch.object(briefing, 'execute', autospec=True,
                                                                        return_value='') as called:
                self.stand_in(self.request('brief', [TASK], REVIEWER))
                self.assertEqual(called.call_args.kwargs.get('operators'), frozenset(expected))

    def test_no_action_reads_the_list_by_itself(self):
        """The other actions of P14 take the same list; the reader is the kit's own in every one of them."""
        source = (ROOT / 'tools' / 'strict_canonical_endpoint.py').read_text(encoding='utf-8')
        self.assertEqual([line.strip() for line in source.split('\n')
                          if "get('operators')" in line or "get('verifiers')" in line], [])

    def judged(self, check):
        """``check(refusal)`` for both writes of an override, by P14 and then by the endpoint."""
        self.gate()
        for program in (self.stand_in, self.real):
            for action, payload in (('lifecycle', s4.fact(run_evidence_override=OVERRIDE)),
                                    ('review', approve(run_evidence_override=OVERRIDE, ci=CI))):
                with self.subTest(program=program.__name__, action=action):
                    self.tracker = s4.Tracker(contribute(accepted_tests=NAMES))
                    check(self.said(program, action, payload, ALIAS))

    def test_another_name_of_the_author_does_not_override(self):
        """The list names the actor; only the registry says that the actor is the author's party."""
        self.configure([OPERATOR, ALIAS])
        self.registry({ALIAS: 'person:ann', WORKER: 'person:ann'})
        self.judged(lambda said: self.assertIn('nobody overrides for their own work', str(said)))

    def test_another_name_of_the_operator_overrides(self):
        """The registry says that the actor is a listed operator's party."""
        self.judged(self.assertIsNone)

    def test_a_damaged_registry_refuses(self):
        self.registry(None, '{not json')
        self.judged(lambda said: self.assertIn('the session registry is unreadable', str(said)))

    def test_a_damaged_configuration_is_the_servers_fault(self):
        for text in ('{not json', '[]', json.dumps({'operators': {'a': 1}})):
            self.configure(None, text)
            self.judged(lambda said: self.assertEqual((said or ('nothing refused',))[0], 'ConfigurationUnreadable', said))

    def test_p14_marks_that_fault_as_the_endpoint_does(self):
        """The web service answers 503 for the mark, and keeps the path the line names to its log."""
        (self.root / 'pp').mkdir()
        reads = [self.request('trace', ['summary'], WORKER), self.request('ref', ['list'], WORKER),
                 self.request('capability', ['list'], WORKER)]
        for text, words, requests in (
                ('{not json', 'Deployment configuration ', [self.request('lifecycle', s4.fact(), WORKER)] + reads),
                (json.dumps({'operators': [OPERATOR], 'verifiers': {'a': 1}}), 'deployment verifiers must be a list', reads)):
            self.configure(None, text)
            for request in requests:
                with self.subTest(text=text, action=request['action']):
                    done = subprocess.run(
                        [sys.executable, str(ROOT / 'tools' / 'strict_canonical_endpoint.py'), '--root', str(self.root)],
                        input=json.dumps(request), capture_output=True, text=True, encoding='utf-8', timeout=120,
                        env=dict(os.environ, PYTHONUTF8='1'))
                    answer = json.loads(done.stdout)
                    self.assertEqual((answer['returncode'], answer.get('fault')), (2, 'configuration'), answer)
                    self.assertTrue(answer['stderr'].startswith('ValueError: ' + words), answer)


class OperatorList(s4.Base):
    """A-2LQZ-S34-02: without an operator list nothing is judged by the environment's."""

    SAID = 'tested=passed refused: the operator list is unreadable'

    def test_the_history_is_not_read(self):
        def chain():
            self.fail('the review history was read')
        bare, sent = s4.fact(), [s4.fact(run_evidence=evidence('c3' * 32)), s4.fact(run_evidence_override=OVERRIDE)]
        for name, gate, payloads in (('required', REQUIRED, [bare] + sent), ('off', {'mode': 'off'}, [bare] + sent),
                                     ('left out', run_evidence._NOT_PASSED, sent)):
            for payload in payloads:
                with self.subTest(gate=name, field=run_evidence.fact_field(payload)):
                    with self.assertRaises(run_evidence.RunEvidenceRefusal) as caught:
                        run_evidence.check_tested(payload, gate, chain, actor=WORKER, assignee=WORKER, files=self.project,
                                                  task=TASK, operators=None, owners={})
                    self.assertEqual(str(caught.exception), self.SAID)

    def test_a_writer_that_forgot_the_list(self):
        """Two contributions contradict each other, and somebody the environment names voided one of them."""
        self.tracker.add(WORKER, rw.PREFIX + canonical_bytes(contribute(operation_id='op-8', commit=OTHER)).decode())
        text = self.tracker.row['comments'][-1]['text']
        self.tracker.add('env-operator', recovery.PREFIX + canonical_bytes(dict(
            schema_version=1, operation='void-record', operation_id='v1', task=TASK, target='c-2', disposition='void',
            target_kind='contribution-review', target_sha256=recovery.digest(text), original=text, reason='Sent twice.',
            operator='env-operator')).decode())
        with mock.patch.dict(os.environ, {recovery.OPERATORS_ENV: 'env-operator'}):
            for gate in (REQUIRED, {'mode': 'off'}):
                for payload in (s4.fact(run_evidence=self.good()), s4.fact(operation_id='fact-2')):
                    with self.subTest(gate=gate['mode'], payload=payload['operation_id']):
                        self.refused(payload, gate=gate, operators=None, words=[self.SAID])
            # An empty list was read, and it names nobody: the void is inert, whatever the environment says.
            self.refused(s4.fact(run_evidence=self.good()), operators=(), words=['the review history cannot be read'])
            # Nor does it speak for a caller that passes no gate, no field and no list.
            for name, operators in (('fact-3', None), ('fact-4', ())):
                with self.subTest(gate='left out', operators=operators):
                    self.refused(s4.fact(operation_id=name), gate='left out', operators=operators,
                                 words=['the review history cannot be read'])

    def test_a_caller_that_passes_no_gate_and_no_field_writes_as_before(self):
        self.accepted(s4.fact(), gate='left out', operators=None)


class Retry(inprocess.Backend):
    """A-2LQZ-S34-03: the answer of an exact retry of an approve."""

    @staticmethod
    def told(answer):
        return {name: answer.get(name) for name in ('acceptance', 'warnings')}

    def both(self, sent):
        """``(first answer, answer of the retry)``. A new key: the same one replays the whole first answer."""
        first = self.written('reviews.add', sent)
        records = len(self.backend.state['contributions'][self.task])
        again = self.written('reviews.add', sent)
        self.assertEqual(len(self.backend.state['contributions'][self.task]), records)
        self.assertEqual(again['review'], first['review'])
        return first, again

    def test_with_evidence(self):
        self.configure(files_root=True)
        self.deliver()
        first, again = self.both(self.approve(run_evidence=self.good()))
        self.assertEqual((first.get('acceptance') or {}).get('state'), 'LOGGED')
        self.assertEqual(self.told(again), self.told(first))

    def test_the_warning_of_a_backend_without_a_gate(self):
        self.configure()
        self.deliver()
        first, again = self.both(self.approve(due_at='2030-01-01T00:00:00Z'))
        self.assertEqual(self.told(first), {'acceptance': {'state': 'NO-LOG', 'reason': inprocess.NO_GATE, 'accepted': True},
                                            'warnings': [inprocess.NO_GATE]})
        self.assertEqual(self.told(again), self.told(first))

    def test_it_is_the_first_answer_and_not_a_new_judgement(self):
        """As the same request under the same key is answered. A reader judges again."""
        self.configure(files_root=True)
        self.deliver()
        sent = self.approve(run_evidence=self.good())
        first = self.written('reviews.add', sent)
        self.configure(files_root=True, gate='required')
        self.backend.files_root = self.folder / 'elsewhere'
        self.assertEqual(self.told(self.written('reviews.add', sent)), self.told(first))
        self.assertEqual(self.read()[1]['acceptance']['state'], 'NO-LOG')

    def test_an_approval_from_before_this_was_kept_is_judged(self):
        self.configure(files_root=True)
        self.deliver()
        sent = self.approve(run_evidence=self.good())
        first = self.written('reviews.add', sent)
        self.backend.state.pop('approve_answers', None)
        self.assertEqual(self.told(self.written('reviews.add', sent)), self.told(first))

    def test_beside_the_warning_of_the_standards_gate(self):
        """Both answers name both reasons, in one order."""
        import review_standards
        self.configure()
        self.deliver()
        signed = {'status': 'committed', 'would_have_refused': ['no check of rule r1']}
        with mock.patch.object(type(self.backend), '_standards_store') as store, \
                mock.patch.object(review_standards, 'evaluate_approval_signoff', return_value=dict(signed)), \
                mock.patch.object(review_standards, 'read_signoff_for_contribution', return_value=dict(signed)):
            store.return_value.inspect_register_raw.return_value = ('damaged', None, None)
            first, again = self.both(self.approve())
        self.assertEqual(len(first['warnings']), 2, first)
        self.assertEqual(self.told(again), self.told(first))

    def test_the_endpoints_own_retry_answers_as_its_first(self):
        """The rule both backends keep: here over P14, where the canonical writer answers."""
        case = s3.Http('message')
        case.setUp()
        self.addCleanup(case.doCleanups)
        self.assertEqual(case.send(contribute(accepted_tests=NAMES)).status, 201)
        digest = attach(case.project, document(), task=case.task)
        body = {'schema_version': 1, 'operation': 'approve', 'operation_id': 'op-again', 'contribution': case.comments()[0]['id'],
                'previous': case.comments()[-1]['id'], 'summary': 'Fine.', 'run_evidence': evidence(digest)}
        first, again = (case.running.request('POST', case.path + '/reviews', body, token=case.token) for _ in range(2))
        self.assertEqual((first.status, again.status), (201, 201), (first.data, again.data))
        self.assertEqual(len(case.comments()), 2)
        self.assertEqual(self.told(again.data), self.told(first.data))


class Refused(inprocess.Backend):
    """A-2LQZ-S34-04: the type of the refusal reaches both routes, beside its words."""

    def post(self, suffix, body):
        self.count += 1
        return self.running.request('POST', self.path + suffix, body, token=self.token, key='x6yr-key-%d' % self.count)

    def error(self, answer, status):
        self.assertEqual(answer.status, status, answer.data)
        return answer.data['error']

    def test_both_routes_of_the_in_process_backend(self):
        self.configure(files_root=True, gate='required')
        error = self.error(self.post('/reviews', self.contribution()), 422)
        self.assertEqual((error['code'], error.get('detail')), ('invalid_payload', TYPED))
        self.assertIn('requires accepted_tests', error['message'])
        self.deliver()
        self.scope()
        error = self.error(self.post('/reviews', self.approve(ci=CI)), 422)
        self.assertEqual((error['code'], error.get('detail')), ('invalid_payload', TYPED))
        self.assertIn('approve refused: run_evidence is missing', error['message'])
        body = {key: value for key, value in self.fact().items() if key not in ('dimension', 'actor')}
        error = self.error(self.post('/lifecycle/facts/tested', body), 409)
        self.assertEqual((error['code'], error.get('detail')), ('conflict', TYPED))

    def test_another_refusal_of_the_gate_keeps_its_form(self):
        self.configure(files_root=True, gate='required')
        self.deliver()
        self.assertIsNone(self.refused('reviews.add', self.approve(), 422, 'requires a green CI record').detail)

    def test_the_review_route_over_the_endpoint(self):
        case = s3.Http('message')
        case.setUp()
        self.addCleanup(case.doCleanups)
        case.gate()
        error = self.error(case.send(contribute()), 422)
        self.assertEqual((error['code'], error.get('detail')), ('invalid_payload', TYPED))
        self.assertTrue(error['message'].startswith('contribute refused: this project requires accepted_tests'), error)
        self.assertEqual(case.send(contribute(accepted_tests=NAMES)).status, 201)
        error = self.error(case.send(approve(), ci=CI), 422)
        self.assertEqual(error.get('detail'), TYPED)
        self.assertTrue(error['message'].startswith('approve refused: run_evidence is missing'), error)
        error = self.error(case.send(approve()), 422)
        self.assertEqual(error['message'], 'Canonical command rejected the request')
        self.assertIn('requires a green CI record', error['detail'])

    def test_both_replies_of_the_endpoint(self):
        """The two forms ``endpoint.main`` prints, each with fifty long names."""
        import http_service
        text = 'refused: ' + '; '.join('%s (skipped: %s)' % ('n' * 200, 'r' * 160) for _ in range(50))
        backend = object.__new__(http_service.EndpointBackend)
        for action, stderr, extra, status in (('web-lifecycle', text, {'lifecycle_status': 409}, 409),
                                              ('review', 'ValueError: ' + text, {}, 422)):
            with self.subTest(action=action):
                reply = dict({'returncode': 2, 'stdout': '', 'stderr': stderr + '\n', 'refused': 'run-evidence'}, **extra)
                error = s4.WebReply('test_both_routes').failure(http_service, backend, action, reply)
                self.assertEqual((error.status, error.message, error.detail), (status, text, TYPED))


class ReservedComments(Both):
    """A-2LQZ-S34-05: P14's raw ``bd`` refuses a machine record written as a comment."""

    BODIES = (rw.PREFIX + canonical_bytes(approve()).decode(), recovery.PREFIX + '{}', lifecycle.PREFIX + '{}',
              '\ufeff' + rw.PREFIX + '{}', worker_gate.PREFIX + 'not a plan')

    def sent(self, body):
        """The body in each place a raw comment carries one."""
        yield {'project': 'pp', 'actor': WORKER, 'action': 'bd', 'args': ['comments', 'add', TASK, body]}
        yield {'project': 'pp', 'actor': WORKER, 'action': 'bd', 'args': ['comments', '--json', 'add', TASK, body]}
        yield {'project': 'pp', 'actor': WORKER, 'action': 'bd', 'args': ['comments', 'add', TASK, '@attachment:0'],
               'attachments': {'0': {'flag': '--file', 'text': body}}}

    def refusal(self, program, request):
        try:
            program(request)
        except ValueError as error:
            return str(error)
        return None

    def raw(self, request):
        """P14 over its own row store."""
        store = self.root / 'canonical.json'
        if not store.exists():
            strict.save(store, {'rows': [dict(self.tracker.row, comments=[])], 'seq': 0, 'comments': 0, 'journal': {}})
        canonical = strict.Canonical(self.root, 'pp', actor=request['actor'])
        folder = self.root / 'raw'
        folder.mkdir(exist_ok=True)
        return strict.dispatch(canonical, request, str(folder))

    def stored(self):
        return [each['text'] for each in strict.load(self.root / 'canonical.json')['rows'][0]['comments']]

    def test_a_reserved_comment_is_refused_and_nothing_is_kept(self):
        for body in self.BODIES:
            for request in self.sent(body):
                with self.subTest(body=body[:30], args=request['args'][:3]):
                    self.assertIn('Refusing raw ', str(self.refusal(self.raw, request)))
                    self.assertEqual(self.stored(), [])
        self.assertEqual(list((self.root / 'raw').iterdir()), [], 'refused before the body is put in a file')

    def beside(self, words, flag, text):
        """An attached file with other words beside it."""
        return {'project': 'pp', 'actor': WORKER, 'action': 'bd', 'args': ['comments', 'add', TASK] + words + ['@attachment:0'],
                'attachments': {'0': {'flag': flag, 'text': text}}}

    def test_an_attached_file_is_the_comment(self):
        """Beside an ordinary text the file is what is kept, as it was sent."""
        prose = 'Kind words.\nTwo lines, \u00e9 and all.'
        # A lone carriage return ends no line for the guard, so it must not be kept as one that does.
        lookalike = rw.PREFIX.rstrip('\n') + '\r{}'
        for flag in ('--file', '-f'):
            for words in ([], ['Words beside it.']):
                with self.subTest(flag=flag, words=words):
                    for text in (prose, lookalike):
                        self.assertIsNone(self.refusal(self.raw, self.beside(words, flag, text)))
                        self.assertEqual(self.stored()[-1], text)

    def test_a_reserved_text_beside_an_attached_file_is_refused(self):
        """The guard judges every text of the command, so nothing of it is kept."""
        for flag in ('--file', '-f'):
            for body in self.BODIES:
                with self.subTest(flag=flag, body=body[:30]):
                    request = self.beside([body], flag, 'Kind words.')
                    self.assertIn('Refusing raw positional', str(self.refusal(self.raw, request)))
                    self.assertEqual(self.refusal(self.raw, request), self.refusal(self.real, request))
                    self.assertEqual(self.stored(), [])

    def test_a_request_without_an_actor_registers_no_plan(self):
        plan = worker_gate.body_for(worker_gate.payload_for('pp', TASK, WORKER, 'launch-1', 'c3' * 32, 4, 'Plan', '/x', 'd4' * 32))
        for actor in (None, ''):
            for request in self.sent(plan):
                with self.subTest(actor=actor, args=request['args'][:3]):
                    self.assertIn('Refusing raw ', str(self.refusal(self.raw, dict(request, actor=actor))))
                    self.assertEqual(self.stored(), [])

    def test_the_words_are_the_endpoints(self):
        for body in self.BODIES:
            for request in self.sent(body):
                with self.subTest(body=body[:30], args=request['args'][:3]):
                    self.assertEqual(self.refusal(self.raw, request), self.refusal(self.real, request))

    def test_prose_and_the_callers_own_plan_are_written(self):
        """A plan registration is the one record that travels as a raw comment: by its actor, on its task."""
        def plan(actor=WORKER, task=TASK):
            return worker_gate.body_for(worker_gate.payload_for('pp', task, actor, 'launch-1', 'c3' * 32, 4, 'Plan', '/x', 'd4' * 32))
        for body in ('Kind words are not a record.', 'Done.\nKind: contribution-review-v1\n{}', plan()):
            self.assertIsNone(self.refusal(self.raw, next(self.sent(body))))
            self.assertEqual(self.stored()[-1], body)
        for body in (plan(actor=REVIEWER), plan(task='p-2')):
            for request in self.sent(body):
                self.assertIn('Refusing raw ', str(self.refusal(self.raw, request)))
                self.assertEqual(self.refusal(self.raw, request), self.refusal(self.real, request))
        self.assertEqual(len(self.stored()), 3)


if __name__ == '__main__':
    unittest.main()
