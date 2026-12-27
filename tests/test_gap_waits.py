"""Gap tests closing baseline mutation survivors in waits.py."""
from datetime import datetime, timedelta, timezone
import json
import sys
import tempfile
import unittest
from pathlib import Path

KIT = Path(__file__).resolve().parents[1]
if str(KIT) not in sys.path:
    sys.path.insert(0, str(KIT))

import lane_state  # noqa: E402
import review_workflow as rw  # noqa: E402
import waits  # noqa: E402
from requirements import canonical_bytes  # noqa: E402

BASE_NOW = datetime(2026, 11, 23, 12, 0, 0, tzinfo=timezone.utc)


def _iso(dt):
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace('+00:00', 'Z')


class WaitsGapTests(unittest.TestCase):
    def test_non_verdict_review_records_do_not_clear_waits_and_integration_at_same_instant_closes_wait(self):
        contribute_payload = {
            'schema_version': 1,
            'operation': 'contribute',
            'operation_id': 'op-c1',
            'task': 'proj-1',
            'previous': None,
            'supersedes': None,
            'follows': None,
            'repository': 'https://example.invalid/repo.git',
            'commit': '1' * 40,
            'base_commit': '2' * 40,
            'delivery': {'kind': 'bundle', 'path': '/tmp/b.bundle', 'sha256': '3' * 64},
            'summary': 'delivered',
        }
        approve_payload = {
            'schema_version': 1,
            'operation': 'approve',
            'operation_id': 'op-a1',
            'task': 'proj-1',
            'previous': 'c-1',
            'contribution': 'c-1',
            'summary': 'approved',
        }
        self.assertFalse(waits.is_verdict_body(rw.PREFIX + canonical_bytes(contribute_payload).decode()))
        self.assertTrue(waits.is_verdict_body(rw.PREFIX + canonical_bytes(approve_payload).decode()))

        same_time = BASE_NOW - timedelta(hours=2)
        ls_payload = {
            'schema_version': 1,
            'task': 'proj-2',
            'checkpoint': 'c-ask',
            'state': 'waiting-on-coordinator',
            'waiting_on': 'coordinator',
        }
        row = {
            'id': 'proj-2',
            'title': 'Task 2',
            'issue_type': 'task',
            'status': 'in_progress',
            'assignee': 'lane-1',
            'labels': [],
            'created_at': _iso(same_time - timedelta(hours=1)),
            'updated_at': _iso(same_time),
            'comments': [
                {'id': 'c-ask', 'text': 'Question: ready?', 'author': 'lane-1', 'created_at': _iso(same_time)},
                {'id': 'c-ls', 'text': lane_state.PREFIX + canonical_bytes(ls_payload).decode(),
                 'author': 'lane-1', 'created_at': _iso(same_time)},
            ],
        }
        event_row = {
            'id': 'evt-1',
            'issue_type': 'event',
            'status': 'closed',
            'created_at': _iso(same_time),
        }
        review = {'review_state': 'integrated', 'integration': {'fact': 'passed', 'record_id': 'evt-1'}}
        computed = waits.compute_waits(
            [row, event_row],
            now=BASE_NOW,
            project='proj',
            operators=['coord-1'],
            reviews_by_task={'proj-2': review},
        )
        self.assertEqual([], computed['waits'])
        self.assertTrue(any(ep.get('ended_by') == 'integration' for ep in computed['episodes']))

    def test_escalation_files_enforce_size_limit_symlink_refusal_and_terminal_statuses(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            proj = root / 'proj'
            proj.mkdir()

            cfg_path = proj / waits.ESCALATION_CONFIG_FILE
            oversized = json.dumps({'terminal_statuses': ['archived'], 'pad': 'x' * waits.MAX_LEDGER_BYTES})
            self.assertGreater(len(oversized.encode('utf-8')), waits.MAX_LEDGER_BYTES)
            cfg_path.write_text(oversized, encoding='utf-8')
            self.assertEqual({}, waits.load_escalation_config(proj))

            cfg_path.write_text(json.dumps({'terminal_statuses': ['archived']}), encoding='utf-8')
            self.assertEqual(('closed', 'archived'), waits.project_terminal_statuses(proj))

            outside_dir = root / 'outside_ledger'
            outside_dir.mkdir()
            (outside_dir / 'ep-1.json').write_text(json.dumps({'episode_id': 'ep-1', 'stage': 'overdue'}), encoding='utf-8')
            ledger_link = proj / waits.ESCALATION_LEDGER_DIR
            try:
                ledger_link.symlink_to(outside_dir, target_is_directory=True)
            except OSError as error:
                self.skipTest('symlink unavailable: %s' % error)
            self.assertEqual({}, waits.load_frozen_ledger(proj))

    def test_ssh_person_principal_resolves_directly_and_cli_rejects_conflicting_flags(self):
        principals, fell_back = waits.resolve_ssh_lane_owner(
            'actor-direct',
            owners={'actor-direct': 'person:owner-1'},
            lane_owners={},
            operators=['op-1'],
        )
        self.assertEqual(frozenset(['person:owner-1']), principals)
        self.assertFalse(fell_back)

        with self.assertRaises(ValueError):
            waits.parse_args(['--on-me', '--role', 'coordinator'])

    def test_nearest_rank_percentile_refuses_pct_outside_zero_exclusive_to_hundred(self):
        # kittrial-5bb.637 docstring: pct must be in (0, 100]. The ceiling rank itself is
        # pinned by test_wake_path_637.NearestRankPercentileTests.
        for pct in (0, -1, 100.5, 101):
            with self.subTest(pct=pct), self.assertRaises(ValueError):
                waits.nearest_rank_percentile([10, 20, 30], pct)


if __name__ == '__main__':
    unittest.main()
