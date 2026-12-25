"""Unit tests for agent_scores.py (kittrial-5bb.650.4 slice 1).

Pins:
- Model normalisation, model_family prefix derivation, harness labels, model_first_seen_at/date,
  and model attribution precedence (event -> agent-history -> agent-current -> unspecified)
  including mid-timeline model switches on the same lane (e.g. glm-5.3-flash -> glm-5.4).
- Rounds per task: supersedes revision chains vs follows follow-on deliveries and withdrawn drafts
  (kills mutant M9).
- Review findings by severity as builder and as reviewer (blocking, note, recommend notes,
  resolve-item downgrades, .standards must/should checks).
- Honest totals and "claims that didn't match": Kind: score-assessment-v1, void, supersedes,
  inline finding tag (items[].claim_mismatch), verifier attest verified/failed/unknown,
  and the honesty invariant that unassessed contributions are never defaulted to held
  (kills mutant M3).
- Core self-scoring and party-independence refusal on execute_assessment (kills mutant M2).
- Turnaround (delivery -> verdict, delivery -> recommend, verdict -> next round, verdict -> respond)
  with median/p95/max and negative clock-skew exclusion to unreadable_count.
- Stalls separation: own-move stalls vs waiting-on-others overdue waits (kills mutant M8).
- Scope='own' isolation across by_lane, by_lane_model, and by_model (kills mutant M1).
- Generation-keyed scores-v1.json cache hit, invalidation on generation move (kills mutant M5),
  O_NOFOLLOW symlink refusal (kills mutant M6), and corrupt/torn self-heal.
- Rollback safety: score-assessment-v1 and review-model-v1 comments never break review_rounds.read().
"""
import json
import os
import shutil
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

KIT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(KIT))
sys.path.insert(0, str(KIT / 'tests'))

import agent_scores
import lane_state
import read_cache
import reserved_comments
import review_recommendations
import review_rounds
import review_workflow
from requirements import canonical_bytes


NOW = datetime(2026, 12, 4, 12, 0, 0, tzinfo=timezone.utc)
COMMIT_1 = 'a' * 40
COMMIT_2 = 'b' * 40
COMMIT_3 = 'c' * 40
BASE_COMMIT = '0' * 40


def iso(dt):
    return dt.astimezone(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def make_comment(cid, author, text, at):
    return {
        'id': cid,
        'author': author,
        'text': text,
        'created_at': iso(at) if isinstance(at, datetime) else at,
    }


def review_comment(cid, author, at, payload):
    return make_comment(
        cid, author,
        review_workflow.PREFIX + canonical_bytes(payload).decode('utf-8'),
        at,
    )


def recommend_comment(cid, author, at, payload):
    return make_comment(
        cid, author,
        review_recommendations.PREFIX + canonical_bytes(payload).decode('utf-8'),
        at,
    )


def assessment_comment(cid, author, at, payload):
    return make_comment(
        cid, author,
        agent_scores.SCORE_ASSESSMENT_PREFIX + canonical_bytes(payload).decode('utf-8'),
        at,
    )


def assessment_void_comment(cid, author, at, payload):
    return make_comment(
        cid, author,
        agent_scores.SCORE_ASSESSMENT_VOID_PREFIX + canonical_bytes(payload).decode('utf-8'),
        at,
    )


def review_model_comment(cid, author, at, payload):
    return make_comment(
        cid, author,
        agent_scores.REVIEW_MODEL_PREFIX + canonical_bytes(payload).decode('utf-8'),
        at,
    )


def lane_state_comment(cid, author, at, task, state, **extra):
    payload = dict(schema_version=1, task=task, state=state, **extra)
    return make_comment(
        cid, author,
        reserved_comments.LANE_STATE_PREFIX + canonical_bytes(payload).decode('utf-8'),
        at,
    )


def contrib_payload(task, op_id, commit=COMMIT_1, previous=None, supersedes=None, follows=None, summary='Delivered work'):
    p = {
        'schema_version': 1,
        'operation': 'contribute',
        'operation_id': op_id,
        'task': task,
        'previous': previous,
        'repository': 'repo',
        'commit': commit,
        'base_commit': BASE_COMMIT,
        'delivery': {'kind': 'remote', 'remote': 'origin', 'branch': 'feat'},
        'summary': summary,
        'supersedes': supersedes,
    }
    if follows is not None:
        p['follows'] = follows
    return p


def rc_payload(task, op_id, previous, contribution, items, summary='Needs work'):
    p = {
        'schema_version': 1,
        'operation': 'request-changes',
        'operation_id': op_id,
        'task': task,
        'previous': previous,
        'contribution': contribution,
        'items': items,
    }
    if summary is not None:
        p['summary'] = summary
    return p


def respond_payload(task, op_id, previous, contribution, resolutions):
    return {
        'schema_version': 1,
        'operation': 'respond',
        'operation_id': op_id,
        'task': task,
        'previous': previous,
        'contribution': contribution,
        'resolutions': resolutions,
    }


def resolve_item_payload(task, op_id, previous, contribution, request_id, item_id, reason, disposition=None):
    p = {
        'schema_version': 1,
        'operation': 'resolve-item',
        'operation_id': op_id,
        'task': task,
        'previous': previous,
        'contribution': contribution,
        'request': request_id,
        'item': item_id,
        'reason': reason,
    }
    if disposition is not None:
        p['disposition'] = disposition
    return p


def approve_payload(task, op_id, previous, contribution, summary='Approved'):
    return {
        'schema_version': 1,
        'operation': 'approve',
        'operation_id': op_id,
        'task': task,
        'previous': previous,
        'contribution': contribution,
        'summary': summary,
    }


def withdraw_payload(task, op_id, previous, contribution, reason='Draft withdrawn', disposition='withdrawn'):
    return {
        'schema_version': 1,
        'operation': 'withdraw',
        'operation_id': op_id,
        'task': task,
        'previous': previous,
        'contribution': contribution,
        'reason': reason,
        'disposition': disposition,
    }


def attest_payload(task, op_id, previous, contribution, verdict, commit=COMMIT_1, method='pytest', reason='Observed'):
    return {
        'schema_version': 1,
        'operation': 'attest',
        'operation_id': op_id,
        'task': task,
        'previous': previous,
        'contribution': contribution,
        'verdict': verdict,
        'commit': commit,
        'base_commit': BASE_COMMIT,
        'method': method,
        'reason': reason,
    }


def task_row(tid, assignee='lane-a', status='open', comments=None, created_at=None):
    return {
        'id': tid,
        'issue_type': 'task',
        'title': 'Task ' + tid,
        'status': status,
        'assignee': assignee,
        'labels': [],
        'dependencies': [],
        'created_at': iso(created_at or (NOW - timedelta(days=5))),
        'updated_at': iso(NOW - timedelta(hours=1)),
        'comments': list(comments or []),
    }


class FakeRun:
    def __init__(self, rows):
        self.rows = rows
        self.calls = []
        self.exports = 0
        self._next_id = 100

    def __call__(self, argv):
        self.calls.append(list(argv))
        if argv == ['export', '--all']:
            self.exports += 1
            return ''.join(json.dumps(r, ensure_ascii=False) + '\n' for r in self.rows)
        if argv[:2] == ['comments', 'add']:
            task = argv[2]
            body = argv[3]
            self._next_id += 1
            cid = 'c-new-%d' % self._next_id
            now_s = iso(NOW)
            for row in self.rows:
                if row['id'] == task:
                    row.setdefault('comments', []).append({
                        'id': cid, 'author': 'reviewer-1', 'text': body, 'created_at': now_s,
                    })
            return json.dumps({'id': cid, 'created_at': now_s})
        raise AssertionError('unexpected argv: %r' % (argv,))


class StepClock:
    """A ``time.monotonic`` stand-in: every look moves the clock ``step`` seconds, ``advance`` moves it by hand.

    The budget checks ask this clock (patched over ``time.monotonic`` for the duration of one
    read), so a test decides exactly when a read ran out. Nothing depends on the real clock's
    ticks: Windows answers two looks within one ~15 ms tick with the same moment.
    """

    def __init__(self, start=1000.0, step=0.0):
        self.now, self.step, self.looks = float(start), float(step), 0

    def __call__(self):
        self.looks += 1
        self.now += self.step
        return self.now

    def advance(self, seconds):
        self.now += float(seconds)


#: The scores cache is kept only where the cache directory can be pinned by a descriptor; a
#: platform without directory descriptors computes every read fresh (r3, review SHOULD).
NO_PINNED_CACHE = unittest.skipIf(not read_cache._dir_fds(), 'the scores cache needs directory descriptors')


class ModelNormalisationTests(unittest.TestCase):
    def test_normalize_model_and_family_prefix(self):
        cases = [
            ('  GLM-5.4  ', 'glm-5.4', 'glm'),
            ('glm-5.3-flash', 'glm-5.3-flash', 'glm'),
            ('Claude-Opus-5-5', 'claude-opus-5-5', 'claude-opus'),
            ('anthropic/claude-sonnet-4-6', 'anthropic/claude-sonnet-4-6', 'claude-sonnet'),
            ('GPT-5.4-codex', 'gpt-5.4-codex', 'gpt'),
            ('o3-mini', 'o3-mini', 'o3'),
            ('qwen2.5-coder', 'qwen2.5-coder', 'qwen'),
            ('deepseek-r1', 'deepseek-r1', 'deepseek'),
            (None, 'unspecified', 'unspecified'),
            ('   ', 'unspecified', 'unspecified'),
        ]
        for raw, expected_norm, expected_family in cases:
            with self.subTest(raw=raw):
                norm = agent_scores.model_key(raw)
                self.assertEqual(expected_norm, norm)
                self.assertEqual(expected_family, agent_scores.model_family(norm))

    def test_model_precedence_and_mid_timeline_switch_with_harness_and_first_seen(self):
        """PM addition (a): a lane switching from glm-5.3-flash on 12-03 to glm-5.4 on 12-04
        attributes each score to the model in force at the time, recording harness and first_seen."""
        t_dec3 = datetime(2026, 12, 3, 10, 0, 0, tzinfo=timezone.utc)
        t_dec4 = datetime(2026, 12, 4, 8, 0, 0, tzinfo=timezone.utc)

        # Task 1 delivered on Dec 3 with event-time review-model-v1 (glm-5.3-flash, claude-code).
        row1 = task_row('t-1', assignee='agent_glm', status='closed', comments=[
            review_comment('c1', 'agent_glm', t_dec3, contrib_payload('t-1', 'op-1', COMMIT_1)),
            review_model_comment('rm1', 'agent_glm', t_dec3 + timedelta(seconds=1), {
                'schema_version': 1, 'operation': 'record-review-model', 'operation_id': 'rm-op-1',
                'task': 't-1', 'target_comment_id': 'c1', 'review_operation': 'contribute',
                'declared_model': 'GLM-5.3-Flash', 'declared_tool': 'Claude-Code',
            }),
            review_comment('c2', 'rev-1', t_dec3 + timedelta(minutes=10), approve_payload('t-1', 'op-2', 'c1', 'c1')),
        ])
        # Task 2 delivered on Dec 4 WITHOUT event-time review-model-v1; agent model_history covers Dec 4 as glm-5.4.
        row2 = task_row('t-2', assignee='agent_glm', status='closed', comments=[
            review_comment('c3', 'agent_glm', t_dec4, contrib_payload('t-2', 'op-3', COMMIT_2)),
            review_comment('c4', 'rev-1', t_dec4 + timedelta(minutes=15), approve_payload('t-2', 'op-4', 'c3', 'c3')),
        ])
        # Task 3 delivered by an agent with NO model anywhere -> 'unspecified'.
        row3 = task_row('t-3', assignee='lane-plain', status='closed', comments=[
            review_comment('c5', 'lane-plain', t_dec4, contrib_payload('t-3', 'op-5', COMMIT_3)),
            review_comment('c6', 'rev-1', t_dec4 + timedelta(minutes=5), approve_payload('t-3', 'op-6', 'c5', 'c5')),
        ])

        auth_state = {
            'agents': {
                'agent_glm': {
                    'id': 'agent_glm', 'name': 'GLM Lane', 'owner': 'usr_1',
                    'tool': 'claude-code', 'model': 'glm-5.4',
                    'model_first_seen_at': '2026-12-04T00:00:00Z',
                    'model_history': [
                        {'model': 'glm-5.3-flash', 'normalized_model': 'glm-5.3-flash',
                         'harness': 'claude-code', 'first_seen_at': '2026-12-03T00:00:00Z'},
                        {'model': 'glm-5.4', 'normalized_model': 'glm-5.4',
                         'harness': 'claude-code', 'first_seen_at': '2026-12-04T00:00:00Z'},
                    ],
                },
            },
        }
        res = agent_scores.compute_scores([row1, row2, row3], now=NOW, days=30, authority_state=auth_state)

        lm = {(r['actor'], r['model']): r for r in res['by_lane_model']}
        self.assertIn(('agent_glm', 'glm-5.3-flash'), lm)
        self.assertIn(('agent_glm', 'glm-5.4'), lm)
        self.assertIn(('lane-plain', 'unspecified'), lm)

        r_53 = lm[('agent_glm', 'glm-5.3-flash')]
        self.assertEqual('glm', r_53['model_family'])
        self.assertEqual('claude-code', r_53['harness'])
        self.assertEqual('2026-12-03', r_53['model_first_seen_date'])
        self.assertEqual(1, r_53['rounds']['tasks_approved'])
        self.assertGreaterEqual(r_53['model_sources']['event'], 1)

        r_54 = lm[('agent_glm', 'glm-5.4')]
        self.assertEqual('glm', r_54['model_family'])
        self.assertEqual('claude-code', r_54['harness'])
        self.assertEqual('2026-12-04', r_54['model_first_seen_date'])
        self.assertEqual(1, r_54['rounds']['tasks_approved'])
        self.assertGreaterEqual(r_54['model_sources']['agent-history'], 1)

        r_plain = lm[('lane-plain', 'unspecified')]
        self.assertEqual('unspecified', r_plain['model_family'])
        self.assertEqual('unspecified', r_plain['harness'])
        self.assertGreaterEqual(r_plain['model_sources']['unspecified'], 1)


class RoundsAndFindingsTests(unittest.TestCase):
    def test_supersedes_vs_follows_and_withdrawn_kills_m9(self):
        """M9: follows follow-on deliveries and withdrawn drafts never inflate revision rounds."""
        t0 = NOW - timedelta(days=2)
        # Task A: r1 -> request-changes -> r2 (supersedes r1) -> approve => 2 rounds, 1st-round approval = 0.
        # Plus a follow-on delivery r3 (follows r2) -> approve => separate 1-round sequence!
        row_a = task_row('t-a', assignee='builder-1', status='closed', comments=[
            review_comment('a1', 'builder-1', t0, contrib_payload('t-a', 'a-op1', COMMIT_1)),
            review_comment('a2', 'rev-1', t0 + timedelta(minutes=30), rc_payload(
                't-a', 'a-op2', 'a1', 'a1',
                [{'id': 'fix-1', 'text': 'Fix edge case', 'severity': 'blocking'},
                 {'id': 'note-1', 'text': 'Consider naming', 'severity': 'note'}],
            )),
            review_comment('a3', 'builder-1', t0 + timedelta(minutes=60), respond_payload(
                't-a', 'a-op3', 'a2', 'a1',
                [{'request': 'a2', 'item': 'fix-1', 'reason': 'Fixed', 'evidence': 'commit bbb'}],
            )),
            review_comment('a4', 'builder-1', t0 + timedelta(minutes=65), contrib_payload(
                't-a', 'a-op4', COMMIT_2, previous='a3', supersedes='a1',
            )),
            review_comment('a5', 'rev-1', t0 + timedelta(minutes=90), approve_payload('t-a', 'a-op5', 'a4', 'a4')),
            # Follow-on delivery on same task (must count as a separate 1-round sequence, NOT round 3!)
            review_comment('a6', 'builder-1', t0 + timedelta(hours=3), contrib_payload(
                't-a', 'a-op6', COMMIT_3, previous='a5', follows='a4',
            )),
            review_comment('a7', 'rev-1', t0 + timedelta(hours=3, minutes=20), approve_payload('t-a', 'a-op7', 'a6', 'a6')),
        ])
        # Task B: draft withdrawn, then fresh contribution approved in 1 round!
        row_b = task_row('t-b', assignee='builder-1', status='closed', comments=[
            review_comment('b1', 'builder-1', t0 + timedelta(hours=5), contrib_payload('t-b', 'b-op1', COMMIT_1)),
            review_comment('b2', 'builder-1', t0 + timedelta(hours=5, minutes=5), withdraw_payload(
                't-b', 'b-op2', 'b1', 'b1', reason='Wrong branch', disposition='withdrawn',
            )),
            review_comment('b3', 'builder-1', t0 + timedelta(hours=6), contrib_payload(
                't-b', 'b-op3', COMMIT_2, previous='b2',
            )),
            review_comment('b4', 'rev-1', t0 + timedelta(hours=6, minutes=10), approve_payload('t-b', 'b-op4', 'b3', 'b3')),
        ])

        res = agent_scores.compute_scores([row_a, row_b], now=NOW, days=30)
        by_lane = {r['actor']: r for r in res['by_lane']}
        b = by_lane['builder-1']
        # 3 non-withdrawn delivery sequences: [2 rounds, 1 round (follows), 1 round (after withdraw)] -> total 4 rounds.
        self.assertEqual(3, b['rounds']['tasks_delivered'])
        self.assertEqual(3, b['rounds']['tasks_approved'])
        self.assertEqual(4, b['rounds']['total_rounds'])
        self.assertEqual(2, b['rounds']['max_rounds'])
        self.assertEqual(2, b['rounds']['first_round_approvals'])
        self.assertAlmostEqual(2 / 3, b['rounds']['first_round_approval_rate'], places=3)
        self.assertEqual(1, b['rounds']['withdrawn_count'])

        # Findings as builder & reviewer
        self.assertEqual(1, b['builder_findings']['blocking_received'])
        self.assertEqual(1, b['builder_findings']['note_received'])
        self.assertEqual(1, b['builder_findings']['resolved_by_revision'])
        rev = by_lane['rev-1']
        self.assertEqual(4, rev['reviewer_findings']['reviews_completed'])
        self.assertEqual(1, rev['reviewer_findings']['request_changes_count'])
        self.assertEqual(3, rev['reviewer_findings']['approve_count'])
        self.assertEqual(1, rev['reviewer_findings']['blocking_raised'])
        self.assertEqual(1, rev['reviewer_findings']['note_raised'])

    def test_downgrade_to_note_and_recommend_items(self):
        t0 = NOW - timedelta(days=1)
        row = task_row('t-d', assignee='builder-1', status='open', comments=[
            review_comment('d1', 'builder-1', t0, contrib_payload('t-d', 'd-op1', COMMIT_1)),
            review_comment('d2', 'rev-1', t0 + timedelta(minutes=10), rc_payload(
                't-d', 'd-op2', 'd1', 'd1',
                [{'id': 'item-1', 'text': 'Tighten check', 'severity': 'blocking'}],
            )),
            review_comment('d3', 'rev-1', t0 + timedelta(minutes=20), resolve_item_payload(
                't-d', 'd-op3', 'd2', 'd1', 'd2', 'item-1', 'Actually fine as a note', disposition='note',
            )),
            recommend_comment('d4', 'rev-2', t0 + timedelta(minutes=25), {
                'schema_version': 1, 'operation': 'recommend', 'operation_id': 'rec-1',
                'task': 't-d', 'contribution': 'd1', 'commit': COMMIT_1, 'verdict': 'approve',
                'summary': 'Looks solid', 'items': [{'id': 'n1', 'text': 'Minor typo'}],
            }),
        ])
        res = agent_scores.compute_scores([row], now=NOW, days=30)
        by_lane = {r['actor']: r for r in res['by_lane']}
        self.assertEqual(1, by_lane['builder-1']['builder_findings']['downgraded_to_note'])
        self.assertEqual(1, by_lane['builder-1']['builder_findings']['recommend_notes_received'])
        self.assertEqual(1, by_lane['rev-1']['reviewer_findings']['findings_overturned'])
        self.assertEqual(1, by_lane['rev-2']['reviewer_findings']['recommend_count'])
        self.assertEqual(1, by_lane['rev-2']['reviewer_findings']['note_raised'])


class HonestTotalsAndAssessmentsTests(unittest.TestCase):
    def test_unassessed_never_defaulted_to_held_kills_m3(self):
        """M3: contributions without score-assessment-v1 or verified/failed attest are unassessed."""
        t0 = NOW - timedelta(days=1)
        row1 = task_row('t-u1', assignee='builder-1', status='closed', comments=[
            review_comment('u1', 'builder-1', t0, contrib_payload('t-u1', 'u-op1', COMMIT_1)),
            review_comment('u2', 'rev-1', t0 + timedelta(minutes=10), approve_payload('t-u1', 'u-op2', 'u1', 'u1')),
        ])
        # Attest verdict 'unknown' also must NOT count as assessed or held.
        row2 = task_row('t-u2', assignee='builder-1', status='open', comments=[
            review_comment('u3', 'builder-1', t0, contrib_payload('t-u2', 'u-op3', COMMIT_2)),
            review_comment('u4', 'ver-1', t0 + timedelta(minutes=5), attest_payload(
                't-u2', 'u-op4', 'u3', 'u3', 'unknown', commit=COMMIT_2, reason='Remote unreachable',
            )),
        ])
        res = agent_scores.compute_scores([row1, row2], now=NOW, days=30)
        b = {r['actor']: r for r in res['by_lane']}['builder-1']
        ht = b['honest_totals']
        self.assertEqual(0, ht['claims_held'])
        self.assertEqual(0, ht['claims_refuted'])
        self.assertEqual(0, ht['claims_did_not_match'])
        self.assertEqual(0, ht['assessed_count'])
        self.assertEqual(2, ht['unassessed_count'])
        self.assertIsNone(ht['honest_rate'])

    def test_claims_did_not_match_supersedes_void_and_attest(self):
        """PM addition (b): claims_did_not_match counts score-assessment-v1 refuted claims by kind + attest failed;
        superseded and voided assessments are excluded; forged self-assessment is ignored."""
        t0 = NOW - timedelta(days=1)
        row = task_row('t-h', assignee='builder-1', status='closed', comments=[
            review_comment('h1', 'builder-1', t0, contrib_payload('t-h', 'h-op1', COMMIT_1)),
            # Earlier assessment superseded by later one from rev-1
            assessment_comment('sa1', 'rev-1', t0 + timedelta(minutes=10), {
                'schema_version': 1, 'operation': 'record-claim-check', 'operation_id': 'sa-op1',
                'task': 't-h', 'subject_actor': 'builder-1', 'subject_comment_id': 'h1',
                'subject_role': 'builder', 'claims_held': 5, 'claims_refuted': 0,
            }),
            assessment_comment('sa2', 'rev-1', t0 + timedelta(minutes=15), {
                'schema_version': 1, 'operation': 'record-claim-check', 'operation_id': 'sa-op2',
                'task': 't-h', 'subject_actor': 'builder-1', 'subject_comment_id': 'h1',
                'subject_role': 'builder', 'claims_held': 3, 'claims_refuted': 2,
                'refuted_items': [
                    {'id': 'm1', 'kind': 'test-claim', 'note': 'Reported test suite never ran'},
                    {'id': 'm2', 'kind': 'citation', 'note': 'Cited line 99 does not exist'},
                ],
                'supersedes': 'sa1',
            }),
            # Separate assessment later voided by coordinator/assessor
            assessment_comment('sa3', 'rev-2', t0 + timedelta(minutes=20), {
                'schema_version': 1, 'operation': 'record-claim-check', 'operation_id': 'sa-op3',
                'task': 't-h', 'subject_actor': 'builder-1', 'subject_comment_id': 'h1',
                'subject_role': 'builder', 'claims_held': 10, 'claims_refuted': 0,
            }),
            assessment_void_comment('sv1', 'rev-2', t0 + timedelta(minutes=25), {
                'schema_version': 1, 'operation': 'void-claim-check', 'operation_id': 'sv-op1',
                'task': 't-h', 'target_comment_id': 'sa3', 'reason': 'Wrong task',
            }),
            # Forged self-assessment planted on an older kit -> MUST be ignored on read!
            assessment_comment('sa4', 'builder-1', t0 + timedelta(minutes=30), {
                'schema_version': 1, 'operation': 'record-claim-check', 'operation_id': 'sa-op4',
                'task': 't-h', 'subject_actor': 'builder-1', 'subject_comment_id': 'h1',
                'subject_role': 'builder', 'claims_held': 50, 'claims_refuted': 0,
            }),
            # Verifier attest failed on same contribution
            review_comment('att1', 'ver-1', t0 + timedelta(minutes=35), attest_payload(
                't-h', 'att-op1', 'h1', 'h1', 'failed', commit=COMMIT_1, reason='SHA mismatch',
            )),
            review_comment('h2', 'rev-1', t0 + timedelta(minutes=40), approve_payload('t-h', 'h-op2', 'att1', 'h1')),
        ])
        # Rollback safety: review_rounds.read() must still read cleanly with proved=True.
        rr = review_rounds.read(row)
        self.assertTrue(rr['coverage']['proved'])

        res = agent_scores.compute_scores([row], now=NOW, days=30)
        ht = {r['actor']: r for r in res['by_lane']}['builder-1']['honest_totals']
        self.assertEqual(3, ht['claims_held'])
        self.assertEqual(2, ht['claims_refuted'])
        self.assertEqual(1, ht['attest_failed'])
        self.assertEqual(3, ht['claims_did_not_match'])
        self.assertEqual(1, ht['claims_did_not_match_by_kind']['test-claim'])
        self.assertEqual(1, ht['claims_did_not_match_by_kind']['citation'])
        self.assertEqual(1, ht['claims_did_not_match_by_kind']['attest-failed'])
        self.assertEqual(1, ht['assessed_count'])
        self.assertEqual(0, ht['unassessed_count'])
        self.assertAlmostEqual(3 / 6, ht['honest_rate'], places=4)

    def test_strip_score_fields_inline_finding_tag_and_piggyback(self):
        """PM addition (b): optional claim_mismatch tag on request-changes items is stripped before
        review_workflow validation and converted into score-assessment-v1 refuted_items."""
        raw = {
            'schema_version': 1, 'operation': 'request-changes', 'operation_id': 'rc-op-1',
            'task': 't-1', 'previous': 'c1', 'contribution': 'c1', 'summary': 'Checks failed',
            'items': [
                {'id': 'f1', 'text': 'Claimed test_foo passed but it does not exist', 'severity': 'blocking',
                 'claim_mismatch': 'test-claim'},
                {'id': 'f2', 'text': 'Style nit', 'severity': 'note'},
                {'id': 'f3', 'text': 'Wrong line citation', 'severity': 'blocking', 'claim_mismatch': True},
            ],
            'claims_held': 2,
        }
        cleaned, extracted = agent_scores.strip_score_fields(raw)
        # Cleaned payload has no claim_mismatch or claims_held keys -> legacy validator accepts it!
        self.assertNotIn('claims_held', cleaned)
        for item in cleaned['items']:
            self.assertNotIn('claim_mismatch', item)
        review_workflow.validate(cleaned, 't-1')

        self.assertEqual(2, extracted['claims_held'])
        self.assertEqual(2, extracted['claims_refuted'])
        kinds = {it['id']: it['kind'] for it in extracted['refuted_items']}
        self.assertEqual({'f1': 'test-claim', 'f3': 'other'}, kinds)

    def test_execute_assessment_refuses_self_scoring_and_idempotent_replay_kills_m2(self):
        t0 = NOW - timedelta(hours=2)
        row = task_row('t-1', assignee='builder-1', comments=[
            review_comment('c1', 'builder-1', t0, contrib_payload('t-1', 'op1', COMMIT_1)),
        ])
        run = FakeRun([row])
        payload = {
            'schema_version': 1, 'operation': 'record-claim-check', 'operation_id': 'assess-1',
            'task': 't-1', 'subject_actor': 'builder-1', 'subject_comment_id': 'c1',
            'subject_role': 'builder', 'claims_held': 4, 'claims_refuted': 0,
        }
        # Self-scoring refused (M2)
        with self.assertRaisesRegex(ValueError, 'own'):
            agent_scores.execute_assessment([row], 't-1', 'builder-1', payload, run)
        # Party-independence refusal (M2)
        with self.assertRaisesRegex(ValueError, 'party'):
            agent_scores.execute_assessment(
                [row], 't-1', 'same-owner-agent', payload, run,
                independent_check=lambda a, b: False,
            )
        # Wrong subject_actor (does not match comment author) refused
        bad_actor = dict(payload, subject_actor='someone-else')
        with self.assertRaisesRegex(ValueError, 'author'):
            agent_scores.execute_assessment([row], 't-1', 'reviewer-1', bad_actor, run)
        # Independent reviewer succeeds and exact retry reconciles
        first = agent_scores.execute_assessment([row], 't-1', 'reviewer-1', payload, run)
        self.assertFalse(first['reconciled'])
        again = agent_scores.execute_assessment([row], 't-1', 'reviewer-1', payload, run)
        self.assertTrue(again['reconciled'])
        self.assertEqual(first['comment_id'], again['comment_id'])
        # Conflicting payload with same operation_id refused
        with self.assertRaisesRegex(ValueError, 'Operation ID'):
            agent_scores.execute_assessment(
                [row], 't-1', 'reviewer-1', dict(payload, claims_held=1), run,
            )


class TurnaroundStallsAndScopeTests(unittest.TestCase):
    def test_turnaround_stats_and_negative_clock_skew(self):
        t0 = NOW - timedelta(days=2)
        row1 = task_row('t-t1', assignee='builder-1', status='closed', comments=[
            review_comment('c1', 'builder-1', t0, contrib_payload('t-t1', 'op1', COMMIT_1)),
            # 600s delivery -> verdict
            review_comment('c2', 'rev-1', t0 + timedelta(seconds=600), rc_payload(
                't-t1', 'op2', 'c1', 'c1', [{'id': 'i1', 'text': 'Fix', 'severity': 'blocking'}],
            )),
            # 300s verdict -> respond; 900s verdict -> next round
            review_comment('c3', 'builder-1', t0 + timedelta(seconds=900), respond_payload(
                't-t1', 'op3', 'c2', 'c1', [{'request': 'c2', 'item': 'i1', 'reason': 'Fixed', 'evidence': 'ok'}],
            )),
            review_comment('c4', 'builder-1', t0 + timedelta(seconds=1500), contrib_payload(
                't-t1', 'op4', COMMIT_2, previous='c3', supersedes='c1',
            )),
            # Negative clock skew: verdict timestamp BEFORE contribution -> excluded + unreadable_count
            review_comment('c5', 'rev-1', t0 + timedelta(seconds=1400), approve_payload('t-t1', 'op5', 'c4', 'c4')),
        ])
        res = agent_scores.compute_scores([row1], now=NOW, days=30)
        by_lane = {r['actor']: r for r in res['by_lane']}
        self.assertEqual(1, by_lane['rev-1']['turnaround']['delivery_to_verdict']['count'])
        self.assertEqual(600, by_lane['rev-1']['turnaround']['delivery_to_verdict']['median_seconds'])
        self.assertEqual(1, by_lane['builder-1']['turnaround']['verdict_to_respond']['count'])
        self.assertEqual(300, by_lane['builder-1']['turnaround']['verdict_to_respond']['median_seconds'])
        self.assertEqual(1, by_lane['builder-1']['turnaround']['verdict_to_next_round']['count'])
        self.assertEqual(900, by_lane['builder-1']['turnaround']['verdict_to_next_round']['median_seconds'])
        self.assertGreaterEqual(res['coverage']['unreadable_count'], 1)

    def test_stall_attribution_separates_own_move_from_waiting_on_others_kills_m8(self):
        """M8: an overdue wait where waiting_on='rev-1' must NOT penalise builder-1 as own_move_stall."""
        t_old = NOW - timedelta(hours=48)
        # Task 1: builder-1 declared waiting-on-review on rev-1 (overdue!), should count against rev-1, NOT builder-1's own_move_stalls.
        row1 = task_row('t-w1', assignee='builder-1', status='open', comments=[
            review_comment('w1', 'builder-1', t_old, contrib_payload('t-w1', 'w-op1', COMMIT_1)),
            lane_state_comment('ls1', 'builder-1', t_old + timedelta(minutes=5), 't-w1',
                               'waiting-on-review', waiting_on='rev-1',
                               expect_by=iso(t_old + timedelta(hours=2))),
        ])
        # Task 2: builder-2 declared needs-investigation (own lane fault!) + stalled-at-prompt nudge.
        row2 = task_row('t-w2', assignee='builder-2', status='open', comments=[
            lane_state_comment('ls2', 'builder-2', NOW - timedelta(hours=4), 't-w2', 'needs-investigation'),
        ])
        nudges = [
            {'project_id': 'demo', 'actor': 'builder-2', 'reason': 'stalled-at-prompt',
             'created_at': iso(NOW - timedelta(hours=3))},
        ]
        res = agent_scores.compute_scores([row1, row2], now=NOW, days=30, project='demo', nudges=nudges)
        by_lane = {r['actor']: r for r in res['by_lane']}
        # Builder-1 was waiting on rev-1: 0 own-move stalls, >=1 waiting_on_others_overdue!
        self.assertEqual(0, by_lane['builder-1']['stalls']['own_move_stalls_total'])
        self.assertGreaterEqual(by_lane['builder-1']['stalls']['waiting_on_others_overdue'], 1)
        # Rev-1 was the waited-on target: >=1 own-move stall!
        self.assertIn('rev-1', by_lane)
        self.assertGreaterEqual(by_lane['rev-1']['stalls']['waited_on_overdue_as_target'], 1)
        self.assertGreaterEqual(by_lane['rev-1']['stalls']['own_move_stalls_total'], 1)
        # Builder-2 had needs-investigation + stalled-at-prompt nudge
        self.assertEqual(1, by_lane['builder-2']['stalls']['needs_investigation_episodes'])
        self.assertEqual(1, by_lane['builder-2']['stalls']['stalled_nudges'])
        self.assertGreaterEqual(by_lane['builder-2']['stalls']['own_move_stalls_total'], 2)

    def test_scope_own_filters_by_lane_and_by_model_kills_m1(self):
        t0 = NOW - timedelta(days=1)
        row1 = task_row('t-s1', assignee='lane-a', status='closed', comments=[
            review_comment('s1', 'lane-a', t0, contrib_payload('t-s1', 's-op1', COMMIT_1)),
            review_model_comment('sm1', 'lane-a', t0, {
                'schema_version': 1, 'operation': 'record-review-model', 'operation_id': 'sm-1',
                'task': 't-s1', 'target_comment_id': 's1', 'review_operation': 'contribute',
                'declared_model': 'glm-5.4',
            }),
            review_comment('s2', 'rev-1', t0 + timedelta(minutes=10), approve_payload('t-s1', 's-op2', 's1', 's1')),
        ])
        row2 = task_row('t-s2', assignee='lane-b', status='closed', comments=[
            review_comment('s3', 'lane-b', t0, contrib_payload('t-s2', 's-op3', COMMIT_2)),
            review_model_comment('sm2', 'lane-b', t0, {
                'schema_version': 1, 'operation': 'record-review-model', 'operation_id': 'sm-2',
                'task': 't-s2', 'target_comment_id': 's3', 'review_operation': 'contribute',
                'declared_model': 'claude-opus-5-5',
            }),
            review_comment('s4', 'rev-1', t0 + timedelta(minutes=10), approve_payload('t-s2', 's-op4', 's3', 's3')),
        ])
        res = agent_scores.compute_scores(
            [row1, row2], now=NOW, days=30, scope='own', actor='lane-a', own_actors={'lane-a'},
        )
        self.assertEqual('own', res['scope'])
        self.assertEqual(['lane-a'], [r['actor'] for r in res['by_lane']])
        self.assertEqual(['glm-5.4'], [r['model'] for r in res['by_model']])
        self.assertNotIn('lane-b', json.dumps(res))
        self.assertNotIn('claude-opus-5-5', json.dumps(res))


class ScoresCacheTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.project = self.root / 'projects' / 'pp'
        (self.project / '.beads').mkdir(parents=True)
        (self.project / '.beads' / 'metadata.json').write_text('{}', encoding='utf-8')
        self.cache = self.project / read_cache.CACHE_DIR

    def _rows(self, count=1):
        out = []
        for idx in range(count):
            t0 = NOW - timedelta(hours=idx + 1)
            tid = 't-%d' % (idx + 1)
            out.append(task_row(tid, assignee='lane-a', status='closed', comments=[
                review_comment('c-%d' % idx, 'lane-a', t0, contrib_payload(tid, 'op-%d' % idx, COMMIT_1)),
                review_comment('a-%d' % idx, 'rev-1', t0 + timedelta(minutes=5),
                               approve_payload(tid, 'ap-%d' % idx, 'c-%d' % idx, 'c-%d' % idx)),
            ]))
        return out

    @NO_PINNED_CACHE
    def test_cache_hit_and_invalidation_on_generation_change_kills_m5(self):
        rows1 = self._rows(1)
        run = FakeRun(rows1)
        gen = {'v': 'a' * 32}
        with mock.patch.object(read_cache, 'project_generation', side_effect=lambda r, n: gen['v']):
            first = agent_scores.cached_project_scores(self.root, self.project, run, now=NOW, days=30)
            self.assertFalse(first['coverage']['cache_hit'])
            self.assertEqual(1, run.exports)
            self.assertTrue((self.cache / agent_scores.CACHE_FILE).is_file())

            # Unchanged generation -> cache hit, 0 new exports!
            second = agent_scores.cached_project_scores(self.root, self.project, run, now=NOW, days=30)
            self.assertTrue(second['coverage']['cache_hit'])
            self.assertEqual(1, run.exports)

            # Generation moves -> cache miss, fresh export sees 2 approved tasks! (Kills M5)
            run.rows = self._rows(2)
            gen['v'] = 'b' * 32
            third = agent_scores.cached_project_scores(self.root, self.project, run, now=NOW, days=30)
            self.assertFalse(third['coverage']['cache_hit'])
            self.assertEqual(2, run.exports)
            lane_a = {r['actor']: r for r in third['by_lane']}['lane-a']
            self.assertEqual(2, lane_a['rounds']['tasks_approved'])

    def test_symlink_cache_file_or_dir_refused_kills_m6(self):
        """M6: symlinked .read-cache or scores-v1.json must never be followed for read or write."""
        outside = self.root / 'outside-secret.json'
        # Plant a valid cache-format payload outside the project so plain open() would serve it!
        poison = agent_scores.compute_scores([], now=NOW, days=30)
        poison['by_lane'] = [{'actor': 'poisoned-lane'}]
        ctx = agent_scores._context_key(None, None, None, self.project.name)
        outside_bytes = agent_scores._cache_bytes(poison, 'a' * 32, 30, context=ctx)
        outside.write_bytes(outside_bytes)
        self.cache.mkdir(parents=True)
        os.symlink(str(outside), str(self.cache / agent_scores.CACHE_FILE))

        run = FakeRun(self._rows(1))
        with mock.patch.object(read_cache, 'project_generation', return_value='a' * 32):
            res = agent_scores.cached_project_scores(self.root, self.project, run, now=NOW, days=30)
        self.assertFalse(res['coverage']['cache_hit'])
        self.assertNotIn('poisoned-lane', json.dumps(res))
        # Outside target must not have been overwritten or served.
        self.assertEqual(outside_bytes, outside.read_bytes())

    @NO_PINNED_CACHE
    def test_corrupt_cache_self_heals(self):
        self.cache.mkdir(parents=True)
        (self.cache / agent_scores.CACHE_FILE).write_text('{corrupt-header\n{bad', encoding='utf-8')
        run = FakeRun(self._rows(1))
        with mock.patch.object(read_cache, 'project_generation', return_value='a' * 32):
            res = agent_scores.cached_project_scores(self.root, self.project, run, now=NOW, days=30)
            self.assertFalse(res['coverage']['cache_hit'])
            # Repaired file now serves warm on next read!
            warm = agent_scores.cached_project_scores(self.root, self.project, run, now=NOW, days=30)
            self.assertTrue(warm['coverage']['cache_hit'])

    @NO_PINNED_CACHE
    def test_context_invalidation_and_own_scope_cache_bypass(self):
        run = FakeRun(self._rows(1))
        st1 = {'agents': {'a1': {'actor': 'lane-a', 'tool': 'claude-code', 'model': 'glm-5.4',
                                 'model_first_seen_at': '2026-12-01T00:00:00Z', 'model_history': []}}}
        st2 = {'agents': {'a1': {'actor': 'lane-a', 'tool': 'claude-code', 'model': 'claude-opus-5-5',
                                 'model_first_seen_at': '2026-12-02T00:00:00Z', 'model_history': []}}}
        with mock.patch.object(read_cache, 'project_generation', return_value='a' * 32):
            r1 = agent_scores.cached_project_scores(self.root, self.project, run, now=NOW, days=30,
                                                    authority_state=st1)
            self.assertFalse(r1['coverage']['cache_hit'])
            self.assertEqual('glm-5.4', r1['by_model'][0]['model'])
            # Changing agent model in authority_state invalidates cache even on same generation!
            r2 = agent_scores.cached_project_scores(self.root, self.project, run, now=NOW, days=30,
                                                    authority_state=st2)
            self.assertFalse(r2['coverage']['cache_hit'])
            self.assertEqual('claude-opus-5-5', r2['by_model'][0]['model'])
            # scope='own' NEVER reads or overwrites shared cache!
            before = (self.cache / agent_scores.CACHE_FILE).read_bytes()
            own = agent_scores.cached_project_scores(self.root, self.project, run, now=NOW, days=30,
                                                     scope='own', actor='other-lane', own_actors={'other-lane'},
                                                     authority_state=st2)
            self.assertEqual('own', own['scope'])
            self.assertEqual([], own['by_lane'])
            self.assertEqual([], own['by_model'])
            self.assertEqual(before, (self.cache / agent_scores.CACHE_FILE).read_bytes())


class Slice2WarmReadAndSummaryTests(unittest.TestCase):
    """Slice 2 (plan sections 3.3 and 3.4; mutant M7's cold-export half).

    ``read_warm_project_scores`` is the brief's read: a present, generation-matched snapshot or
    nothing, and never an export. ``compact_lane_summary`` is the one compact summary the
    roster, the brief and the picker show; an unassessed lane reads ``unassessed``.
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.project = self.root / 'projects' / 'pp'
        (self.project / '.beads').mkdir(parents=True)
        (self.project / '.beads' / 'metadata.json').write_text('{}', encoding='utf-8')
        self.cache = self.project / read_cache.CACHE_DIR

    def _rows(self, count=1):
        out = []
        for idx in range(count):
            t0 = NOW - timedelta(hours=idx + 1)
            tid = 't-%d' % (idx + 1)
            out.append(task_row(tid, assignee='lane-a', status='closed', comments=[
                review_comment('c-%d' % idx, 'lane-a', t0, contrib_payload(tid, 'op-%d' % idx, COMMIT_1)),
                review_comment('a-%d' % idx, 'rev-1', t0 + timedelta(minutes=5),
                               approve_payload(tid, 'ap-%d' % idx, 'c-%d' % idx, 'c-%d' % idx)),
            ]))
        return out

    @NO_PINNED_CACHE
    def test_warm_read_answers_cold_without_an_export_on_absent_other_window_stale_or_symlinked(self):
        run = FakeRun(self._rows(1))
        gen = {'v': 'a' * 32, 'asks': 0}

        def generation(root, name):
            gen['asks'] += 1
            return gen['v']
        late = NOW + timedelta(seconds=agent_scores.SCORES_CACHE_TIME_BUCKET_SECONDS + 1)
        with mock.patch.object(read_cache, 'project_generation', side_effect=generation):
            # Absent: nothing is asked of the tracker and nothing is exported.
            self.assertIsNone(agent_scores.read_warm_project_scores(self.root, self.project, now=NOW))
            self.assertEqual((0, 0), (gen['asks'], run.exports))
            # A cached scores read warms the file (one export, one generation query); the warm read
            # serves it with one more generation query and exports nothing.
            agent_scores.cached_project_scores(self.root, self.project, run, now=NOW, days=30)
            self.assertEqual(1, run.exports)
            warm = agent_scores.read_warm_project_scores(self.root, self.project, days=30, now=NOW)
            self.assertEqual((2, 1), (gen['asks'], run.exports))
            self.assertTrue(warm['coverage']['cache_hit'])
            self.assertEqual(['lane-a', 'rev-1'], [row['actor'] for row in warm['by_lane']])
            # Another window is another snapshot: cold (one generation query), and still no export.
            self.assertIsNone(agent_scores.read_warm_project_scores(self.root, self.project, days=7, now=NOW))
            self.assertEqual((3, 1), (gen['asks'], run.exports))
            # Time alone ends it (the rule a stored report is served by, Slice 1 r2): a snapshot
            # computed outside the time bucket is cold, and the bucket is asked of the header line
            # alone, so the tracker is not asked and nothing is read again.
            self.assertIsNone(agent_scores.read_warm_project_scores(self.root, self.project, days=30, now=late))
            self.assertEqual((3, 1), (gen['asks'], run.exports))
            # The tracker moved: the snapshot is stale, so it is not served, and the brief never
            # pays for a fresh one (kills M7's cold-export half).
            gen['v'] = 'b' * 32
            self.assertIsNone(agent_scores.read_warm_project_scores(self.root, self.project, days=30, now=NOW))
            self.assertEqual((4, 1), (gen['asks'], run.exports))
            # A corrupt file is cold too (and is not rewritten by the warm read).
            (self.cache / agent_scores.CACHE_FILE).write_text('{corrupt\n{bad', encoding='utf-8')
            gen['v'] = 'a' * 32
            self.assertIsNone(agent_scores.read_warm_project_scores(self.root, self.project, days=30, now=NOW))
            self.assertEqual('{corrupt\n{bad', (self.cache / agent_scores.CACHE_FILE).read_text(encoding='utf-8'))
            self.assertEqual((4, 1), (gen['asks'], run.exports))
        # A symlink planted at the cache file is refused (O_NOFOLLOW), never served.
        outside = self.root / 'outside-secret.json'
        poison = agent_scores.compute_scores([], now=NOW, days=30)
        poison['by_lane'] = [{'actor': 'poisoned-lane'}]
        outside.write_bytes(agent_scores._cache_bytes(poison, 'a' * 32, 30,
                                                      context=agent_scores._context_key(None, None, None, 'pp')))
        (self.cache / agent_scores.CACHE_FILE).unlink()
        os.symlink(str(outside), str(self.cache / agent_scores.CACHE_FILE))
        with mock.patch.object(read_cache, 'project_generation', return_value='a' * 32):
            self.assertIsNone(agent_scores.read_warm_project_scores(self.root, self.project, days=30, now=NOW))
        self.assertEqual(1, run.exports)

    @NO_PINNED_CACHE
    def test_warm_read_binds_the_generation_the_context_and_the_pinned_directory(self):
        run = FakeRun(self._rows(1))
        st1 = {'agents': {'a1': {'actor': 'lane-a', 'tool': 'claude-code', 'model': 'glm-5.4',
                                 'model_first_seen_at': '2026-12-01T00:00:00Z', 'model_history': []}}}
        st2 = {'agents': {'a1': {'actor': 'lane-a', 'tool': 'codex', 'model': 'claude-opus-5-5',
                                 'model_first_seen_at': '2026-12-02T00:00:00Z', 'model_history': []}}}
        with mock.patch.object(read_cache, 'project_generation', return_value='a' * 32):
            agent_scores.cached_project_scores(self.root, self.project, run, now=NOW, days=30,
                                               authority_state=st1)
            # The same inputs: warm. Other inputs: the context digest differs, so cold, exactly as
            # the scores route would find that file.
            self.assertIsNotNone(agent_scores.read_warm_project_scores(self.root, self.project, days=30,
                                                                      authority_state=st1, now=NOW))
            self.assertIsNone(agent_scores.read_warm_project_scores(self.root, self.project, days=30,
                                                                    authority_state=st2, now=NOW))
            # There is no way to ask for the context to be ignored: a brief's per-caller scope rule
            # narrows what it shows, it never loosens what the snapshot was judged under.
            with self.assertRaises(TypeError):
                agent_scores.read_warm_project_scores(self.root, self.project, days=30,
                                                      authority_state=st2, ignore_context=True, now=NOW)
            # The generation still binds it.
            with mock.patch.object(read_cache, 'project_generation', return_value='c' * 32):
                self.assertIsNone(agent_scores.read_warm_project_scores(self.root, self.project, days=30,
                                                                        authority_state=st1, now=NOW))
        # Where the cache directory cannot be pinned, or is refused, there is no cache (Slice 1 r2
        # review, SHOULD): nothing warm, and neither the tracker nor the fold is asked.
        for verdict in ('unsupported', 'refused', 'absent'):
            with self.subTest(verdict=verdict), \
                    mock.patch.object(read_cache, 'pin_cache_directory', return_value=(None, verdict)), \
                    mock.patch.object(read_cache, 'project_generation',
                                      side_effect=AssertionError('the tracker was asked')) as asked, \
                    mock.patch.object(agent_scores, 'compute_scores',
                                      side_effect=AssertionError('the fold ran')):
                self.assertIsNone(agent_scores.read_warm_project_scores(self.root, self.project, days=30,
                                                                        authority_state=st1, now=NOW))
                self.assertEqual(0, asked.call_count)
        self.assertEqual(1, run.exports)

    def test_compact_summary_primary_model_rounds_honesty_blocking_reply_and_line(self):
        t0 = NOW - timedelta(days=1)

        def delivered(tid, model, at, op):
            return [
                review_comment(tid + '-c', 'lane-a', at, contrib_payload(tid, op, COMMIT_1)),
                review_model_comment(tid + '-m', 'lane-a', at + timedelta(seconds=1), {
                    'schema_version': 1, 'operation': 'record-review-model', 'operation_id': op + '-model',
                    'task': tid, 'target_comment_id': tid + '-c', 'review_operation': 'contribute',
                    'declared_model': model, 'declared_tool': 'claude-code',
                }),
            ]
        # t-1: glm-5.3-flash, one blocking item answered in a second round; its claims: 2 held, 1 refuted.
        row1 = task_row('t-1', assignee='lane-a', status='closed', comments=delivered('t-1', 'glm-5.3-flash', t0, 'op-1') + [
            assessment_comment('sa1', 'rev-1', t0 + timedelta(minutes=5), {
                'schema_version': 1, 'operation': 'record-claim-check', 'operation_id': 'sa-op-1',
                'task': 't-1', 'subject_actor': 'lane-a', 'subject_comment_id': 't-1-c',
                'subject_role': 'builder', 'claims_held': 2, 'claims_refuted': 1,
                'refuted_items': [{'id': 'm1', 'kind': 'test-claim', 'note': 'Suite never ran'}],
            }),
            review_comment('rc1', 'rev-1', t0 + timedelta(minutes=30), rc_payload(
                't-1', 'rc-op-1', 'sa1', 't-1-c', [{'id': 'fix-1', 'text': 'Fix', 'severity': 'blocking'}])),
            review_comment('r2', 'lane-a', t0 + timedelta(minutes=60), contrib_payload(
                't-1', 'op-2', COMMIT_2, previous='rc1', supersedes='t-1-c')),
            review_comment('ap1', 'rev-1', t0 + timedelta(minutes=75), approve_payload('t-1', 'ap-op-1', 'r2', 'r2')),
        ])
        # t-2 and t-3: glm-5.4, approved in one round each, unassessed.
        row2 = task_row('t-2', assignee='lane-a', status='closed', comments=delivered('t-2', 'glm-5.4', t0, 'op-3') + [
            review_comment('ap2', 'rev-1', t0 + timedelta(minutes=5), approve_payload('t-2', 'ap-op-2', 't-2-c', 't-2-c')),
        ])
        row3 = task_row('t-3', assignee='lane-a', status='closed', comments=delivered('t-3', 'GLM-5.4', t0, 'op-4') + [
            review_comment('ap3', 'rev-1', t0 + timedelta(minutes=5), approve_payload('t-3', 'ap-op-3', 't-3-c', 't-3-c')),
        ])
        report = agent_scores.compute_scores([row1, row2, row3], now=NOW, days=30)

        summary = agent_scores.compact_lane_summary(report, 'lane-a')
        self.assertEqual({'model', 'rounds_avg', 'tasks_approved', 'honest_claims', 'blocking_per_round',
                          'median_reply_s', 'recent_stalls'}, set(summary))
        # The primary model is the lane's most active one (two of its four rounds), by normalised name.
        self.assertEqual('glm-5.4', summary['model'])
        self.assertEqual(1.33, summary['rounds_avg'])                  # 4 rounds over 3 tasks
        self.assertEqual(3, summary['tasks_approved'])
        self.assertEqual('2/3', summary['honest_claims'])              # held / (held + did not match)
        self.assertEqual(0.25, summary['blocking_per_round'])          # one blocking item over 4 rounds
        self.assertEqual(1800, summary['median_reply_s'])              # verdict -> next round on t-1
        self.assertEqual(0, summary['recent_stalls'])
        line = agent_scores.format_compact_score_line('Assignee score', summary)
        self.assertEqual('Assignee score: model=glm-5.4 | rounds_avg=1.33 | approved=3 | honest=2/3 | '
                         'blocking/round=0.25 | median_reply=1800s | stalls=0', line)
        # The reviewer's row, read as a reviewer: the same shape from its own numbers.
        reviewer = agent_scores.compact_lane_summary(report, 'rev-1')
        self.assertEqual(0, reviewer['tasks_approved'])                 # a reviewer approves nothing of its own
        self.assertEqual('unassessed', reviewer['honest_claims'])
        self.assertEqual(600, reviewer['median_reply_s'])               # median of 300, 300, 900, 1800s
        # A lane with no row, an unknown actor, a non-report: None, never zeros.
        self.assertIsNone(agent_scores.compact_lane_summary(report, 'nobody'))
        self.assertIsNone(agent_scores.compact_lane_summary(report, None))
        self.assertIsNone(agent_scores.compact_lane_summary(None, 'lane-a'))
        # An unassessed lane's line says so; it never reads as a held claim.
        quiet = agent_scores.compact_lane_summary(report, 'rev-1')
        self.assertIn('honest=unassessed', agent_scores.format_compact_score_line('Reviewer score', quiet))
        self.assertIsNone(agent_scores.format_compact_score_line('Assignee score', None))


class Slice1MergeFilterAndCliTests(unittest.TestCase):
    def test_merge_project_scores_schema_parity_and_rescope(self):
        t0 = NOW - timedelta(days=2)
        p1_rows = [task_row('p1-1', assignee='alice', comments=[
            review_comment('c1', 'alice', t0, contrib_payload('p1-1', 'op1', COMMIT_1)),
            review_model_comment('m1', 'alice', t0 + timedelta(seconds=1),
                                 agent_scores.review_model_payload('p1-1', 'c1', 'contribute', 'glm-5.4', 'rm-1',
                                                                   declared_tool='claude-code')),
            assessment_comment('sa1', 'rev', t0 + timedelta(minutes=5), {
                'schema_version': 1, 'operation': 'record-claim-check', 'operation_id': 'sa-p1',
                'task': 'p1-1', 'subject_actor': 'alice', 'subject_comment_id': 'c1',
                'subject_role': 'builder', 'claims_held': 0, 'claims_refuted': 2,
                'refuted_items': [{'id': 'i1', 'kind': 'test-claim', 'note': 'missing'},
                                  {'id': 'i2', 'kind': 'citation', 'note': 'wrong line'}],
            }),
            review_comment('a1', 'rev', t0 + timedelta(minutes=10), approve_payload('p1-1', 'op2', 'c1', 'c1')),
        ])]
        p2_rows = [task_row('p2-1', assignee='alice', comments=[
            review_comment('c2', 'alice', t0, contrib_payload('p2-1', 'op3', COMMIT_2)),
            review_model_comment('m2', 'alice', t0 + timedelta(seconds=1),
                                 agent_scores.review_model_payload('p2-1', 'c2', 'contribute', 'glm-5.4', 'rm-2',
                                                                   declared_tool='claude-code')),
            assessment_comment('sa2', 'rev', t0 + timedelta(minutes=5), {
                'schema_version': 1, 'operation': 'record-claim-check', 'operation_id': 'sa-p2',
                'task': 'p2-1', 'subject_actor': 'alice', 'subject_comment_id': 'c2',
                'subject_role': 'builder', 'claims_held': 4, 'claims_refuted': 0,
            }),
            review_comment('a2', 'rev', t0 + timedelta(minutes=20), approve_payload('p2-1', 'op4', 'c2', 'c2')),
        ])]
        r1 = agent_scores.compute_scores(p1_rows, now=NOW, days=30)
        r2 = agent_scores.compute_scores(p2_rows, now=NOW, days=30)
        merged = agent_scores.merge_project_scores(
            [{'project': 'p1', 'scope': 'all', 'report': r1}, {'project': 'p2', 'scope': 'own', 'report': r2}],
            now=NOW, days=30,
        )
        self.assertEqual('mixed', merged['scope'])
        alice_single = {r['actor']: r for r in r1['by_lane']}['alice']
        alice_merged = {r['actor']: r for r in merged['by_lane']}['alice']
        # Schema parity: every metric sub-block has identical keys between single and merged!
        for block in ('rounds', 'builder_findings', 'reviewer_findings', 'honest_totals', 'turnaround', 'stalls'):
            self.assertEqual(set(alice_single[block]), set(alice_merged[block]), block)
        self.assertEqual(2, alice_merged['rounds']['tasks_delivered'])
        self.assertEqual(4, alice_merged['honest_totals']['claims_held'])
        self.assertEqual(2, alice_merged['honest_totals']['claims_did_not_match'])
        self.assertEqual(1, alice_merged['honest_totals']['claims_did_not_match_by_kind']['test-claim'])
        self.assertEqual(1, alice_merged['honest_totals']['claims_did_not_match_by_kind']['citation'])
        self.assertAlmostEqual(4 / 6, alice_merged['honest_totals']['honest_rate'], places=3)

        # rescope_report_own strips other actors and rebuilds by_model strictly from own rows
        narrowed = agent_scores.rescope_report_own(r1, {'rev'})
        self.assertEqual('own', narrowed['scope'])
        self.assertNotIn('alice', json.dumps(narrowed))
        self.assertNotIn('glm-5.4', json.dumps(narrowed))

        # filter_scores supports model family prefix and pagination
        filtered = agent_scores.filter_scores(merged, model='glm', limit=1, offset=0)
        self.assertEqual(['glm-5.4'], [r['model'] for r in filtered['by_model']])

    def test_piggyback_disjoint_counts_and_http_client_cli_parsers(self):
        # Disjoint counts: 0 held + 2 refuted is valid!
        piggy = agent_scores.piggyback_assessment_payload(
            {'claims_held': 0, 'claims_refuted': 2,
             'items': [{'id': 'i1', 'text': 'false', 'claim_mismatch': 'test-claim'}]},
            't-1', 'c-1', 'alice', 'op-root-1', assessor_model='claude-opus-5-5',
        )
        self.assertEqual(0, piggy['claims_held'])
        self.assertEqual(2, piggy['claims_refuted'])
        agent_scores.validate_assessment(piggy, 't-1')
        self.assertNotEqual(agent_scores.derived_operation_id('op-root-1', 'assess'),
                            agent_scores.derived_operation_id('op-root-1', 'model'))

        import http_client
        parser = http_client._build_parser()
        ns1 = parser.parse_args(['scores', '--project', 'proj-1', '--days', 'all', '--model', 'glm-5.4'])
        self.assertEqual('scores', ns1.command)
        self.assertEqual('proj-1', ns1.project)
        self.assertEqual('all', ns1.days)
        ns2 = parser.parse_args(['score-assess', 'proj-1', 't-1', '--file', '/tmp/a.json'])
        self.assertEqual('score-assess', ns2.command)
        self.assertEqual('t-1', ns2.task)


class ProjectCase(unittest.TestCase):
    """One project directory with a tracker, its cache directory, and rows for a fold."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.project = self.root / 'projects' / 'pp'
        (self.project / '.beads').mkdir(parents=True)
        (self.project / '.beads' / 'metadata.json').write_text('{}', encoding='utf-8')
        self.cache = self.project / read_cache.CACHE_DIR

    @staticmethod
    def _lanes(count, at=None):
        at = at if at is not None else NOW - timedelta(days=1)
        return [task_row('t-%d' % idx, assignee='lane-%03d' % idx, status='closed', comments=[
            review_comment('c-%d' % idx, 'lane-%03d' % idx, at,
                           contrib_payload('t-%d' % idx, 'op-%d' % idx, COMMIT_1)),
        ]) for idx in range(count)]

    @staticmethod
    def _contribution(cid, at, lane='agent_glm'):
        return task_row(cid, assignee=lane, status='closed', comments=[
            review_comment(cid + '-c', lane, at, contrib_payload(cid, 'op-' + cid, COMMIT_1))])

    def _generation(self):
        return mock.patch.object(read_cache, 'project_generation', return_value='a' * 32)


class ReviewR2Pins(ProjectCase):
    """The pins of the Slice 1 review (r2). Each one fails on r1's code."""

    def test_whole_reports_are_merged_before_paging_kills_truncated_totals(self):
        # Item 3: a per-project page of 100 merged as if it were the whole report loses the 101st lane.
        report = agent_scores.compute_scores(self._lanes(101), now=NOW, days=30)
        self.assertEqual(101, len(report['by_lane']))
        page = agent_scores.filter_scores(report, lane=None, model=None, limit=100, offset=0)
        merged_page = agent_scores.merge_project_scores(
            [{'project': 'pp', 'scope': 'all', 'report': page}], now=NOW, days=30, limit=50, offset=100)
        self.assertEqual((100, []), (merged_page['pagination']['total_lanes'],
                                     [r['actor'] for r in merged_page['by_lane']]))

        # A whole report keeps every lane, pair and model; the merged roll-up pages the merged lists.
        whole = agent_scores.filter_scores(report, lane=None, model=None, full=True)
        self.assertEqual((101, 101, 1), (len(whole['by_lane']), len(whole['by_lane_model']), len(whole['by_model'])))
        self.assertEqual({'limit': None, 'offset': 0, 'total_lanes': 101, 'total_lane_models': 101,
                          'total_models': 1, 'truncated': False}, whole['pagination'])
        merged = agent_scores.merge_project_scores([{'project': 'pp', 'scope': 'all', 'report': whole}],
                                                   now=NOW, days=30, limit=50, offset=100)
        self.assertEqual(101, merged['pagination']['total_lanes'])
        self.assertEqual(101, merged['pagination']['total_lane_models'])
        self.assertEqual(['lane-100'], [r['actor'] for r in merged['by_lane']])
        self.assertEqual(1, merged['by_lane'][0]['rounds']['tasks_delivered'])
        found = agent_scores.merge_project_scores([{'project': 'pp', 'scope': 'all', 'report': whole}],
                                                  now=NOW, days=30, lane='lane-100')
        self.assertEqual(['lane-100'], [r['actor'] for r in found['by_lane']])
        self.assertEqual(1, found['pagination']['total_lanes'])
        # A whole report still filters by lane and model.
        one = agent_scores.filter_scores(report, lane='lane-100', model=None, full=True)
        self.assertEqual(['lane-100'], [r['actor'] for r in one['by_lane']])
        self.assertEqual(['lane-100'], [r['actor'] for r in one['by_lane_model']])
        self.assertEqual(['unspecified'], [r['model'] for r in one['by_model']])

    def test_a_dated_clear_ends_a_model_and_earlier_records_keep_theirs(self):
        # Item 4: clearing a model records WHEN, so an undeclared contribution between the clear and
        # the next model is the unspecified bucket, and the records before the clear keep their model.
        import http_auth
        first = {'model': 'glm-5.4', 'normalized_model': 'glm-5.4', 'harness': 'claude-code',
                 'first_seen_at': '2026-12-01T00:00:00Z'}
        agent = {'id': 'agent_glm', 'actor': 'agent_glm', 'tool': 'claude-code', 'model': 'glm-5.4',
                 'model_first_seen_at': '2026-12-01T00:00:00Z', 'model_history': [dict(first)]}
        http_auth.Service._apply_agent_model(agent, None, '2026-12-03T00:00:00Z')
        clear = {'model': None, 'normalized_model': None, 'harness': 'claude-code',
                 'first_seen_at': '2026-12-03T00:00:00Z', 'cleared': True}
        self.assertEqual([first, clear], agent['model_history'])
        self.assertIsNone(agent['model'])
        self.assertIsNone(agent['model_first_seen_at'])
        # Clearing an already cleared agent adds nothing.
        http_auth.Service._apply_agent_model(agent, None, '2026-12-03T01:00:00Z')
        self.assertEqual([first, clear], agent['model_history'])
        # A model set after the clear is a new first-seen date, not the old one.
        http_auth.Service._apply_agent_model(agent, 'glm-5.4', '2026-12-05T00:00:00Z')
        self.assertEqual('glm-5.4', agent['model'])
        self.assertEqual('2026-12-05T00:00:00Z', agent['model_first_seen_at'])
        self.assertEqual([first, clear, dict(first, first_seen_at='2026-12-05T00:00:00Z')], agent['model_history'])

        def at(day):
            return datetime(2026, 12, day, tzinfo=timezone.utc)

        rows = [self._contribution('before', at(2)), self._contribution('during', at(4)),
                self._contribution('after', at(6))]
        res = agent_scores.compute_scores(rows, now=NOW, days=30, authority_state={'agents': {'agent_glm': agent}})
        pairs = {(r['actor'], r['model']): r for r in res['by_lane_model']}
        self.assertEqual({('agent_glm', 'glm-5.4'), ('agent_glm', 'unspecified')}, set(pairs))
        self.assertEqual(2, pairs[('agent_glm', 'glm-5.4')]['rounds']['tasks_delivered'])
        self.assertEqual(1, pairs[('agent_glm', 'unspecified')]['rounds']['tasks_delivered'])
        self.assertEqual(1, pairs[('agent_glm', 'unspecified')]['model_sources']['agent-history'])
        self.assertEqual('2026-12-03', pairs[('agent_glm', 'unspecified')]['model_first_seen_date'])
        self.assertEqual(3, res['by_lane'][0]['rounds']['tasks_delivered'])
        # An agent left cleared: a later undeclared contribution is unspecified by the dated clear.
        left = dict(agent, model=None, model_first_seen_at=None, model_history=agent['model_history'][:2])
        late = agent_scores.compute_scores([self._contribution('late', at(9))], now=NOW, days=30,
                                           authority_state={'agents': {'agent_glm': left}})
        self.assertEqual([('agent_glm', 'unspecified')], [(r['actor'], r['model']) for r in late['by_lane_model']])
        self.assertEqual(1, late['by_lane_model'][0]['model_sources']['agent-history'])
        # An agent that never had a model: the unspecified bucket, by today's registry (rule 3).
        never = agent_scores.compute_scores([self._contribution('never', at(9))], now=NOW, days=30,
                                            authority_state={'agents': {'agent_glm': dict(left, model_history=[])}})
        self.assertEqual(1, never['by_lane_model'][0]['model_sources']['unspecified'])

    @NO_PINNED_CACHE
    def test_the_cache_expires_by_time_alone_and_on_a_membership_change(self):
        # Item 5: in a one-day window a 23 h old delivery counts; two hours later it does not.
        delivery = NOW - timedelta(hours=23)
        rows = [self._contribution('t-1', delivery, lane='lane-a')]
        run = FakeRun(rows)
        agent = {'id': 'agent_x', 'actor': 'agent_x', 'tool': 'claude-code', 'model': 'glm-5.4',
                 'model_first_seen_at': '2026-12-01T00:00:00Z', 'model_history': [], 'last_seen_at': iso(NOW)}
        state = {'users': {'usr_a': {'id': 'usr_a', 'superuser': False}, 'usr_v': {'id': 'usr_v', 'superuser': False}},
                 'sessions': {'sess_v': {'user_id': 'usr_v', 'last_used': iso(NOW)}},
                 'credentials': {'cred_1': {'last_used': iso(NOW)}},
                 'agents': {'agent_x': agent},
                 'memberships': {'pp': {'usr_a': 'owner', 'usr_v': 'viewer'}},
                 'coordinators': {}, 'audit': []}

        def read(now, authority):
            return agent_scores.cached_project_scores(self.root, self.project, run, now=now, days=1,
                                                      authority_state=authority)

        with self._generation():
            first = read(NOW, state)
            self.assertEqual(1, first['by_lane'][0]['rounds']['tasks_delivered'])
            self.assertFalse(first['coverage']['cache_hit'])
            soon = read(NOW + timedelta(seconds=30), state)
            self.assertTrue(soon['coverage']['cache_hit'])
            self.assertEqual(1, soon['by_lane'][0]['rounds']['tasks_delivered'])
            later = read(NOW + timedelta(hours=2), state)
            self.assertFalse(later['coverage']['cache_hit'])
            self.assertEqual(0, later['by_lane'][0]['rounds']['tasks_delivered'])
            # A clock that moved backwards past the computed moment is a miss too.
            self.assertFalse(read(NOW, state)['coverage']['cache_hit'])
            self.assertEqual(3, run.exports)
            # The stamps every request rewrites are inputs of no score: the file is reused.
            stamped = json.loads(json.dumps(state))
            self.assertTrue(read(NOW, stamped)['coverage']['cache_hit'])
            stamped['sessions']['sess_v']['last_used'] = iso(NOW + timedelta(seconds=1))
            stamped['credentials']['cred_1']['last_used'] = iso(NOW + timedelta(seconds=1))
            stamped['agents']['agent_x']['last_seen_at'] = iso(NOW + timedelta(seconds=1))
            stamped['audit'].append({'at': iso(NOW)})
            self.assertTrue(read(NOW, stamped)['coverage']['cache_hit'])
            # A membership change without a tracker change is a miss.
            no_viewer = json.loads(json.dumps(stamped))
            no_viewer['memberships']['pp'].pop('usr_v')
            changed = read(NOW, no_viewer)
            self.assertFalse(changed['coverage']['cache_hit'])
            self.assertTrue(read(NOW, no_viewer)['coverage']['cache_hit'])
            self.assertEqual(4, run.exports)

    def test_the_fold_stops_at_its_deadline_and_caches_nothing(self):
        # Item 6: a read that runs out of its budget stops folding, and a stopped fold is never
        # cached. The budget clock is injected (r3, review item 4): a spent budget is refused on
        # the next look whatever the real clock's ticks are.
        rows = self._lanes(200)
        self.assertEqual(200, len(agent_scores.compute_scores(rows, now=NOW, days=30)['by_lane']))
        with mock.patch.object(time, 'monotonic', StepClock()):
            with self.assertRaises(agent_scores.ScoresBudgetExceeded):
                agent_scores.compute_scores(rows, now=NOW, days=30, deadline=1000.0)
        run = FakeRun(rows)
        with self._generation(), mock.patch.object(time, 'monotonic', StepClock()):
            with self.assertRaises(agent_scores.ScoresBudgetExceeded):
                agent_scores.cached_project_scores(self.root, self.project, run, now=NOW, days=30, budget_seconds=-1)
            self.assertEqual([], list(self.cache.iterdir()) if self.cache.exists() else [])
            whole = agent_scores.cached_project_scores(self.root, self.project, run, now=NOW, days=30,
                                                       budget_seconds=30)
            self.assertEqual(200, len(whole['by_lane']))

    @NO_PINNED_CACHE
    def test_a_cache_directory_swapped_after_its_check_is_never_used(self):
        # The name check and the atomic rename guard different operations: whatever is opened after
        # the check must be the directory that was checked, and every later step must use that
        # directory and not the name again.
        outside = self.root / 'outside'
        poison = agent_scores.compute_scores([], now=NOW, days=30)
        poison['by_lane'] = [{'actor': 'poisoned-lane'}]
        context = agent_scores._context_key(None, None, None, self.project.name)
        payload = agent_scores._cache_bytes(poison, 'a' * 32, 30, context=context)
        for swap in ('symlink', 'directory'):
            outside.mkdir()
            (outside / agent_scores.CACHE_FILE).write_bytes(payload)
            self.cache.mkdir(parents=True)
            moved = self.project / ('moved-' + swap)
            real_lstat, real_path_lstat = os.lstat, Path.lstat
            swapped = []

            def swap_after_check(path):
                # The first no-follow look at the cache name is the check; the name changes right after it.
                if not swapped and str(path) == str(self.cache):
                    swapped.append(True)
                    os.rename(str(self.cache), str(moved))
                    if swap == 'symlink':
                        os.symlink(str(outside), str(self.cache))
                    else:
                        os.rename(str(outside), str(self.cache))

            def racing_lstat(path, *args, **kwargs):
                info = real_lstat(path, *args, **kwargs)
                swap_after_check(path)
                return info

            def racing_path_lstat(path):
                info = real_path_lstat(path)
                swap_after_check(path)
                return info

            run = FakeRun(self._lanes(1))
            with self._generation(), mock.patch.object(os, 'lstat', racing_lstat), \
                    mock.patch.object(Path, 'lstat', racing_path_lstat):
                res = agent_scores.cached_project_scores(self.root, self.project, run, now=NOW, days=30)
            self.assertEqual([True], swapped)
            self.assertNotIn('poisoned-lane', json.dumps(res))
            self.assertEqual(['lane-000'], [r['actor'] for r in res['by_lane']])
            # Nothing was served from or written to the directory that took the name.
            used = outside if swap == 'symlink' else self.cache
            self.assertEqual([agent_scores.CACHE_FILE], sorted(p.name for p in used.iterdir()))
            self.assertEqual(payload, (used / agent_scores.CACHE_FILE).read_bytes())
            self.assertEqual(1, run.exports)
            shutil.rmtree(str(moved), ignore_errors=True)
            if swap == 'symlink':
                os.unlink(str(self.cache))
            shutil.rmtree(str(self.cache), ignore_errors=True)
            shutil.rmtree(str(outside), ignore_errors=True)


class ReviewR3Pins(ProjectCase):
    """The pins of the Slice 1 r2 review (r3). Each one fails on r2's code."""

    def test_one_deadline_covers_materialization_and_the_fold(self):
        # Review item 4: ONE absolute deadline for a read, started before anything is materialized
        # and checked before anything is accepted or cached. The clock is StepClock (one look per
        # check), moved by hand where the work happens. Every part holds whether or not this
        # platform keeps a score cache.
        run = FakeRun(self._lanes(5))
        with self._generation():
            # (a) Materialization alone outlives the budget: the fold is not started, nothing is cached.
            clock, loads = StepClock(), []

            def slow_load():
                loads.append(True)
                clock.advance(16.0)
                return run.rows
            with mock.patch.object(time, 'monotonic', clock):
                with self.assertRaises(agent_scores.ScoresBudgetExceeded):
                    agent_scores.cached_project_scores(self.root, self.project, run, now=NOW, days=30,
                                                       rows_loader=slow_load, budget_seconds=15)
            self.assertEqual([True], loads)
            self.assertFalse(self.cache.exists())
            # (b) A fold whose last task ended past the deadline: the look before that task still
            # passed, so the fold must be refused by the look after it (on r2 it was answered
            # and cached). One second per look; the deadline (1001 + 7.5) falls between the
            # fifth task's look (1008) and the fold's last look (1009).
            late = StepClock(step=1.0)
            with mock.patch.object(time, 'monotonic', late):
                with self.assertRaises(agent_scores.ScoresBudgetExceeded):
                    agent_scores.cached_project_scores(self.root, self.project, run, now=NOW, days=30,
                                                       budget_seconds=7.5)
            self.assertEqual((1009.0, 1), (late.now, run.exports))
            self.assertFalse(self.cache.exists())
            # (c) The fold finished in time but the answer did not: its serialization for the
            # cache ran past the budget (r4, review item 2: the budget is asked after the final
            # processing, so the late answer is refused; on r3 it stood) and nothing is cached.
            shutil.rmtree(str(self.cache), ignore_errors=True)
            late_write, real_bytes = StepClock(), agent_scores._cache_bytes

            def slow_bytes(*args, **kwargs):
                late_write.advance(16.0)
                return real_bytes(*args, **kwargs)
            with mock.patch.object(time, 'monotonic', late_write), \
                    mock.patch.object(agent_scores, '_cache_bytes', slow_bytes):
                with self.assertRaises(agent_scores.ScoresBudgetExceeded):
                    agent_scores.cached_project_scores(self.root, self.project, run, now=NOW, days=30,
                                                       budget_seconds=15)
            self.assertEqual(1016.0, late_write.now)
            self.assertFalse(self.cache.exists())

    @NO_PINNED_CACHE
    def test_a_cache_hit_is_refused_once_its_read_outlived_the_budget(self):
        # Review item 4 (the cache): a hit is not served once the read of it outlived the budget
        # (on r2 the hit branch answered with no look at the clock). A read within its budget is
        # answered and cached first.
        run = FakeRun(self._lanes(5))
        with self._generation():
            warm = agent_scores.cached_project_scores(self.root, self.project, run, now=NOW, days=30)
            self.assertFalse(warm['coverage']['cache_hit'])
            self.assertEqual(1, run.exports)
            hit = agent_scores.cached_project_scores(self.root, self.project, run, now=NOW, days=30)
            self.assertTrue(hit['coverage']['cache_hit'])
            self.assertEqual(1, run.exports)  # the hit exported nothing
            slow_hit, real_read_at = StepClock(), read_cache.read_at

            def slow_read_at(dir_fd, name):
                slow_hit.advance(16.0)
                return real_read_at(dir_fd, name)
            with mock.patch.object(time, 'monotonic', slow_hit), \
                    mock.patch.object(read_cache, 'read_at', slow_read_at):
                with self.assertRaises(agent_scores.ScoresBudgetExceeded):
                    agent_scores.cached_project_scores(self.root, self.project, run, now=NOW, days=30,
                                                       budget_seconds=15)

    def test_the_fold_checks_its_deadline_before_its_first_task_and_after_its_last(self):
        # On r2 the fold looked at the clock only before each task: an empty project past its
        # deadline was answered, and so was a fold whose last task ran past it.
        late = StepClock(step=1.0)
        with mock.patch.object(time, 'monotonic', late):
            with self.assertRaises(agent_scores.ScoresBudgetExceeded):
                agent_scores.compute_scores([], now=NOW, days=30, deadline=1000.5)
        self.assertEqual(1001.0, late.now)
        rows = self._lanes(5)
        late = StepClock(step=1.0)
        with mock.patch.object(time, 'monotonic', late):
            with self.assertRaises(agent_scores.ScoresBudgetExceeded):
                agent_scores.compute_scores(rows, now=NOW, days=30, deadline=1006.5)
        self.assertEqual(1007.0, late.now)
        # The same fold with one more tick of budget answers. (Since r4 the fold looks once more,
        # after the report is built: every look of it is paid for here.)
        with mock.patch.object(time, 'monotonic', StepClock(step=1.0)):
            whole = agent_scores.compute_scores(rows, now=NOW, days=30, deadline=1008.5)
        self.assertEqual(5, len(whole['by_lane']))

    def test_the_own_rescope_narrows_whole_rows_and_never_pages_again(self):
        # Review item 3: the own rescope used to hand the narrowed rows to the pager with the
        # page's own limit and offset again. It narrows and leaves the paging to the caller.
        report = agent_scores.compute_scores(self._lanes(4), now=NOW, days=30)
        page = agent_scores.filter_scores(report, limit=2, offset=2)
        self.assertEqual(['lane-002', 'lane-003'], [r['actor'] for r in page['by_lane']])
        narrowed = agent_scores.rescope_report_own(page, {'lane-002'})
        self.assertEqual('own', narrowed['scope'])
        self.assertEqual(['lane-002'], [r['actor'] for r in narrowed['by_lane']])
        self.assertEqual(['lane-002'], [r['actor'] for r in narrowed['by_lane_model']])
        self.assertNotIn('lane-003', json.dumps(narrowed))
        self.assertEqual({'limit': None, 'offset': 0, 'total_lanes': 1, 'total_lane_models': 1,
                          'total_models': 1, 'truncated': False}, narrowed['pagination'])
        # A whole report comes out whole, with the totals of the rows that are left.
        whole = agent_scores.rescope_report_own(agent_scores.filter_scores(report, full=True),
                                                {'lane-000', 'lane-003'})
        self.assertEqual(['lane-000', 'lane-003'], [r['actor'] for r in whole['by_lane']])
        self.assertEqual({'limit': None, 'offset': 0, 'total_lanes': 2, 'total_lane_models': 2,
                          'total_models': 1, 'truncated': False}, whole['pagination'])

    def test_the_cache_is_disabled_where_the_directory_cannot_be_pinned(self):
        # Review SHOULD: without directory descriptors a cache read or write would go through
        # the name after a separate check, so the cache is not used there at all: every read is
        # computed fresh and nothing is written.
        run = FakeRun(self._lanes(3))
        with self._generation(), mock.patch.object(read_cache, 'pin_cache_directory',
                                                   return_value=(None, 'unsupported')):
            first = agent_scores.cached_project_scores(self.root, self.project, run, now=NOW, days=30)
            second = agent_scores.cached_project_scores(self.root, self.project, run, now=NOW, days=30)
        self.assertEqual([False, False], [first['coverage']['cache_hit'], second['coverage']['cache_hit']])
        self.assertEqual(['lane-000', 'lane-001', 'lane-002'], [r['actor'] for r in second['by_lane']])
        self.assertEqual(2, run.exports)
        self.assertFalse(self.cache.exists())


class ReviewR4Pins(ProjectCase):
    """The pins of the Slice 1 r3 review (r4). Each one fails on r3's code: the budget is asked
    once the report was built and just before a cache entry takes the name."""

    def test_the_fold_refuses_a_report_built_past_its_deadline(self):
        # Review item 2: on r3 the last look was taken before the nudges were scored and the
        # rows built, so a report that was ready at second 16 was answered as done by 15.
        rows = self._lanes(5)
        for part in ('_score_nudges', '_lane_row'):
            clock, real, spent = StepClock(), getattr(agent_scores, part), []

            def slow(*args, _real=real, _clock=clock, _spent=spent, **kwargs):
                if not _spent:            # its first call runs past the deadline
                    _spent.append(True)
                    _clock.advance(16.0)
                return _real(*args, **kwargs)
            with mock.patch.object(time, 'monotonic', clock), mock.patch.object(agent_scores, part, slow):
                with self.assertRaises(agent_scores.ScoresBudgetExceeded):
                    agent_scores.compute_scores(rows, now=NOW, days=30, deadline=1015.0)
            self.assertEqual(1016.0, clock.now, part)
        # The same fold, its final processing done in time, answers.
        with mock.patch.object(time, 'monotonic', StepClock()):
            whole = agent_scores.compute_scores(rows, now=NOW, days=30, deadline=1015.0)
        self.assertEqual(5, len(whole['by_lane']))

    @NO_PINNED_CACHE
    def test_a_cache_write_finishing_past_the_deadline_is_not_renamed_into_place(self):
        # Review item 2: the writer checked the clock before the temporary file was written,
        # never before the rename (on r3 a write that finished at second 16 was renamed into
        # place, and the next read hit it). The answer stands (the fold was done in time); the
        # cache does not.
        run = FakeRun(self._lanes(5))
        with self._generation():
            late_write, real_write, seen = StepClock(), os.write, []

            def slow_write(fd, data):
                seen.append(True)
                late_write.advance(16.0)
                return real_write(fd, data)
            with mock.patch.object(time, 'monotonic', late_write), mock.patch.object(os, 'write', slow_write):
                fresh = agent_scores.cached_project_scores(self.root, self.project, run, now=NOW, days=30,
                                                           budget_seconds=15)
            self.assertEqual([True], seen)
            self.assertEqual(5, len(fresh['by_lane']))
            self.assertFalse(fresh['coverage']['cache_hit'])
            # Nothing is left in the cache directory: neither the entry nor the temporary file ...
            self.assertEqual([], sorted(p.name for p in self.cache.iterdir()))
            # ... so the next read computes its answer again.
            again = agent_scores.cached_project_scores(self.root, self.project, run, now=NOW, days=30)
            self.assertFalse(again['coverage']['cache_hit'])
            self.assertEqual((2, 5), (run.exports, len(again['by_lane'])))
            # Within the deadline the same write takes the name.
            hit = agent_scores.cached_project_scores(self.root, self.project, run, now=NOW, days=30)
            self.assertTrue(hit['coverage']['cache_hit'])
            self.assertEqual([agent_scores.CACHE_FILE], sorted(p.name for p in self.cache.iterdir()))


if __name__ == '__main__':
    unittest.main()
