"""Slice 1 tests for server-computed waits, silent lanes, and daily metrics (kittrial-5bb.598).

Covers all Slice 1 adversarial cases from design-598-r2b.md §7.2 (#1-#12, #14, #18-#25, #30, #33)
plus review-598r2b.md Conditions 1, 2, and 6. Every test passes an explicit ``now=`` and never
compares a hard-coded date against the real wall clock.
"""
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import briefing as b
import lane_state
import lanes
import review_workflow as rw
import sessions
import waits
import work
from requirements import canonical_bytes

PROJECT = 'kittrial'
BASE_NOW = datetime(2026, 11, 23, 12, 0, 0, tzinfo=timezone.utc)


def actor_id(seed):
    return 'session-' + str(uuid.uuid5(uuid.NAMESPACE_URL, seed))


LANE_A = actor_id('lane-a')
LANE_B = actor_id('lane-b')
COORD = actor_id('coord-1')
REVIEWER = actor_id('rev-1')
OTHER = actor_id('other-1')
OWNER_HUMAN = actor_id('owner-james')


def iso(dt):
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace('+00:00', 'Z')


def make_registry(entries, owners=None, runs=None):
    records = {}
    for name, act in entries:
        rid = str(uuid.uuid5(uuid.NAMESPACE_URL, name + '|' + act))
        records[rid] = {'request_id': rid, 'actor': act, 'name': name,
                        'created_at': iso(BASE_NOW - timedelta(days=5))}
    reg = {'schema_version': 1, 'records': records}
    if owners is not None:
        reg['owners'] = dict(owners)
    if runs is not None:
        reg['runs'] = dict(runs)
    return reg


def make_comment(cid, text, author, when):
    return {'id': cid, 'text': text, 'author': author, 'created_at': iso(when) if isinstance(when, datetime) else when}


def make_task(task_id, assignee, comments=None, status='in_progress', labels=None,
              created_at=None, updated_at=None, closed_at=None):
    created = created_at or (BASE_NOW - timedelta(hours=10))
    updated = updated_at or created
    row = {
        'id': task_id,
        'title': 'Task ' + task_id,
        'issue_type': 'task',
        'status': status,
        'assignee': assignee,
        'description': 'Intent',
        'acceptance_criteria': 'Acceptance',
        'labels': list(labels or []),
        'priority': 2,
        'created_by': assignee or COORD,
        'created_at': iso(created) if isinstance(created, datetime) else created,
        'updated_at': iso(updated) if isinstance(updated, datetime) else updated,
        'dependencies': [],
        'comments': list(comments or []),
    }
    if closed_at is not None:
        row['closed_at'] = iso(closed_at) if isinstance(closed_at, datetime) else closed_at
    return row


def add_checkpoint(row, cid, when, author=None, previous=None, with_provenance=False, **changes):
    snap = b.snapshot([row], PROJECT, row['id'])
    payload = {
        'schema_version': 1,
        'task': row['id'],
        'previous': previous,
        'activity_cursor': b.activity_cursor(snap),
        'source_commit': '',
        'branch': '',
        'intent': 'intent',
        'acceptance': 'acceptance',
        'summary': 'summary',
        'next_action': 'continue work',
        'open_items': [],
        'resolved': [],
    }
    payload.update(changes)
    if with_provenance:
        payload, _ = b.fit_provenance(payload, snap['entry_digests'])
    who = author if author is not None else row['assignee']
    row['comments'].append(make_comment(cid, b.PREFIX + canonical_bytes(payload).decode(), who, when))
    return payload


def add_lane_state(row, cid, checkpoint_id, when, author=None, **changes):
    payload = {
        'schema_version': 1,
        'task': row['id'],
        'checkpoint': checkpoint_id,
        'state': 'waiting-on-coordinator',
        'waiting_on': 'coordinator',
    }
    payload.update(changes)
    who = author if author is not None else row['assignee']
    row['comments'].append(make_comment(cid, lane_state.PREFIX + canonical_bytes(payload).decode(), who, when))
    return payload


def add_review_record(row, cid, when, author, payload):
    body = rw.PREFIX + canonical_bytes(payload).decode()
    row['comments'].append(make_comment(cid, body, author, when))


def add_contribution(row, cid, when, author=None, op_id='op-c1'):
    who = author if author is not None else row['assignee']
    add_review_record(row, cid, when, who, {
        'schema_version': 1,
        'operation': 'contribute',
        'operation_id': op_id,
        'task': row['id'],
        'previous': None,
        'supersedes': None,
        'follows': None,
        'repository': 'https://example.org/repo.git',
        'commit': '1' * 40,
        'base_commit': '2' * 40,
        'delivery': {'kind': 'bundle', 'path': '/tmp/x.bundle', 'sha256': '3' * 64},
        'summary': 'delivered',
    })


def default_reg():
    return make_registry(
        [('lane-a', LANE_A), ('lane-b', LANE_B), ('coord', COORD), ('rev', REVIEWER), ('james', OWNER_HUMAN)],
        owners={
            LANE_A: 'lane:agyneon',
            LANE_B: 'lane:agyargon',
            COORD: 'person:coord',
            OWNER_HUMAN: 'person:james',
        },
    )


class WaitAnswerTests(unittest.TestCase):
    """Tests #1, #2, #3, #4, #20c (including Condition 1)."""

    def test_answer_by_wrong_actor_does_not_clear_wait(self):
        t0 = BASE_NOW - timedelta(hours=5)
        row = make_task('t-1', LANE_A, created_at=t0)
        add_checkpoint(row, 'cp1', t0)
        add_lane_state(row, 'ls1', 'cp1', t0, state='waiting-on-coordinator', waiting_on='coordinator')
        row['comments'].append(make_comment('c-other', 'VERIFIED', OTHER, t0 + timedelta(hours=1)))
        res = waits.compute_waits([row], now=BASE_NOW, project=PROJECT, registry=default_reg(), operators=[COORD])
        self.assertEqual(len(res['waits']), 1)
        self.assertEqual(res['waits'][0]['task'], 't-1')

    def test_holders_own_comment_never_answers_wait(self):
        t0 = BASE_NOW - timedelta(hours=5)
        row = make_task('t-2', LANE_A, created_at=t0)
        add_checkpoint(row, 'cp1', t0)
        add_lane_state(row, 'ls1', 'cp1', t0, state='waiting-on-coordinator', waiting_on='coordinator')
        row['comments'].append(make_comment('c-own', 'VERIFIED', LANE_A, t0 + timedelta(hours=1)))
        # Even if holder were listed as operator, same_activity_actor excludes own comment.
        res = waits.compute_waits([row], now=BASE_NOW, project=PROJECT, registry=default_reg(), operators=[COORD, LANE_A])
        self.assertEqual(len(res['waits']), 1)

    def test_answer_before_checkpoint_does_not_clear_wait(self):
        t0 = BASE_NOW - timedelta(hours=5)
        row = make_task('t-3', LANE_A, created_at=t0 - timedelta(hours=1))
        row['comments'].append(make_comment('c-prior', 'VERIFIED', COORD, t0 - timedelta(minutes=30)))
        add_checkpoint(row, 'cp1', t0)
        add_lane_state(row, 'ls1', 'cp1', t0, state='waiting-on-coordinator', waiting_on='coordinator')
        res = waits.compute_waits([row], now=BASE_NOW, project=PROJECT, registry=default_reg(), operators=[COORD])
        self.assertEqual(len(res['waits']), 1)

    def test_coordinator_comment_on_other_task_does_not_clear_wait(self):
        t0 = BASE_NOW - timedelta(hours=5)
        row_a = make_task('t-a', LANE_A, created_at=t0)
        add_checkpoint(row_a, 'cp1', t0)
        add_lane_state(row_a, 'ls1', 'cp1', t0, state='waiting-on-coordinator', waiting_on='coordinator')
        row_b = make_task('t-b', LANE_B, created_at=t0)
        row_b['comments'].append(make_comment('c-b', 'VERIFIED', COORD, t0 + timedelta(hours=1)))
        res = waits.compute_waits([row_a, row_b], now=BASE_NOW, project=PROJECT, registry=default_reg(), operators=[COORD])
        self.assertEqual([w['task'] for w in res['waits']], ['t-a'])

    def test_acknowledgement_does_not_answer_wait_while_verdict_does(self):
        """#20c + Condition 1: case-insensitive header & first ': ' anchor."""
        # Non-verdicts (must stay open)
        non_verdicts = [
            'received',
            'under review',
            'CI started',
            'Coordinator: received r2; for .511: VERIFIED earlier',
            'Coordinator:received r2; for .511: VERIFIED earlier',
            'Coordinator received r2; for .511: VERIFIED earlier',
            'Coordinator, 2026-11-23 00:52Z received r2 - for .511: VERIFIED',
            'Coordinator, received: REVISE requested by Fable earlier',
            'Coordinator: received r1; see .511 VERIFIED',
            'Kittrial coordinator, 2026-11-23 05:16Z: Slice 0 received (f4f8d602). Not a verdict yet.',
            'Coordinator: VERIFICATION pending',
            'Coordinator: APPROVEDX not a token',
            'Coordinator: APPROVE_LATER',
        ]
        # Verdicts (must close the wait)
        verdicts = [
            'Kittrial coordinator, 2026-11-23 00:52Z: REVISE',
            'VERIFIED',
            'VERIFIED WITH CONDITIONS. Build Slice 0.',
            'Coordinator, 2026-11-22 22:35Z: **VERIFIED** plan',
            'Coordinator, 2026-11-23T00:52:05Z: APPROVED',
            'Coordinator (2026-11-23 00:52Z): REQUEST CHANGES on Slice 0',
            'PM: ANSWER — use option B',
            'REVISE, design round 3, delta only.',
            'Reviewer: APPROVED',
        ]
        t0 = BASE_NOW - timedelta(hours=5)
        for idx, text in enumerate(non_verdicts):
            with self.subTest(non_verdict=text):
                self.assertFalse(waits.is_verdict_body(text))
                row = make_task('t-nv-%d' % idx, LANE_A, created_at=t0)
                add_checkpoint(row, 'cp1', t0)
                add_lane_state(row, 'ls1', 'cp1', t0, state='waiting-on-coordinator', waiting_on='coordinator')
                row['comments'].append(make_comment('c1', text, COORD, t0 + timedelta(minutes=30)))
                res = waits.compute_waits([row], now=BASE_NOW, project=PROJECT, registry=default_reg(), operators=[COORD])
                self.assertEqual(len(res['waits']), 1, 'ack wrongly closed wait: %r' % text)
        for idx, text in enumerate(verdicts):
            with self.subTest(verdict=text):
                self.assertTrue(waits.is_verdict_body(text))
                row = make_task('t-v-%d' % idx, LANE_A, created_at=t0)
                add_checkpoint(row, 'cp1', t0)
                add_lane_state(row, 'ls1', 'cp1', t0, state='waiting-on-coordinator', waiting_on='coordinator')
                row['comments'].append(make_comment('c1', text, COORD, t0 + timedelta(minutes=30)))
                res = waits.compute_waits([row], now=BASE_NOW, project=PROJECT, registry=default_reg(), operators=[COORD])
                self.assertEqual(res['waits'], [], 'verdict failed to close wait: %r' % text)


class WaitStatusTests(unittest.TestCase):
    """Tests #5, #6, #7, #12, unassigned tasks."""

    def test_open_status_task_with_lane_state_produces_wait(self):
        t0 = BASE_NOW - timedelta(hours=6)
        row = make_task('t-open', LANE_A, status='open', created_at=t0)
        add_checkpoint(row, 'cp1', t0)
        add_lane_state(row, 'ls1', 'cp1', t0, state='waiting-on-coordinator', waiting_on='coordinator')
        out = waits.read([row], COORD, default_reg(), ['--on-me'], now=BASE_NOW, operators=[COORD], project=PROJECT)
        self.assertEqual([w['task'] for w in out['items']], ['t-open'])
        self.assertTrue(out['items'][0]['overdue'])

    def test_blocked_task_keeps_open_wait(self):
        t0 = BASE_NOW - timedelta(hours=6)
        row = make_task('t-blk', LANE_A, status='blocked', created_at=t0)
        add_checkpoint(row, 'cp1', t0)
        add_lane_state(row, 'ls1', 'cp1', t0, state='waiting-on-coordinator', waiting_on='coordinator')
        res = waits.compute_waits([row], now=BASE_NOW, project=PROJECT, registry=default_reg(), operators=[COORD])
        self.assertEqual(len(res['waits']), 1)
        self.assertEqual(res['waits'][0]['status'], 'blocked')

    def test_closed_task_with_stale_lane_state_produces_no_wait_or_alarm(self):
        t0 = BASE_NOW - timedelta(hours=10)
        row = make_task('t-cls', LANE_A, status='closed', created_at=t0, closed_at=t0 + timedelta(hours=6))
        add_checkpoint(row, 'cp1', t0)
        add_lane_state(row, 'ls1', 'cp1', t0, state='waiting-on-coordinator', waiting_on='coordinator')
        res = waits.compute_waits([row], now=BASE_NOW, project=PROJECT, registry=default_reg(), operators=[COORD])
        self.assertEqual(res['waits'], [])
        self.assertEqual(res['silent'], [])
        metrics = waits.compute_daily_metrics([row], now=BASE_NOW, days=7, project=PROJECT,
                                              registry=default_reg(), operators=[COORD])
        self.assertEqual(metrics['by_target'][0]['closed_unanswered']['count'], 1)

    def test_labels_and_status_cannot_hide_overdue_wait(self):
        t0 = BASE_NOW - timedelta(hours=8)
        row = make_task('t-lbl', LANE_A, status='open', labels=['ignore', 'deferred', 'paused'], created_at=t0)
        add_checkpoint(row, 'cp1', t0)
        add_lane_state(row, 'ls1', 'cp1', t0, state='waiting-on-coordinator', waiting_on='coordinator')
        res = waits.compute_waits([row], now=BASE_NOW, project=PROJECT, registry=default_reg(), operators=[COORD])
        self.assertEqual(len(res['waits']), 1)
        self.assertTrue(res['waits'][0]['overdue'])

    def test_unassigned_task_produces_no_wait(self):
        t0 = BASE_NOW - timedelta(hours=8)
        row = make_task('t-un', None, status='open', created_at=t0)
        add_checkpoint(row, 'cp1', t0, author=OTHER, next_action='coordinator review')
        res = waits.compute_waits([row], now=BASE_NOW, project=PROJECT, registry=default_reg(), operators=[COORD])
        self.assertEqual(res['waits'], [])
        self.assertEqual(res['silent'], [])

    def test_standalone_holder_lane_state_without_checkpoint_chain_is_honored_and_answered_by_verdict(self):
        t0 = BASE_NOW - timedelta(hours=6)
        row = make_task('t-standalone', LANE_A, created_at=t0)
        row['comments'].append(make_comment('c-anchor', 'plain status anchor', LANE_A, t0))
        add_lane_state(row, 'ls1', 'c-anchor', t0, state='waiting-on-coordinator', waiting_on='coordinator')
        res = waits.compute_waits([row], now=BASE_NOW, project=PROJECT, registry=default_reg(), operators=[COORD])
        self.assertEqual(len(res['waits']), 1)
        self.assertEqual(res['waits'][0]['waiting_on'], 'coordinator')
        # Acknowledgement keeps it open; verdict closes it.
        row['comments'].append(make_comment('c-ack', 'received, looking', COORD, t0 + timedelta(hours=1)))
        res2 = waits.compute_waits([row], now=BASE_NOW, project=PROJECT, registry=default_reg(), operators=[COORD])
        self.assertEqual(len(res2['waits']), 1)
        row['comments'].append(make_comment('c-ver', 'Kittrial coordinator, 2026-11-23 00:52Z: VERIFIED',
                                            COORD, t0 + timedelta(hours=2)))
        res3 = waits.compute_waits([row], now=BASE_NOW, project=PROJECT, registry=default_reg(), operators=[COORD])
        self.assertEqual(res3['waits'], [])


class WaitPrecedenceAndSourceTests(unittest.TestCase):
    """Tests #8, #9, inferred decision items, and lanes.py delegation."""

    def test_newer_checkpoint_dropping_wait_clears_prior_wait(self):
        t0 = BASE_NOW - timedelta(hours=6)
        # Case 1: explicit state='working'
        row1 = make_task('t-work', LANE_A, created_at=t0)
        add_checkpoint(row1, 'cp1', t0)
        add_lane_state(row1, 'ls1', 'cp1', t0, state='waiting-on-coordinator', waiting_on='coordinator')
        add_checkpoint(row1, 'cp2', t0 + timedelta(hours=2), previous='cp1')
        add_lane_state(row1, 'ls2', 'cp2', t0 + timedelta(hours=2), state='working', waiting_on=None)
        res1 = waits.compute_waits([row1], now=BASE_NOW, project=PROJECT, registry=default_reg(), operators=[COORD])
        self.assertEqual(res1['waits'], [])

        # Case 2: Case C3 (no paired lane_state, cleared open_items, neutral next_action)
        row2 = make_task('t-c3', LANE_A, created_at=t0)
        add_checkpoint(row2, 'cp1', t0)
        add_lane_state(row2, 'ls1', 'cp1', t0, state='waiting-on-coordinator', waiting_on='coordinator')
        add_checkpoint(row2, 'cp2', t0 + timedelta(hours=2), previous='cp1', next_action='run tests locally', open_items=[])
        res2 = waits.compute_waits([row2], now=BASE_NOW, project=PROJECT, registry=default_reg(), operators=[COORD])
        self.assertEqual(res2['waits'], [])

        # Lanes board also clears stale waiting flags (gap 1 of §1.1).
        entry = lanes.held_task(row2, 't-c3', LANE_A, BASE_NOW, 1800, operators=[COORD])
        self.assertNotIn('waiting_too_long', entry['flags'])
        self.assertNotIn('expect_by_passed', entry['flags'])

    def test_plain_comment_without_checkpoint_creates_no_wait_caught_by_silent(self):
        t0 = BASE_NOW - timedelta(hours=6)
        row = make_task('t-prose', LANE_A, created_at=t0)
        row['comments'].append(make_comment('c1', 'Hey coordinator, what should I do?', LANE_A, t0))
        res = waits.compute_waits([row], now=BASE_NOW, project=PROJECT, registry=default_reg(), operators=[COORD])
        self.assertEqual(res['waits'], [])
        self.assertEqual([s['task'] for s in res['silent']], ['t-prose'])

    def test_inferred_decision_open_item_and_page_eligibility(self):
        t0 = BASE_NOW - timedelta(hours=5)
        row_dec = make_task('t-dec', LANE_A, created_at=t0)
        add_checkpoint(row_dec, 'cp1', t0, open_items=[{'id': 'd1', 'kind': 'decision', 'text': 'pick A or B', 'source': 'plan'}])
        row_blk = make_task('t-blk-only', LANE_B, created_at=t0)
        add_checkpoint(row_blk, 'cp1', t0, open_items=[{'id': 'b1', 'kind': 'blocker', 'text': 'external dep', 'source': 'ci'}],
                       next_action='continue locally')
        res = waits.compute_waits([row_dec, row_blk], now=BASE_NOW, project=PROJECT, registry=default_reg(), operators=[COORD])
        by_t = {w['task']: w for w in res['waits']}
        self.assertTrue(by_t['t-dec']['inferred'])
        self.assertTrue(by_t['t-dec']['page_eligible'])
        self.assertEqual(by_t['t-dec']['waiting_on'], 'coordinator')
        self.assertTrue(by_t['t-blk-only']['inferred'])
        self.assertFalse(by_t['t-blk-only']['page_eligible'])


class WaitClockTests(unittest.TestCase):
    """Tests #10 and #30."""

    def test_past_expect_by_flags_overdue_and_clamps_escalation_base(self):
        t0 = BASE_NOW - timedelta(hours=1)
        row = make_task('t-skew', LANE_A, created_at=t0 - timedelta(hours=1))
        add_checkpoint(row, 'cp1', t0)
        add_lane_state(row, 'ls1', 'cp1', t0, state='waiting-on-coordinator', waiting_on='coordinator',
                       expect_by=iso(t0 - timedelta(hours=2)))
        res = waits.compute_waits([row], now=BASE_NOW, project=PROJECT, registry=default_reg(), operators=[COORD])
        w = res['waits'][0]
        self.assertTrue(w['overdue'])
        self.assertTrue(w['expect_by_before_checkpoint'])
        self.assertEqual(w['escalation_base'], iso(t0))

    def test_missing_or_garbage_expect_by_defaults_to_4h(self):
        t0 = BASE_NOW - timedelta(hours=5)
        row_missing = make_task('t-miss', LANE_A, created_at=t0)
        add_checkpoint(row_missing, 'cp1', t0)
        add_lane_state(row_missing, 'ls1', 'cp1', t0, state='waiting-on-coordinator', waiting_on='coordinator')

        row_garbage = make_task('t-garb', LANE_B, created_at=t0)
        add_checkpoint(row_garbage, 'cp1', t0)
        add_lane_state(row_garbage, 'ls1', 'cp1', t0, state='waiting-on-coordinator', waiting_on='coordinator',
                       expect_by='not-a-timestamp')

        res = waits.compute_waits([row_missing, row_garbage], now=BASE_NOW, project=PROJECT,
                                  registry=default_reg(), operators=[COORD])
        by_t = {w['task']: w for w in res['waits']}
        self.assertEqual(by_t['t-miss']['expect_by'], iso(t0 + timedelta(hours=4)))
        self.assertTrue(by_t['t-miss']['expect_by_defaulted'])
        self.assertEqual(by_t['t-garb']['expect_by'], iso(t0 + timedelta(hours=4)))
        self.assertIn('expect_by_unparseable', by_t['t-garb']['warnings'])

    def test_far_future_expect_by_clamped_to_72h(self):
        t0 = BASE_NOW - timedelta(hours=1)
        row = make_task('t-far', LANE_A, created_at=t0)
        add_checkpoint(row, 'cp1', t0)
        add_lane_state(row, 'ls1', 'cp1', t0, state='waiting-on-coordinator', waiting_on='coordinator',
                       expect_by=iso(t0 + timedelta(days=365)))
        res = waits.compute_waits([row], now=BASE_NOW, project=PROJECT, registry=default_reg(), operators=[COORD])
        w = res['waits'][0]
        self.assertTrue(w['expect_by_clamped'])
        self.assertEqual(w['expect_by'], iso(t0 + timedelta(hours=72)))


class WaitAnchorAndEpisodeTests(unittest.TestCase):
    """Tests #14, #19, #20a, #20b, #21a, #21b, #21c."""

    def test_two_lanes_waiting_on_one_coordinator_oldest_first(self):
        t_old = BASE_NOW - timedelta(hours=8)
        t_new = BASE_NOW - timedelta(hours=5)
        row1 = make_task('t-new', LANE_A, created_at=t_new)
        add_checkpoint(row1, 'cp1', t_new)
        add_lane_state(row1, 'ls1', 'cp1', t_new, state='waiting-on-coordinator', waiting_on='coordinator')
        row2 = make_task('t-old', LANE_B, created_at=t_old)
        add_checkpoint(row2, 'cp1', t_old)
        add_lane_state(row2, 'ls1', 'cp1', t_old, state='waiting-on-coordinator', waiting_on='coordinator')
        res = waits.compute_waits([row1, row2], now=BASE_NOW, project=PROJECT, registry=default_reg(), operators=[COORD])
        self.assertEqual([w['task'] for w in res['waits']], ['t-old', 't-new'])

        # Answering t-old leaves t-new aging
        row2['comments'].append(make_comment('v1', 'VERIFIED', COORD, t_old + timedelta(hours=1)))
        res2 = waits.compute_waits([row1, row2], now=BASE_NOW, project=PROJECT, registry=default_reg(), operators=[COORD])
        self.assertEqual([w['task'] for w in res2['waits']], ['t-new'])

    def test_non_holder_checkpoint_does_not_clear_or_reage_wait(self):
        t0 = BASE_NOW - timedelta(hours=6)
        row = make_task('t-19', LANE_A, created_at=t0)
        add_checkpoint(row, 'cp1', t0)
        add_lane_state(row, 'ls1', 'cp1', t0, state='waiting-on-coordinator', waiting_on='coordinator',
                       expect_by=iso(t0 + timedelta(hours=2)))
        # Third-party checkpoint (by COORD or REVIEWER) with state='working' must NOT clear or re-age!
        add_checkpoint(row, 'cp2', t0 + timedelta(hours=3), author=COORD, previous='cp1', next_action='unrelated')
        add_lane_state(row, 'ls2', 'cp2', t0 + timedelta(hours=3), author=COORD, state='working', waiting_on=None)
        res = waits.compute_waits([row], now=BASE_NOW, project=PROJECT, registry=default_reg(), operators=[COORD])
        self.assertEqual(len(res['waits']), 1)
        self.assertEqual(res['waits'][0]['origin_checkpoint'], 'cp1')
        self.assertEqual(res['waits'][0]['started_at'], iso(t0))

    def test_answer_listed_out_of_native_order_is_still_found(self):
        t0 = BASE_NOW - timedelta(hours=6)
        row = make_task('t-20a', LANE_A, created_at=t0)
        add_checkpoint(row, 'cp1', t0)
        add_lane_state(row, 'ls1', 'cp1', t0, state='waiting-on-coordinator', waiting_on='coordinator')
        # Insert newer verdict at index 0 (out of native comment list order)
        row['comments'].insert(0, make_comment('c-verdict', 'VERIFIED', COORD, t0 + timedelta(hours=1)))
        res = waits.compute_waits([row], now=BASE_NOW, project=PROJECT, registry=default_reg(), operators=[COORD])
        self.assertEqual(res['waits'], [])

    def test_backdated_late_answer_seen_by_both_whose_move_and_waits(self):
        """#20b (Change 1): unincorporated backdated verdict seen by BOTH assignee_comment_pending and waits.py."""
        t0 = BASE_NOW - timedelta(hours=6)
        row = make_task('t-20b', LANE_A, created_at=t0 - timedelta(hours=2))
        add_checkpoint(row, 'cp1', t0, with_provenance=True)
        add_lane_state(row, 'ls1', 'cp1', t0, state='waiting-on-coordinator', waiting_on='coordinator')
        # Late arrival backdated BEFORE cp1, NOT in cp1's provenance digests
        row['comments'].append(make_comment('c-late', 'VERIFIED', COORD, t0 - timedelta(minutes=15)))
        auth = lambda who: who == COORD
        self.assertTrue(b.assignee_comment_pending(row, authority=auth))
        res = waits.compute_waits([row], now=BASE_NOW, project=PROJECT, registry=default_reg(), operators=[COORD])
        self.assertEqual(res['waits'], [])

    def test_recheckpointing_same_wait_every_30m_for_43h_keeps_episode_age(self):
        """#21a (MUST-2): 86 re-checkpoints keep origin started_at, ignore later expect_by, 1 metric sample."""
        t0 = BASE_NOW - timedelta(hours=43)
        row = make_task('t-43h', LANE_A, created_at=t0)
        prev = None
        for i in range(10):
            when = t0 + timedelta(hours=i * 4)
            cid = 'cp%d' % i
            add_checkpoint(row, cid, when, previous=prev)
            add_lane_state(row, 'ls%d' % i, cid, when, state='waiting-on-coordinator', waiting_on='coordinator',
                           expect_by=iso(when + timedelta(hours=4)))
            prev = cid
        res = waits.compute_waits([row], now=BASE_NOW, project=PROJECT, registry=default_reg(), operators=[COORD])
        self.assertEqual(len(res['waits']), 1)
        w = res['waits'][0]
        self.assertEqual(w['origin_checkpoint'], 'cp0')
        self.assertEqual(w['latest_checkpoint'], 'cp9')
        self.assertEqual(w['started_at'], iso(t0))
        self.assertEqual(w['age_seconds'], 43 * 3600)
        self.assertEqual(w['expect_by'], iso(t0 + timedelta(hours=4)))
        self.assertTrue(w['expect_by_extension_ignored'])

    def test_idle_stop_checkpoint_preserves_open_episode_and_started_at(self):
        """#21b (Change 3): wait -> idle-stop (state: idle) -> wait again preserves started_at & episode_id."""
        t0 = BASE_NOW - timedelta(hours=14)
        row = make_task('t-idle', LANE_A, created_at=t0)
        add_checkpoint(row, 'cp1', t0)
        add_lane_state(row, 'ls1', 'cp1', t0, state='waiting-on-coordinator', waiting_on='coordinator')
        res1 = waits.compute_waits([row], now=t0 + timedelta(hours=1), project=PROJECT, registry=default_reg(), operators=[COORD])
        eid1 = res1['waits'][0]['episode_id']

        # 12h idle-stop checkpoint with state='idle'
        add_checkpoint(row, 'cp2', t0 + timedelta(hours=12), previous='cp1')
        add_lane_state(row, 'ls2', 'cp2', t0 + timedelta(hours=12), state='idle', waiting_on=None)
        res2 = waits.compute_waits([row], now=t0 + timedelta(hours=13), project=PROJECT, registry=default_reg(), operators=[COORD])
        self.assertEqual(len(res2['waits']), 1)
        self.assertEqual(res2['waits'][0]['episode_id'], eid1)
        self.assertEqual(res2['waits'][0]['started_at'], iso(t0))

        # Resume and wait again
        add_checkpoint(row, 'cp3', t0 + timedelta(hours=13), previous='cp2')
        add_lane_state(row, 'ls3', 'cp3', t0 + timedelta(hours=13), state='waiting-on-coordinator', waiting_on='coordinator')
        res3 = waits.compute_waits([row], now=BASE_NOW, project=PROJECT, registry=default_reg(), operators=[COORD])
        self.assertEqual(res3['waits'][0]['episode_id'], eid1)
        self.assertEqual(res3['waits'][0]['started_at'], iso(t0))

    def test_alternating_waiting_on_preserves_task_wait_age_and_flags_churn(self):
        """#21c (Change 4): alternating coordinator <-> reviewer without verdict keeps started_at & target_churn=True."""
        t0 = BASE_NOW - timedelta(hours=10)
        row = make_task('t-churn', LANE_A, created_at=t0)
        add_checkpoint(row, 'cp1', t0)
        add_lane_state(row, 'ls1', 'cp1', t0, state='waiting-on-coordinator', waiting_on='coordinator')
        add_checkpoint(row, 'cp2', t0 + timedelta(hours=3), previous='cp1')
        add_lane_state(row, 'ls2', 'cp2', t0 + timedelta(hours=3), state='waiting-on-review', waiting_on='reviewer')
        add_checkpoint(row, 'cp3', t0 + timedelta(hours=6), previous='cp2')
        add_lane_state(row, 'ls3', 'cp3', t0 + timedelta(hours=6), state='waiting-on-coordinator', waiting_on='coordinator')
        res = waits.compute_waits([row], now=BASE_NOW, project=PROJECT, registry=default_reg(), operators=[COORD])
        self.assertEqual(len(res['waits']), 1)
        w = res['waits'][0]
        self.assertEqual(w['started_at'], iso(t0))
        self.assertEqual(w['origin_checkpoint'], 'cp1')
        self.assertEqual(w['target_switches'], 2)
        self.assertTrue(w['target_churn'])


class DeliveryWaitTests(unittest.TestCase):
    """Tests #22 and #23 (MUST-3, Change 5)."""

    def test_delivered_work_with_lane_state_working_and_ack_no_review_for_30h_is_overdue(self):
        """#22: pending delivery + lane_state working + coordinator 'received, reviewing' ack stays overdue!"""
        t0 = BASE_NOW - timedelta(hours=30)
        row = make_task('t-deliv', LANE_A, created_at=t0 - timedelta(hours=1))
        add_contribution(row, 'c-contrib', t0, author=LANE_A)
        add_checkpoint(row, 'cp1', t0 + timedelta(minutes=1))
        add_lane_state(row, 'ls1', 'cp1', t0 + timedelta(minutes=1), state='working', waiting_on=None)
        # Coordinator acknowledgement comment (which flips work.py:384-391 next_actor to assignee!)
        row['comments'].append(make_comment('c-ack', 'received, reviewing CI now', COORD, t0 + timedelta(hours=1)))
        res = waits.compute_waits([row], now=BASE_NOW, project=PROJECT, registry=default_reg(), operators=[COORD])
        self.assertEqual(len(res['waits']), 1)
        w = res['waits'][0]
        self.assertEqual(w['source'], 'delivery-awaiting-review')
        self.assertEqual(w['waiting_on'], 'reviewer')
        self.assertTrue(w['overdue'])
        self.assertEqual(w['age_seconds'], 30 * 3600)

    def test_named_pending_review_request_creates_wait_on_named_reviewer(self):
        """#23: named pending_review_requests targets named reviewer independent of comment_pending."""
        t0 = BASE_NOW - timedelta(hours=6)
        row = make_task('t-req', LANE_A, created_at=t0 - timedelta(hours=1))
        add_contribution(row, 'c-contrib', t0, author=LANE_A)
        add_review_record(row, 'c-req', t0 + timedelta(minutes=5), COORD, {
            'schema_version': 1,
            'operation': 'request-review',
            'operation_id': 'op-req-1',
            'task': 't-req',
            'previous': 'c-contrib',
            'contribution': 'c-contrib',
            'reviewer': REVIEWER,
            'summary': 'Please review slice 1',
        })
        row['comments'].append(make_comment('c-ack', 'received, taking a look', REVIEWER, t0 + timedelta(hours=1)))
        res = waits.compute_waits([row], now=BASE_NOW, project=PROJECT, registry=default_reg(), operators=[COORD])
        req_waits = [w for w in res['waits'] if w['source'] == 'review-request']
        self.assertEqual(len(req_waits), 1)
        self.assertEqual(req_waits[0]['waiting_on'], REVIEWER)
        self.assertTrue(req_waits[0]['overdue'])


class SilentLaneTests(unittest.TestCase):
    """Tests #18, #24, #25, and Change 6 (SSH lane_owners)."""

    def test_silent_lane_flagged_after_n_hours_while_declared_wait_is_not(self):
        t0 = BASE_NOW - timedelta(hours=6)
        row_silent = make_task('t-sil', LANE_A, created_at=t0)
        row_silent['comments'].append(make_comment('c1', 'starting work', LANE_A, t0))
        row_wait = make_task('t-wait', LANE_B, created_at=t0)
        add_checkpoint(row_wait, 'cp1', t0)
        add_lane_state(row_wait, 'ls1', 'cp1', t0, state='waiting-on-coordinator', waiting_on='coordinator')
        res = waits.compute_waits([row_silent, row_wait], now=BASE_NOW, project=PROJECT,
                                  registry=default_reg(), operators=[COORD])
        self.assertEqual([w['task'] for w in res['waits']], ['t-wait'])
        self.assertEqual([s['task'] for s in res['silent']], ['t-sil'])

    def test_label_edit_and_coordinator_comment_do_not_reset_silent_lane_clock(self):
        """#24: neither updated_at bump nor coordinator comment resets last_holder_activity_at."""
        t0 = BASE_NOW - timedelta(hours=6)
        row = make_task('t-24', LANE_A, created_at=t0, updated_at=BASE_NOW - timedelta(minutes=5))
        row['comments'].append(make_comment('c-coord', 'ping are you there?', COORD, BASE_NOW - timedelta(minutes=10)))
        res = waits.compute_waits([row], now=BASE_NOW, project=PROJECT, registry=default_reg(), operators=[COORD])
        self.assertEqual(len(res['silent']), 1)
        self.assertEqual(res['silent'][0]['age_seconds'], 6 * 3600)

    def test_open_status_held_task_goes_silent_after_n_hours(self):
        """#25: status='open' held task flags silent after N hours."""
        t0 = BASE_NOW - timedelta(hours=5)
        row = make_task('t-25', LANE_A, status='open', created_at=t0)
        res = waits.compute_waits([row], now=BASE_NOW, project=PROJECT, registry=default_reg(), operators=[COORD])
        self.assertEqual([s['task'] for s in res['silent']], ['t-25'])

    def test_ssh_lane_owners_resolves_person_for_user_role_and_silent_on_me(self):
        """Change 6: lane:* -> person:* via .escalation-config.json lane_owners, fallback to operators."""
        t0 = BASE_NOW - timedelta(hours=6)
        with tempfile.TemporaryDirectory() as tmp:
            jdir = Path(tmp) / PROJECT
            jdir.mkdir()
            (jdir / waits.ESCALATION_CONFIG_FILE).write_text(
                json.dumps({'lane_owners': {'lane:agyneon': 'person:james'}}),
                encoding='utf-8',
            )
            # 1. waiting_on='user': LANE_B (lane:agyargon) cannot answer; OWNER_HUMAN (person:james) CAN.
            row_u = make_task('t-user', LANE_A, created_at=t0)
            add_checkpoint(row_u, 'cp1', t0)
            add_lane_state(row_u, 'ls1', 'cp1', t0, state='waiting-on-user', waiting_on='user')
            row_u['comments'].append(make_comment('c-lane', 'ANSWER: ok', LANE_B, t0 + timedelta(hours=1)))
            res1 = waits.compute_waits([row_u], now=BASE_NOW, project=PROJECT, registry=default_reg(),
                                       operators=[COORD], journal=jdir)
            self.assertEqual(len(res1['waits']), 1)
            row_u['comments'].append(make_comment('c-james', 'Owner: ANSWER yes', OWNER_HUMAN, t0 + timedelta(hours=2)))
            res2 = waits.compute_waits([row_u], now=BASE_NOW, project=PROJECT, registry=default_reg(),
                                       operators=[COORD], journal=jdir)
            self.assertEqual(res2['waits'], [])

            # 2. Silent lane owned by person:james appears on OWNER_HUMAN's --on-me!
            row_s = make_task('t-sil-owner', LANE_A, created_at=t0)
            view = waits.read([row_s], OWNER_HUMAN, default_reg(), ['--on-me'], now=BASE_NOW,
                              operators=[COORD], journal=jdir, project=PROJECT)
            self.assertEqual([s['task'] for s in view['silent']], ['t-sil-owner'])

            # 3. Unmapped lane:agyargon falls back to operators.
            mapped, fell_back = waits.resolve_ssh_lane_owner(
                LANE_B, default_reg()['owners'], {'lane:agyneon': 'person:james'}, [COORD]
            )
            self.assertTrue(fell_back)
            self.assertEqual(mapped, frozenset([COORD]))

    def test_silent_lane_exact_boundary_at_n_hours(self):
        """M6 pin: silent triggers at >= N hours (exact boundary included, 1s short excluded)."""
        row_exact = make_task('t-exact', LANE_A, created_at=BASE_NOW - timedelta(hours=6))
        row_exact['comments'].append(make_comment('c1', 'working', LANE_A, BASE_NOW - timedelta(hours=4)))
        row_short = make_task('t-short', LANE_B, created_at=BASE_NOW - timedelta(hours=6))
        row_short['comments'].append(make_comment('c2', 'working', LANE_B, BASE_NOW - timedelta(hours=4) + timedelta(seconds=1)))
        res = waits.compute_waits([row_exact, row_short], now=BASE_NOW, project=PROJECT,
                                  registry=default_reg(), operators=[COORD], silent_hours=4)
        self.assertEqual([s['task'] for s in res['silent']], ['t-exact'])
        self.assertEqual(res['silent'][0]['overdue_seconds'], 0)

    def test_real_registry_run_last_heartbeat_resets_silent_clock_for_same_task_only(self):
        """SHOULD-3: silent clock reads validated registry['runs'][*]['last_heartbeat'] for this task."""
        t0 = BASE_NOW - timedelta(hours=6)
        run_id_a = str(uuid.uuid5(uuid.NAMESPACE_URL, 'run-a'))
        run_id_b = str(uuid.uuid5(uuid.NAMESPACE_URL, 'run-b'))
        reg = make_registry(
            [('agy-neon', LANE_A), ('agy-argon', LANE_B), ('coord', COORD)],
            owners={LANE_A: 'lane:agyneon', LANE_B: 'lane:agyargon', COORD: 'person:coord'},
            runs={
                run_id_a: {
                    'run_id': run_id_a,
                    'actor': LANE_A,
                    'task': 't-active-run',
                    'status': 'running',
                    'started_at': iso(t0),
                    'last_heartbeat': iso(BASE_NOW - timedelta(minutes=30)),
                    'ended_at': None,
                    'events': {},
                },
                run_id_b: {
                    'run_id': run_id_b,
                    'actor': LANE_B,
                    'task': 't-other-task',
                    'status': 'running',
                    'started_at': iso(t0),
                    'last_heartbeat': iso(BASE_NOW - timedelta(minutes=10)),
                    'ended_at': None,
                    'events': {},
                },
            },
        )
        # Must pass the real session registry validator (never a synthetic 'sessions' key).
        sessions.validate(reg)
        row_active = make_task('t-active-run', LANE_A, created_at=t0)
        row_other_task = make_task('t-silent-task', LANE_B, created_at=t0)
        res = waits.compute_waits([row_active, row_other_task], now=BASE_NOW, project=PROJECT,
                                  registry=reg, operators=[COORD])
        self.assertEqual([s['task'] for s in res['silent']], ['t-silent-task'])


class WaitRoleAndMetricTests(unittest.TestCase):
    """Tests #11, #33, read-only guarantee (S6), CLI parsing, and scope isolation."""

    def test_role_with_no_members_flagged_visible(self):
        t0 = BASE_NOW - timedelta(hours=5)
        row = make_task('t-11', LANE_A, created_at=t0)
        add_checkpoint(row, 'cp1', t0)
        add_lane_state(row, 'ls1', 'cp1', t0, state='waiting-on-coordinator', waiting_on='coordinator')
        res = waits.compute_waits([row], now=BASE_NOW, project=PROJECT, registry=default_reg(), operators=[])
        self.assertEqual(len(res['waits']), 1)
        self.assertTrue(res['waits'][0]['role_has_no_members'])

    def test_closed_unanswered_superseded_and_by_actor_metrics(self):
        """#33 (SHOULD-7): all 4 buckets + by_target and by_actor metrics."""
        t0 = BASE_NOW - timedelta(hours=6)
        # Task 1: answered after 2h by COORD
        r_ans = make_task('t-ans', LANE_A, created_at=t0)
        add_checkpoint(r_ans, 'cp1', t0)
        add_lane_state(r_ans, 'ls1', 'cp1', t0, state='waiting-on-coordinator', waiting_on='coordinator')
        r_ans['comments'].append(make_comment('v1', 'VERIFIED', COORD, t0 + timedelta(hours=2)))
        # Task 2: closed unanswered after 3h
        r_cls = make_task('t-cls', LANE_A, status='closed', created_at=t0, closed_at=t0 + timedelta(hours=3))
        add_checkpoint(r_cls, 'cp1', t0)
        add_lane_state(r_cls, 'ls1', 'cp1', t0, state='waiting-on-coordinator', waiting_on='coordinator')
        # Task 3: superseded after 1h by state='working'
        r_sup = make_task('t-sup', LANE_B, created_at=t0)
        add_checkpoint(r_sup, 'cp1', t0)
        add_lane_state(r_sup, 'ls1', 'cp1', t0, state='waiting-on-coordinator', waiting_on='coordinator')
        add_checkpoint(r_sup, 'cp2', t0 + timedelta(hours=1), previous='cp1')
        add_lane_state(r_sup, 'ls2', 'cp2', t0 + timedelta(hours=1), state='working', waiting_on=None)
        # Task 4: still open after 6h
        r_opn = make_task('t-opn', LANE_B, created_at=t0)
        add_checkpoint(r_opn, 'cp1', t0)
        add_lane_state(r_opn, 'ls1', 'cp1', t0, state='waiting-on-coordinator', waiting_on='coordinator')

        m = waits.compute_daily_metrics(
            [r_ans, r_cls, r_sup, r_opn], now=BASE_NOW, days=7, project=PROJECT,
            registry=default_reg(), operators=[COORD],
        )
        coord_row = next(x for x in m['by_target'] if x['waiting_on'] == 'coordinator')
        self.assertEqual(coord_row['answered']['count'], 1)
        self.assertEqual(coord_row['answered']['median_seconds'], 7200)
        self.assertEqual(coord_row['closed_unanswered']['count'], 1)
        self.assertEqual(coord_row['superseded']['count'], 1)
        self.assertEqual(coord_row['open_now']['open_count'], 1)
        self.assertEqual(coord_row['open_now']['open_max_seconds'], 6 * 3600)
        actor_row = next(x for x in m['by_actor'] if x['actor'] == COORD)
        self.assertEqual(actor_row['answered']['count'], 1)
        self.assertEqual(actor_row['answered']['median_seconds'], 7200)

    def test_plain_read_never_writes_escalation_ledger_and_parses_all_cli_spellings(self):
        with tempfile.TemporaryDirectory() as tmp:
            jdir = Path(tmp) / PROJECT
            jdir.mkdir()
            t0 = BASE_NOW - timedelta(hours=5)
            row = make_task('t-ro', LANE_A, created_at=t0)
            add_checkpoint(row, 'cp1', t0)
            add_lane_state(row, 'ls1', 'cp1', t0, state='waiting-on-coordinator', waiting_on='coordinator')
            # Separate and '=' option spellings
            p1 = waits.parse_args(['--role', 'coordinator', '--silent-hours', '6', '--limit', '10', '--offset', '0', '--json'])
            p2 = waits.parse_args(['--role=coordinator', '--silent-hours=6', '--limit=10', '--offset=0'])
            self.assertEqual((p1.role, p1.silent_hours, p1.limit, p1.offset),
                             (p2.role, p2.silent_hours, p2.limit, p2.offset))
            p3 = waits.parse_args(['--metrics', '--days=7'])
            self.assertTrue(p3.metrics)
            self.assertEqual(p3.days, 7)
            with self.assertRaises(ValueError):
                waits.parse_args(['--on-me', '--all'])
            with self.assertRaises(ValueError):
                waits.parse_args(['--unknown-flag'])
            # Plain read must not create .wait-escalations/
            waits.read([row], COORD, default_reg(), ['--on-me'], now=BASE_NOW, operators=[COORD], journal=jdir, project=PROJECT)
            self.assertFalse((jdir / waits.ESCALATION_LEDGER_DIR).exists())
            # Scope='own' hides other lanes
            row_b = make_task('t-b', LANE_B, created_at=t0)
            add_checkpoint(row_b, 'cp1', t0)
            add_lane_state(row_b, 'ls1', 'cp1', t0, state='waiting-on-coordinator', waiting_on='coordinator')
            own_view = waits.read([row, row_b], LANE_A, default_reg(), ['--all'], now=BASE_NOW,
                                  operators=[COORD], journal=jdir, scope='own', project=PROJECT)
            self.assertEqual([w['task'] for w in own_view['items']], ['t-ro'])

    def test_scope_own_filters_silent_rows_and_metrics(self):
        """MUST-2 (M9) + SHOULD-1: scope='own' narrows waits, silent lanes, and --metrics."""
        t0 = BASE_NOW - timedelta(hours=6)
        r_wait_a = make_task('t-wa', LANE_A, created_at=t0)
        add_checkpoint(r_wait_a, 'cp1', t0)
        add_lane_state(r_wait_a, 'ls1', 'cp1', t0, state='waiting-on-coordinator', waiting_on='coordinator')
        r_sil_a = make_task('t-sa', LANE_A, created_at=t0)
        r_ans_a = make_task('t-aa', LANE_A, created_at=t0)
        add_checkpoint(r_ans_a, 'cp1', t0)
        add_lane_state(r_ans_a, 'ls1', 'cp1', t0, state='waiting-on-coordinator', waiting_on='coordinator')
        r_ans_a['comments'].append(make_comment('va', 'VERIFIED', COORD, t0 + timedelta(hours=1)))
        r_ans_a['comments'].append(make_comment('fa', 'resumed work', LANE_A, BASE_NOW - timedelta(minutes=30)))

        r_wait_b = make_task('t-wb', LANE_B, created_at=t0)
        add_checkpoint(r_wait_b, 'cp1', t0)
        add_lane_state(r_wait_b, 'ls1', 'cp1', t0, state='waiting-on-user', waiting_on='user')
        r_sil_b = make_task('t-sb', LANE_B, created_at=t0)
        r_ans_b = make_task('t-ab', LANE_B, created_at=t0)
        add_checkpoint(r_ans_b, 'cp1', t0)
        add_lane_state(r_ans_b, 'ls1', 'cp1', t0, state='waiting-on-review', waiting_on=REVIEWER)
        r_ans_b['comments'].append(make_comment('vb', 'APPROVED', REVIEWER, t0 + timedelta(hours=2)))
        r_ans_b['comments'].append(make_comment('fb', 'resumed work', LANE_B, BASE_NOW - timedelta(minutes=30)))

        rows = [r_wait_a, r_sil_a, r_ans_a, r_wait_b, r_sil_b, r_ans_b]
        own = waits.read(rows, LANE_A, default_reg(), ['--all'], now=BASE_NOW,
                         operators=[COORD], scope='own', project=PROJECT)
        self.assertEqual([w['task'] for w in own['items']], ['t-wa'])
        self.assertEqual([s['task'] for s in own['silent']], ['t-sa'])
        self.assertEqual(own['silent_count'], 1)

        m_own = waits.read(rows, LANE_A, default_reg(), ['--metrics', '--days=7'], now=BASE_NOW,
                           operators=[COORD], scope='own', project=PROJECT)
        self.assertEqual(m_own['scope'], 'own')
        self.assertEqual({x['waiting_on'] for x in m_own['by_target']}, {'coordinator'})
        self.assertEqual({x['actor'] for x in m_own['by_actor']}, {COORD})

        m_all = waits.read(rows, COORD, default_reg(), ['--metrics', '--days=7'], now=BASE_NOW,
                           operators=[COORD], scope='all', project=PROJECT)
        self.assertEqual(m_all['scope'], 'all')
        self.assertEqual({x['waiting_on'] for x in m_all['by_target']}, {'coordinator', 'user', REVIEWER})
        self.assertEqual({x['actor'] for x in m_all['by_actor']}, {COORD, REVIEWER})

    def test_on_me_hides_silent_rows_from_non_coordinator_non_owner(self):
        """MUST-2 (M12): --on-me never shows another lane's silent row to a non-coordinator non-owner."""
        t0 = BASE_NOW - timedelta(hours=6)
        row_sil = make_task('t-sil-hidden', LANE_A, created_at=t0)
        view_other = waits.read([row_sil], OTHER, default_reg(), ['--on-me'], now=BASE_NOW,
                                operators=[COORD], project=PROJECT)
        self.assertEqual(view_other['silent'], [])
        self.assertEqual(view_other['silent_count'], 0)
        view_coord = waits.read([row_sil], COORD, default_reg(), ['--on-me'], now=BASE_NOW,
                                operators=[COORD], project=PROJECT)
        self.assertEqual([s['task'] for s in view_coord['silent']], ['t-sil-hidden'])

    @unittest.skipIf(os.name == 'nt', 'endpoint requires POSIX fcntl')
    def test_endpoint_marks_waiting_read_only_for_shared_lock(self):
        """MUST-2 (M15): endpoint classifies waiting under READ_ONLY_ACTIONS (shared lock)."""
        import endpoint
        self.assertIn('waiting', endpoint.READ_ONLY_ACTIONS)

    def test_work_execute_forwards_lanes_scope_validates_args_early(self):
        """MUST-2 (M11) + NOTE 6: work.execute forwards lanes_scope and parses args pre-export.

        kittrial-5bb.644 r3: the two reads are clocked at BASE_NOW (``waiting_now``), the rows' own
        clock, because the 14-day cut of the stale group reads the read's clock. Before, the test
        depended on the wall-clock date: it went red on 2026-12-07 06:00Z, when its waits (6 hours
        old at BASE_NOW) turned 14 days old by the wall clock. The empty stale group is pinned too."""
        t0 = BASE_NOW - timedelta(hours=6)
        r_wa = make_task('t-ex-wa', LANE_A, created_at=t0)
        add_checkpoint(r_wa, 'cp1', t0)
        add_lane_state(r_wa, 'ls1', 'cp1', t0, state='waiting-on-coordinator', waiting_on='coordinator')
        r_sa = make_task('t-ex-sa', LANE_A, created_at=t0)
        r_wb = make_task('t-ex-wb', LANE_B, created_at=t0)
        add_checkpoint(r_wb, 'cp1', t0)
        add_lane_state(r_wb, 'ls1', 'cp1', t0, state='waiting-on-coordinator', waiting_on='coordinator')
        r_sb = make_task('t-ex-sb', LANE_B, created_at=t0)
        rows = [r_wa, r_sa, r_wb, r_sb]

        with tempfile.TemporaryDirectory() as tmp:
            jdir = Path(tmp) / 'projects' / PROJECT
            jdir.mkdir(parents=True)
            with mock.patch('read_cache.cached_export_rows', return_value=rows) as mock_exp, \
                 mock.patch('record_json.classify', side_effect=lambda rs, *a, **kw: rs), \
                 mock.patch('lifecycle.host_snapshot', side_effect=lambda rs, *a, **kw: rs), \
                 mock.patch('sessions.read_registry', return_value=default_reg()):
                with self.assertRaises(ValueError):
                    work.execute(jdir, LANE_A, 'waiting', ['--bogus-flag'], {}, lambda a: '',
                                 operators=[COORD], lanes_scope='own')
                mock_exp.assert_not_called()

                res_own = work.execute(jdir, LANE_A, 'waiting', ['--all'], {}, lambda a: '',
                                       operators=[COORD], lanes_scope='own', waiting_now=BASE_NOW)
                self.assertEqual(res_own['scope'], 'own')
                self.assertEqual([w['task'] for w in res_own['items']], ['t-ex-wa'])
                self.assertEqual([s['task'] for s in res_own['silent']], ['t-ex-sa'])
                self.assertEqual((res_own['stale'], res_own['stale_count']), ([], 0))

                res_all = work.execute(jdir, COORD, 'waiting', ['--all'], {}, lambda a: '',
                                       operators=[COORD], lanes_scope='all', waiting_now=BASE_NOW)
                self.assertEqual({w['task'] for w in res_all['items']}, {'t-ex-wa', 't-ex-wb'})
                self.assertEqual({s['task'] for s in res_all['silent']}, {'t-ex-sa', 't-ex-sb'})
                self.assertEqual((res_all['stale'], res_all['stale_count']), ([], 0))

    def test_work_execute_waiting_cut_reads_the_given_clock_not_the_wall_clock(self):
        """kittrial-5bb.644 r3 (the 14-day clock bomb): ``waiting_now`` is the clock of the stale cut.

        The rows are dated against BASE_NOW. A wait 13 days old there stays under ``items`` while
        the wall clock, at any moment from BASE_NOW on, already calls it 14 days old or older; a
        wait 15 days old there is stale whatever the wall clock says. The cut must read the given
        clock, and ``computed_at`` names it."""
        fresh = BASE_NOW - timedelta(days=13)
        r_13 = make_task('t-cut-13d', LANE_A, created_at=fresh)
        add_checkpoint(r_13, 'cp1', fresh)
        add_lane_state(r_13, 'ls1', 'cp1', fresh, state='waiting-on-coordinator', waiting_on='coordinator')
        old = BASE_NOW - timedelta(days=15)
        r_15 = make_task('t-cut-15d', LANE_A, created_at=old)
        add_checkpoint(r_15, 'cp1', old)
        add_lane_state(r_15, 'ls1', 'cp1', old, state='waiting-on-coordinator', waiting_on='coordinator')
        rows = [r_13, r_15]

        with tempfile.TemporaryDirectory() as tmp:
            jdir = Path(tmp) / 'projects' / PROJECT
            jdir.mkdir(parents=True)
            with mock.patch('read_cache.cached_export_rows', return_value=rows), \
                 mock.patch('record_json.classify', side_effect=lambda rs, *a, **kw: rs), \
                 mock.patch('lifecycle.host_snapshot', side_effect=lambda rs, *a, **kw: rs), \
                 mock.patch('sessions.read_registry', return_value=default_reg()):
                res = work.execute(jdir, COORD, 'waiting', ['--all'], {}, lambda a: '',
                                   operators=[COORD], lanes_scope='all', waiting_now=BASE_NOW)
        self.assertEqual([w['task'] for w in res['items']], ['t-cut-13d'])
        self.assertEqual([w['task'] for w in res['stale']], ['t-cut-15d'])
        self.assertEqual((res['total'], res['stale_count'], res['computed_at']), (1, 1, iso(BASE_NOW)))

    def test_lanes_board_agrees_with_waits_on_clamped_and_unextended_expect_by_and_clears_verdict(self):
        """SHOULD-2 (P3, P3b) + M16: lanes.read shares effective expect_by, overdue, and verdict clearing."""
        # P3: far-future expect_by clamped to +72h; now is +80h -> overdue in BOTH waits and lanes.
        t_start = BASE_NOW - timedelta(hours=80)
        r_clamp = make_task('t-p3', LANE_A, created_at=t_start)
        add_checkpoint(r_clamp, 'cp1', t_start)
        add_lane_state(r_clamp, 'ls1', 'cp1', t_start, state='waiting-on-coordinator',
                       waiting_on='coordinator', expect_by='2027-06-01T00:00:00Z')

        # P3b: re-checkpoint tries to push expect_by +14h later -> ignored in BOTH waits and lanes.
        t_b = BASE_NOW - timedelta(hours=10)
        r_ext = make_task('t-p3b', LANE_B, created_at=t_b)
        add_checkpoint(r_ext, 'cp1', t_b)
        add_lane_state(r_ext, 'ls1', 'cp1', t_b, state='waiting-on-coordinator',
                       waiting_on='coordinator', expect_by=iso(t_b + timedelta(hours=4)))
        add_checkpoint(r_ext, 'cp2', t_b + timedelta(hours=2), previous='cp1')
        add_lane_state(r_ext, 'ls2', 'cp2', t_b + timedelta(hours=2), state='waiting-on-coordinator',
                       waiting_on='coordinator', expect_by=iso(t_b + timedelta(hours=18)))

        # M16: answered wait clears stale waiting flags on lanes.read too.
        r_ans = make_task('t-m16', OTHER, created_at=t_b)
        add_checkpoint(r_ans, 'cp1', t_b)
        add_lane_state(r_ans, 'ls1', 'cp1', t_b, state='waiting-on-coordinator',
                       waiting_on='coordinator', expect_by=iso(t_b + timedelta(hours=1)))
        r_ans['comments'].append(make_comment('v1', 'Kittrial coordinator, 2026-11-23 03:00Z: VERIFIED',
                                              COORD, t_b + timedelta(hours=2)))

        rows = [r_clamp, r_ext, r_ans]
        w_view = waits.compute_waits(rows, now=BASE_NOW, project=PROJECT, registry=default_reg(), operators=[COORD])
        w_by_task = {w['task']: w for w in w_view['waits']}
        board = lanes.read(rows, COORD, default_reg(), [], now=BASE_NOW, operators=[COORD], project=PROJECT)
        h_by_task = {h['task']: h for lane in board['items'] for h in lane['held']}

        for tid in ('t-p3', 't-p3b'):
            self.assertEqual(h_by_task[tid]['expect_by'], w_by_task[tid]['expect_by'])
            self.assertTrue(w_by_task[tid]['overdue'])
            self.assertIn('expect_by_passed', h_by_task[tid]['flags'])

        self.assertIsNone(h_by_task['t-m16']['state'])
        self.assertNotIn('waiting_too_long', h_by_task['t-m16']['flags'])
        self.assertNotIn('expect_by_passed', h_by_task['t-m16']['flags'])

        # Wait with no declared expect_by: waits.py applies the 4 h default (overdue=True),
        # while lanes.read keeps expect_by=None so idle_minutes stays the sole board threshold.
        r_no_eb = make_task('t-no-eb', LANE_A, created_at=t_b)
        add_checkpoint(r_no_eb, 'cp1', t_b)
        add_lane_state(r_no_eb, 'ls1', 'cp1', t_b, state='waiting-on-coordinator', waiting_on='coordinator')
        w_no = waits.compute_waits([r_no_eb], now=BASE_NOW, project=PROJECT, registry=default_reg(), operators=[COORD])
        self.assertTrue(w_no['waits'][0]['expect_by_defaulted'])
        self.assertTrue(w_no['waits'][0]['overdue'])
        b_wide = lanes.read([r_no_eb], COORD, default_reg(), ['--idle-minutes', '10080'],
                            now=BASE_NOW, operators=[COORD], project=PROJECT)
        h_no = next(h for lane in b_wide['items'] for h in lane['held'] if h['task'] == 't-no-eb')
        self.assertIsNone(h_no['expect_by'])
        self.assertEqual(h_no['flags'], [])

    def test_verdict_after_recheckpoint_keeps_origin_started_at_and_single_metric(self):
        """SHOULD-4 (M17): _find_checkpoint_verdict respects its before bound across re-checkpoints."""
        t0 = BASE_NOW - timedelta(hours=20)
        row = make_task('t-m17', LANE_A, created_at=t0)
        add_checkpoint(row, 'cp1', t0)
        add_lane_state(row, 'ls1', 'cp1', t0, state='waiting-on-coordinator', waiting_on='coordinator')
        add_checkpoint(row, 'cp2', t0 + timedelta(hours=10), previous='cp1')
        add_lane_state(row, 'ls2', 'cp2', t0 + timedelta(hours=10), state='waiting-on-coordinator', waiting_on='coordinator')
        row['comments'].append(make_comment('v1', 'Coordinator: VERIFIED', COORD, t0 + timedelta(hours=15)))

        res = waits.compute_waits([row], now=BASE_NOW, project=PROJECT, registry=default_reg(), operators=[COORD])
        self.assertEqual(res['waits'], [])
        answered = [e for e in res['episodes'] if e['outcome'] == 'answered']
        self.assertEqual(len(answered), 1)
        self.assertEqual(answered[0]['origin_checkpoint'], 'cp1')
        self.assertEqual(answered[0]['started_at'], t0)

        m = waits.compute_daily_metrics([row], now=BASE_NOW, days=7, project=PROJECT,
                                        registry=default_reg(), operators=[COORD])
        coord_row = next(x for x in m['by_target'] if x['waiting_on'] == 'coordinator')
        self.assertEqual(coord_row['answered']['count'], 1)
        self.assertEqual(coord_row['answered']['median_seconds'], 15 * 3600)

    def test_read_leaves_entire_journal_tree_byte_identical_and_refuses_symlinks(self):
        """SHOULD-4 (M13) + NOTE 5: journal tree is byte-identical after read; symlinks ignored."""
        def snapshot_tree(root):
            snap = []
            for p in sorted(root.rglob('*')):
                rel = p.relative_to(root).as_posix()
                if p.is_symlink():
                    snap.append((rel, 'symlink', None))
                elif p.is_dir():
                    snap.append((rel, 'dir', None))
                else:
                    snap.append((rel, 'file', hashlib.sha256(p.read_bytes()).hexdigest()))
            return snap

        with tempfile.TemporaryDirectory() as tmp:
            jdir = Path(tmp) / PROJECT
            jdir.mkdir()
            (jdir / waits.ESCALATION_CONFIG_FILE).write_text(
                json.dumps({'lane_owners': {'lane:agyneon': 'person:james'}}), encoding='utf-8'
            )
            t0 = BASE_NOW - timedelta(hours=5)
            row = make_task('t-snap', LANE_A, created_at=t0)
            add_checkpoint(row, 'cp1', t0)
            add_lane_state(row, 'ls1', 'cp1', t0, state='waiting-on-coordinator', waiting_on='coordinator')

            before = snapshot_tree(jdir)
            waits.read([row], COORD, default_reg(), ['--all'], now=BASE_NOW, operators=[COORD], journal=jdir, project=PROJECT)
            waits.read([row], COORD, default_reg(), ['--metrics', '--days=7'], now=BASE_NOW, operators=[COORD], journal=jdir, project=PROJECT)
            self.assertEqual(before, snapshot_tree(jdir))

            # Symlink refusal in load_frozen_ledger (skipped only if platform forbids symlinks).
            led_dir = jdir / waits.ESCALATION_LEDGER_DIR
            led_dir.mkdir()
            outside = Path(tmp) / 'outside.json'
            outside.write_text(json.dumps({'episode_id': 'ep-sym', 'answered_at': iso(BASE_NOW)}), encoding='utf-8')
            link = led_dir / 'ep-sym.json'
            try:
                link.symlink_to(outside)
            except OSError:
                return
            self.assertEqual(waits.load_frozen_ledger(jdir), {})


class WaitsUnreadable613Tests(unittest.TestCase):
    """kittrial-5bb.613: damaged tasks in compute_waits / waits.read / --metrics, reconciled to
    kittrial-5bb.644 H2a (D2).

    A row whose history does not parse STRICTLY is no longer dropped: it is recomputed tolerantly
    and listed - its silent lane or its wait record flagged 'waits-unreadable' with the sanitized
    reason the lanes board shows (Condition 4 parity) - and the read reports it under
    ``unreadable_tasks`` [{task, lane, actor, reason}] and ``unreadable_tasks_count``, under the
    scoping rules the dropped-row entry had. Nothing is dropped in this module (``unreadable``
    stays []): every shape here is readable tolerantly; the dropped-row entry itself stays only
    for a row whose tolerant walk raises too (test_waiting_lane_questions pins that path).
    ``task_wait_summary`` keeps raising, so the lanes board keeps flagging the row."""

    def _healthy_waiting_task(self, task_id='t-ok', holder=LANE_A):
        t0 = BASE_NOW - timedelta(hours=6)
        row = make_task(task_id, holder, created_at=t0)
        add_checkpoint(row, 'cp-ok', t0)
        add_lane_state(row, 'ls-ok', 'cp-ok', t0, state='waiting-on-coordinator', waiting_on='coordinator')
        return row

    def _corrupt_task(self, task_id, holder, bad_comment):
        t0 = BASE_NOW - timedelta(hours=5)
        row = make_task(task_id, holder, created_at=t0)
        add_checkpoint(row, 'cp-1', t0)
        add_lane_state(row, 'ls-1', 'cp-1', t0, state='working')
        row['comments'].append(bad_comment)
        return row

    def _check_reason(self, reason, expected_reason, forbidden):
        self.assertTrue(reason.isprintable(), reason)
        self.assertNotIn('\n', reason)
        self.assertLessEqual(len(reason), 240)
        if expected_reason is not None:
            self.assertEqual(reason, expected_reason)
        else:
            self.assertTrue(reason.startswith('t-4c comment x?yyy'), reason)
        if forbidden is not None:
            self.assertNotIn(forbidden, reason)

    def _check_advisory(self, res, task_id, lane, holder, reason, note=None):
        """The read-level advisory: nothing dropped, one ``unreadable_tasks`` entry for the row."""
        self.assertEqual((res['unreadable'], res['unreadable_count']), ([], 0), note)
        self.assertEqual(res['unreadable_tasks'],
                         [{'task': task_id, 'lane': lane, 'actor': holder, 'reason': reason}], note)
        self.assertEqual(res['unreadable_tasks_count'], 1, note)

    def test_neon_4a_4c_4d_and_missing_id_through_on_me_all_and_metrics(self):
        healthy = self._healthy_waiting_task('t-ok', LANE_A)
        base_all = waits.read([healthy], COORD, default_reg(), ['--all'], now=BASE_NOW, operators=[COORD], project=PROJECT)
        base_on_me = waits.read([healthy], COORD, default_reg(), ['--on-me'], now=BASE_NOW, operators=[COORD], project=PROJECT)
        base_metrics = waits.read([healthy], COORD, default_reg(), ['--metrics', '--days=7'], now=BASE_NOW, operators=[COORD], project=PROJECT)
        for baseline in (base_all, base_on_me, base_metrics):
            self.assertEqual(baseline['unreadable'], [])
            self.assertEqual(baseline['unreadable_count'], 0)
            self.assertEqual(baseline['unreadable_tasks'], [])
            self.assertEqual(baseline['unreadable_tasks_count'], 0)

        cases = [
            (
                '4A-unparseable-created-at',
                't-4a',
                {'id': 'c-bad-4a', 'author': OTHER, 'text': 'note', 'created_at': 'not-a-timestamp'},
                't-4a comment c-bad-4a: created_at is not ISO-8601',
                'not-a-timestamp',
            ),
            (
                '4C-control-chars-and-secret-raw-value',
                't-4c',
                {'id': 'x\n' + 'y' * 300, 'author': OTHER, 'text': 'note', 'created_at': 'secret\u202erawval'},
                None,
                'secret',
            ),
            (
                '4D-empty-created-at',
                't-4d-empty',
                {'id': 'c-bad-4d', 'author': OTHER, 'text': 'note', 'created_at': ''},
                't-4d-empty comment c-bad-4d: created_at is not ISO-8601',
                None,
            ),
            (
                '4D-null-created-at',
                't-4d-null',
                {'id': 'c-bad-4d-null', 'author': OTHER, 'text': 'note', 'created_at': None},
                't-4d-null comment c-bad-4d-null: created_at is not ISO-8601',
                None,
            ),
            (
                'missing-comment-id-key',
                't-noid',
                {'author': OTHER, 'text': 'note', 'created_at': iso(BASE_NOW - timedelta(hours=1))},
                't-noid: waits could not be read',
                None,
            ),
            (
                'null-comment-id',
                't-nullid',
                {'id': None, 'author': OTHER, 'text': 'note', 'created_at': iso(BASE_NOW - timedelta(hours=1))},
                't-nullid: waits could not be read',
                None,
            ),
        ]

        for label, tid, bad_comment, expected_reason, forbidden in cases:
            with self.subTest(case=label):
                corrupt = self._corrupt_task(tid, LANE_B, bad_comment)
                rows = [healthy, corrupt]

                # compute_waits lists the row - here as its flagged silent lane, since it declares
                # no wait - invents no open wait for it, and reports it under unreadable_tasks.
                comp = waits.compute_waits(rows, now=BASE_NOW, project=PROJECT, registry=default_reg(), operators=[COORD])
                self.assertNotIn(tid, comp['by_task'])
                self.assertNotIn(tid, [w['task'] for w in comp['waits']])
                self.assertNotIn(tid, [e['task'] for e in comp['episodes']])
                self.assertEqual(comp['unreadable'], [])
                self.assertEqual([(u['task'], u['lane'], u['actor']) for u in comp['unreadable_tasks']],
                                 [(tid, 'lane-b', LANE_B)])
                self.assertEqual(set(comp['unreadable_tasks'][0]), {'task', 'lane', 'actor', 'reason'})
                reason = comp['unreadable_tasks'][0]['reason']
                self._check_reason(reason, expected_reason, forbidden)
                self.assertEqual([(s['task'], s['warnings'], s['waits_unreadable_reason']) for s in comp['silent']],
                                 [(tid, ['waits-unreadable'], reason)])

                # task_wait_summary still raises ValueError so lanes.held_task keeps catching it.
                with self.assertRaises(ValueError):
                    waits.task_wait_summary(corrupt, tid, LANE_B, BASE_NOW, operators=[COORD], project=PROJECT)

                for mode, args, baseline in [
                    ('--on-me', ['--on-me'], base_on_me),
                    ('--all', ['--all'], base_all),
                    ('--metrics', ['--metrics', '--days=7'], base_metrics),
                ]:
                    res = waits.read(rows, COORD, default_reg(), args, now=BASE_NOW, operators=[COORD], project=PROJECT)
                    self._check_advisory(res, tid, 'lane-b', LANE_B, reason, (label, mode))
                    self._check_reason(res['unreadable_tasks'][0]['reason'], expected_reason, forbidden)
                    # Healthy task output is 100% unchanged; the damaged row adds only its own
                    # flagged silent lane to the list views.
                    if mode == '--metrics':
                        self.assertEqual(res['by_target'], baseline['by_target'])
                        self.assertEqual(res['by_actor'], baseline['by_actor'])
                    else:
                        self.assertEqual(res['items'], baseline['items'])
                        self.assertEqual(res['total'], baseline['total'])
                        self.assertEqual(res['overdue_count'], baseline['overdue_count'])
                        self.assertEqual(baseline['silent'], [])
                        self.assertEqual([(s['task'], s['warnings'], s['waits_unreadable_reason']) for s in res['silent']],
                                         [(tid, ['waits-unreadable'], reason)], (label, mode))

    def test_unreadable_scoping_own_on_me_all_metrics_and_roles(self):
        bad_a = self._corrupt_task('t-bad-a', LANE_A, {'id': 'ca', 'author': OTHER, 'text': 'x', 'created_at': 'bad'})
        bad_b = self._corrupt_task('t-bad-b', LANE_B, {'id': 'cb', 'author': OTHER, 'text': 'x', 'created_at': 'bad'})
        bad_closed = self._corrupt_task('t-bad-closed', LANE_A, {'id': 'cc', 'author': OTHER, 'text': 'x', 'created_at': 'bad'})
        bad_closed['status'] = 'closed'
        rows = [bad_a, bad_b, bad_closed]
        reasons = {row['id']: f"{row['id']} comment {row['comments'][-1]['id']}: created_at is not ISO-8601"
                   for row in (bad_a, bad_b, bad_closed)}

        def advisory(res, expected):
            """Nothing dropped; ``unreadable_tasks`` holds exactly ``expected`` [(task, lane, actor)]."""
            self.assertEqual((res['unreadable'], res['unreadable_count']), ([], 0))
            self.assertEqual([(u['task'], u['lane'], u['actor']) for u in res['unreadable_tasks']], expected)
            self.assertEqual(res['unreadable_tasks_count'], len(expected))
            for u in res['unreadable_tasks']:
                self.assertEqual(u['reason'], reasons[u['task']])

        reg = default_reg()
        reg['owners'][OTHER] = 'person:owner-a'
        with tempfile.TemporaryDirectory() as tmp:
            jdir = Path(tmp) / PROJECT
            jdir.mkdir()
            # Configure OTHER's principal as lane owner of LANE_A's principal.
            (jdir / waits.ESCALATION_CONFIG_FILE).write_text(
                json.dumps({'lane_owners': {reg['owners'][LANE_A]: 'person:owner-a'}}), encoding='utf-8'
            )

            # scope='own': sees only own unreadable tasks on both waiting --all and --metrics
            # (the closed row reaches --metrics only, which walks closed tasks).
            own_all = waits.read(rows, LANE_A, reg, ['--all'], now=BASE_NOW,
                                 operators=[COORD], journal=jdir, scope='own', project=PROJECT)
            advisory(own_all, [('t-bad-a', 'lane-a', LANE_A)])
            self.assertEqual([s['task'] for s in own_all['silent']], ['t-bad-a'])

            own_metrics = waits.read(rows, LANE_A, reg, ['--metrics', '--days=7'], now=BASE_NOW,
                                     operators=[COORD], journal=jdir, scope='own', project=PROJECT)
            advisory(own_metrics, [('t-bad-a', 'lane-a', LANE_A), ('t-bad-closed', 'lane-a', LANE_A)])

            # --on-me: coordinator sees all; lane owner sees owned lane; holder sees own; outsider sees [].
            # The flagged silent lanes follow the same rule.
            coord_on_me = waits.read(rows, COORD, reg, ['--on-me'], now=BASE_NOW,
                                     operators=[COORD], journal=jdir, project=PROJECT)
            advisory(coord_on_me, [('t-bad-a', 'lane-a', LANE_A), ('t-bad-b', 'lane-b', LANE_B)])

            owner_on_me = waits.read(rows, OTHER, reg, ['--on-me'], now=BASE_NOW,
                                     operators=[COORD], journal=jdir, project=PROJECT)
            advisory(owner_on_me, [('t-bad-a', 'lane-a', LANE_A)])

            holder_on_me = waits.read(rows, LANE_B, reg, ['--on-me'], now=BASE_NOW,
                                      operators=[COORD], journal=jdir, project=PROJECT)
            advisory(holder_on_me, [('t-bad-b', 'lane-b', LANE_B)])

            outsider_on_me = waits.read(rows, REVIEWER, reg, ['--on-me'], now=BASE_NOW,
                                        operators=[COORD], journal=jdir, project=PROJECT)
            advisory(outsider_on_me, [])
            for res, expected in ((coord_on_me, ['t-bad-a', 't-bad-b']), (owner_on_me, ['t-bad-a']),
                                  (holder_on_me, []), (outsider_on_me, [])):
                self.assertEqual([(s['task'], s['warnings']) for s in res['silent']],
                                 [(task, ['waits-unreadable']) for task in expected])

            # --role coordinator shows them; other roles return [].
            role_coord = waits.read(rows, COORD, reg, ['--role', 'coordinator'], now=BASE_NOW,
                                    operators=[COORD], journal=jdir, project=PROJECT)
            advisory(role_coord, [('t-bad-a', 'lane-a', LANE_A), ('t-bad-b', 'lane-b', LANE_B)])
            for other_role in ('reviewer', 'user', REVIEWER):
                res = waits.read(rows, COORD, reg, ['--role', other_role], now=BASE_NOW,
                                 operators=[COORD], journal=jdir, project=PROJECT)
                advisory(res, [])

    def test_parity_between_lanes_board_and_waiting_list(self):
        """Condition 4: identical 'waits-unreadable' flag and reason on lanes.read and waits.read.
        The board keeps the row on its declared state, flagged; the waiting list lists the row's
        silent lane flagged with the same reason and reports it under unreadable_tasks."""
        for label, tid, bad_comment in [
            ('bad-timestamp', 't-par-ts', {'id': 'c-par', 'author': OTHER, 'text': 'x', 'created_at': 'bogus-ts'}),
            ('missing-id', 't-par-noid', {'author': OTHER, 'text': 'x', 'created_at': iso(BASE_NOW - timedelta(hours=1))}),
        ]:
            with self.subTest(case=label):
                corrupt = self._corrupt_task(tid, LANE_A, bad_comment)
                board = lanes.read([corrupt], COORD, default_reg(), [], now=BASE_NOW, operators=[COORD], project=PROJECT)
                held = [h for item in board['items'] for h in item['held'] if h['task'] == tid]
                self.assertEqual(len(held), 1)
                self.assertIn('waits-unreadable', held[0]['flags'])
                reason = held[0]['waits_unreadable_reason']
                for args in (['--all'], ['--on-me']):
                    waiting_res = waits.read([corrupt], COORD, default_reg(), args, now=BASE_NOW,
                                             operators=[COORD], project=PROJECT)
                    self._check_advisory(waiting_res, tid, 'lane-a', LANE_A, reason, args)
                    self.assertEqual([(w['task'], w['warnings'], w['waits_unreadable_reason'])
                                      for group in ('items', 'stale', 'silent') for w in waiting_res[group]],
                                     [(tid, ['waits-unreadable'], reason)], args)

    def test_plan_shapes_4a_4c_4d_and_board_parity(self):
        """kittrial-5bb.613 r2 (Opus SHOULD 1) shapes, reconciled to kittrial-5bb.644: plan 4A, 4C
        and 4D beside a healthy sibling, matching lanes.read on the flag and the reason.

        4A with no checkpoint chain never builds the strict snapshot, so it is not flagged at all
        and reads as a normal delivery-awaiting-review wait. Under kittrial-5bb.644 F2 that
        reviewer-addressed wait reaches an operator-coordinator through ``--all``, ``--role
        reviewer`` or the holder's own view, no longer through ``--on-me``. 4C and 4D (a damaged
        checkpoint stamp on a waiting-on-coordinator row) keep their declared wait: listed in the
        ``stale`` group with an unparseable start, flagged, and counted nowhere as dropped."""
        reg = default_reg()
        healthy = self._healthy_waiting_task('t-healthy-plan', LANE_A)

        t4a_plain = make_task('t-plan-4a-nocp', LANE_B)
        add_contribution(t4a_plain, 'c-4a-nc-contrib', BASE_NOW - timedelta(hours=3), author=LANE_B)
        t4a_plain['comments'].append(make_comment('c-4a-nc-bad', 'malformed plain note', OTHER, '2026-13-45'))
        with self.subTest(case='plan-4a-delivery-no-checkpoint'):
            for mode in (['--all'], ['--on-me'], ['--metrics', '--days=7']):
                res = waits.read([healthy, t4a_plain], COORD, reg, mode, now=BASE_NOW, operators=[COORD], project=PROJECT)
                self.assertEqual((res['unreadable'], res['unreadable_count']), ([], 0), mode)
                self.assertEqual((res['unreadable_tasks'], res['unreadable_tasks_count']), ([], 0), mode)
            for args, expected in ((['--all'], ['t-healthy-plan', 't-plan-4a-nocp']),
                                   (['--on-me'], ['t-healthy-plan']),
                                   (['--role', 'reviewer'], ['t-plan-4a-nocp'])):
                res = waits.read([healthy, t4a_plain], COORD, reg, args, now=BASE_NOW, operators=[COORD], project=PROJECT)
                self.assertEqual(sorted(item['task'] for item in res['items']), expected, args)
                delivery = [item for item in res['items'] if item['task'] == 't-plan-4a-nocp']
                self.assertEqual([item['source'] for item in delivery],
                                 ['delivery-awaiting-review'] if delivery else [], args)
            own = waits.read([t4a_plain], LANE_B, reg, ['--json'], now=BASE_NOW, operators=[COORD],
                             project=PROJECT, scope='own')
            self.assertEqual([item['source'] for item in own['items']], ['delivery-awaiting-review'])

        # Plan 4A (delivery with holder checkpoint chain + malformed plain comment),
        # Plan 4C (waiting-on-coordinator + overdue expect_by + naive checkpoint created_at),
        # Plan 4D (waiting-on-coordinator + overdue expect_by + garbage checkpoint created_at).
        # ``where`` names the group the flagged record is listed in per view (None: the view does
        # not list the reviewer-addressed wait for an operator, F2).
        overdue_by = iso(BASE_NOW - timedelta(hours=1))
        t4a_cp = make_task('t-plan-4a', LANE_B)
        add_contribution(t4a_cp, 'c-4a-contrib', BASE_NOW - timedelta(hours=3), author=LANE_B)
        add_checkpoint(t4a_cp, 'cp-4a', BASE_NOW - timedelta(hours=2), author=LANE_B)
        add_lane_state(t4a_cp, 'ls-4a', 'cp-4a', BASE_NOW - timedelta(hours=2), author=LANE_B,
                       state='working', waiting_on=None)
        t4a_cp['comments'].append(make_comment('c-4a-bad', 'malformed plain note', OTHER, '2026-13-45'))

        t4c = make_task('t-plan-4c', LANE_B)
        add_checkpoint(t4c, 'cp-4c', '2026-11-21T10:00:00', author=LANE_B)
        add_lane_state(t4c, 'ls-4c', 'cp-4c', BASE_NOW - timedelta(hours=2), author=LANE_B,
                       state='waiting-on-coordinator', waiting_on='coordinator', expect_by=overdue_by)

        t4d = make_task('t-plan-4d', LANE_B)
        add_checkpoint(t4d, 'cp-4d', 'yesterday', author=LANE_B)
        add_lane_state(t4d, 'ls-4d', 'cp-4d', BASE_NOW - timedelta(hours=2), author=LANE_B,
                       state='waiting-on-coordinator', waiting_on='coordinator', expect_by=overdue_by)

        for label, bad, bad_cid, bad_ts, where in [
            ('plan-4a-delivery-with-checkpoint', t4a_cp, 'c-4a-bad', '2026-13-45',
             {'--all': 'items', '--on-me': None}),
            ('plan-4c-naive-checkpoint', t4c, 'cp-4c', '2026-11-21T10:00:00',
             {'--all': 'stale', '--on-me': 'stale'}),
            ('plan-4d-garbage-checkpoint', t4d, 'cp-4d', 'yesterday',
             {'--all': 'stale', '--on-me': 'stale'}),
        ]:
            with self.subTest(case=label):
                tid = bad['id']
                board = lanes.read([healthy, bad], COORD, reg, [], now=BASE_NOW, operators=[COORD], project=PROJECT)
                held = [h for item in board['items'] for h in item['held'] if h['task'] == tid]
                self.assertEqual(len(held), 1)
                expected_reason = f'{tid} comment {bad_cid}: created_at is not ISO-8601'
                self.assertIn('waits-unreadable', held[0]['flags'])
                self.assertEqual(held[0]['waits_unreadable_reason'], expected_reason)
                for mode in (['--all'], ['--on-me'], ['--metrics', '--days=7']):
                    res = waits.read([healthy, bad], COORD, reg, mode, now=BASE_NOW, operators=[COORD], project=PROJECT)
                    self._check_advisory(res, tid, 'lane-b', LANE_B, expected_reason, (label, mode))
                    self.assertNotIn(bad_ts, res['unreadable_tasks'][0]['reason'])
                    if '--metrics' in mode:
                        continue
                    group = where[mode[0]]
                    self.assertEqual([item['task'] for item in res['items']],
                                     ['t-healthy-plan'] + ([tid] if group == 'items' else []), mode)
                    flagged = [(w['task'], w['warnings'], w['waits_unreadable_reason'])
                               for g in ('items', 'stale', 'silent') for w in res[g] if w['task'] == tid]
                    self.assertEqual(flagged, [] if group is None else [(tid, ['waits-unreadable'], expected_reason)], mode)
                    if group == 'stale':
                        # The declared wait keeps its place with an unparseable start: fail-visible.
                        self.assertEqual([(w['task'], w['started_at'], w['timestamp_unparseable']) for w in res['stale']],
                                         [(tid, None, True)], mode)
                        self.assertEqual((res['stale_count'], res['stale_next_offset']), (1, None), mode)


if __name__ == '__main__':
    unittest.main()
