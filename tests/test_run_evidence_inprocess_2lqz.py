"""The in-process backend and run evidence (kittrial-2lqz slice S4).

Its two writers, ``_review_add`` and ``_lifecycle_write``, call none of the functions the caller guard watches,
so every rule is placed by hand there and tested by hand here: the gate and the file store in each of their four
combinations, the live contribution, retries, the write switch, and what a reader is shown.
"""
import copy
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
for folder in (str(ROOT), str(ROOT / 'tests')):
    if folder not in sys.path:
        sys.path.insert(0, folder)

import admin
from http_auth import HttpError
from test_run_evidence_approve_2lqz import (BASE, CI, COMMIT, NAMES, OTHER, OVERRIDE, REQUIRED, attach, document, evidence)

NO_GATE = 'in-process backend: no CI gate configured'
NO_STORE = 'this in-process backend has no file store (files_root is not set)'
NO_STORE_READ = 'in-process backend: no file store, so run evidence cannot be checked'
SCOPE = {'source_commit': COMMIT, 'integration_commit': '', 'release_id': '', 'environment': ''}


class Backend(unittest.TestCase):
    """One task on the in-process backend, written to by a caller in its process unless a test says HTTP."""

    def setUp(self):
        import test_http_review_fixes as fixes
        class Running(fixes.Harness):
            def runTest(self):
                pass
        self.running = running = Running()
        self.addCleanup(running.doCleanups)
        running.setUp()
        self.token = running.admin_token()
        self.name = running.create_project(self.token, 'Alpha')
        self.backend = running.backend
        self.backend.review_workflow_writes = True
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.count = 0
        self.fresh()

    def fresh(self):
        self.task = self.running.create_task(self.token, self.name, 'Evidence').data['id']
        self.path = '/v1/projects/%s/tasks/%s' % (self.name, self.task)
        claimed = self.running.request('POST', self.path + '/claim', {}, token=self.token)
        self.assertEqual(claimed.status, 200, claimed.data)

    def configure(self, gate_root=False, files_root=False, gate='off'):
        """Which of the two roots are set; the gate file is in the folder the backend reads it from."""
        self.backend.ci_gate_root = self.folder / 'gate' if gate_root else None
        self.backend.files_root = self.folder / 'files' if files_root else None
        for root in ('gate', 'files'):
            where = self.folder / root / self.name
            where.mkdir(parents=True, exist_ok=True)
            text = {'off': None, 'required': json.dumps(REQUIRED), 'damaged': '{not json'}[gate]
            if text is None:
                (where / admin.CI_GATE_FILE).unlink(missing_ok=True)
            else:
                (where / admin.CI_GATE_FILE).write_text(text, encoding='utf-8')

    def state(self):
        return json.dumps(self.running.service.state['canonical'], sort_keys=True, default=repr)

    def call(self, route, payload, key=None):
        self.count += 1
        return self.backend.invoke(route, self.running.service.authenticate(self.token), self.name,
                                   dict(payload, task_id=self.task), key or 'key-%d' % self.count)

    def written(self, route, payload, key=None):
        try:
            return self.call(route, payload, key)
        except HttpError as error:
            self.fail('refused: %s %s' % (error.message, error.detail))

    def refused(self, route, payload, status, *words, key=None):
        before = self.state()
        try:
            self.call(route, payload, key)
        except HttpError as error:
            self.assertEqual(self.state(), before)
            self.assertEqual(error.status, status, error.message)
            for word in words:
                self.assertIn(word, str(error.message))
            return error
        self.fail('not refused')

    def last(self):
        return self.backend.state['contributions'][self.task][-1]

    def contribution(self, commit=COMMIT, **extra):
        self.count += 1
        records = [r for r in self.backend.state['contributions'].get(self.task, []) if r['kind'] == 'contribution']
        previous = records[-1]['id'] if records else None
        return dict({'schema_version': 1, 'operation': 'contribute', 'operation_id': 'con-%d' % self.count, 'previous': previous,
                     'repository': 'owner/name', 'commit': commit, 'base_commit': BASE, 'summary': 'Delivered.',
                     'supersedes': previous, 'delivery': {'kind': 'remote', 'remote': 'origin', 'branch': 'topic'}}, **extra)

    def deliver(self, *arguments, **extra):
        return self.written('reviews.add', self.contribution(*arguments, **dict({'accepted_tests': NAMES}, **extra)))

    def approve(self, **extra):
        self.count += 1
        contribution = [r for r in self.backend.state['contributions'][self.task] if r['kind'] == 'contribution'][-1]['id']
        return dict({'schema_version': 1, 'operation': 'approve', 'operation_id': 'app-%d' % self.count, 'previous': contribution,
                     'contribution': contribution, 'summary': 'Fine.'}, **extra)

    def scope(self, commit=COMMIT, expected=None):
        self.written('lifecycle.scope', dict(scope=dict(SCOPE, source_commit=commit), expected_scope_token=expected,
                                             evidence=['log'], provenance='performed', actor=self.actor()))

    def actor(self):
        return self.running.admin_user['id']

    def fact(self, value='passed', dimension='tested', commit=COMMIT, **extra):
        return dict({'dimension': dimension, 'value': value, 'scope': dict(SCOPE, source_commit=commit), 'evidence': ['log'],
                     'provenance': 'performed', 'actor': self.actor()}, **extra)

    def good(self):
        return evidence(attach(self.folder / 'files' / self.name, document(), task=self.task))

    def read(self):
        principal = self.running.service.authenticate(self.token)
        return (self.backend.lifecycle_read(principal, self.name, self.task)['facts']['tested'],
                self.backend.task_brief(self.name, self.task)['review'])


class Table(Backend):
    """The four rows of plan 7.3, for both writers. B-3: the last one no longer lets an approve through."""

    def begin(self, **configured):
        self.fresh()
        self.configure(**configured)
        self.deliver()
        self.scope()

    def test_neither_root(self):
        self.begin()
        for route, payload, status in (('reviews.add', self.approve(run_evidence=evidence('c3' * 32)), 422),
                                       ('lifecycle.fact', self.fact(run_evidence=evidence('c3' * 32)), 409)):
            self.refused(route, payload, status, 'run_evidence cannot be checked', NO_STORE)
        for route, payload in (('reviews.add', self.approve()), ('lifecycle.fact', self.fact())):
            with self.subTest(route=route):
                answer = self.written(route, payload)
                self.assertEqual(answer.get('acceptance'), {'state': 'NO-LOG', 'reason': NO_GATE, 'accepted': True})
                self.assertEqual(answer.get('warnings'), [NO_GATE])
        self.assertEqual(self.last().get('acceptance_stamp', {}).get('gate'), {'mode': 'off', 'source': 'in-process: no gate root'})

    def test_with_a_file_store(self):
        for gate_root in (False, True):
            for gate in ('off', 'required'):
                with self.subTest(gate_root=gate_root, gate=gate):
                    self.begin(gate_root=gate_root, files_root=True, gate=gate)
                    ci = {'ci': CI} if gate == 'required' else {}
                    wrong = dict(self.good(), run_id='ci:9')
                    self.refused('reviews.add', self.approve(run_evidence=wrong, **ci), 422, 'approve refused: run_id ci:9')
                    self.refused('lifecycle.fact', self.fact(run_evidence=wrong), 409, 'tested=passed refused: run_id ci:9')
                    if gate == 'required':
                        self.refused('reviews.add', self.approve(ci=CI), 422, 'approve refused: run_evidence is missing: run_id')
                        self.refused('lifecycle.fact', self.fact(), 409, 'tested=passed refused: run_evidence is missing: run_id')
                    else:
                        answer = self.written('lifecycle.fact', self.fact())
                        self.assertEqual(answer.get('acceptance'), {'state': 'NO-LOG', 'reason': 'no run evidence', 'accepted': True})
                        self.assertNotIn('warnings', answer)
                    for route, payload in (('lifecycle.fact', self.fact(run_evidence=self.good())),
                                           ('reviews.add', self.approve(run_evidence=self.good(), **ci))):
                        answer = self.written(route, payload)
                        self.assertEqual((answer.get('acceptance') or {}).get('state'), 'LOGGED', answer)
                        self.assertNotIn('warnings', answer)

    def test_a_gate_without_a_file_store(self):
        self.begin(gate_root=True)
        self.refused('lifecycle.fact', self.fact(run_evidence=evidence('c3' * 32)), 409, NO_STORE)
        self.assertEqual(self.written('lifecycle.fact', self.fact()).get('acceptance', {}).get('state'), 'NO-LOG')
        self.begin(gate_root=True, gate='required')
        self.refused('lifecycle.fact', self.fact(), 409, 'tested=passed refused: run_evidence cannot be checked', NO_STORE)
        self.refused('reviews.add', self.approve(ci=CI), 422, 'approve refused: run_evidence cannot be checked', NO_STORE)
        self.refused('reviews.add', self.approve(ci=CI, run_evidence=evidence('c3' * 32)), 422, NO_STORE)

    def test_there_a_contribution_without_named_tests_is_approved_but_never_silently(self):
        """As it was contributed before the gate (Q-16)."""
        self.configure()
        self.deliver(accepted_tests=NAMES)
        del self.last()['accepted_tests']
        self.configure(gate_root=True, gate='required')
        answer = self.written('reviews.add', self.approve(ci=CI))
        said = {'state': 'NO-LOG', 'reason': NO_STORE_READ, 'accepted': False}
        self.assertEqual((answer.get('acceptance'), answer.get('warnings')), (said, [NO_STORE_READ]))
        self.assertEqual(self.read()[1].get('acceptance'), said)

    def test_a_damaged_gate_refuses_all_three(self):
        self.begin(files_root=True)
        self.configure(files_root=True, gate='damaged')
        self.refused('reviews.add', self.approve(ci=CI, run_evidence=self.good()), 422, 'configuration is unreadable')
        self.refused('lifecycle.fact', self.fact(run_evidence=self.good()), 409, 'configuration is unreadable')
        self.refused('reviews.add', self.contribution(OTHER, accepted_tests=NAMES), 422, 'contribute refused: ')

    def test_a_refusal_creates_no_folder(self):
        self.begin()
        self.backend.files_root = self.folder / 'none'
        self.refused('lifecycle.fact', self.fact(run_evidence=evidence('c3' * 32)), 409, 'file_sha256')
        self.assertFalse((self.folder / 'none').exists())


class Contribute(Backend):
    """W5: the fifth writer of a contribution."""

    def test_a_required_gate_asks_for_the_tests(self):
        self.configure(files_root=True, gate='required')
        self.refused('reviews.add', self.contribution(), 422, 'contribute refused: this project requires accepted_tests')
        self.deliver()
        self.assertEqual(self.last().get('accepted_tests'), NAMES)

    def test_they_are_checked_whatever_the_delivery_is(self):
        """``validate`` runs only for a delivery object; a bare digest is a contribution too."""
        self.configure()
        bare = {key: value for key, value in self.contribution().items() if key != 'delivery'}
        for value in ([], ['a', 'a'], None):
            self.refused('reviews.add', dict(bare, bundle_sha256='c3' * 32, accepted_tests=value), 422, 'accepted_tests')
        self.written('reviews.add', dict(bare, bundle_sha256='c3' * 32, accepted_tests=NAMES))
        self.assertEqual(self.last().get('accepted_tests'), NAMES)

    def test_the_write_switch(self):
        self.configure()
        self.backend.review_workflow_writes = False
        self.refused('reviews.add', self.contribution(accepted_tests=NAMES), 422, 'accepted_tests')
        self.written('reviews.add', self.contribution())

    def test_an_exact_retry(self):
        self.configure()
        sent = self.contribution(accepted_tests=NAMES)
        self.written('reviews.add', sent)
        self.configure(files_root=True, gate='damaged')
        before = self.state()
        self.assertTrue(self.written('reviews.add', sent).get('reconciled'))
        self.refused('reviews.add', dict(sent, accepted_tests=NAMES[:1]), 422, 'already used')
        del sent['accepted_tests']
        self.refused('reviews.add', sent, 422, 'already used')
        self.assertEqual(len(json.loads(self.state())['contributions'][self.task]), len(json.loads(before)['contributions'][self.task]))


class Lifecycle(Backend):
    def setUp(self):
        super().setUp()
        self.configure(files_root=True)

    def test_the_live_contribution(self):
        self.scope()
        said = 'tested=passed refused: this task has no live contribution'
        self.refused('lifecycle.fact', self.fact(run_evidence=self.good()), 409, said)
        self.written('lifecycle.fact', self.fact())
        self.configure(files_root=True, gate='required')
        self.refused('lifecycle.fact', self.fact(), 409, said)
        self.configure(files_root=True)
        first = self.deliver()['contribution']['id']
        self.written('lifecycle.fact', self.fact(run_evidence=self.good()))
        newer = self.deliver(OTHER)['contribution']['id']
        for extra in ({}, {'run_evidence': self.good()}):
            self.refused('lifecycle.fact', self.fact(**extra), 409, 'is the commit of contribution %s, which is superseded; '
                         'the live contribution is %s at %s' % (first, newer, OTHER))
        # What was recorded for the older one says so on read.
        self.assertIn('is contribution %s, replaced by %s' % (first, newer), self.read()[0].get('acceptance', {}).get('reason', ''))

    def test_a_stored_contribution_without_a_commit_is_refused_in_words(self):
        """An old or damaged record; it matches no commit, and must not crash the writer."""
        self.deliver(); self.scope()
        del self.last()['commit']
        self.refused('lifecycle.fact', self.fact(), 409, 'matches no contribution on this task')
        self.refused('reviews.add', self.approve(run_evidence=self.good()), 422, 'is not the accepted commit')
        self.assertEqual(self.written('reviews.add', self.approve()).get('acceptance', {}).get('state'), 'NO-LOG')

    def test_the_refusal_is_typed_and_says_that_nothing_was_done(self):
        self.deliver(); self.scope()
        error = self.refused('lifecycle.fact', self.fact(run_evidence=evidence('c3' * 32)), 409)
        self.assertEqual((error.detail, getattr(error, 'nothing_done', None)), ({'refused': 'run-evidence'}, True))

    def test_other_facts_are_not_judged(self):
        self.deliver(OTHER); self.scope()
        self.configure(files_root=True, gate='damaged')
        for payload in (self.fact('failed'), self.fact(dimension='implemented')):
            self.assertNotIn('acceptance', self.written('lifecycle.fact', payload))

    def test_the_write_switch(self):
        self.deliver(); self.scope()
        self.backend.review_workflow_writes = False
        self.refused('lifecycle.fact', self.fact(run_evidence=self.good()), 409, 'run_evidence', 'review-writes on')
        self.written('lifecycle.fact', self.fact())

    def test_the_evidence_is_kept_and_shown(self):
        self.deliver(); self.scope()
        sent = self.good()
        self.written('lifecycle.fact', self.fact(run_evidence=sent))
        tested, review = self.read()
        self.assertEqual((tested.get('run_evidence'), tested.get('acceptance', {}).get('state')), (sent, 'LOGGED'))
        self.assertEqual(review.get('tested_acceptance', {}).get('state'), 'LOGGED')

    def test_a_retry(self):
        self.deliver(); self.scope()
        sent = self.fact(run_evidence=self.good())
        first = self.written('lifecycle.fact', sent, 'same-key')
        before = self.state()
        self.assertEqual(self.written('lifecycle.fact', sent, 'same-key'), first)
        self.assertEqual(self.state(), before)


class Approve(Backend):
    def setUp(self):
        super().setUp()
        self.configure(files_root=True)
        self.deliver()

    def test_the_record_and_what_a_reader_sees(self):
        sent = self.good()
        self.written('reviews.add', self.approve(run_evidence=sent))
        stored = self.last()
        self.assertEqual(stored.get('run_evidence'), sent)
        self.assertEqual(stored.get('acceptance_stamp'), {
            'schema_version': 1, 'accepted_sha': COMMIT, 'gate': {'mode': 'off', 'source': 'file'},
            'tests': {'named': 2, 'passed': 2}, 'file': {'attached_by': 'attacher', 'attached_at': '2026-12-08T00:00:00Z'},
            'attested': 'client', 'scope': {'state': 'UNKNOWN', 'reason': 'this in-process backend runs no git'}})
        self.assertEqual(self.read()[1].get('acceptance', {}).get('state'), 'LOGGED')
        # Judged again on every read: the file is gone, so is the evidence.
        self.backend.files_root = self.folder / 'elsewhere'
        self.assertEqual(self.read()[1].get('acceptance', {}).get('state'), 'NO-LOG')

    def test_without_the_write_switch(self):
        self.backend.review_workflow_writes = False
        self.refused('reviews.add', self.approve(run_evidence=self.good()), 422, 'run_evidence')
        self.written('reviews.add', self.approve())
        self.assertNotIn('acceptance_stamp', self.last())

    def test_a_retry_with_the_same_and_with_other_evidence(self):
        sent = self.approve(run_evidence=self.good())
        self.written('reviews.add', sent)
        before = self.state()
        self.assertEqual(self.written('reviews.add', sent).get('review'), self.last())
        count = len(json.loads(before)['contributions'][self.task])
        self.assertEqual(len(self.backend.state['contributions'][self.task]), count)
        self.refused('reviews.add', dict(sent, run_evidence=dict(sent['run_evidence'], run_id='ci:9')), 422, 'already used')
        without = {key: value for key, value in sent.items() if key != 'run_evidence'}
        self.refused('reviews.add', without, 422, 'already used')

    def test_a_field_the_web_never_takes(self):
        self.scope()
        for name, value in (('run_evidence_override', OVERRIDE), ('acceptance_stamp', {'schema_version': 1})):
            self.refused('reviews.add', self.approve(**{name: value}), 422, name)
            self.refused('lifecycle.fact', self.fact(**{name: value}), 422, name)

    def test_a_brief_of_a_task_with_neither_has_no_block(self):
        review = self.read()[1]
        self.assertNotIn('acceptance', review)
        self.assertNotIn('tested_acceptance', review)


class Http(Backend):
    """The same writers behind the web route, whose own field lists stand before them."""

    def post(self, suffix, body, key='http-key-0'):
        return self.running.request('POST', self.path + suffix, copy.deepcopy(body), token=self.token, key=key)

    def test_both_routes(self):
        self.configure(files_root=True, gate='required')
        refused = self.post('/reviews', self.contribution(), 'http-key-a')
        self.assertEqual(refused.status, 422, refused.data)
        self.assertIn('requires accepted_tests', refused.data['error']['message'])
        made = self.post('/reviews', self.contribution(accepted_tests=NAMES), 'http-key-b')
        self.assertEqual(made.status, 201, made.data)
        scoped = self.post('/lifecycle/scope', dict(scope=SCOPE, expected_scope_token=None, evidence=['log'], provenance='performed'),
                           'http-key-c')
        self.assertEqual(scoped.status, 201, scoped.data)
        body = {key: value for key, value in self.fact().items() if key not in ('dimension', 'actor')}
        refused = self.post('/lifecycle/facts/tested', body, 'http-key-d')
        self.assertEqual(refused.status, 409, refused.data)
        self.assertIn('run_evidence is missing', refused.data['error']['message'])
        self.assertEqual(refused.data['error'].get('detail'), {'refused': 'run-evidence'})
        for value in (None, {}):
            self.assertEqual(self.post('/lifecycle/facts/tested', dict(body, run_evidence=value), 'http-key-e').status, 422)
        self.assertEqual(self.post('/lifecycle/facts/tested', dict(body, run_evidence_override=OVERRIDE), 'http-key-f').status, 422)
        good = self.post('/lifecycle/facts/tested', dict(body, run_evidence=self.good()), 'http-key-g')
        self.assertEqual((good.status, good.data.get('acceptance', {}).get('state')), (201, 'LOGGED'), good.data)
        approved = self.post('/reviews', self.approve(run_evidence=self.good(), ci=CI), 'http-key-h')
        self.assertEqual((approved.status, approved.data.get('acceptance', {}).get('state')), (201, 'LOGGED'), approved.data)


if __name__ == '__main__':
    unittest.main()
