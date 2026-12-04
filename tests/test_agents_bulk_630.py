"""kittrial-5bb.630: the Agents table's logic, web/js/agentsBulk.js, under Node (tests/web_agents_bulk_630.mjs).

Plan 01a232f2, VERIFIED 2026-12-02 05:10Z with conditions C1-C9. The rules here:
- The whole list: GET /v1/agents at limit 100, following next_cursor, at most 20 pages; rows kept once by id, and
  the result says when fewer arrived than the total, or when the cap stopped it (C8).
- Superseded keys: (a) unrevoked and not working; (b) unrevoked and working, with a newer working key of the SAME
  scopes (C1). Never the newest working key of a scope set. A (b) key used in the last 24 h is in use, unticked.
- A revoke batch sends the dead keys first, and a 404 on a key of the set counts as done (C2). A 401 or 403 stops
  the batch; any other refusal is recorded and the batch goes on.
- Bulk extend: 'selected' takes every working key of the ticked rows, 'expiring' every working key with
  expires_soon.
- Sorting: by default Expires ascending, ties by name, a missing value last.

KITTRIAL_630_WEB, when set, names another tree's web/js to run against (failing first on the base, mutants).
"""
import json
import os
import shutil
import subprocess
import unittest
from pathlib import Path

TESTS = Path(__file__).resolve().parent
WEB = Path(os.environ.get('KITTRIAL_630_WEB') or TESTS.parent / 'web' / 'js')
_RESULT = None


def seen(case, key):
    global _RESULT
    if _RESULT is None:
        node = shutil.which('node')
        if not node:
            case.skipTest('node is not installed')
        done = subprocess.run([node, str(TESTS / 'web_agents_bulk_630.mjs'), (WEB / 'agentsBulk.js').as_uri()],
                              capture_output=True, text=True, timeout=120)
        case.assertEqual(0, done.returncode, done.stderr[-3000:])
        _RESULT = json.loads(done.stdout.strip().splitlines()[-1])
    for name, error in _RESULT.get('errors', {}).items():
        if key.startswith(name):
            case.fail('section %s failed: %s' % (name, error))
    return _RESULT.get(key)


class TheWholeList(unittest.TestCase):
    def test_every_page_at_limit_100_once_each_row_once(self):
        got = seen(self, 'load')
        self.assertEqual((230, 230, 230, 3), (got['count'], got['unique'], got['total'], got['pages']))
        self.assertEqual([100, 100, 100], got['limits'])
        self.assertEqual([None, '100', '200'], got['cursors'])
        self.assertEqual((False, False, True), (got['clipped'], got['short'], got['multipleOwners']))

    def test_the_page_cap_stops_the_walk_and_says_so(self):
        self.assertEqual({'count': 200, 'clipped': True, 'short': True, 'pages': 2}, seen(self, 'loadCapped'))

    def test_fewer_rows_than_the_total_is_reported(self):
        self.assertEqual({'count': 1, 'short': True}, seen(self, 'loadShort'))

    def test_the_audit_view_keeps_unconfirmed_true(self):
        seen(self, 'load')
        self.assertEqual('true', seen(self, 'auditParam'))


class SupersededKeys(unittest.TestCase):
    def test_dead_older_and_in_use_keys_and_never_the_newest(self):
        self.assertEqual([['dead', 'a', False, True], ['old', 'b', False, True], ['busy', 'b', True, False]],
                         seen(self, 'superseded'))
        self.assertEqual(['new'], seen(self, 'newest'))

    def test_an_older_working_key_names_the_newest_working_key_it_keeps(self):
        # codexrev M4: the revoke sends it; the server verifies it.
        self.assertEqual([['dead', None], ['old', 'new'], ['busy', 'new']], seen(self, 'supersededKeep'))

    def test_an_older_nudges_key_beside_a_newer_work_key_is_not_superseded(self):
        self.assertEqual([], seen(self, 'carrier'))
        self.assertEqual(['nudge', 'work'], seen(self, 'carrierNewest'))

    def test_the_same_scopes_in_another_order_are_the_same_set(self):
        self.assertEqual([['x', 'b', False, True]], seen(self, 'order'))

    def test_a_key_without_a_creation_time_is_never_called_older(self):
        self.assertEqual([], seen(self, 'undated'))

    def test_dead_keys_are_revoked_first(self):
        self.assertEqual(['dead', 'old', 'busy'], seen(self, 'revokeOrder'))


class BulkExtendTargets(unittest.TestCase):
    def test_selected_takes_every_working_key_expiring_only_the_flagged(self):
        self.assertEqual(['A:a1', 'A:a2'], seen(self, 'targetsSelected'))
        self.assertEqual(['A:a1'], seen(self, 'targetsExpiring'))


class TheBatch(unittest.TestCase):
    def test_a_refusal_is_recorded_and_the_rest_still_run(self):
        got = seen(self, 'batchExtend')
        self.assertEqual(['k1', 'k2', 'k3', 'k4'], got['sent'])
        self.assertEqual(['done', 'refused', 'done', 'done'], got['states'])
        self.assertEqual((3, 1, 'Credential is revoked'), (got['done'], got['refused'], got['message']))

    def test_the_batch_says_where_it_is(self):
        # kittrial-5bb.630 C3: a request is one locked save (about 2 s on 3 MB); the page shows "N of M".
        self.assertEqual([[1, 4, 'k1'], [2, 4, 'k2'], [3, 4, 'k3'], [4, 4, 'k4']], seen(self, 'batchProgress'))

    def test_a_revoke_404_is_a_key_already_pruned(self):
        self.assertEqual({'states': ['done'] * 4, 'done': 4, 'gone': True}, seen(self, 'batchPruned'))

    def test_an_extend_404_is_a_refusal(self):
        self.assertEqual(['refused'], seen(self, 'batchExtend404'))

    def test_a_403_stops_the_batch(self):
        got = seen(self, 'batchStopped')
        self.assertEqual(['k1', 'k2'], got['sent'])
        self.assertEqual(['done', 'refused', 'not-sent', 'not-sent'], got['states'])
        self.assertEqual({'status': 403, 'message': 'Not your agent'}, got['stopped'])
        self.assertEqual(2, got['notSent'])


class Sorting(unittest.TestCase):
    def test_the_default_is_expires_ascending_then_name_with_no_expiry_last(self):
        self.assertEqual(['Charlie', 'Delta', 'alpha', 'Bravo'], seen(self, 'sortDefault'))
        self.assertEqual(['alpha', 'Charlie', 'Delta', 'Bravo'], seen(self, 'sortExpiresDesc'))

    def test_name_sorts_without_case_both_ways(self):
        self.assertEqual(['alpha', 'Bravo', 'Charlie', 'Delta'], seen(self, 'sortName'))
        self.assertEqual(['Delta', 'Charlie', 'Bravo', 'alpha'], seen(self, 'sortNameDesc'))

    def test_every_column_sorts_and_the_constants_are_named(self):
        self.assertEqual(['expires', 'keys', 'machine', 'name', 'owner', 'projects', 'seen', 'state'], seen(self, 'sortKeys'))
        self.assertEqual([100, 20, 24], seen(self, 'constants'))


if __name__ == '__main__':
    unittest.main()
