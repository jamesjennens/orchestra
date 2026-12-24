"""Run evidence (kittrial-2lqz slices S3 and S4) through the real endpoint and a real bd (condition B-7).

What a fake tracker cannot show: that bd stores and gives back the new records, that a refusal leaves its
export as it was, and that a ``tested=passed`` event bd made itself, around the kit, reads as NO-LOG.

Skipped without a real bd. A skip is not evidence: run it with ORCHESTRA_BD_BIN set to a bd that has its
``dolt`` beside it.
"""
import json
import secrets
import sys
import unittest
from pathlib import Path

KIT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(KIT), str(KIT / 'tests')]
import admin
import lifecycle
import run_evidence
import task_files
import test_coordinator_rules_endpoint as rules
from requirements import canonical_bytes
from test_run_evidence_approve_2lqz import CI, COMMIT, NAMES, OVERRIDE, REQUIRED, attach, document, evidence

SCOPE = {'source_commit': COMMIT, 'integration_commit': 'b' * 40, 'release_id': '', 'environment': ''}


@unittest.skipIf(rules.fixture.endpoint is None, 'endpoint imports fcntl (POSIX-only)')
@unittest.skipIf(rules.fixture.BD is None, 'no real bd binary: set ORCHESTRA_BD_BIN; this skip is not evidence')
class RunEvidenceRealBd(rules.RulesHelpers, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.deployment(review_workflow_writes=True)
        gate = self.project / admin.CI_GATE_FILE
        gate.write_text(json.dumps(REQUIRED), encoding='utf-8')
        self.addCleanup(gate.unlink)
        self.id = self.task('Run evidence', assignee='w1')

    def review(self, operation, actor, previous, **extra):
        return json.loads(self.post_review(self.id, actor, dict({
            'schema_version': 1, 'operation': operation, 'operation_id': operation + '-' + secrets.token_hex(8), 'task': self.id,
            'previous': previous}, **extra))['stdout'])['comment_id']

    def deliver(self, **extra):
        return self.review('contribute', 'w1', None, repository='owner/name', commit=COMMIT, base_commit='e' * 40,
                           delivery={'kind': 'bundle', 'path': 'server:/r.bundle', 'sha256': 'f' * 64}, summary='Delivered',
                           supersedes=None, **extra)

    def approve_with(self, actor, contribution, **extra):
        return self.review('approve', actor, contribution, contribution=contribution, summary='Fine', ci=CI, **extra)

    def record(self, actor, value='passed', **extra):
        payload = dict({'schema_version': 1, 'operation_id': 'l-' + secrets.token_hex(8), 'task': self.id, 'dimension': 'tested',
                        'value': value, 'scope': SCOPE, 'evidence': ['log'], 'provenance': 'performed', 'actor': actor}, **extra)
        return payload, lambda: json.loads(self.endpoint('lifecycle', actor, [json.dumps(payload)])['stdout'])['event_id']

    def refused(self, words, call, *arguments, **options):
        before = self.rows()
        with self.assertRaisesRegex(ValueError, words):
            call(*arguments, **options)
        self.assertEqual(self.rows(), before)

    def stored(self, comment):
        row = next(row for row in self.rows() if row['id'] == self.id)
        text = next(each['text'] for each in row['comments'] if str(each['id']) == comment)
        return json.loads(text.partition('\n')[2])

    def state(self, event):
        rows = self.rows()
        row = next(row for row in rows if row['id'] == self.id)
        payload = lifecycle.native_event(next(each for each in rows if each['id'] == event))['payload']
        self.assertIsNotNone(payload)
        return run_evidence.acceptance_state(dict(payload, author=payload['actor']), admin.ci_gate_config(self.project), {
            'operators': ['ops'], 'owners': {}, 'files': self.project, 'task': self.id, 'assignee': row.get('assignee'),
            'chain': lambda: run_evidence.review_chain(row, ['ops'], self.project)})

    def test_s3_the_approve(self):
        self.refused('requires accepted_tests', self.deliver)
        contribution = self.deliver(accepted_tests=NAMES)
        self.assertEqual(self.stored(contribution)['accepted_tests'], NAMES)
        self.refused('run_evidence is missing', self.approve_with, 'rita', contribution)
        self.refused('is not attached', self.approve_with, 'rita', contribution, run_evidence=evidence('c3' * 32))
        self.refused('only a listed operator', self.approve_with, 'rita', contribution, run_evidence_override=OVERRIDE)
        sent = evidence(attach(self.project, document(), task=self.id))
        approved = self.stored(self.approve_with('rita', contribution, run_evidence=sent))
        self.assertEqual((approved['run_evidence'], approved['acceptance_stamp']['tests']), (sent, {'named': 2, 'passed': 2}))

    def test_s3_the_override(self):
        contribution = self.deliver(accepted_tests=NAMES)
        self.assertEqual(self.stored(self.approve_with('ops', contribution, run_evidence_override=OVERRIDE))
                         ['run_evidence_override'], OVERRIDE)

    def test_s4_the_fact(self):
        self.lifecycle('w1', 'lifecycle-scope', self.id, scope=SCOPE)
        self.refused('no live contribution', self.record('w1')[1])
        self.deliver(accepted_tests=NAMES)
        self.refused('run_evidence is missing', self.record('w1')[1])
        digest = attach(self.project, document(), task=self.id)
        payload, write = self.record('w1', run_evidence=evidence(digest))
        event = write()
        self.assertEqual(self.state(event)['state'], 'LOGGED')
        task_files.blob_path(self.project, digest).unlink()
        self.assertEqual(write(), event)                                    # an exact retry is not judged again
        self.assertEqual((self.state(event)['state'], self.state(event)['accepted']), ('NO-LOG', False))

    def test_s4_an_event_written_around_the_kit(self):
        self.lifecycle('w1', 'lifecycle-scope', self.id, scope=SCOPE)
        self.deliver(accepted_tests=NAMES)
        payload = dict(self.record('w1')[0], evidence=["reviewer gates recorded in this task's approval summary"])
        made = self.r.bd('set-state', self.id, 'tested=passed', '--reason', lifecycle.PREFIX + canonical_bytes(payload).decode(),
                         '--json', actor='w1')
        self.assertEqual(made.returncode, 0, made.stderr)
        self.assertEqual(self.state(json.loads(made.stdout)['event_id']),
                         {'state': 'NO-LOG', 'reason': 'no run evidence', 'accepted': False})


if __name__ == '__main__':
    unittest.main()
