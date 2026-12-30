"""Gap tests closing baseline mutation survivors in task_assignment.py."""
import json
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

KIT = Path(__file__).resolve().parents[1]
if str(KIT) not in sys.path:
    sys.path.insert(0, str(KIT))

import review_state  # noqa: E402
import task_assignment as assignment  # noqa: E402
import web_merge_slot  # noqa: E402


class TaskAssignmentGapTests(unittest.TestCase):
    def _request(self, **overrides):
        req = {
            'schema_version': 1,
            'operation_id': 'op-gap-0001',
            'task': 'proj-1',
            'expected_assignee': 'actor-a',
            'assignee': 'actor-b',
            'reason': 'Hand over remaining work',
            'allow_pending_review': False,
            'allow_held_slot': False,
        }
        req.update(overrides)
        return req

    def _notice(self, **req_overrides):
        assigned_by = req_overrides.pop('assigned_by', 'coord-1')
        at = req_overrides.pop('at', '2026-10-20T12:00:00Z')
        return assignment.make_notice(
            self._request(**req_overrides),
            project='proj',
            assigned_by=assigned_by,
            at=at,
        )

    def test_apply_updates_assignee_before_posting_notice_and_keeps_in_flight_status(self):
        row = {
            'id': 'proj-1',
            'status': 'in_progress',
            'assignee': 'actor-a',
            'labels': [],
            'comments': [],
            'issue_type': 'task',
        }
        calls = []

        def fake_run(argv):
            calls.append(list(argv))
            if argv[:2] == ['export', '--all']:
                return json.dumps(row) + '\n'
            if argv[0] == 'update':
                return json.dumps({'id': 'proj-1'})
            if argv[:2] == ['comments', 'add']:
                return json.dumps({'id': 'cmt-99'})
            raise AssertionError('unexpected command: %r' % (argv,))

        in_flight_review = {'review_state': 'awaiting-review', 'contribution': {'id': 'c-1'}}
        clean_slot = {'available': True, 'holder': None, 'context': None, 'missing': False, 'damaged': False}
        payload = self._request(assignee=None, allow_pending_review=True)
        with patch.object(review_state, 'project', return_value=in_flight_review), \
                patch.object(web_merge_slot, 'snapshot', return_value=clean_slot):
            result = assignment.apply(
                payload,
                'coord-1',
                fake_run,
                Path('proj'),
                eligible=lambda actor: True,
                at='2026-10-20T12:00:00Z',
            )
        self.assertFalse(result['reopened'])
        self.assertEqual('in_progress', result['status_after'])
        write_cmds = [cmd[0] for cmd in calls if cmd[0] in ('update', 'comments')]
        self.assertEqual(['update', 'comments'], write_cmds)
        update_cmd = [cmd for cmd in calls if cmd[0] == 'update'][0]
        self.assertNotIn('--status', update_cmd)

    def test_holder_message_matches_sub_labels_and_distinguishes_self_reassignment_from_release(self):
        # A sub-label <agent>/<label> is the same holder as <agent> (claim_limit.actor_holds):
        # the parent agent polls the same displacement notice the sub-label would.
        sub_notice = self._notice(expected_assignee='agent-1/sub0', assignee=None, assigned_by='coord-1')
        msg_parent = assignment.holder_message(sub_notice, 'agent-1')
        self.assertIsNotNone(msg_parent)
        self.assertEqual(assignment.holder_message(sub_notice, 'agent-1/sub0'), msg_parent)
        self.assertIsNone(assignment.holder_message(sub_notice, 'agent-10'))

        # kittrial-5bb.301: only a holder that released its own claim (to: null) is told it
        # released the task; a holder that handed the task to another actor is not.
        self_release = self._notice(expected_assignee='actor-a', assignee=None, assigned_by='actor-a')
        self_reassign = self._notice(expected_assignee='actor-a', assignee='actor-b', assigned_by='actor-a')
        by_other = self._notice(expected_assignee='actor-a', assignee='actor-b', assigned_by='coord-1')
        msg_release = assignment.holder_message(self_release, 'actor-a')
        msg_reassign = assignment.holder_message(self_reassign, 'actor-a')
        self.assertIsNotNone(msg_release)
        self.assertIsNotNone(msg_reassign)
        self.assertNotEqual(msg_release, msg_reassign)
        self.assertEqual(assignment.holder_message(by_other, 'actor-a').replace('coord-1', 'actor-a'),
                         msg_reassign)

    def test_notice_acknowledgement_requires_later_comment(self):
        notice = self._notice(
            expected_assignee='actor-a',
            assignee=None,
            assigned_by='actor-a',
            at='2026-10-20T12:00:00Z',
        )
        notice_comment = {
            'id': 'c-10',
            'author': 'actor-a',
            'text': assignment.body(notice),
            'created_at': '2026-10-20T12:00:00Z',
        }
        entry = {'comment_id': 'c-10', 'notice': notice}
        issue_only_notice = {'id': 'proj-1', 'comments': [notice_comment]}
        self.assertFalse(assignment.notice_acknowledged(issue_only_notice, entry, 'actor-a'))

        followup = {'id': 'c-11', 'author': 'actor-a', 'text': 'noted', 'created_at': '2026-10-20T12:01:00Z'}
        issue_with_ack = {'id': 'proj-1', 'comments': [notice_comment, followup]}
        self.assertTrue(assignment.notice_acknowledged(issue_with_ack, entry, 'actor-a'))

        # Fallback path when the notice comment itself is absent from the comments list:
        # a later comment by the holder acknowledges, an earlier one does not.
        missing = {'comment_id': 'missing', 'notice': notice}
        later = {'id': 'c-20', 'author': 'actor-a', 'text': 'ack', 'created_at': '2026-10-20T12:05:00Z'}
        earlier = {'id': 'c-19', 'author': 'actor-a', 'text': 'old', 'created_at': '2026-10-20T11:55:00Z'}
        self.assertTrue(assignment.notice_acknowledged({'id': 'proj-1', 'comments': [later]}, missing, 'actor-a'))
        self.assertFalse(assignment.notice_acknowledged({'id': 'proj-1', 'comments': [earlier]}, missing, 'actor-a'))

    def test_request_and_notice_validation_enforce_exact_types_bounds_and_utc_offset(self):
        exact_reason = 'r' * assignment.REASON_MAX
        try:
            assignment.validate_request(self._request(reason=exact_reason))
        except ValueError as exc:
            self.fail('exact max-length reason was unexpectedly refused: %s' % exc)
        with self.assertRaises(ValueError):
            assignment.validate_request(self._request(schema_version=True))
        with self.assertRaises(ValueError):
            self._notice(at='2026-10-20T14:00:00+02:00')

    def test_check_change_and_standing_allowed_fail_closed_on_bad_hook_and_404_ineligibility(self):
        payload = self._request()
        row = {'id': 'proj-1', 'assignee': 'actor-a', 'status': 'open', 'labels': [], 'comments': [], 'issue_type': 'task'}
        review = {'review_state': 'none', 'contribution': None}
        slot = {'available': True, 'holder': None, 'context': None, 'missing': False, 'damaged': False}
        try:
            assignment.check_change(payload, row, review, slot, None)
        except Exception as exc:  # noqa: BLE001 - assert structured refusal instead of TypeError
            self.assertIsInstance(exc, assignment.AssignmentError)
            self.assertEqual(503, exc.status)
        else:
            self.fail('non-callable target_is_eligible did not raise AssignmentError')
        try:
            verdict = assignment.standing_allowed({'authority_status': 404})
        except assignment.AssignmentError as exc:
            self.fail('404 standing denial raised read fault instead of returning False: %s' % exc)
        self.assertIs(False, verdict)
        self.assertIs(True, assignment.standing_allowed(None))


if __name__ == '__main__':
    unittest.main()
