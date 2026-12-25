"""Round 2 of kittrial-x6yr: what the outside review found in P14 and in ``run_evidence.review_chain`` (F1, F2, F3, F6).

P14 is ``tools/strict_canonical_endpoint.py``. As in ``test_x6yr_2lqz_followups``, one request goes to it and to ``endpoint.py``.
"""
import contextlib
import functools
import io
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
import briefing
import delegations
import http_authority
import lifecycle
import proposal_records
import recovery
import review_workflow as rw
import run_evidence
import test_run_evidence_tested_2lqz as s4
import test_x6yr_2lqz_followups as r1
import work
from requirements import canonical_bytes
from test_run_evidence_approve_2lqz import OPERATOR, OTHER, REVIEWER, TASK, WORKER, contribute
from tools import strict_canonical_endpoint as strict

CONFIG = 'deployment.private.json'
WORDS = 'Kind words are not a record.'


class RawFlags(r1.Both):
    """F1: a flag that takes the attachment as its value hid it from the guard, and P14 then stored the file."""

    BODIES = r1.ReservedComments.BODIES
    refusal, raw, stored = r1.ReservedComments.refusal, r1.ReservedComments.raw, r1.ReservedComments.stored

    def sent(self, body):
        """Each form with nothing before the flag, and after a positional text."""
        for text in ([], ['Words first.']):
            for flag in ('--dolt-auto-commit', '-a', '-qf', '-qa'):
                yield {'project': 'pp', 'actor': WORKER, 'action': 'bd',
                       'args': ['comments', 'add', TASK] + text + [flag, '@attachment:0'],
                       'attachments': {'0': {'flag': '--file', 'text': body}}}
            for flag in ('--file=/x', '-f=/x'):
                yield {'project': 'pp', 'actor': WORKER, 'action': 'bd', 'args': ['comments', 'add', TASK] + text + [flag]}

    def test_the_refusal_is_the_endpoints_and_nothing_is_kept(self):
        for body in self.BODIES + (WORDS,):
            for request in self.sent(body):
                with self.subTest(body=body[:30], args=request['args'][3:]):
                    ours, theirs = self.refusal(self.raw, request), self.refusal(self.real, request)
                    self.assertIsNotNone(theirs)
                    self.assertEqual(ours, theirs)
                    self.assertEqual(self.stored(), [])
        self.assertEqual(list((self.root / 'raw').iterdir()), [], 'refused before the text is put in a file')

    def test_a_plain_attachment_is_still_kept(self):
        for flag in ('--file', '-f'):
            self.assertIsNone(self.refusal(self.raw, {
                'project': 'pp', 'actor': WORKER, 'action': 'bd', 'args': ['comments', 'add', TASK, '@attachment:0'],
                'attachments': {'0': {'flag': flag, 'text': WORDS}}}))
        self.assertEqual(self.stored(), [WORDS, WORDS])

    def test_materialize_takes_no_file_path_in_any_spelling(self):
        """By itself: the refusals in front of it answer these forms first, except behind a ``--``."""
        for name in sorted(strict.FILE_FLAGS):
            for value in (name, name + '=/x'):
                with self.subTest(value=value), self.assertRaisesRegex(ValueError, 'raw server file paths are not accepted'):
                    strict.materialize(['comments', 'add', TASK, value], {}, str(self.root))


class Unreadable(r1.Both):
    """F2: a configuration file that cannot be opened is the server's fault, while nothing was written."""

    def setUp(self):
        super().setUp()
        self.tracker.event(s4.fact())            # so that the fact below is an exact retry: P14 writes no events
        strict.save(self.root / 'canonical.json', {'rows': [self.tracker.row] + self.tracker.events, 'seq': 0,
                                                   'comments': 0, 'journal': {}})
        self.config = self.root / CONFIG

    def requests(self):
        for action, payload in (('lifecycle', s4.fact()), ('trace', ['summary']), ('ref', ['list']), ('work', [])):
            yield dict(self.request(action, payload, WORKER), operation_id='op-' + action)

    def command(self):
        return [str(ROOT / 'tools' / 'strict_canonical_endpoint.py'), '--root', str(self.root)]

    def started(self, request):
        done = subprocess.run([sys.executable] + self.command(), input=json.dumps(request), capture_output=True, text=True,
                              encoding='utf-8', timeout=120, env=dict(os.environ, PYTHONUTF8='1'))
        return json.loads(done.stdout)

    def here(self, request):
        """P14's ``main`` in this process, where a test can make a read fail."""
        printed = io.StringIO()
        with mock.patch.object(sys, 'argv', self.command()), mock.patch.object(sys, 'stdin', io.StringIO(json.dumps(request))), \
                contextlib.redirect_stdout(printed):
            strict.main()
        return json.loads(printed.getvalue())

    def closed(self):
        """The read of that one file fails as it does for a file closed to this user."""
        kits_own = admin.read_regular_text

        def read(path, *arguments, **options):
            if Path(path).name == CONFIG:
                raise PermissionError(13, 'Permission denied', str(path))
            return kits_own(path, *arguments, **options)
        return mock.patch.object(admin, 'read_regular_text', read)

    def marked(self, answer):
        self.assertEqual((answer['returncode'], answer.get('fault')), (2, 'configuration'), answer)
        self.assertTrue(answer['stderr'].startswith('PermissionError: '), answer)
        self.assertIn(CONFIG, answer['stderr'])

    def unknown(self, answer):
        self.assertEqual((answer['returncode'], answer.get('fault')), (124, None), answer)
        self.assertIn('outcome unknown', answer['stderr'])

    def test_a_file_closed_to_this_user(self):
        if os.name == 'nt' or os.geteuid() == 0:
            self.skipTest('mode 0 does not stop this user from reading: Windows, or root')
        for request in self.requests():
            with self.subTest(action=request['action']):
                self.config.chmod(0)
                try:
                    self.marked(self.started(request))
                    with self.assertRaises(PermissionError) as caught:
                        self.real(request)
                    self.assertTrue(r1.real_endpoint().configuration_fault(self.root, caught.exception))
                finally:
                    self.config.chmod(0o600)
                answer = self.started(request)
                self.assertEqual(answer['returncode'], 0, answer)       # the same operation_id: the reservation was released

    def test_on_every_platform(self):
        for request in self.requests():
            with self.subTest(action=request['action']):
                with self.closed():
                    self.marked(self.here(request))
                answer = self.here(request)
                self.assertEqual(answer['returncode'], 0, answer)

    def failing(self, error, write=False):
        """The lifecycle writer fails with ``error``, before or after a native write."""
        @functools.wraps(lifecycle.apply_native)
        def apply(payload, actor, run, **_):
            if write:
                run(['comments', 'add', TASK, WORDS])
            raise error
        return mock.patch.object(lifecycle, 'apply_native', apply)

    def kept(self):
        return [each['text'] for each in strict.load(self.root / 'canonical.json')['rows'][0]['comments']].count(WORDS)

    def test_any_other_failure_stays_unknown(self):
        for number, (name, write) in enumerate((('other.json', False), (CONFIG, True), ('other.json', True))):
            request = dict(self.request('lifecycle', s4.fact(), WORKER), operation_id='op-%d' % number)
            before = self.kept()
            with self.subTest(name=name, write=write):
                with self.failing(PermissionError(13, 'Permission denied', str(self.root / name)), write):
                    self.unknown(self.here(request))
                self.unknown(self.here(request))                         # the operation_id is still held
                self.assertEqual(self.kept(), before + write)


class ReviewChain(s4.Base):
    """F3: a direct caller of ``review_chain`` without a list is not given the environment's."""

    def setUp(self):
        super().setUp()
        self.tracker.add(WORKER, rw.PREFIX + canonical_bytes(contribute(operation_id='op-8', commit=OTHER)).decode())
        text = self.tracker.row['comments'][-1]['text']
        self.tracker.add('env-operator', recovery.PREFIX + canonical_bytes(dict(
            schema_version=1, operation='void-record', operation_id='v1', task=TASK, target='c-2', disposition='void',
            target_kind='contribution-review', target_sha256=recovery.digest(text), original=text, reason='Sent twice.',
            operator='env-operator')).decode())
        patch = mock.patch.dict(os.environ, {recovery.OPERATORS_ENV: 'env-operator'})
        patch.start()
        self.addCleanup(patch.stop)

    def test_a_void_by_that_name_does_not_count(self):
        row = self.tracker.row
        self.assertEqual([each['state'] for each in run_evidence.review_chain(row, ['env-operator'])], ['live'])
        for arguments in ((), (None,), (None, self.project), ((), self.project)):
            with self.subTest(arguments=len(arguments)), self.assertRaises(ValueError):
                run_evidence.review_chain(row, *arguments)

    def test_nor_for_a_caller_of_check_tested(self):
        with self.assertRaisesRegex(run_evidence.RunEvidenceRefusal, 'the review history cannot be read'):
            run_evidence.check_tested(s4.fact(), run_evidence._NOT_PASSED,
                                      lambda: run_evidence.review_chain(self.tracker.row, None, self.project), actor=WORKER,
                                      assignee=WORKER, files=self.project, task=TASK, operators=None, owners={})


class Store:
    """P14's own rows as the native runner of both programs."""

    def __init__(self, root):
        self.root, self.author, self.writes = root, OPERATOR, []

    def __call__(self, argv):
        return strict.Canonical(self.root, 'pp', actor=self.author).run(argv)


class SameList(r1.Both):
    """F6: delegation, proposal, handoff and history use the configured operator list."""

    LISTS = (([OPERATOR], True), ([WORKER, OPERATOR], True), ([WORKER], False), ([], False), (None, False))

    def both_say(self, request, read, listed, unlisted):
        """What ``read`` finds in the answer follows the list, in P14 and in the endpoint."""
        for configured, counts in self.LISTS:
            self.configure(configured)
            for program in (self.stand_in, self.real):
                with self.subTest(program=program.__name__, configured=configured):
                    answer = program(request)
                    self.assertEqual(answer['returncode'], 0, answer)
                    self.assertEqual(read(json.loads(answer['stdout'])), listed if counts else unlisted)

    def test_a_delegation_is_in_force_while_its_operator_is_listed(self):
        self.tracker = Store(self.root)
        delegations.apply({'schema_version': 1, 'operation_id': 'd-1', 'decision': None, 'title': 'Delegate', 'action': 'grant',
                           'right': 'record-acceptance', 'grantee': 'coordinator-grant', 'scope': ['references'],
                           'escalate': 'Money.', 'reason': 'The operator delegates.'}, project='pp', journal=self.project,
                          run=self.tracker, recorded_by=OPERATOR, via='operator', account=None, at='2026-10-25T01:00:01Z')
        with mock.patch.object(http_authority, 'verified_web_authority', return_value=True), \
                mock.patch.object(http_authority, 'read_state', return_value={}), self.web():
            self.both_say(self.request('delegation', ['list'], REVIEWER),
                          lambda told: [each['in_force'] for each in told['items']], [True], [False])

    @contextlib.contextmanager
    def web(self):
        """Both programs as the web service starts them; whose session it is, is not what is asked here."""
        config = types.SimpleNamespace(store=None, lock=None)
        endpoint = r1.real_endpoint()
        execute, dispatch = endpoint.execute, strict.dispatch

        def dispatched(canonical, *rest):
            canonical.authority_config = config
            return dispatch(canonical, *rest)
        with mock.patch.object(endpoint, 'execute', lambda root, request: execute(root, request, authority_config=config)), \
                mock.patch.object(endpoint, 'verified_web_authority', return_value=True), \
                mock.patch.object(strict, 'dispatch', dispatched):
            yield

    def test_a_proposal_setting_counts_while_its_operator_is_listed(self):
        self.tracker = Store(self.root)
        proposal_records.change_settings({'add_decider': 'person:ann'}, OPERATOR, self.tracker, [OPERATOR])
        self.tracker.author = WORKER
        made = proposal_records.apply_native(
            {'schema_version': 1, 'operation_id': 'p-1', 'operation': 'submit', 'submitter': 'person:wen',
             'target': {'kind': 'requirement-new'}, 'text': 'Charts must be reproducible.', 'rationale': 'Two runs disagree.',
             'evidence': ['https://example.invalid/17'], 'attachments': []}, WORKER, self.tracker, self.project, [OPERATOR])
        self.both_say(self.request('proposal', ['get', made['key']], REVIEWER), lambda told: told['deciders'], ['person:ann'], [])

    def handoff(self):
        payload = {'schema_version': 1, 'operation': 'request', 'request_id': '0d6f2c1e-5b7a-4c3d-8e9f-0a1b2c3d4e5f', 'task': TASK, 'from_actor': WORKER,
                   'to_actor': REVIEWER, 'reason': 'Taking over.'}
        return {'project': 'pp', 'actor': REVIEWER, 'action': 'handoff', 'args': [TASK, '@attachment:0'],
                'attachments': {'0': {'flag': '--file', 'text': json.dumps(payload)}}}

    def test_handoff_and_history_are_given_the_list(self):
        for module, request in ((work, self.handoff()), (briefing, self.request('history', [TASK], REVIEWER))):
            for configured, expected in ((['%s ' % OPERATOR, WORKER], {OPERATOR, WORKER}), (OPERATOR, {OPERATOR}), ([], set())):
                self.configure(configured)
                with self.subTest(action=request['action'], configured=configured), \
                        mock.patch.object(module, 'execute', autospec=True, return_value='') as called:
                    self.stand_in(request)
                    self.assertEqual(called.call_args.kwargs.get('operators'), frozenset(expected))

    def test_handoff_and_history_refuse_a_damaged_list(self):
        """Neither answer names an operator, so a list that cannot be read is where a caller sees that it is read."""
        for request in (self.handoff(), self.request('history', [TASK], REVIEWER)):
            for text, refused in ((json.dumps({'password': 'x', 'operators': {'a': 1}}), True), ('{not json', True),
                                  (json.dumps({'password': 'x', 'operators': [OPERATOR]}), False)):
                self.configure(None, text)
                for program in (self.stand_in, self.real):
                    with self.subTest(action=request['action'], text=text, program=program.__name__):
                        said = None
                        try:
                            program(request)
                        except ValueError as error:
                            said = type(error).__name__
                        self.assertEqual(said, 'ConfigurationUnreadable' if refused else None)
                        if request['action'] == 'handoff':
                            self.assertEqual((self.project / '.handoff-requests').exists(), not refused)


if __name__ == '__main__':
    unittest.main()
