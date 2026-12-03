"""Unit tests for wait_snooze.py — Slice 2 (#13, #29, #31, SHOULD-1/5)."""
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import briefing
import lane_state
import reserved_comments
import wait_snooze
import waiting
import waits


def _iso(dt):
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace('+00:00', 'Z')


def _checkpoint_comment(cid, author, created_at, *, task='proj-1', previous=None,
                        summary='waiting for review', open_items=None):
    payload = {
        'schema_version': 1,
        'task': task,
        'intent': 'test',
        'summary': summary,
        'next_action': 'wait',
        'acceptance': 'verified',
        'open_items': list(open_items or ()),
        'previous': previous,
    }
    return {
        'id': cid,
        'issue_id': task,
        'author': author,
        'created_at': _iso(created_at),
        'text': 'Kind: task-checkpoint-v1\n' + json.dumps(payload, sort_keys=True, separators=(',', ':')),
    }


def _lane_state_comment(cid, author, created_at, *, task='proj-1', checkpoint, state='waiting-on-coordinator',
                        waiting_on='coordinator', expect_by=None):
    payload = {
        'schema_version': 1,
        'task': task,
        'checkpoint': checkpoint,
        'state': state,
        'waiting_on': waiting_on,
    }
    if expect_by is not None:
        payload['expect_by'] = _iso(expect_by)
    return {
        'id': cid,
        'issue_id': task,
        'author': author,
        'created_at': _iso(created_at),
        'text': 'Kind: lane-state-v1\n' + json.dumps(payload, sort_keys=True, separators=(',', ':')),
    }


def _make_waiting_row(now, *, task='proj-1', holder='lane-a', waiting_on='coordinator',
                      state='waiting-on-coordinator', hours_ago=6, expect_hours=2):
    started = now - timedelta(hours=hours_ago)
    expect = started + timedelta(hours=expect_hours)
    cp = _checkpoint_comment('cp-1', holder, started, task=task)
    ls = _lane_state_comment('ls-1', holder, started + timedelta(seconds=1), task=task,
                             checkpoint='cp-1', state=state, waiting_on=waiting_on, expect_by=expect)
    return {
        'id': task,
        'title': 'Secret title for ' + task,
        'status': 'in_progress',
        'issue_type': 'task',
        'assignee': holder,
        'created_at': _iso(started - timedelta(hours=1)),
        'updated_at': _iso(started + timedelta(seconds=1)),
        'labels': [],
        'dependencies': [],
        'comments': [cp, ls],
    }


def _authority_state(project='proj'):
    return {
        'users': {
            'usr_owner': {'id': 'usr_owner', 'display_name': 'Owner Pat', 'disabled': False},
            'usr_coord': {'id': 'usr_coord', 'display_name': 'Coord Sam', 'disabled': False},
            'usr_rev': {'id': 'usr_rev', 'display_name': 'Reviewer Kai', 'disabled': False},
            'usr_contrib': {'id': 'usr_contrib', 'display_name': 'Contrib Lee', 'disabled': False},
        },
        'memberships': {
            project: {
                'usr_owner': 'owner',
                'usr_coord': 'coordinator',
                'usr_rev': 'reviewer',
                'usr_contrib': 'contributor',
            },
        },
        'agents': {},
    }


class SnoozeValidationTests(unittest.TestCase):
    """Matrix #13: every snooze requires a bounded future until and single-line reason (422)."""

    def setUp(self):
        self.now = datetime(2026, 11, 24, 16, 0, 0, tzinfo=timezone.utc)
        self.tmp = tempfile.TemporaryDirectory()
        self.pdir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_snooze_without_end_time_is_refused(self):
        """Matrix #13: missing or empty `until` is refused (422), writes nothing, wait stays visible."""
        row = _make_waiting_row(self.now)
        computed = waits.compute_waits([row], now=self.now, project='proj',
                                       authority_state=_authority_state())
        wait_rec = computed['waits'][0]
        wrote = []

        for bad_body in (
            {'task': 'proj-1', 'episode_id': wait_rec['episode_id'], 'reason': 'busy today'},
            {'task': 'proj-1', 'episode_id': wait_rec['episode_id'], 'reason': 'busy', 'until': ''},
            {'task': 'proj-1', 'episode_id': wait_rec['episode_id'], 'reason': 'busy', 'until': None},
        ):
            with self.assertRaises(wait_snooze.SnoozeRefusal) as ctx:
                wait_snooze.apply(
                    bad_body, actor='usr_coord', wait_record=wait_rec, now=self.now,
                    journal=self.pdir, resolver=computed['resolver'],
                    authority_state=_authority_state(), project='proj',
                    write_comment=lambda tid, text: wrote.append((tid, text)) or 'c-1',
                )
            self.assertEqual(ctx.exception.status, 422)
        self.assertEqual(wrote, [])
        self.assertEqual(wait_snooze.load_snoozes(self.pdir), {})
        after = waits.compute_waits([row], now=self.now, project='proj',
                                    authority_state=_authority_state(),
                                    snoozes=wait_snooze.load_snoozes(self.pdir))
        self.assertEqual(len(after['waits']), 1)
        self.assertFalse(after['waits'][0]['snoozed'])

    def test_validation_rejects_past_far_future_malformed_until_bad_reason_and_unknown_fields(self):
        good_until = _iso(self.now + timedelta(hours=6))
        base = {'task': 'proj-1', 'episode_id': 'abcdef1234567890', 'reason': 'ok', 'until': good_until}
        bad_cases = [
            dict(base, until=_iso(self.now)),                             # not strictly future
            dict(base, until=_iso(self.now - timedelta(seconds=1))),      # past
            dict(base, until=_iso(self.now + timedelta(days=7, seconds=1))),  # > 7 days
            dict(base, until='2026-11-25'),                               # missing seconds & offset
            dict(base, until='2026-11-25T12:00:00'),                      # missing offset
            dict(base, reason='   '),                                     # empty
            dict(base, reason='line1\nline2'),                            # multiline
            dict(base, reason='x' * (wait_snooze.REASON_LIMIT + 1)),      # > 300 chars
            dict(base, extra='nope'),                                     # unknown field
            dict(base, schema_version=2),                                 # bad schema_version
        ]
        for body in bad_cases:
            with self.assertRaises(wait_snooze.SnoozeRefusal) as ctx:
                wait_snooze.validate_request(body, now=self.now)
            self.assertEqual(ctx.exception.status, 422, f'Expected 422 for {body!r}')

        # Exactly 7 days ahead is accepted.
        valid = wait_snooze.validate_request(
            dict(base, until=_iso(self.now + timedelta(days=7))), now=self.now
        )
        self.assertEqual(valid['reason'], 'ok')

    def test_cli_snooze_parser_handles_all_spellings_and_refuses_bad_flags(self):
        until = _iso(self.now + timedelta(hours=5))
        parsed1 = wait_snooze.parse_cli_snooze_args(
            ['snooze', 'proj-1', '--until', until, '--reason', 'waiting on batch', '--episode', 'ep12345678', '--json']
        )
        parsed2 = wait_snooze.parse_cli_snooze_args(
            ['snooze', 'proj-1', f'--until={until}', '--reason=waiting on batch', '--episode=ep12345678']
        )
        self.assertEqual(parsed1, parsed2)
        self.assertEqual(parsed1, {'task': 'proj-1', 'until': until, 'reason': 'waiting on batch', 'episode_id': 'ep12345678'})

        for bad_args in (
            ['snooze'],
            ['snooze', 'proj-1', '--until'],
            ['snooze', 'proj-1', '--bogus', '1'],
            ['snooze', 'proj-1', '--until', until, '--until', until],
            ['snooze', 'proj-1', 'extra-task', '--until', until],
        ):
            with self.assertRaises(wait_snooze.SnoozeRefusal) as ctx:
                wait_snooze.parse_cli_snooze_args(bad_args)
            self.assertEqual(ctx.exception.status, 422, f'Expected 422 for {bad_args!r}')

    @unittest.skipIf(os.name == 'nt', 'endpoint requires POSIX fcntl')
    def test_endpoint_waiting_lock_mode_and_service_only_wait_snooze(self):
        import endpoint
        self.assertIn('wait-snooze', endpoint.SERVICE_ONLY_ACTIONS)
        self.assertTrue(endpoint.READ_ONLY_ACTIONS['waiting'](['--on-me'], None))
        self.assertTrue(endpoint.READ_ONLY_ACTIONS['waiting'](['--metrics'], None))
        self.assertFalse(endpoint.READ_ONLY_ACTIONS['waiting'](['snooze', 'proj-1'], None))


class SnoozeAuthorityTests(unittest.TestCase):
    """Matrix #29 (SHOULD-1): anti-self-suppression, 2-renewal cap (409), auto-expiry, visibility."""

    def setUp(self):
        self.now = datetime(2026, 11, 24, 16, 0, 0, tzinfo=timezone.utc)
        self.tmp = tempfile.TemporaryDirectory()
        self.pdir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def _apply(self, row, wait_rec, computed, *, actor, until, reason, is_human_owner=False, now=None):
        now = now or self.now
        existing = wait_snooze.load_snoozes(self.pdir).get(wait_rec['episode_id'], [])
        counter = [len(row['comments'])]

        def write_comment(tid, text):
            counter[0] += 1
            cid = f'c-sn-{counter[0]}'
            row['comments'].append({
                'id': cid, 'issue_id': tid, 'author': actor,
                'created_at': _iso(now), 'text': text,
            })
            return cid

        return wait_snooze.apply(
            {'task': row['id'], 'episode_id': wait_rec['episode_id'], 'reason': reason, 'until': _iso(until)},
            actor=actor, actor_display=actor, wait_record=wait_rec, now=now,
            journal=self.pdir, existing_entries=existing, resolver=computed['resolver'],
            authority_state=_authority_state(), project='proj',
            is_human_project_owner=is_human_owner, write_comment=write_comment,
        )

    def test_waited_on_snooze_still_notifies_owner_and_third_renewal_refused(self):
        """Matrix #29: waited-on party snooze keeps suppresses_owner_notice=False; 3rd renewal -> 409."""
        auth = _authority_state()
        row = _make_waiting_row(self.now, waiting_on='coordinator')
        computed = waits.compute_waits([row], now=self.now, project='proj', authority_state=auth)
        wait_rec = computed['waits'][0]

        # 1st snooze by coordinator (who IS a member of waiting_on='coordinator'):
        r1 = self._apply(row, wait_rec, computed, actor='usr_coord',
                         until=self.now + timedelta(hours=8), reason='In release freeze')
        self.assertTrue(r1['waited_on_party'])
        self.assertFalse(r1['suppresses_owner_notice'])
        self.assertEqual(r1['snooze_count'], 1)

        # Wait stays visible on reads, carrying snooze metadata + anti-self-suppression flag.
        loaded = wait_snooze.load_snoozes(self.pdir)
        view = waits.read([row], 'usr_coord', {}, ['--all'], now=self.now + timedelta(minutes=5),
                          project='proj', authority_state=auth, snoozes=loaded)
        self.assertEqual(view['total'], 1)
        self.assertEqual(view['overdue_count'], 1)
        self.assertEqual(view['snoozed_count'], 1)
        item = view['items'][0]
        self.assertTrue(item['snoozed'])
        self.assertEqual(item['snooze_count'], 1)
        self.assertTrue(item['snooze']['waited_on_party'])
        self.assertFalse(item['snooze']['suppresses_owner_notice'])
        self.assertEqual(item['snooze']['reason'], 'In release freeze')

        # 2nd snooze succeeds.
        r2 = self._apply(row, wait_rec, computed, actor='usr_coord',
                         until=self.now + timedelta(hours=16), reason='Still in freeze',
                         now=self.now + timedelta(hours=1))
        self.assertEqual(r2['snooze_count'], 2)
        self.assertFalse(r2['suppresses_owner_notice'])

        # 3rd snooze by waited-on party (even a human owner who IS waited-on via coordinator role) -> 409!
        with self.assertRaises(wait_snooze.SnoozeRefusal) as ctx:
            self._apply(row, wait_rec, computed, actor='usr_owner',
                        until=self.now + timedelta(hours=24), reason='Third try',
                        is_human_owner=True, now=self.now + timedelta(hours=2))
        self.assertEqual(ctx.exception.status, 409)

        # Auto-expiry once clock reaches `until`: snoozed flips False, row stays visible, count stays 2.
        expired = waits.read([row], 'usr_coord', {}, ['--all'], now=self.now + timedelta(hours=16),
                             project='proj', authority_state=auth,
                             snoozes=wait_snooze.load_snoozes(self.pdir))
        self.assertEqual(expired['total'], 1)
        self.assertEqual(expired['snoozed_count'], 0)
        self.assertFalse(expired['items'][0]['snoozed'])
        self.assertIsNone(expired['items'][0]['snooze'])
        self.assertEqual(expired['items'][0]['snooze_count'], 2)

    def test_non_waited_on_human_owner_suppresses_owner_notice_and_may_renew_past_cap(self):
        """A human project owner who is NOT the waited-on actor suppresses notice and may override 3rd cap."""
        auth = _authority_state()
        row = _make_waiting_row(self.now, waiting_on='usr_rev', state='waiting-on-review')
        computed = waits.compute_waits([row], now=self.now, project='proj', authority_state=auth)
        wait_rec = computed['waits'][0]

        # 1st & 2nd snooze by usr_coord (not usr_rev) -> suppresses_owner_notice=True
        r1 = self._apply(row, wait_rec, computed, actor='usr_coord',
                         until=self.now + timedelta(hours=4), reason='Reviewer on PTO')
        self.assertFalse(r1['waited_on_party'])
        self.assertTrue(r1['suppresses_owner_notice'])
        self._apply(row, wait_rec, computed, actor='usr_coord',
                    until=self.now + timedelta(hours=8), reason='Reviewer still out',
                    now=self.now + timedelta(hours=1))

        # 3rd snooze by non-owner coordinator is refused (409).
        with self.assertRaises(wait_snooze.SnoozeRefusal) as ctx:
            self._apply(row, wait_rec, computed, actor='usr_coord',
                        until=self.now + timedelta(hours=12), reason='Coord 3rd try',
                        is_human_owner=False, now=self.now + timedelta(hours=2))
        self.assertEqual(ctx.exception.status, 409)

        # 3rd snooze by non-waited-on human project owner IS allowed (even past 2 renewals).
        r3 = self._apply(row, wait_rec, computed, actor='usr_owner',
                         until=self.now + timedelta(hours=12), reason='Owner approved extension',
                         is_human_owner=True, now=self.now + timedelta(hours=2))
        self.assertFalse(r3['waited_on_party'])
        self.assertTrue(r3['suppresses_owner_notice'])
        self.assertEqual(r3['snooze_count'], 3)

    def test_seven_day_total_span_cap_refused_and_symlink_journal_ignored(self):
        auth = _authority_state()
        row = _make_waiting_row(self.now, waiting_on='usr_rev', state='waiting-on-review')
        computed = waits.compute_waits([row], now=self.now, project='proj', authority_state=auth)
        wait_rec = computed['waits'][0]

        self._apply(row, wait_rec, computed, actor='usr_coord',
                    until=self.now + timedelta(days=5), reason='First 5 days')
        # Renewing 3 days later for another 5 days exceeds 7 days from first snooze -> 409.
        with self.assertRaises(wait_snooze.SnoozeRefusal) as ctx:
            self._apply(row, wait_rec, computed, actor='usr_coord',
                        until=self.now + timedelta(days=8), reason='Past 7d total span',
                        now=self.now + timedelta(days=3))
        self.assertEqual(ctx.exception.status, 409)

        # Raw comment without journal entry is never honoured by waits.compute_waits.
        raw_row = _make_waiting_row(self.now, task='proj-2', waiting_on='coordinator')
        raw_comp = waits.compute_waits([raw_row], now=self.now, project='proj', authority_state=auth)
        ep2 = raw_comp['waits'][0]['episode_id']
        raw_row['comments'].append({
            'id': 'c-forged', 'issue_id': 'proj-2', 'author': 'usr_coord',
            'created_at': _iso(self.now),
            'text': wait_snooze.comment_body({
                'schema_version': 1, 'task': 'proj-2', 'episode_id': ep2,
                'reason': 'forged', 'until': _iso(self.now + timedelta(hours=5)),
                'actor': 'usr_coord', 'actor_display': 'usr_coord',
                'waited_on_party': False, 'suppresses_owner_notice': True,
                'created_at': _iso(self.now),
            }),
        })
        check = waits.compute_waits([raw_row], now=self.now, project='proj', authority_state=auth,
                                    snoozes=wait_snooze.load_snoozes(self.pdir))
        self.assertFalse(check['waits'][0]['snoozed'])

    @unittest.skipIf(os.name == 'nt', 'POSIX symlink test')
    def test_symlink_snooze_dir_is_refused(self):
        with tempfile.TemporaryDirectory() as other:
            link_root = Path(self.tmp.name) / 'linked_proj'
            link_root.mkdir()
            (link_root / wait_snooze.JOURNAL_DIR).symlink_to(other)
            self.assertEqual(wait_snooze.load_snoozes(link_root), {})
            with self.assertRaises(wait_snooze.SnoozeRefusal) as ctx:
                wait_snooze.write_journal_entry(link_root, {
                    'task': 'proj-1', 'episode_id': 'abcdef1234567890',
                    'actor': 'usr_coord', 'created_at': _iso(self.now),
                }, 'c-1')
            self.assertEqual(ctx.exception.status, 422)


class LaneWakeIsolationTests(unittest.TestCase):
    """Matrix #31 (SHOULD-5): snooze & escalation comments never move wait_activity_marker or comment_pointers."""

    def setUp(self):
        self.now = datetime(2026, 11, 24, 16, 0, 0, tzinfo=timezone.utc)

    def test_escalation_and_snooze_comments_do_not_move_wait_marker(self):
        """Matrix #31: wait-snooze-v1 and wait-escalation-v1 are invisible to lane wake markers."""
        auth = _authority_state()
        row = _make_waiting_row(self.now, holder='lane-a', waiting_on='coordinator')
        computed = waits.compute_waits([row], now=self.now, project='proj', authority_state=auth)
        ep = computed['waits'][0]['episode_id']

        before_state = briefing.checkpoint_state(row, normalize=False)
        before_snap = briefing.checkpoint_snapshot([row], row, before_state)
        before_marker = briefing.wait_activity_marker(before_snap, row)
        before_ptrs = waiting.comment_pointers([row], {'proj-1'})

        snooze_text = wait_snooze.comment_body({
            'schema_version': 1, 'task': 'proj-1', 'episode_id': ep,
            'reason': 'Coordinating batch', 'until': _iso(self.now + timedelta(hours=6)),
            'actor': 'usr_coord', 'actor_display': 'Coord Sam',
            'waited_on_party': True, 'suppresses_owner_notice': False,
            'created_at': _iso(self.now),
        })
        esc_text = (
            reserved_comments.WAIT_ESCALATION_PREFIX
            + json.dumps({'schema_version': 1, 'task': 'proj-1', 'episode_id': ep,
                          'stage': 'owner-notified', 'at': _iso(self.now)}, sort_keys=True)
        )
        row['comments'].append({
            'id': 'c-sn-1', 'issue_id': 'proj-1', 'author': 'usr_coord',
            'created_at': _iso(self.now + timedelta(seconds=5)), 'text': snooze_text,
        })
        row['comments'].append({
            'id': 'c-esc-1', 'issue_id': 'proj-1', 'author': 'system:wait-escalator',
            'created_at': _iso(self.now + timedelta(seconds=10)), 'text': esc_text,
        })

        after_state = briefing.checkpoint_state(row, normalize=False)
        after_snap = briefing.checkpoint_snapshot([row], row, after_state)
        after_marker = briefing.wait_activity_marker(after_snap, row)
        after_ptrs = waiting.comment_pointers([row], {'proj-1'})

        self.assertEqual(before_marker, after_marker)
        self.assertEqual(before_ptrs, after_ptrs)
        # Neither comment answers the wait episode.
        after_waits = waits.compute_waits([row], now=self.now + timedelta(seconds=20),
                                          project='proj', authority_state=auth)
        self.assertEqual(len(after_waits['waits']), 1)

        # Both prefixes are reserved against raw comments add (and NOT in RECORD_COMMENT_FAMILIES).
        self.assertIsNotNone(reserved_comments.reserved_match(snooze_text))
        self.assertIsNotNone(reserved_comments.reserved_match(esc_text))
        self.assertNotIn('wait-snooze-v1', reserved_comments.RECORD_COMMENT_FAMILIES)
        self.assertNotIn('wait-escalation-v1', reserved_comments.RECORD_COMMENT_FAMILIES)
        self.assertTrue(reserved_comments.is_wait_meta_comment(snooze_text))
        self.assertTrue(reserved_comments.is_wait_meta_comment(esc_text))
        self.assertFalse(reserved_comments.is_wait_meta_comment('VERIFIED'))


class Slice2R8CounterexampleTests(unittest.TestCase):
    """Counterexamples from Opus + codexrev reviews of Slice 2 r7 (items 1, 3, 4, 6-12)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.pdir = Path(self.tmp.name) / 'proj'
        self.pdir.mkdir()
        self.now = datetime(2026, 11, 25, 12, 0, 0, tzinfo=timezone.utc)

    def tearDown(self):
        self.tmp.cleanup()

    def test_item1_block_capabilities_allow_waiting_reads_and_wait_snooze_and_refuse_cli_snooze(self):
        """Item 1 (canonical-routes): BLOCK_CAPABILITIES must allow waiting reads under CAP_READ
        (refusing snooze) and wait-snooze under CAP_COORDINATE."""
        import http_authority as ha
        cfg = ha.AuthorityConfig(store=str(Path(self.tmp.name) / 'state.json'))
        self.assertEqual(ha.required_capability({'action': 'waiting', 'args': ['--all']}), ha.CAP_READ)
        self.assertEqual(ha.required_capability({'action': 'waiting', 'args': ['--metrics', '--days', '14']}), ha.CAP_READ)
        self.assertIsNone(ha.required_capability({'action': 'waiting', 'args': ['snooze', 'proj-1']}))
        self.assertEqual(ha.required_capability({'action': 'wait-snooze', 'args': []}), ha.CAP_COORDINATE)

        for action, args, cap in (
            ('waiting', ['--all'], ha.CAP_READ),
            ('waiting', ['--metrics'], ha.CAP_READ),
            ('wait-snooze', [], ha.CAP_COORDINATE),
        ):
            req = {'action': action, 'project': 'proj', 'args': args,
                   'authority': {'project': 'proj', 'capability': cap}}
            self.assertIsNone(ha.block_mismatch_denial(req, cfg), (action, args, cap))

        # CAP_READ cannot authorize wait-snooze or waiting snooze
        bad_snooze = {'action': 'wait-snooze', 'project': 'proj', 'args': [],
                      'authority': {'project': 'proj', 'capability': ha.CAP_READ}}
        self.assertIsNotNone(ha.block_mismatch_denial(bad_snooze, cfg))
        bad_cli = {'action': 'waiting', 'project': 'proj', 'args': ['snooze', 'proj-1'],
                   'authority': {'project': 'proj', 'capability': ha.CAP_READ}}
        self.assertIsNotNone(ha.block_mismatch_denial(bad_cli, cfg))

    def test_item3_waited_on_party_includes_silent_lane_owner_and_waiting_lane_self(self):
        """Item 3 (waited-on-party): owner of a silent lane AND the waiting lane itself
        are both waited-on parties (suppresses_owner_notice=False, no owner-cap override)."""
        auth = {
            'memberships': {'proj': {'usr_owner_coord': 'owner', 'usr_coord': 'coordinator'}},
            'agents': {'agent_sil': {'id': 'agent_sil', 'owner': 'usr_owner_coord'}},
            'users': {
                'usr_owner_coord': {'id': 'usr_owner_coord', 'display_name': 'Owner Coord'},
                'usr_coord': {'id': 'usr_coord', 'display_name': 'Coord Sam'},
            },
        }
        # Silent lane owned by usr_owner_coord
        silent_row = {
            'id': 'proj-sil', 'title': 'Silent task', 'status': 'in_progress',
            'assignee': 'agent_sil',
            'created_at': _iso(self.now - timedelta(hours=30)),
            'updated_at': _iso(self.now - timedelta(hours=30)),
            'comments': [],
        }
        computed_sil = waits.compute_waits([silent_row], now=self.now, project='proj', authority_state=auth)
        self.assertEqual(len(computed_sil['silent']), 1)
        sil_rec = computed_sil['silent'][0]
        self.assertTrue(computed_sil['resolver'].caller_owns_lane('usr_owner_coord', 'agent_sil'))
        self.assertTrue(wait_snooze.is_waited_on_party(
            'usr_owner_coord', sil_rec, resolver=computed_sil['resolver'],
            caller_user_id='usr_owner_coord', authority_state=auth, project='proj',
        ))
        res_sil = wait_snooze.apply(
            {'task': 'proj-sil', 'episode_id': sil_rec['episode_id'],
             'reason': 'Owner investigating', 'until': _iso(self.now + timedelta(hours=4))},
            actor='usr_owner_coord', caller_user_id='usr_owner_coord', wait_record=sil_rec,
            now=self.now, journal=self.pdir, resolver=computed_sil['resolver'],
            authority_state=auth, project='proj', is_human_project_owner=True,
        )
        self.assertTrue(res_sil['waited_on_party'])
        self.assertFalse(res_sil['suppresses_owner_notice'])

        # Waiting lane itself snoozing its own waiting-on-coordinator wait
        wait_row = _make_waiting_row(self.now, task='proj-self', holder='lane-a', waiting_on='coordinator')
        computed_w = waits.compute_waits([wait_row], now=self.now, project='proj', authority_state=auth)
        w_rec = computed_w['waits'][0]
        self.assertTrue(wait_snooze.is_waited_on_party(
            'lane-a', w_rec, resolver=computed_w['resolver'], authority_state=auth, project='proj',
        ))

    def test_item4_ssh_snooze_authority_requires_operator_and_uses_verified_key_identity(self):
        """Item 4 + r9 ssh-snooze-identity: SSH snooze requires a principal-bound key, verifies
        actor binding through the ownership map, checks operator standing on that verified actor,
        and carries (actor, principal) separately."""
        try:
            import endpoint
        except ImportError:
            self.skipTest('endpoint requires POSIX fcntl')
        # Unbound key (key_principal=None) -> 403 even if --actor names a listed operator
        with self.assertRaises(wait_snooze.SnoozeRefusal) as ctx1:
            endpoint._ssh_snooze_identity(
                actor='op-1', operators={'op-1'}, key_principal=None, owners={'op-1': 'lane:op-1'},
            )
        self.assertEqual(ctx1.exception.status, 403)
        # Bound non-operator key spoofing --actor op-1 -> 403
        with self.assertRaises(wait_snooze.SnoozeRefusal) as ctx2:
            endpoint._ssh_snooze_identity(
                actor='op-1', operators={'op-1'}, key_principal='lane:worker-1',
                owners={'op-1': 'lane:op-1', 'worker-1': 'lane:worker-1'},
            )
        self.assertEqual(ctx2.exception.status, 403)
        # Bound non-operator key acting as its own registered actor -> 403
        with self.assertRaises(wait_snooze.SnoozeRefusal) as ctx3:
            endpoint._ssh_snooze_identity(
                actor='worker-1', operators={'op-1'}, key_principal='lane:worker-1',
                owners={'op-1': 'lane:op-1', 'worker-1': 'lane:worker-1'},
            )
        self.assertEqual(ctx3.exception.status, 403)
        # Bound operator key ('lane:op-1') acting as its registered actor ('op-1') -> ('op-1', 'lane:op-1')
        eff_actor, eff_principal = endpoint._ssh_snooze_identity(
            actor='op-1', operators={'op-1'}, key_principal='lane:op-1',
            owners={'op-1': 'lane:op-1'},
        )
        self.assertEqual((eff_actor, eff_principal), ('op-1', 'lane:op-1'))
        # Bound operator key acting as a sibling registered session -> ('session-op2', 'lane:op-1')
        eff_actor2, eff_principal2 = endpoint._ssh_snooze_identity(
            actor='session-op2', operators={'op-1'}, key_principal='lane:op-1',
            owners={'op-1': 'lane:op-1', 'session-op2': 'lane:op-1'},
        )
        self.assertEqual((eff_actor2, eff_principal2), ('session-op2', 'lane:op-1'))

    def test_item6_same_second_renewals_persist_distinct_and_count_audit_comments(self):
        """Item 6 (same-second-renewals): two accepted renewals in the same second produce
        two distinct files, count=2, and a 3rd renewal is refused (409)."""
        auth = _authority_state()
        row = _make_waiting_row(self.now, holder='lane-a', waiting_on='coordinator')
        computed = waits.compute_waits([row], now=self.now, project='proj', authority_state=auth)
        w = computed['waits'][0]
        body = {'task': 'proj-1', 'episode_id': w['episode_id'],
                'reason': 'Batch hold', 'until': _iso(self.now + timedelta(hours=6))}
        r1 = wait_snooze.apply(body, actor='usr_coord', caller_user_id='usr_coord',
                               wait_record=w, now=self.now, journal=self.pdir,
                               resolver=computed['resolver'], authority_state=auth, project='proj')
        r2 = wait_snooze.apply(body, actor='usr_coord', caller_user_id='usr_coord',
                               wait_record=w, now=self.now, journal=self.pdir,
                               resolver=computed['resolver'], authority_state=auth, project='proj')
        self.assertEqual(r1['snooze_count'], 1)
        self.assertEqual(r2['snooze_count'], 2)
        loaded = wait_snooze.load_snoozes(self.pdir).get(w['episode_id'], [])
        self.assertEqual(len(loaded), 2)
        with self.assertRaises(wait_snooze.SnoozeRefusal) as ctx:
            wait_snooze.apply(body, actor='usr_coord', caller_user_id='usr_coord',
                              wait_record=w, now=self.now, journal=self.pdir,
                              resolver=computed['resolver'], authority_state=auth, project='proj')
        self.assertEqual(ctx.exception.status, 409)

    def test_item7_loader_limit_surfaces_incomplete_and_fails_closed_on_renewal(self):
        """Item 7 (loader-limit): hitting MAX_JOURNAL_FILES surfaces snooze_journal_incomplete
        on reads and refuses non-override renewals instead of silently undercounting."""
        from unittest import mock
        auth = _authority_state()
        rows = [_make_waiting_row(self.now, task=f'proj-{i}', holder=f'lane-{i}', waiting_on='coordinator')
                for i in (1, 2, 3)]
        computed = waits.compute_waits(rows, now=self.now, project='proj', authority_state=auth)
        for idx, w in enumerate(computed['waits']):
            wait_snooze.apply(
                {'task': w['task'], 'episode_id': w['episode_id'],
                 'reason': f'Hold {idx}', 'until': _iso(self.now + timedelta(hours=6))},
                actor='usr_coord', caller_user_id='usr_coord', wait_record=w,
                now=self.now + timedelta(seconds=idx), journal=self.pdir,
                resolver=computed['resolver'], authority_state=auth, project='proj',
            )
        with mock.patch.object(wait_snooze, 'MAX_JOURNAL_FILES', 2):
            read_out = waits.read(rows, 'usr_coord', {'records': {}}, ['--all'],
                                  now=self.now + timedelta(minutes=1), journal=self.pdir,
                                  project='proj', authority_state=auth)
            self.assertTrue(read_out.get('snooze_journal_incomplete'))
            self.assertTrue(read_out.get('snooze_journal_warnings'))
            with self.assertRaises(wait_snooze.SnoozeRefusal) as ctx:
                wait_snooze.apply(
                    {'task': computed['waits'][0]['task'],
                     'episode_id': computed['waits'][0]['episode_id'],
                     'reason': 'Another', 'until': _iso(self.now + timedelta(hours=8))},
                    actor='usr_coord', caller_user_id='usr_coord', wait_record=computed['waits'][0],
                    now=self.now + timedelta(minutes=2), journal=self.pdir,
                    resolver=computed['resolver'], authority_state=auth, project='proj',
                )
            self.assertIn(ctx.exception.status, (409, 503))

    def test_item8_partial_write_reports_uncertain_with_comment_id_and_reconciles_on_retry(self):
        """Item 8 (honest-failure): rename failure after audit comment raises SnoozeUncertain(503)
        naming comment_id (never 'Nothing was written'), and retry with same request_id reconciles."""
        from unittest import mock
        auth = _authority_state()
        row = _make_waiting_row(self.now, holder='lane-a', waiting_on='coordinator')
        computed = waits.compute_waits([row], now=self.now, project='proj', authority_state=auth)
        w = computed['waits'][0]
        written_comments = []

        def fake_write_comment(tid, text):
            cid = 'c-audit-%d' % (len(written_comments) + 1)
            written_comments.append({
                'id': cid, 'issue_id': tid, 'author': 'usr_coord',
                'created_at': _iso(self.now), 'text': text,
            })
            row['comments'].append(written_comments[-1])
            return cid

        body = {'task': 'proj-1', 'episode_id': w['episode_id'],
                'reason': 'Batch hold', 'until': _iso(self.now + timedelta(hours=6)),
                'request_id': 'req-partial-001'}
        with mock.patch('os.replace', side_effect=OSError('simulated disk full')):
            with self.assertRaises(wait_snooze.SnoozeUncertain) as ctx:
                wait_snooze.apply(
                    body, actor='usr_coord', caller_user_id='usr_coord', wait_record=w,
                    now=self.now, journal=self.pdir, resolver=computed['resolver'],
                    authority_state=auth, project='proj', write_comment=fake_write_comment,
                    task_comments=row['comments'],
                )
        self.assertEqual(ctx.exception.status, 503)
        self.assertIn('c-audit-1', str(ctx.exception))
        self.assertNotIn('Nothing was written', str(ctx.exception))
        self.assertEqual(len(written_comments), 1)
        self.assertEqual(wait_snooze.load_snoozes(self.pdir), {})

        # Retry with the same request_id reconciles from the audit comment without writing a 2nd comment
        reconciled = wait_snooze.apply(
            body, actor='usr_coord', caller_user_id='usr_coord', wait_record=w,
            now=self.now + timedelta(seconds=5), journal=self.pdir,
            resolver=computed['resolver'], authority_state=auth, project='proj',
            write_comment=fake_write_comment, task_comments=row['comments'],
        )
        self.assertEqual(len(written_comments), 1)
        self.assertEqual(reconciled['comment_id'], 'c-audit-1')
        self.assertTrue(reconciled.get('reconciled'))
        self.assertEqual(reconciled['snooze_count'], 1)
        self.assertEqual(len(wait_snooze.load_snoozes(self.pdir).get(w['episode_id'], [])), 1)

    def test_item9_cli_request_id_parsed_and_idempotent_retry_does_not_spend_renewal(self):
        """Item 9 (request-id): CLI --request-id is accepted in both spellings and replays idempotently."""
        u = _iso(self.now + timedelta(hours=6))
        p1 = wait_snooze.parse_cli_snooze_args(
            ['snooze', 'proj-1', '--until', u, '--reason', 'Hold', '--request-id', 'rid-abc-1'])
        self.assertEqual(p1['request_id'], 'rid-abc-1')
        p2 = wait_snooze.parse_cli_snooze_args(
            ['snooze', 'proj-1', f'--until={u}', '--reason=Hold', '--request-id=rid-abc-2'])
        self.assertEqual(p2['request_id'], 'rid-abc-2')

        auth = _authority_state()
        row = _make_waiting_row(self.now, holder='lane-a', waiting_on='coordinator')
        computed = waits.compute_waits([row], now=self.now, project='proj', authority_state=auth)
        w = computed['waits'][0]
        calls = []
        def write_c(tid, text):
            calls.append(text)
            return 'c-%d' % len(calls)
        body = {'task': 'proj-1', 'episode_id': w['episode_id'],
                'reason': 'Hold', 'until': u, 'request_id': 'rid-abc-1'}
        first = wait_snooze.apply(body, actor='usr_coord', caller_user_id='usr_coord',
                                  wait_record=w, now=self.now, journal=self.pdir,
                                  resolver=computed['resolver'], authority_state=auth,
                                  project='proj', write_comment=write_c)
        second = wait_snooze.apply(body, actor='usr_coord', caller_user_id='usr_coord',
                                   wait_record=w, now=self.now + timedelta(seconds=10), journal=self.pdir,
                                   resolver=computed['resolver'], authority_state=auth,
                                   project='proj', write_comment=write_c)
        self.assertEqual(len(calls), 1)
        self.assertEqual(first['comment_id'], second['comment_id'])
        self.assertEqual(second['snooze_count'], 1)
        self.assertTrue(second.get('replayed'))

        # Different payload with same request_id -> 409 conflict
        with self.assertRaises(wait_snooze.SnoozeRefusal) as ctx:
            wait_snooze.apply(dict(body, reason='Different reason'), actor='usr_coord',
                              caller_user_id='usr_coord', wait_record=w,
                              now=self.now + timedelta(seconds=20), journal=self.pdir,
                              resolver=computed['resolver'], authority_state=auth, project='proj')
        self.assertEqual(ctx.exception.status, 409)

    @unittest.skipIf(os.name == 'nt', 'POSIX file mode & O_NOFOLLOW test')
    def test_item10_store_io_creates_0600_files_without_post_chmod_and_0700_dir(self):
        """Item 10 (store-io): journal dir created 0700 and files created 0600 at open time
        (never relying on post-write os.chmod)."""
        from unittest import mock
        import stat
        auth = _authority_state()
        row = _make_waiting_row(self.now, holder='lane-a', waiting_on='coordinator')
        computed = waits.compute_waits([row], now=self.now, project='proj', authority_state=auth)
        w = computed['waits'][0]
        with mock.patch('os.chmod', side_effect=AssertionError('must not rely on post-write chmod')):
            wait_snooze.apply(
                {'task': 'proj-1', 'episode_id': w['episode_id'],
                 'reason': 'Secure mode', 'until': _iso(self.now + timedelta(hours=6))},
                actor='usr_coord', caller_user_id='usr_coord', wait_record=w,
                now=self.now, journal=self.pdir, resolver=computed['resolver'],
                authority_state=auth, project='proj',
            )
        jdir = self.pdir / wait_snooze.JOURNAL_DIR
        self.assertEqual(stat.S_IMODE(jdir.stat().st_mode), 0o700)
        files = list(jdir.glob('*.json'))
        self.assertEqual(len(files), 1)
        self.assertEqual(stat.S_IMODE(files[0].stat().st_mode), 0o600)

    def test_item11_damaged_journal_history_surfaced_and_blocks_non_override_renewal(self):
        """Item 11 (damaged-history): truncated/corrupt journal file is surfaced to operators
        and prevents silently resetting the renewal cap."""
        auth = _authority_state()
        row = _make_waiting_row(self.now, holder='lane-a', waiting_on='coordinator')
        computed = waits.compute_waits([row], now=self.now, project='proj', authority_state=auth)
        w = computed['waits'][0]
        jdir = self.pdir / wait_snooze.JOURNAL_DIR
        jdir.mkdir(exist_ok=True)
        (jdir / 'corrupt-entry.json').write_text('{truncated', encoding='utf-8')
        read_out = waits.read([row], 'usr_coord', {'records': {}}, ['--all'],
                              now=self.now, journal=self.pdir, project='proj', authority_state=auth)
        self.assertIn('corrupt-entry.json', read_out.get('snooze_journal_damaged') or [])
        self.assertTrue(read_out.get('snooze_journal_warnings'))
        with self.assertRaises(wait_snooze.SnoozeRefusal) as ctx:
            wait_snooze.apply(
                {'task': 'proj-1', 'episode_id': w['episode_id'],
                 'reason': 'Should not bypass cap', 'until': _iso(self.now + timedelta(hours=6))},
                actor='usr_coord', caller_user_id='usr_coord', wait_record=w,
                now=self.now, journal=self.pdir, resolver=computed['resolver'],
                authority_state=auth, project='proj',
            )
        self.assertIn(ctx.exception.status, (409, 503))

    def test_item12_shortened_snooze_is_authoritative_and_never_resurrects_earlier_until(self):
        """Item 12 (shortening): shortening 18:00 -> 13:00 makes 13:00 authoritative;
        reading at 14:00 must show expired (None), NOT the old 18:00 snooze."""
        auth = _authority_state()
        row = _make_waiting_row(self.now, holder='lane-a', waiting_on='coordinator')
        computed = waits.compute_waits([row], now=self.now, project='proj', authority_state=auth)
        w = computed['waits'][0]
        t_1200 = self.now
        t_1205 = self.now + timedelta(minutes=5)
        t_1230 = self.now + timedelta(minutes=30)
        t_1300 = self.now + timedelta(hours=1)
        t_1400 = self.now + timedelta(hours=2)
        t_1800 = self.now + timedelta(hours=6)

        wait_snooze.apply(
            {'task': 'proj-1', 'episode_id': w['episode_id'],
             'reason': 'Long hold', 'until': _iso(t_1800)},
            actor='usr_coord', caller_user_id='usr_coord', wait_record=w,
            now=t_1200, journal=self.pdir, resolver=computed['resolver'],
            authority_state=auth, project='proj',
        )
        wait_snooze.apply(
            {'task': 'proj-1', 'episode_id': w['episode_id'],
             'reason': 'Shortened hold', 'until': _iso(t_1300)},
            actor='usr_coord', caller_user_id='usr_coord', wait_record=w,
            now=t_1205, journal=self.pdir, resolver=computed['resolver'],
            authority_state=auth, project='proj',
        )
        entries = wait_snooze.load_snoozes(self.pdir)[w['episode_id']]
        at_1230, cnt_1230 = wait_snooze.active_snooze(entries, now=t_1230)
        self.assertIsNotNone(at_1230)
        self.assertEqual(at_1230['until'], _iso(t_1300))
        self.assertEqual(cnt_1230, 2)

        at_1400, cnt_1400 = wait_snooze.active_snooze(entries, now=t_1400)
        self.assertIsNone(at_1400, 'shortened snooze must not resurrect earlier 18:00 until')
        self.assertEqual(cnt_1400, 2)


class Slice2R9CounterexampleTests(unittest.TestCase):
    """Fail-on-r8 counterexamples for all r9 MUST & required SHOULD items (01a22705-0395)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.pdir = Path(self.tmp.name) / 'proj'
        self.pdir.mkdir()
        self.now = datetime(2026, 11, 24, 12, 0, 0, tzinfo=timezone.utc)

    def tearDown(self):
        self.tmp.cleanup()

    def test_r9_item1_ssh_bound_identity_party_check_and_project_only_read_scope(self):
        """MUST 1 (ssh-snooze-identity): bound 'lane:...' operator works, unbound/project-only
        refused 403, party check receives (actor, principal) separately, project-only key reads 'own'."""
        try:
            import endpoint
        except ImportError:
            self.skipTest('endpoint requires POSIX fcntl')
        owners = {'coord-1': 'lane:coord-1', 'session-c2': 'lane:coord-1', 'worker-1': 'lane:worker-1'}
        # Project-only key (key_projects set, key_principal None) MUST read 'own', never 'all'
        self.assertEqual(
            'own',
            endpoint.lanes_scope_for('coord-1', {'coord-1'}, None, owners, key_projects=frozenset({'proj'})),
        )
        # Host route (both None) keeps 'all'
        self.assertEqual(
            'all',
            endpoint.lanes_scope_for('coord-1', {'coord-1'}, None, owners, key_projects=None),
        )
        # Unbound key naming listed operator refused 403
        with self.assertRaises(wait_snooze.SnoozeRefusal) as ctx_unbound:
            endpoint._ssh_snooze_identity('coord-1', {'coord-1'}, None, owners)
        self.assertEqual(ctx_unbound.exception.status, 403)
        # Bound key with realistic 'lane:coord-1' principal succeeds for both 'coord-1' and sibling session
        a1, p1 = endpoint._ssh_snooze_identity('coord-1', {'coord-1'}, 'lane:coord-1', owners)
        self.assertEqual((a1, p1), ('coord-1', 'lane:coord-1'))
        a2, p2 = endpoint._ssh_snooze_identity('session-c2', {'coord-1'}, 'lane:coord-1', owners)
        self.assertEqual((a2, p2), ('session-c2', 'lane:coord-1'))
        # Party check with separate verified actor & principal recognizes waited-on coordinator AND same-principal lane
        row_coord = _make_waiting_row(self.now, task='proj-c1', holder='worker-1', waiting_on='coordinator')
        row_named = _make_waiting_row(self.now, task='proj-c2', holder='worker-1', waiting_on='coord-1')
        row_self = _make_waiting_row(self.now, task='proj-c3', holder='coord-1', waiting_on='other-reviewer')
        reg = {'records': {}, 'owners': owners}
        computed = waits.compute_waits(
            [row_coord, row_named, row_self], now=self.now, project='proj',
            registry=reg, operators=['coord-1'],
        )
        by_t = {w['task']: w for w in computed['waits']}
        for tid in ('proj-c1', 'proj-c2', 'proj-c3'):
            self.assertTrue(
                wait_snooze.is_waited_on_party(
                    a2, by_t[tid], resolver=computed['resolver'], caller_principal=p2, project='proj',
                ),
                f'expected waited_on_party=True for sibling session {a2} ({p2}) on {tid}',
            )

    def test_r9_item2_audit_comment_native_author_must_match_embedded_actor(self):
        """MUST 2 (http-retry-audit): a forged Kind: wait-snooze-v1 comment whose native author
        does not match payload['actor'] must never be promoted to journal or counted toward cap."""
        auth = _authority_state()
        row = _make_waiting_row(self.now, holder='lane-a', waiting_on='coordinator')
        computed = waits.compute_waits([row], now=self.now, project='proj', authority_state=auth)
        w = computed['waits'][0]
        until_iso = _iso(self.now + timedelta(hours=6))
        forged_payload = {
            'schema_version': 1, 'task': 'proj-1', 'episode_id': w['episode_id'],
            'reason': 'Forged hold', 'until': until_iso,
            'actor': 'usr_coord', 'actor_display': 'Coord',
            'waited_on_party': True, 'suppresses_owner_notice': False,
            'created_at': _iso(self.now - timedelta(minutes=1)),
            'snooze_id': 'forged-sid-1', 'seq': 1, 'request_id': 'req-forged-1',
        }
        forged_comments = [
            {
                'id': 'c-forged-1', 'issue_id': 'proj-1', 'author': 'eve-spoof',
                'created_at': _iso(self.now - timedelta(minutes=1)),
                'text': wait_snooze.comment_body(forged_payload),
            },
            {
                'id': 'c-forged-2', 'issue_id': 'proj-1', 'author': 'eve-spoof',
                'created_at': _iso(self.now - timedelta(seconds=30)),
                'text': wait_snooze.comment_body(dict(forged_payload, snooze_id='forged-sid-2', request_id='req-forged-2', seq=2)),
            },
        ]
        # 1. Forged comments are ignored by _audit_snooze_comments
        self.assertEqual([], wait_snooze._audit_snooze_comments(forged_comments, 'proj-1', w['episode_id']))
        # 2. Calling apply with the same request_id must NOT promote the forged comment
        calls = []
        res = wait_snooze.apply(
            {'task': 'proj-1', 'episode_id': w['episode_id'], 'reason': 'Forged hold',
             'until': until_iso, 'request_id': 'req-forged-1'},
            actor='usr_coord', caller_user_id='usr_coord', wait_record=w,
            now=self.now, journal=self.pdir, resolver=computed['resolver'],
            authority_state=auth, project='proj',
            write_comment=lambda tid, txt: (calls.append(txt) or f'c-real-{len(calls)}'),
            task_comments=forged_comments,
        )
        self.assertFalse(res.get('reconciled'))
        self.assertEqual(res['comment_id'], 'c-real-1')
        self.assertEqual(res['snooze_count'], 1)
        self.assertEqual(len(calls), 1)

    def test_r9_item4_damaged_list_capped_and_hidden_from_own_scope(self):
        """MUST 4 (journal-integrity): snooze_journal_damaged is capped at SNOOZE_DAMAGED_LIST_LIMIT
        for scope='all' and filenames are withheld from scope='own' readers."""
        auth = _authority_state()
        row = _make_waiting_row(self.now, holder='lane-a', waiting_on='coordinator')
        jdir = self.pdir / wait_snooze.JOURNAL_DIR
        jdir.mkdir(exist_ok=True)
        for i in range(25):
            (jdir / f'bad-secret-{i:02d}.json').write_text('{corrupt', encoding='utf-8')
        all_out = waits.read(
            [row], 'usr_coord', {'records': {}}, ['--all'],
            now=self.now, journal=self.pdir, scope='all', project='proj', authority_state=auth,
        )
        self.assertEqual(len(all_out['snooze_journal_damaged']), waits.SNOOZE_DAMAGED_LIST_LIMIT)
        self.assertEqual(all_out['snooze_journal_damaged_count'], 25)
        self.assertEqual(all_out['snooze_journal_damaged_omitted'], 5)

        own_out = waits.read(
            [row], 'lane-a', {'records': {}}, ['--all'],
            now=self.now, journal=self.pdir, scope='own', project='proj', authority_state=auth,
        )
        self.assertNotIn('snooze_journal_damaged', own_out)
        self.assertEqual(own_out['snooze_journal_damaged_count'], 25)
        self.assertTrue(own_out.get('snooze_journal_warnings'))
        for wmsg in own_out['snooze_journal_warnings']:
            self.assertNotIn('bad-secret-', wmsg)

    def test_r9_item5_silent_lane_paging_and_bounded_metrics_groups(self):
        """MUST 5 (silent-lane-paging): silent-only project with limit=1 pages silent rows with
        silent_next_offset and honest silent_count; metrics bounds per-day by_target and by_actor."""
        # Silent-only project (3 held tasks with old activity, 0 ordinary waits)
        silent_rows = []
        for i in range(3):
            silent_rows.append({
                'id': f'proj-s{i + 1}', 'title': f'Silent {i + 1}', 'status': 'in_progress',
                'assignee': f'lane-s{i + 1}',
                'created_at': _iso(self.now - timedelta(hours=10 - i)),
                'updated_at': _iso(self.now - timedelta(hours=10 - i)),
                'comments': [],
            })
        p1 = waits.read(silent_rows, 'usr_coord', {'records': {}}, ['--all', '--limit', '1'],
                        now=self.now, project='proj', scope='all')
        self.assertEqual(p1['total'], 0)
        self.assertEqual(p1['items'], [])
        self.assertEqual(p1['silent_count'], 3)
        self.assertEqual(len(p1['silent']), 1)
        self.assertEqual(p1['silent_next_offset'], 1)
        self.assertIsNone(p1['next_offset'])

        p2 = waits.read(silent_rows, 'usr_coord', {'records': {}},
                        ['--all', '--limit', '1', '--silent-offset', '1'],
                        now=self.now, project='proj', scope='all')
        self.assertEqual(len(p2['silent']), 1)
        self.assertEqual(p2['silent_next_offset'], 2)
        self.assertNotEqual(p1['silent'][0]['task'], p2['silent'][0]['task'])

        p3 = waits.read(silent_rows, 'usr_coord', {'records': {}},
                        ['--all', '--limit', '1', '--silent-offset', '2'],
                        now=self.now, project='proj', scope='all')
        self.assertEqual(len(p3['silent']), 1)
        self.assertIsNone(p3['silent_next_offset'])
        seen_tasks = {p1['silent'][0]['task'], p2['silent'][0]['task'], p3['silent'][0]['task']}
        self.assertEqual(seen_tasks, {'proj-s1', 'proj-s2', 'proj-s3'})

        # Metrics per-day cap: 60 distinct targets and 60 distinct answering actors on one day
        metric_rows = []
        for i in range(60):
            target = f'reviewer-{i:02d}'
            row = _make_waiting_row(self.now, task=f'proj-m{i:02d}', holder=f'lane-m{i:02d}',
                                    waiting_on=target)
            row['comments'].append({
                'id': f'c-ans-{i:02d}', 'author': target,
                'created_at': _iso(self.now - timedelta(hours=1)),
                'text': 'APPROVED',
            })
            metric_rows.append(row)
        metrics = waits.compute_daily_metrics(metric_rows, now=self.now, days=7, project='proj')
        self.assertEqual(len(metrics['by_target']), waits.METRICS_GROUPS_PER_DAY_LIMIT)
        self.assertEqual(metrics['by_target_omitted'], 10)
        self.assertEqual(len(metrics['by_actor']), waits.METRICS_GROUPS_PER_DAY_LIMIT)
        self.assertEqual(metrics['by_actor_omitted'], 10)
        self.assertTrue(metrics['truncated'])

    def test_r9_item6_stored_validation_rejects_missing_created_at_and_bad_suppression_flags(self):
        """SHOULD 1 (stored-validation): missing/invalid created_at or non-bool/inconsistent
        suppression flags are treated as damaged history and never honoured as active."""
        auth = _authority_state()
        row = _make_waiting_row(self.now, holder='lane-a', waiting_on='coordinator')
        computed = waits.compute_waits([row], now=self.now, project='proj', authority_state=auth)
        w = computed['waits'][0]
        jdir = self.pdir / wait_snooze.JOURNAL_DIR
        jdir.mkdir(exist_ok=True)

        def write_raw(fname, payload):
            doc = {
                'schema_version': 1, 'kind': wait_snooze.JOURNAL_KIND,
                'payload': payload, 'sha256': wait_snooze.content_hash(payload),
            }
            (jdir / fname).write_text(json.dumps(doc), encoding='utf-8')

        # 1. Missing created_at with until 2099-01-01 (Opus probe) -> damaged
        write_raw('missing-created.json', {
            'schema_version': 1, 'task': 'proj-1', 'episode_id': w['episode_id'],
            'reason': 'Forever snooze', 'until': '2099-01-01T00:00:00Z',
            'actor': 'usr_coord', 'waited_on_party': True, 'suppresses_owner_notice': False,
        })
        # 2. Non-boolean suppression flags (string "false" would be truthy under bool()) -> damaged
        write_raw('string-flag.json', {
            'schema_version': 1, 'task': 'proj-1', 'episode_id': w['episode_id'],
            'reason': 'String bool', 'until': _iso(self.now + timedelta(hours=4)),
            'created_at': _iso(self.now), 'actor': 'usr_coord',
            'waited_on_party': 'false', 'suppresses_owner_notice': 'true',
        })
        # 3. Inconsistent suppression flags (both True) -> damaged
        write_raw('inconsistent-flag.json', {
            'schema_version': 1, 'task': 'proj-1', 'episode_id': w['episode_id'],
            'reason': 'Both true', 'until': _iso(self.now + timedelta(hours=4)),
            'created_at': _iso(self.now), 'actor': 'usr_coord',
            'waited_on_party': True, 'suppresses_owner_notice': True,
        })
        status = wait_snooze.load_snoozes_with_status(self.pdir)
        self.assertEqual(status['entries'], {})
        self.assertEqual(
            set(status['damaged_files']),
            {'missing-created.json', 'string-flag.json', 'inconsistent-flag.json'},
        )
        # active_snooze also rejects non-bool / inconsistent flags directly
        act_bad, _cnt = wait_snooze.active_snooze([
            {'until': _iso(self.now + timedelta(hours=4)), 'reason': 'Bad',
             'waited_on_party': 'false', 'suppresses_owner_notice': 'true'},
            {'until': _iso(self.now + timedelta(hours=4)), 'reason': 'Bad2',
             'waited_on_party': True, 'suppresses_owner_notice': True},
        ], now=self.now)
        self.assertIsNone(act_bad)

    def test_r9_item7_pins_o5_o8_o10_o11_fifo_nonblock_and_work_help(self):
        """SHOULD 2 (pins-and-io): kills Opus O5, O8, O10, O11, codexrev FIFO O_NONBLOCK, and Opus S4."""
        import work
        auth = _authority_state()
        row = _make_waiting_row(self.now, holder='lane-a', waiting_on='coordinator')
        computed = waits.compute_waits([row], now=self.now, project='proj', authority_state=auth)
        w = computed['waits'][0]
        jdir = self.pdir / wait_snooze.JOURNAL_DIR
        jdir.mkdir(exist_ok=True)

        # O5: load-time 7-day until clamp rejects hand-written >7d journal entry
        over_7d_payload = {
            'schema_version': 1, 'task': 'proj-1', 'episode_id': w['episode_id'],
            'reason': 'Ten days', 'until': _iso(self.now + timedelta(days=10)),
            'created_at': _iso(self.now), 'actor': 'usr_coord',
            'waited_on_party': True, 'suppresses_owner_notice': False,
        }
        (jdir / 'over-7d.json').write_text(json.dumps({
            'schema_version': 1, 'kind': wait_snooze.JOURNAL_KIND,
            'payload': over_7d_payload, 'sha256': wait_snooze.content_hash(over_7d_payload),
        }), encoding='utf-8')
        st_o5 = wait_snooze.load_snoozes_with_status(self.pdir)
        self.assertEqual(st_o5['entries'], {})
        self.assertIn('over-7d.json', st_o5['damaged_files'])
        (jdir / 'over-7d.json').unlink()

        # O8: hidden rows (event, gate, <project>-merge-slot, record anchor) excluded from waits
        import reserved_comments
        anchor_row = dict(_make_waiting_row(self.now, task='proj-anc', holder='lane-a', waiting_on='coordinator'), labels=['capability'])
        anchor_row['comments'] = list(anchor_row['comments']) + [{
            'id': 'c-cap-1', 'author': 'usr_coord', 'created_at': _iso(self.now - timedelta(hours=5)),
            'text': reserved_comments.CAPABILITY_ENTRY_PREFIX + '{"key":"k1"}',
        }]
        hidden_rows = [
            dict(_make_waiting_row(self.now, task='proj-ev', holder='lane-a', waiting_on='coordinator'), issue_type='event'),
            dict(_make_waiting_row(self.now, task='proj-gt', holder='lane-a', waiting_on='coordinator'), issue_type='gate'),
            dict(_make_waiting_row(self.now, task='proj-merge-slot', holder='lane-a', waiting_on='coordinator'), labels=['gt:slot']),
            anchor_row,
        ]
        hidden_read = waits.read(hidden_rows, 'usr_coord', {'records': {}}, ['--all'],
                                 now=self.now, project='proj', authority_state=auth)
        self.assertEqual(hidden_read['total'], 0, hidden_read['items'])
        self.assertEqual(hidden_read['items'], [])
        self.assertEqual(hidden_read['silent'], [])

        # O10: request_id replay checks actor match (different actor reusing request_id -> 409)
        u6 = _iso(self.now + timedelta(hours=6))
        body_o10 = {'task': 'proj-1', 'episode_id': w['episode_id'], 'reason': 'Hold',
                    'until': u6, 'request_id': 'req-o10-same'}
        wait_snooze.apply(
            body_o10, actor='usr_coord', caller_user_id='usr_coord', wait_record=w,
            now=self.now, journal=self.pdir, resolver=computed['resolver'],
            authority_state=auth, project='proj',
        )
        with self.assertRaises(wait_snooze.SnoozeRefusal) as ctx_o10:
            wait_snooze.apply(
                body_o10, actor='usr_owner', caller_user_id='usr_owner', wait_record=w,
                now=self.now + timedelta(seconds=5), journal=self.pdir,
                resolver=computed['resolver'], authority_state=auth, project='proj',
                is_human_project_owner=True,
            )
        self.assertEqual(ctx_o10.exception.status, 409)
        for f in jdir.glob('*.json'):
            f.unlink()

        # O11: valid audit comments counted toward renewal cap even when journal is empty
        p_a1 = wait_snooze.build_snooze_payload(
            {'task': 'proj-1', 'episode_id': w['episode_id'], 'reason': 'Audit 1', 'until': u6},
            actor='usr_coord', actor_display='Coord', waited_on_party=True, now=self.now, seq=1,
        )
        p_a2 = wait_snooze.build_snooze_payload(
            {'task': 'proj-1', 'episode_id': w['episode_id'], 'reason': 'Audit 2', 'until': u6},
            actor='usr_coord', actor_display='Coord', waited_on_party=True,
            now=self.now + timedelta(seconds=1), seq=2,
        )
        audit_only_comments = [
            {'id': 'ca-1', 'author': 'usr_coord', 'text': wait_snooze.comment_body(p_a1)},
            {'id': 'ca-2', 'author': 'usr_coord', 'text': wait_snooze.comment_body(p_a2)},
        ]
        with self.assertRaises(wait_snooze.SnoozeRefusal) as ctx_o11:
            wait_snooze.apply(
                {'task': 'proj-1', 'episode_id': w['episode_id'], 'reason': 'Third via audit cap',
                 'until': _iso(self.now + timedelta(hours=8))},
                actor='usr_coord', caller_user_id='usr_coord', wait_record=w,
                now=self.now + timedelta(seconds=5), journal=self.pdir,
                resolver=computed['resolver'], authority_state=auth, project='proj',
                task_comments=audit_only_comments,
            )
        self.assertEqual(ctx_o11.exception.status, 409)

        # codexrev SHOULD 2: FIFO in .wait-snoozes/ opened with O_NONBLOCK never hangs
        if os.name != 'nt' and hasattr(os, 'mkfifo'):
            from unittest import mock
            observed_flags = []
            real_open = os.open

            def spy_open(path, flags, *args, **kwargs):
                if isinstance(path, str) and path.endswith('.json') and 'dir_fd' in kwargs:
                    observed_flags.append(flags)
                    if not (flags & os.O_NONBLOCK):
                        raise AssertionError(f'journal entry opened without O_NONBLOCK: {flags:#x}')
                return real_open(path, flags, *args, **kwargs)

            fifo_path = jdir / 'pipe-entry.json'
            os.mkfifo(fifo_path)
            try:
                with mock.patch('os.open', side_effect=spy_open):
                    st_fifo = wait_snooze.load_snoozes_with_status(self.pdir)
                self.assertIn('pipe-entry.json', st_fifo['damaged_files'])
                self.assertTrue(observed_flags, 'expected dir_fd os.open call for pipe-entry.json')
                for fl in observed_flags:
                    self.assertTrue(fl & os.O_NONBLOCK, f'journal entry opened without O_NONBLOCK: {fl:#x}')
            finally:
                fifo_path.unlink(missing_ok=True)

        # Opus S4: work.py:548 help includes --request-id
        usage = work.help_payload('waiting')['usage']
        self.assertIn('--request-id', usage)


class Slice2R10CounterexampleTests(unittest.TestCase):
    """Fail-on-r9 counterexamples for boundary-date (codexrev SHOULD) and orphan-503-renewal (Opus S1)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.pdir = Path(self.tmp.name) / 'proj'
        self.pdir.mkdir()
        self.now = datetime(2026, 11, 24, 12, 0, 0, tzinfo=timezone.utc)

    def tearDown(self):
        self.tmp.cleanup()

    def test_r10_boundary_date_9999_duration_and_unrepresentable_utc_offset_as_damaged(self):
        """codexrev SHOULD (boundary-date): 9999-12-31 entry must not raise OverflowError;
        an unrepresentable UTC-offset date is treated as one damaged entry without aborting the read."""
        import lane_state
        auth = _authority_state()
        row = _make_waiting_row(self.now, holder='lane-a', waiting_on='coordinator')
        computed = waits.compute_waits([row], now=self.now, project='proj', authority_state=auth)
        w = computed['waits'][0]
        jdir = self.pdir / wait_snooze.JOURNAL_DIR
        jdir.mkdir(exist_ok=True)

        # 1. parse_moment converts UTC-overflowing offset to ValueError (never raw OverflowError)
        try:
            lane_state.parse_moment('9999-12-31T23:59:59-05:00', 'created_at')
            self.fail('expected ValueError for UTC-overflowing timestamp')
        except ValueError:
            pass
        except OverflowError as exc:
            self.fail(f'parse_moment leaked bare OverflowError instead of ValueError: {exc}')

        def write_raw(fname, payload):
            doc = {
                'schema_version': 1, 'kind': wait_snooze.JOURNAL_KIND,
                'payload': payload, 'sha256': wait_snooze.content_hash(payload),
            }
            (jdir / fname).write_text(json.dumps(doc), encoding='utf-8')

        # 2. Valid entry at 9999-12-31 (created + 7d would overflow datetime.max) loads cleanly via duration compare
        valid_9999 = {
            'schema_version': 1, 'task': 'proj-1', 'episode_id': w['episode_id'],
            'reason': 'Far boundary valid', 'until': '9999-12-31T23:30:00Z',
            'actor': 'usr_coord', 'actor_display': 'Coord',
            'waited_on_party': True, 'suppresses_owner_notice': False,
            'created_at': '9999-12-31T23:00:00Z', 'snooze_id': 'sid-9999-ok', 'seq': 1,
        }
        write_raw('01-valid-9999.json', valid_9999)

        # 3. Unrepresentable UTC-offset entry becomes one damaged file; sibling valid entry still loads
        bad_overflow = dict(valid_9999, snooze_id='sid-9999-bad', seq=2,
                            created_at='9999-12-31T23:59:59-05:00', until='9999-12-31T23:59:59Z')
        write_raw('02-overflow-offset.json', bad_overflow)

        status = wait_snooze.load_snoozes_with_status(self.pdir)
        self.assertEqual(status['damaged_files'], ['02-overflow-offset.json'])
        loaded = status['entries'].get(w['episode_id'], [])
        self.assertEqual([e['snooze_id'] for e in loaded], ['sid-9999-ok'])

        # 4. _validate_until and check_renewal_allowed at 9999-12-31 do not overflow
        far_now = datetime(9999, 12, 31, 22, 0, 0, tzinfo=timezone.utc)
        until_iso, until_dt = wait_snooze._validate_until('9999-12-31T23:30:00Z', far_now)
        self.assertEqual(until_iso, '9999-12-31T23:30:00Z')
        wait_snooze.check_renewal_allowed([valid_9999], until_dt=until_dt, now=far_now, waited_on_party=True)

    def test_r10_orphan_503_message_states_cap_and_reconcile_key(self):
        """Opus S1 (orphan-503-renewal): both SnoozeUncertain 503 paths state that the recorded
        audit comment counts toward the renewal cap while hidden from plain reads until reconciled
        by retrying with the same Idempotency-Key / request_id."""
        from unittest import mock
        auth = _authority_state()
        row = _make_waiting_row(self.now, holder='lane-a', waiting_on='coordinator')
        computed = waits.compute_waits([row], now=self.now, project='proj', authority_state=auth)
        w = computed['waits'][0]
        until_iso = _iso(self.now + timedelta(hours=6))
        written_comments = []

        def fake_write(tid, text):
            cid = f'c-orphan-{len(written_comments) + 1}'
            written_comments.append({'id': cid, 'author': 'usr_coord', 'text': text})
            return cid

        body = {'task': 'proj-1', 'episode_id': w['episode_id'], 'reason': 'Orphan check',
                'until': until_iso, 'request_id': 'req-orphan-503'}
        # Path 1: initial write_journal_entry fails after comment written
        with mock.patch.object(wait_snooze, 'write_journal_entry', side_effect=OSError('disk full')):
            with self.assertRaises(wait_snooze.SnoozeUncertain) as ctx1:
                wait_snooze.apply(
                    body, actor='usr_coord', caller_user_id='usr_coord', wait_record=w,
                    now=self.now, journal=self.pdir, resolver=computed['resolver'],
                    authority_state=auth, project='proj', write_comment=fake_write, task_comments=[],
                )
        msg1 = str(ctx1.exception)
        self.assertIn('counts toward the renewal cap', msg1)
        self.assertIn('plain waiting reads will not show it until reconciled', msg1)
        self.assertIn('Idempotency-Key / request_id', msg1)

        # Path 2: retry reconciliation journal write fails again
        with mock.patch.object(wait_snooze, 'write_journal_entry', side_effect=OSError('still full')):
            with self.assertRaises(wait_snooze.SnoozeUncertain) as ctx2:
                wait_snooze.apply(
                    body, actor='usr_coord', caller_user_id='usr_coord', wait_record=w,
                    now=self.now + timedelta(seconds=5), journal=self.pdir, resolver=computed['resolver'],
                    authority_state=auth, project='proj', write_comment=fake_write,
                    task_comments=written_comments,
                )
        msg2 = str(ctx2.exception)
        self.assertIn('counts toward the renewal cap', msg2)
        self.assertIn('plain waiting reads will not show it until reconciled', msg2)
        self.assertIn('Idempotency-Key / request_id', msg2)

    def test_r11_keyless_snooze_journal_failure_wording_keeps_keyed_wording(self):
        """r11 SHOULD: keyless snooze failing on first journal write says renewal is already spent and cannot be reconciled, advising --request-id."""
        from unittest import mock
        auth = _authority_state()
        row = _make_waiting_row(self.now, holder='lane-a', waiting_on='coordinator')
        computed = waits.compute_waits([row], now=self.now, project='proj', authority_state=auth)
        w = computed['waits'][0]
        until_iso = _iso(self.now + timedelta(hours=6))

        body_keyless = {'task': 'proj-1', 'episode_id': w['episode_id'], 'reason': 'Keyless check', 'until': until_iso}
        with mock.patch.object(wait_snooze, 'write_journal_entry', side_effect=OSError('disk full')):
            with self.assertRaises(wait_snooze.SnoozeUncertain) as ctx_k:
                wait_snooze.apply(
                    body_keyless, actor='usr_coord', caller_user_id='usr_coord', wait_record=w,
                    now=self.now, journal=self.pdir, resolver=computed['resolver'],
                    authority_state=auth, project='proj',
                    write_comment=lambda tid, text: 'c-keyless-1', task_comments=[],
                )
        msg_k = str(ctx_k.exception)
        self.assertIn('already spent and cannot be reconciled', msg_k)
        self.assertIn('--request-id', msg_k)
        self.assertNotIn('retry with the same', msg_k)


if __name__ == '__main__':
    unittest.main()
