"""kittrial-5bb.592 r5: the parity guard (PM d), on a REAL pinned bd in server mode.

The direct read (one read-only batch, rows assembled in `bd export`'s shape, then `work` over them with the
endpoint's own `work` action: endpoint.execute(..., rows=ROWS), behind the same gate) must answer EXACTLY what the endpoint's `work` read answers over
`bd export --all`: the same rows in the same queue order, every field. Cases:
- open, claimed and blocked tasks; a dependency on a CLOSED blocker; labels;
- a closed task with a pending change request (kept), and a closed approved task (not kept);
- after the index time T: a native comment on ANOTHER closed task (a malformed review record: 'error' keeps a
  closed row) is found through its created_at, though it does not move updated_at (R1).
"""
import json
import secrets
import sys
import unittest
import unittest.mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import tests.test_coordinator_rules_endpoint as rules  # noqa: E402
import agent_page_direct as direct  # noqa: E402

ARGS = ['--limit', '100', '--offset', '0', '--json']
READER = 'http/read'


def direct_work(root, args, rows, **kwargs):
    """The direct read's `work` answer: endpoint.execute with the rows it holds (a Python-only argument)."""
    reply = rules.fixture.endpoint.execute(root, {'project': 'pp', 'actor': READER, 'action': 'work', 'args': list(args)},
                                           rows=rows, **kwargs)
    assert reply['returncode'] == 0, reply
    return json.loads(reply['stdout'])


@unittest.skipIf(rules.fixture.endpoint is None, 'endpoint imports fcntl (POSIX-only)')
@unittest.skipIf(rules.fixture.BD is None, 'no real bd binary (set ORCHESTRA_BD_BIN or put bd on PATH)')
class Parity(rules.RulesHelpers, unittest.TestCase):
    def work_path(self):
        reply = self.endpoint('work', READER, list(ARGS))
        self.assertEqual(0, reply['returncode'], reply.get('stderr'))
        return json.loads(reply['stdout'])

    def direct_path(self, index_entry):
        answer = direct.run_batch(self.root, direct.build_batch([('pp', 'pp')], {'pp': index_entry}))
        rows = direct.export_rows(answer, 'pp')
        return rows, direct_work(self.root, ARGS, rows), answer

    def request_changes(self, task, actor='worker'):
        made = json.loads(self.contribute(task, actor)['stdout'])['comment_id']
        reply = self.post_review(task, 'reviewer', {
            'schema_version': 1, 'operation': 'request-changes', 'operation_id': 'rc-' + secrets.token_hex(8),
            'task': task, 'previous': made, 'contribution': made, 'items': [{'id': 'fix', 'text': 'Fix it'}]})
        self.assertEqual(0, reply['returncode'], reply.get('stderr'))
        return made

    def approve(self, task, actor='worker'):
        made = json.loads(self.contribute(task, actor)['stdout'])['comment_id']
        reply = self.post_review(task, 'reviewer', {
            'schema_version': 1, 'operation': 'approve', 'operation_id': 'ok-' + secrets.token_hex(8),
            'task': task, 'previous': made, 'contribution': made, 'summary': 'Approved'})
        self.assertEqual(0, reply['returncode'], reply.get('stderr'))

    def close(self, task):
        done = self.r.bd('close', task)
        self.assertEqual(0, done.returncode, done.stderr)

    def assert_same(self, worked, direct_payload):
        # Every field of every row, in the same order; the page-level counts too.
        self.assertEqual([r.get('task') for r in worked['items']], [r.get('task') for r in direct_payload['items']])
        def diff(a, b, path=''):
            if isinstance(a, dict) and isinstance(b, dict):
                for k in sorted(set(a) | set(b)):
                    yield from diff(a.get(k), b.get(k), path + '/' + str(k))
            elif isinstance(a, list) and isinstance(b, list) and len(a) == len(b):
                for i, (x, y) in enumerate(zip(a, b)):
                    yield from diff(x, y, path + '/' + str(i))
            elif a != b:
                yield path, a, b
        found = list(diff(worked, direct_payload))
        # Only the wall-clock moment each read was computed at may differ (`computed_at`, stamped from time.gmtime()
        # at read time: capability_records.py, proposal_records.py); it is not data.
        self.assertEqual([], [d for d in found if not d[0].endswith('/computed_at')], found[:10])

    def test_the_direct_read_answers_what_work_answers(self):
        self.deployment(review_workflow_writes=True)
        open_task = self.task('Parity open')
        claimed = self.task('Parity claimed', assignee='worker')
        self.assertEqual(0, self.r.bd('update', claimed, '--status', 'in_progress').returncode)
        blocker = self.task('Parity blocker')
        blocked = self.task('Parity blocked on a closed blocker')
        self.assertEqual(0, self.r.bd('dep', 'add', blocked, blocker).returncode)
        self.close(blocker)
        self.assertEqual(0, self.r.bd('label', 'add', open_task, 'parity-label').returncode)
        kept = self.task('Parity closed with a pending change request', assignee='worker')
        self.request_changes(kept)
        self.close(kept)
        dropped = self.task('Parity closed and approved', assignee='worker')
        self.approve(dropped)
        self.close(dropped)

        worked = self.work_path()
        self.assertIn(kept, [r['task'] for r in worked['items']])
        self.assertNotIn(dropped, [r['task'] for r in worked['items']])
        # The first index re-judges every closed row (T at the epoch): the full baseline.
        rows, via_direct, answer = self.direct_path({'t': '1970-01-01 00:00:00', 'closed_open': []})
        self.assert_same(worked, via_direct)

        # Roll forward (T from this batch's clock, the kept closed rows), then a new change request lands on ANOTHER
        # closed task after T: R1 finds it through its comment's created_at.
        t = direct.index_time(answer['_/clock'][0]['t'])
        closed_kept = [r['task'] for r in worked['items'] if r.get('status') == 'closed']
        later = self.task('Parity closed earlier, a request after T', assignee='worker')
        self.close(later)
        rows, via_direct, _ = self.direct_path({'t': t, 'closed_open': closed_kept})
        self.assert_same(self.work_path(), via_direct)
        # The kit refuses a change request on a closed task (reopen first, which moves updated_at). What CAN reach a
        # closed task without moving updated_at is a native comment: a malformed review record makes the row 'error',
        # and 'error' keeps a closed row. R1 must find it through the comment's created_at.
        noted = self.r.bd('comments', 'add', later, 'Kind: contribution-review-v1\n{not a record')
        self.assertEqual(0, noted.returncode, noted.stderr)
        worked = self.work_path()
        self.assertIn(later, [r['task'] for r in worked['items']])
        rows, via_direct, _ = self.direct_path({'t': t, 'closed_open': closed_kept})
        self.assert_same(worked, via_direct)


    def test_a_given_authority_state_is_used_and_not_read_again(self):
        import http_authority
        self.deployment(review_workflow_writes=True)
        self.task('Given state, open', assignee='worker')
        answer = direct.run_batch(self.root, direct.build_batch([('pp', 'pp')], {'pp': {'t': '1970-01-01 00:00:00',
                                                                                      'closed_open': []}}))
        rows = direct.export_rows(answer, 'pp')
        plain = direct_work(self.root, ARGS, rows)
        state = http_authority.read_state(self.root / 'http-state.json') if (self.root / 'http-state.json').exists() else {}
        with unittest.mock.patch.object(http_authority, 'read_state', side_effect=AssertionError('read again')):
            given = direct_work(self.root, ARGS, rows, authority_state=state)
        self.assertEqual([r['task'] for r in plain['items']], [r['task'] for r in given['items']])

    def test_rows_reach_only_the_work_action_and_never_from_the_request(self):
        # kittrial-5bb.218: execute is the only path into an action, its project gate first. Rows are a Python-only
        # argument of that one path: a request that carries them is answered from bd as always, and any other action
        # given rows is refused.
        self.deployment()
        made = self.task('Rows gate')
        forged = [{'_type': 'issue', 'id': 'pp-forged', 'title': 'forged', 'status': 'open', 'priority': 2,
                   'issue_type': 'task', 'created_at': '2026-10-01T10:00:00Z', 'updated_at': '2026-10-01T10:00:00Z'}]
        endpoint = rules.fixture.endpoint
        reply = endpoint.execute(self.root, {'project': 'pp', 'actor': READER, 'action': 'work', 'args': list(ARGS),
                                             'rows': forged})
        self.assertEqual(0, reply['returncode'], reply)
        listed = [r['task'] for r in json.loads(reply['stdout'])['items']]
        self.assertIn(made, listed)
        self.assertNotIn('pp-forged', listed)
        self.assertIn('pp-forged', [r['task'] for r in direct_work(self.root, ARGS, forged)['items']])
        # Actions that answer without rows (probed on bd 1.2.2) are refused with rows, by the rows rule itself.
        for action, args in (('review', [made]), ('waiting', []), ('bd', ['show', made, '--json'])):
            with self.subTest(action=action):
                plain = endpoint.execute(self.root, {'project': 'pp', 'actor': READER, 'action': action, 'args': args})
                self.assertEqual(0, plain['returncode'], plain)
                with self.assertRaisesRegex(ValueError, 'only to the work read'):
                    endpoint.execute(self.root, {'project': 'pp', 'actor': READER, 'action': action, 'args': args},
                                     rows=forged)

    def test_the_rows_read_is_the_open_rows_and_the_kept_closed_ones_only(self):
        # r7 (codexrev 5): the budget pin counted dolt processes and work calls, not rows. Four tasks: open, closed
        # with a pending change request (kept), closed and approved, closed and never reviewed. With T after all of
        # them, the batch selects the open rows and the kept one, and NOT the two old closed ones; a broadened query
        # (an old unrelated closed issue selected) fails here.
        import time
        self.deployment(review_workflow_writes=True)
        opened = self.task('Budget open')
        kept = self.task('Budget closed, a request pending', assignee='worker')
        self.request_changes(kept)
        self.close(kept)
        approved = self.task('Budget closed and approved', assignee='worker')
        self.approve(approved)
        self.close(approved)
        unrelated = self.task('Budget closed, never reviewed')
        self.close(unrelated)
        # r9 (codexrev, deterministic-pins): updated_at is stored to the whole second, ROUNDED (a write at 01:02:03.51
        # is stored as 01:02:04), and T is the clock floored minus 1 s; a fixed sleep could leave T equal to an
        # excluded row's stored time, and the query's >= then rightly includes it. Wait, with a deadline, until T is
        # strictly later than both excluded rows' stored update times.
        stored = {r['id']: r.get('updated_at') for r in self.rows() if r.get('id') in (approved, unrelated)}
        latest = max(v.replace('T', ' ').rstrip('Z') for v in stored.values())
        deadline = time.monotonic() + 15
        while True:
            clock = direct.run_batch(self.root, direct.build_guard_batch([('pp', 'pp')]))['_/clock'][0]['t']
            if direct.index_time(clock) > latest:
                break
            self.assertLess(time.monotonic(), deadline, (clock, stored))
            time.sleep(0.25)
        entry = {'t': direct.index_time(clock), 'closed_open': [kept]}
        answer = direct.run_batch(self.root, direct.build_batch([('pp', 'pp')], {'pp': entry}))
        selected = {r['id'] for r in answer['pp/rows'] if r.get('issue_type') != 'event'}
        exported = [r for r in self.rows() if r.get('_type', 'issue') == 'issue' and r.get('issue_type') != 'event']
        expected = {r['id'] for r in exported if r.get('status') != 'closed'} | {kept}
        # r8 saw one failure in seven runs; codexrev found the cause (the rounding race above). Each difference is still
        # reported with its row's status and updated_at against T.
        by_id = {r['id']: r for r in exported}
        detail = {'T': entry['t'], 'clock': clock,
                  'differs': {i: (by_id.get(i, {}).get('status'), by_id.get(i, {}).get('updated_at'))
                              for i in sorted(expected ^ selected | ({approved, unrelated} & selected))}}
        self.assertIn(opened, selected, detail)
        self.assertNotIn(approved, selected, detail)
        self.assertNotIn(unrelated, selected, detail)
        self.assertEqual(expected, selected, detail)

if __name__ == '__main__':
    unittest.main()
