"""Round 2 of kittrial-x6yr: what the outside review found in P14 and in ``run_evidence.review_chain`` (F1, F2, F3, F6),
and what the review of that round found (O-X6R2-01, -02, -03).

P14 is ``tools/strict_canonical_endpoint.py``. As in ``test_x6yr_2lqz_followups``, one request goes to it and to ``endpoint.py``.
"""
import contextlib
import functools
import hashlib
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
import capability_records
import delegations
import http_authority
import lifecycle
import proposal_records
import recovery
import reference_records
import reserved_comments
import review_workflow as rw
import run_evidence
import test_capability_records as capability
import test_reference_records as reference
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

    def test_a_record_beside_such_a_flag_is_refused_for_the_flag(self):
        """O-X6R2-03: both checks refuse this request, and the endpoint's refusals of flags come first."""
        for body in self.BODIES:
            for tail in (['--author', 'x'], ['--file=/x'], ['--dolt-auto-commit', '@attachment:0']):
                request = {'project': 'pp', 'actor': WORKER, 'action': 'bd', 'args': ['comments', 'add', TASK, body] + tail,
                           'attachments': {'0': {'flag': '--file', 'text': WORDS}}}
                with self.subTest(body=body[:30], tail=tail):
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


class Program(r1.Both):
    """P14 as a program: one request on its standard input, one answer printed."""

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


class OlderKit(Program):
    """O-X6R2-01: P14 serves an older checkout too (``STRICT_ENDPOINT_CODE_DIR``), one without ``attachment_value_refusal``."""

    def setUp(self):
        super().setUp()
        self.addCleanup(setattr, reserved_comments, 'attachment_value_refusal', reserved_comments.attachment_value_refusal)
        del reserved_comments.attachment_value_refusal

    def commented(self, text, name):
        """P14's answer to one raw comment, and the texts it added."""
        def texts():
            return [each['text'] for each in strict.load(self.root / 'canonical.json')['rows'][0]['comments']]
        before = texts()
        answer = self.here({'project': 'pp', 'actor': WORKER, 'action': 'bd', 'args': ['comments', 'add', TASK, text],
                            'operation_id': name})
        return answer, texts()[len(before):]

    def test_a_plain_comment_is_kept_and_a_record_is_refused(self):
        answer, added = self.commented(WORDS, 'op-plain')
        self.assertEqual((answer['returncode'], added), (0, [WORDS]), answer)
        for number, body in enumerate(r1.ReservedComments.BODIES):
            with self.subTest(body=body[:30]):
                answer, added = self.commented(body, 'op-%d' % number)
                self.assertEqual((answer['returncode'], added), (2, []), answer)
                self.assertIn('Refusing raw ', answer['stderr'])

    def test_the_operators_are_read_where_the_class_of_the_fault_is_missing(self):
        """A kit from before ``admin.ConfigurationUnreadable``: the stand-in may name that class only when it needs it."""
        kits_own = admin.ConfigurationUnreadable
        self.addCleanup(setattr, admin, 'ConfigurationUnreadable', kits_own)
        del admin.ConfigurationUnreadable
        answer = self.here(dict(self.request('work', [], WORKER), operation_id='op-older'))
        self.assertEqual(answer['returncode'], 0, answer)


class Unreadable(Program):
    """F2: a configuration file that cannot be opened is the server's fault, while nothing was written."""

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

    def test_a_file_nested_too_deeply(self):
        """O-X6R2-02: the kit's reader raises a RecursionError for it, which is no fault of the request either."""
        for request in self.requests():
            with self.subTest(action=request['action']):
                self.configure(None, '{"password":"x","operators":' + '[' * 100 + ']' * 100 + '}')
                answer = self.here(request)
                self.assertEqual((answer['returncode'], answer.get('fault')), (2, 'configuration'), answer)
                self.assertIn('nested too deeply', answer['stderr'])
                self.configure([OPERATOR])
                answer = self.here(request)
                self.assertEqual(answer['returncode'], 0, answer)       # the same operation_id: the reservation was released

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

    def accepted(self, records, entry):
        """``entry`` as the draft and its acceptance, written by the operator."""
        self.tracker = Store(self.root)
        records.apply_native(dict(entry, operation='draft', acceptance_state='accepted', acceptance=reference.acceptance()),
                             OPERATOR, self.tracker, self.project, operator=True, operators=[OPERATOR])

    def test_a_reference_is_accepted_while_its_operator_is_listed(self):
        self.accepted(reference_records, reference.entry())
        self.both_say(self.request('ref', ['get', 'calendar.trading'], WORKER), lambda told: told['state'], 'accepted', 'draft-only')

    def test_a_capability_is_accepted_while_its_operator_is_listed(self):
        self.accepted(capability_records, capability.entry())
        self.both_say(self.request('capability', ['get', 'review.structured-contribution'], WORKER),
                      lambda told: told['state'], 'accepted', 'draft-only')

    def test_a_trace_shows_a_design_as_selected_while_its_operator_is_listed(self):
        text, key = '<!-- design-v1\nscope: charts\nstatus: selected\n-->\n# Charts\n', 'design.charts'
        self.tracker = Store(self.root)
        self.tracker.author = WORKER
        reference_records.apply_native(reference.entry(key=key, authority={
            'type': 'repo-document', 'path': 'docs/design/CHARTS.md', 'commit': 'a' * 40,
            'sha256': hashlib.sha256(text.encode('utf-8')).hexdigest()}), WORKER, self.tracker, self.project, document=text)
        row, _ = reference_records.anchor_for(reference_records.read_key_rows(self.tracker, key), key)
        self.tracker.author = OPERATOR
        reference_records.apply_native(
            {'schema_version': 1, 'operation_id': 'accept-1', 'operation': 'accept', 'key': key, 'revision': 1,
             'record_sha256': reference_records.existing_revisions(row)[1]['sha256'], 'acceptance_state': 'accepted',
             'acceptance': reference.acceptance()}, OPERATOR, self.tracker, self.project, operator=True, operators=[OPERATOR])
        self.both_say(self.request('trace', ['designs'], WORKER),
                      lambda told: [(each['key'], each['selected']) for each in told['rows']],
                      [('design.charts', True)], [('design.charts', False)])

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
