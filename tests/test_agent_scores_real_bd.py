"""Real-bd end-to-end tests for agent scores (kittrial-5bb.650.4 Slice 1).

Exercises the real endpoint.execute + work.execute + agent_scores against a real pinned bd:
- generation-keyed scores-v1.json cache hit, 0600 mode, and invalidation on real bd write (kills M5);
- standalone scores assess / scores void / self-scoring refusal;
- standards-independent review-model-v1 sibling emission on contribute + review piggyback
  (claims_held + inline claim_mismatch tag on request-changes);
- rollback safety: review --rounds ignores review-model-v1 and score-assessment(-void)-v1 cleanly;
- scope='own' never reads or writes the shared scores-v1.json cache and never leaks other lanes.
"""
import json
import os
import secrets
import stat
import sys
import unittest
from pathlib import Path
from unittest import mock

KIT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(KIT), str(KIT / 'tests')]

import agent_scores
import read_cache
import tests.test_coordinator_rules_endpoint as fixture


@unittest.skipIf(fixture.fixture.endpoint is None, 'endpoint imports fcntl (POSIX-only)')
@unittest.skipIf(fixture.fixture.BD is None, 'no real bd binary (set ORCHESTRA_BD_BIN or put bd on PATH)')
class AgentScoresRealBdTests(fixture.RulesHelpers, unittest.TestCase):
    def _post_scores(self, subcmd, task, actor, body):
        return self.endpoint('scores', actor, [subcmd, task, '@attachment:0'],
                             {'0': {'flag': '--file', 'text': json.dumps(body)}})

    def _read_scores(self, actor='ops', args=None):
        real_compute = agent_scores.compute_scores
        counts = {'computes': 0}

        def spy_compute(*a, **kw):
            counts['computes'] += 1
            return real_compute(*a, **kw)

        with mock.patch.object(agent_scores, 'compute_scores', side_effect=spy_compute):
            reply = self.endpoint('scores', actor, list(args or ['--days', '30']))
        return reply, counts

    def test_end_to_end_cache_invalidation_piggyback_void_and_rollback_safety(self):
        self.deployment(review_workflow_writes=True)
        task = self.task('Real-bd agent scores e2e', assignee='alice')

        # 1. Contribute with declared_model + declared_tool (no .standards active -> review-model-v1 sibling!)
        contrib_reply = self.post_review(task, 'alice', {
            'schema_version': 1, 'operation': 'contribute',
            'operation_id': 'c-' + secrets.token_hex(8), 'task': task, 'previous': None,
            'supersedes': None,
            'repository': 'ssh://git/example', 'commit': fixture.COMMIT, 'base_commit': fixture.BASE,
            'delivery': {'kind': 'bundle', 'path': 'server:/rev.bundle', 'sha256': 'f' * 64},
            'summary': 'Delivered Slice 1',
            'declared_model': 'glm-5.4', 'declared_tool': 'claude-code',
        })
        self.assertEqual(0, contrib_reply['returncode'], contrib_reply)
        contrib_data = json.loads(contrib_reply['stdout'])
        cid = contrib_data['comment_id']
        self.assertIn('review_model', contrib_data)

        # 2. First scores read: computes fresh and populates .read-cache/scores-v1.json (0600 on POSIX)
        r1, c1 = self._read_scores('ops', ['--days', '30'])
        self.assertEqual(0, r1['returncode'], r1)
        self.assertEqual(1, c1['computes'])
        d1 = json.loads(r1['stdout'])
        self.assertEqual('all', d1['scope'])
        lanes1 = {row['actor']: row for row in d1['by_lane']}
        self.assertIn('alice', lanes1)
        self.assertEqual(1, lanes1['alice']['rounds']['tasks_delivered'])
        pairs1 = {(row['actor'], row['model']): row for row in d1['by_lane_model']}
        self.assertIn(('alice', 'glm-5.4'), pairs1)
        self.assertEqual('claude-code', pairs1[('alice', 'glm-5.4')]['harness'])
        self.assertGreaterEqual(pairs1[('alice', 'glm-5.4')]['model_sources']['event'], 1)

        cache_file = self.project / read_cache.CACHE_DIR / agent_scores.CACHE_FILE
        self.assertTrue(cache_file.is_file())
        if os.name != 'nt':
            self.assertEqual(0o600, stat.S_IMODE(cache_file.stat().st_mode))

        # 3. Second scores read with NO write between: served from cache (computes == 0!)
        r2, c2 = self._read_scores('ops', ['--days', '30'])
        self.assertEqual(0, r2['returncode'], r2)
        self.assertEqual(0, c2['computes'])
        d2 = json.loads(r2['stdout'])
        self.assertFalse(d1['coverage']['cache_hit'])
        self.assertTrue(d2['coverage']['cache_hit'])
        self.assertEqual(d1['by_lane'], d2['by_lane'])
        self.assertEqual(d1['by_model'], d2['by_model'])
        self.assertEqual(d1['by_lane_model'], d2['by_lane_model'])

        # 4. Self-scoring refused on real bd
        with self.assertRaises(agent_scores.ScorePermissionError):
            self._post_scores('assess', task, 'alice', {
                'schema_version': 1, 'operation': 'record-claim-check',
                'operation_id': 'self-' + secrets.token_hex(6), 'task': task,
                'subject_actor': 'alice', 'subject_comment_id': cid,
                'subject_role': 'builder', 'claims_held': 5, 'claims_refuted': 0,
            })

        # 5. Independent reviewer (bob) posts standalone score-assessment-v1 -> invalidates cache (kills M5!)
        assess_reply = self._post_scores('assess', task, 'bob', {
            'schema_version': 1, 'operation': 'record-claim-check',
            'operation_id': 'assess-' + secrets.token_hex(6), 'task': task,
            'subject_actor': 'alice', 'subject_comment_id': cid,
            'subject_role': 'builder', 'claims_held': 3, 'claims_refuted': 1,
            'refuted_items': [{'id': 'i1', 'kind': 'test-claim', 'note': 'missing test run'}],
        })
        self.assertEqual(0, assess_reply['returncode'], assess_reply)
        assess_cid = json.loads(assess_reply['stdout'])['comment_id']

        r3, c3 = self._read_scores('ops', ['--days', '30'])
        self.assertEqual(0, r3['returncode'], r3)
        self.assertEqual(1, c3['computes'])  # generation moved on real bd write -> cache missed!
        d3 = json.loads(r3['stdout'])
        alice3 = {row['actor']: row for row in d3['by_lane']}['alice']
        self.assertEqual(3, alice3['honest_totals']['claims_held'])
        self.assertEqual(1, alice3['honest_totals']['claims_did_not_match'])
        self.assertEqual(0.75, alice3['honest_totals']['honest_rate'])
        self.assertEqual(1, alice3['honest_totals']['claims_did_not_match_by_kind']['test-claim'])

        # 6. Piggyback on request-changes (claims_held + inline claim_mismatch tag)
        rc_reply = self.post_review(task, 'carol', {
            'schema_version': 1, 'operation': 'request-changes',
            'operation_id': 'rc-' + secrets.token_hex(6), 'task': task,
            'previous': cid, 'contribution': cid,
            'summary': 'Citation did not match file',
            'items': [{'id': 'cite-1', 'text': 'Line 99 does not exist', 'claim_mismatch': 'citation'}],
            'claims_held': 2,
            'declared_model': 'claude-opus-5-5', 'declared_tool': 'codex',
        })
        self.assertEqual(0, rc_reply['returncode'], rc_reply)
        rc_data = json.loads(rc_reply['stdout'])
        self.assertIn('score_assessment', rc_data)
        self.assertIn('review_model', rc_data)

        r4, c4 = self._read_scores('ops', ['--days', '30'])
        self.assertEqual(0, r4['returncode'], r4)
        self.assertEqual(1, c4['computes'])
        d4 = json.loads(r4['stdout'])
        alice4 = {row['actor']: row for row in d4['by_lane']}['alice']
        # Latest effective assessment for cid is now carol's piggyback (2 held, 1 citation; no double-count!)
        self.assertEqual(2, alice4['honest_totals']['claims_held'])
        self.assertEqual(1, alice4['honest_totals']['claims_did_not_match'])
        self.assertEqual(1, alice4['honest_totals']['claims_did_not_match_by_kind']['citation'])

        # 7a. Void carol's piggyback assessment -> cache invalidates and falls back to bob's assessment!
        carol_assess_cid = rc_data['score_assessment']['comment_id']
        void1 = self._post_scores('void', task, 'carol', {
            'schema_version': 1, 'operation': 'void-claim-check',
            'operation_id': 'void-c-' + secrets.token_hex(6), 'task': task,
            'target_comment_id': carol_assess_cid, 'reason': 'retract carol check',
        })
        self.assertEqual(0, void1['returncode'], void1)
        r5a, c5a = self._read_scores('ops', ['--days', '30'])
        self.assertEqual(0, r5a['returncode'], r5a)
        self.assertEqual(1, c5a['computes'])
        alice5a = {row['actor']: row for row in json.loads(r5a['stdout'])['by_lane']}['alice']
        self.assertEqual(3, alice5a['honest_totals']['claims_held'])
        self.assertEqual(1, alice5a['honest_totals']['claims_did_not_match'])
        self.assertEqual(1, alice5a['honest_totals']['claims_did_not_match_by_kind']['test-claim'])

        # 7b. Void bob's assessment -> cache invalidates and cid returns to unassessed!
        void2 = self._post_scores('void', task, 'bob', {
            'schema_version': 1, 'operation': 'void-claim-check',
            'operation_id': 'void-b-' + secrets.token_hex(6), 'task': task,
            'target_comment_id': assess_cid, 'reason': 'retract bob check',
        })
        self.assertEqual(0, void2['returncode'], void2)
        r5, c5 = self._read_scores('ops', ['--days', '30'])
        self.assertEqual(0, r5['returncode'], r5)
        self.assertEqual(1, c5['computes'])
        d5 = json.loads(r5['stdout'])
        alice5 = {row['actor']: row for row in d5['by_lane']}['alice']
        self.assertEqual(0, alice5['honest_totals']['claims_held'])
        self.assertEqual(0, alice5['honest_totals']['claims_did_not_match'])
        self.assertEqual(1, alice5['honest_totals']['unassessed_count'])

        # 8. Rollback safety: review --rounds ignores review-model-v1, score-assessment-v1,
        #    and score-assessment-void-v1 cleanly with zero malformed records!
        rounds_reply = self.endpoint('review', 'ops', [task, '--rounds'])
        self.assertEqual(0, rounds_reply['returncode'], rounds_reply)
        rounds = json.loads(rounds_reply['stdout'])
        self.assertEqual(1, rounds['rounds_total'])
        self.assertEqual(0, rounds['coverage']['malformed'])
        self.assertEqual(2, rounds['coverage']['records'])  # contribute + request-changes only!

        # 9. scope='own' read NEVER reads/writes shared cache and NEVER leaks alice!
        cached_before = cache_file.read_bytes()
        own_report = agent_scores.cached_project_scores(
            self.root, self.project,
            lambda argv: self.r.bd(*argv).stdout,
            days=30, scope='own', actor='carol', own_actors={'carol'},
        )
        self.assertEqual('own', own_report['scope'])
        own_blob = json.dumps(own_report)
        self.assertIn('carol', own_blob)
        self.assertNotIn('alice', own_blob)
        self.assertNotIn('glm-5.4', own_blob)
        self.assertEqual(cached_before, cache_file.read_bytes())


if __name__ == '__main__':
    unittest.main()
