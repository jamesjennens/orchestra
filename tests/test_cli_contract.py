"""Contract tests for the versioned CLI JSON/help/error interface (kittrial-5bb.7).

These tests pin the client/endpoint boundary that automation depends on:
success JSON on stdout stays parseable while warnings travel on stderr, failures
are nonzero and named, documented limits are enforced, common mistaken flags get
a hint, and existing response shapes keep working.
"""
import io
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

KIT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(KIT))
import briefing
import client
import coordination
import native
import onboarding
import work
from requirements import canonical_bytes
from test_briefing import PROJECT, TASK, checkpoint, rows

ITEM_FIELDS = {
    'task', 'title', 'owner', 'status', 'review_state', 'contribution_id', 'commit',
    'pending_review_items', 'pending_handoff_requests', 'pending_handoff_total',
    'pending_handoff_next_offset', 'lifecycle', 'lifecycle_scope',
    'lifecycle_matches_contribution', 'error',
    # Additive fields from the shared review-state projection (kittrial-5bb.24).
    'workflow_state', 'integration',
    # Additive integration disagreement signal (kittrial-5bb.52).
    'integration_disagreements', 'integration_warnings',
    # Additive: what agent attention needs from this read (kittrial-5bb.114).
    'pending_change_requests', 'open_items', 'blocking_items', 'checkpoint_at', 'newer_activity',
    # Additive: a standing reviewer recommendation on the current contribution (kittrial-5bb.115).
    'recommended', 'recommended_by', 'contribution_author',
    # Additive deployed-delivery identification (kittrial-5bb.95).
    'deployed_delivery', 'deployed_delivery_is_current_contribution',
    # Additive review-request identification (kittrial-5bb.94 item 4).
    'review_request', 'review_requests',
    # Additive liveness (kittrial-5bb.107 rev2).
    'deployed_live',
    # Additive checkpoint attention (.1), independent of review completion.
    'newer_activity_marker', 'newer_activity_fields', 'newer_activity_by_others', 'newer_activity_own',
    'newer_activity_coverage', 'unresolved_directions',
    # Additive: the checkpoint-independent marker a worker's wait fingerprints
    # (kittrial-5bb.369).
    'wait_newer_activity_marker',
    # Additive: the one sentence a wake prints (kittrial-5bb.588 T4).
    'wake_summary',
    # Additive assignee comment attention across review states (kittrial-5bb.390).
    'assignee_comment_pending',
    # Additive: one sentence for a contribution that waits for somebody else's approval
    # (kittrial-5bb.197 review request 01a12894, item 3b).
    'waiting_for_approval', 'approval_requires_other_party',
    # Additive move sentence (kittrial-5bb.249): whose move it is, in words.
    'whose_move', 'next',
    # Additive selection facts (kittrial-5bb.6): the next-action actor role, the
    # filterable work state, the reconciliation signal and bounded claimability.
    'next_actor', 'work_state', 'reconciliation_needed', 'reconciliation_reasons', 'claimable',
    # Additive superseding-redelivery fact (kittrial-5bb.253 item 1).
    'redelivered',
    # Additive requirement-record marker (kittrial-5bb.277): the row stays visible
    # but is never claimable work.
    'requirement_record',
    # Additive (kittrial-5bb.433): what an assigned requirement record asks of its
    # assignee (requirement_records.assigned_state); null on any other row.
    'requirement_state',
    # Additive (kittrial-5bb.431): the open blocking review items, [{request, item}],
    # [] once each is answered by a respond record.
    'open_review_items',
    # Additive (kittrial-5bb.435): their true count, taken before the list's cut to 20.
    'open_review_items_total',
}
BRIEF_FIELDS = {
    'task', 'title', 'owner', 'status', 'activity_cursor', 'checkpoint', 'intent',
    'acceptance', 'current_position', 'next_action', 'unresolved', 'review',
    'lifecycle', 'dependencies', 'lifecycle_scope',
    'lifecycle_matches_contribution', 'warnings', 'evidence',
    # Additive deployed-delivery identification (kittrial-5bb.95).
    'deployed_delivery', 'deployed_delivery_is_current_contribution',
    # Additive liveness (kittrial-5bb.107 rev2).
    'deployed_live',
    # The next-action actor role (kittrial-5bb.6) is carried ONCE, in the brief's
    # bounded `review` block -- the shared review-state projection -- together with
    # the filterable `work_state` and the reconciliation signal (review item 2).
    # There is deliberately no second top-level copy: it pushed the compact brief
    # past its hard 6000-byte bound.
}


def completed(stdout='', stderr='', returncode=0):
    return subprocess.CompletedProcess([], returncode, stdout, stderr)


class WorkHelpContractTests(unittest.TestCase):
    """`work --help/--json` are dependable, and help is data (exit 0), not SystemExit."""

    def test_help_is_structured_and_uses_contract_version(self):
        payload = work.queue(rows(), 'alice/session', ['--help'])
        self.assertEqual(payload['schema_version'], 1)
        self.assertEqual(payload['command'], 'work')
        self.assertEqual(payload['contract'], work.CONTRACT_VERSION)
        self.assertTrue(any(option['flag'].startswith('--limit')
                            for option in payload['options']))
        self.assertEqual(json.loads(json.dumps(payload))['limits']['limit'],
                         '%d..%d' % (work.WORK_LIMIT_MIN, work.WORK_LIMIT_MAX))

    def test_help_through_execute_does_not_run_native_commands(self):
        def run(argv):
            raise AssertionError('help must not invoke the native command runner')
        payload = work.execute(Path('.'), 'alice/session', 'work', ['--help'], {}, run)
        self.assertEqual(payload['command'], 'work')
        self.assertTrue(payload['usage'].startswith('work '))

    def test_review_and_handoff_help_are_available(self):
        for action in ('review', 'handoff'):
            with self.subTest(action=action):
                payload = work.execute(Path('.'), 'alice/session', action, ['-h'], {},
                                       lambda argv: None)
                self.assertEqual(payload['command'], action)
                self.assertTrue(payload['usage'])

    def test_json_flag_is_accepted_and_does_not_change_results(self):
        data = rows()
        self.assertEqual(work.queue(data, 'alice/session', ['--mine', '--json']),
                         work.queue(data, 'alice/session', ['--mine']))

    def test_help_documents_identity_of_contribution_id(self):
        payload = work.help_payload('work')
        self.assertIn('contribution comment ID', payload['output']['item_identity'])
        self.assertIn('items[].task is the native task ID', payload['output']['item_identity'])

    def test_documented_limits_are_enforced_and_named(self):
        data = rows()
        cases = ((['--limit', '0'], '--limit'), (['--limit', '101'], '--limit'),
                 (['--offset', '-1'], '--offset'),
                 (['--handoff-limit', '0'], '--handoff-limit'),
                 (['--handoff-offset', '-1'], '--handoff-offset'))
        for args, option in cases:
            with self.subTest(args=args), self.assertRaisesRegex(ValueError, option):
                work.queue(data, 'alice/session', args)

    def test_help_limits_match_enforced_constants(self):
        payload = work.help_payload('work')
        with self.assertRaises(ValueError) as caught:
            work.queue(rows(), 'alice/session', ['--limit', str(work.WORK_LIMIT_MAX + 1)])
        self.assertIn(payload['limits']['limit'], str(caught.exception))

    def test_mistaken_flags_get_a_targeted_hint(self):
        with self.assertRaisesRegex(ValueError, 'hint: use --state'):
            work.queue(rows(), 'alice/session', ['--review-state', 'none'])
        with self.assertRaisesRegex(ValueError, 'hint: use --owner ACTOR or --mine'):
            work.queue(rows(), 'alice/session', ['--assignee', 'alice'])
        with self.assertRaisesRegex(ValueError, 'hint: work lists the queue'):
            work.queue(rows(), 'alice/session', ['--task', 'kittrial-5bb.7'])

    def test_invalid_state_names_the_option(self):
        with self.assertRaisesRegex(ValueError, '--state'):
            work.queue(rows(), 'alice/session', ['--state', 'not-a-state'])

    def test_review_read_accepts_json_consistently(self):
        lines = '\n'.join(json.dumps(row) for row in rows())
        result = work.execute(Path('.'), 'alice/session', 'review', [TASK, '--json'], {},
                              lambda argv: lines)
        self.assertEqual(result['review_state'], 'none')

    def test_review_and_handoff_help_list_json_and_help_flags(self):
        for action in ('review', 'handoff'):
            with self.subTest(action=action):
                flags = [option['flag'] for option in work.help_options(action)]
                self.assertIn('--json', flags)
                self.assertIn('-h, --help', flags)

    def test_work_output_shape_is_backward_compatible(self):
        result = work.queue(rows(), 'alice/session', ['--mine'])
        # Additive claiming setting (kittrial-5bb.352): `claiming` is a new optional
        # top-level key. No existing field changes type or meaning, and a reader that
        # predates it ignores an unknown key, so the v1 shape still works for older
        # clients. The conditional `claiming_warning`/`empty_message` keys are absent
        # for this open project, so they are not part of the shape pinned here.
        self.assertEqual(set(result), {'owner', 'total', 'your_move', 'items', 'next_offset', 'coverage',
                                       'claiming'})
        self.assertEqual(result['total'], 1)
        self.assertEqual(result['your_move'], {'count': 1, 'text': '1 of your tasks need your action'})
        # Every existing field remains; owned authored wait context is additive, and so is
        # the holder's declared wake time `lane_not_before` (kittrial-5bb.509: empty when
        # the lane never set one, so an older reader that ignores it is unaffected).
        self.assertEqual(set(result['items'][0]), ITEM_FIELDS | {'checkpoint_wait', 'lane_not_before'})

    def test_brief_shape_is_backward_compatible(self):
        result = briefing.brief(rows(), PROJECT, TASK)
        # Every v1 field stays; the only additions are the documented, additive
        # reference-review attention fields (kittrial-5bb.66, .41 7.1). kittrial-5bb.354's
        # `activity` and `changes_since_checkpoint` are present only with a checkpoint (this
        # task has none), so a brief without one keeps its compact size.
        self.assertLessEqual(BRIEF_FIELDS, set(result))
        self.assertEqual(set(result) - BRIEF_FIELDS, {'attention', 'attention_total', 'attention_more',
                                                      'reference_drafts_matching','newer','directions'})
        # kittrial-5bb.293 item 1 (r6): `read_whole` is additive and is present ONLY
        # when a compact field was actually cut, so an uncut brief keeps its exact
        # pre-pointer size. `WorkerFeedbackBriefTests` pins the cut case.
        self.assertNotIn('read_whole', result)


class CheckpointErrorContractTests(unittest.TestCase):
    """Validation errors name unknown/missing fields, index and limit."""

    def test_unknown_and_missing_fields_are_named(self):
        bad = checkpoint(rows())
        bad['extra_field'] = 1
        with self.assertRaisesRegex(ValueError, 'unknown fields: extra_field'):
            briefing.validate_checkpoint(bad, TASK)
        missing = checkpoint(rows())
        del missing['summary']
        with self.assertRaisesRegex(ValueError, 'missing fields: summary'):
            briefing.validate_checkpoint(missing, TASK)

    def test_item_text_error_names_path_and_limit(self):
        bad = checkpoint(rows(), open_items=[dict(id='i1', kind='blocker',
                                                  text='x' * 401, source='s')])
        with self.assertRaisesRegex(ValueError, r'open_items\[0\]\.text') as caught:
            briefing.validate_checkpoint(bad, TASK)
        self.assertIn('400', str(caught.exception))

    def test_unknown_item_field_is_named_with_allowed_fields(self):
        bad = checkpoint(rows(), open_items=[dict(id='i1', kind='blocker', text='x',
                                                  source='s', extra=1)])
        with self.assertRaisesRegex(ValueError, r'open_items\[0\].*unknown fields: extra'):
            briefing.validate_checkpoint(bad, TASK)

    def test_invalid_item_kind_is_named(self):
        bad = checkpoint(rows(), open_items=[dict(id='i1', kind='nope', text='x', source='s')])
        with self.assertRaisesRegex(ValueError, r'open_items\[0\]\.kind'):
            briefing.validate_checkpoint(bad, TASK)

    def test_item_list_cap_is_named(self):
        many = [dict(id='i%d' % n, kind='blocker', text='x', source='s')
                for n in range(briefing.CHECKPOINT_ITEMS_MAX + 1)]
        with self.assertRaisesRegex(ValueError, r'open_items.*%d' % briefing.CHECKPOINT_ITEMS_MAX):
            briefing.validate_checkpoint(checkpoint(rows(), open_items=many), TASK)

    def test_errors_do_not_echo_private_item_text(self):
        secret = 'PRIVATE-SECRET-' + 'z' * 420
        bad = checkpoint(rows(), open_items=[dict(id='i1', kind='blocker',
                                                  text=secret, source='s')])
        with self.assertRaises(ValueError) as caught:
            briefing.validate_checkpoint(bad, TASK)
        self.assertNotIn('PRIVATE-SECRET', str(caught.exception))


class DocumentedLimitContractTests(unittest.TestCase):
    def test_brief_item_page_limits_are_named(self):
        with self.assertRaisesRegex(ValueError, r'--items-limit must be 1\.\.10'):
            briefing.brief(rows(), PROJECT, TASK, 0, 0)
        with self.assertRaisesRegex(ValueError, r'--items-offset must be >= 0'):
            briefing.brief(rows(), PROJECT, TASK, -1, 5)

    def test_history_limits_are_named(self):
        snapshot = briefing.snapshot(rows(), PROJECT, TASK)
        with self.assertRaisesRegex(ValueError, r'History limit must be 1\.\.20'):
            briefing.history_page(snapshot, PROJECT, TASK, limit=21)
        with self.assertRaisesRegex(ValueError, r'History body budget must be 256\.\.8000'):
            briefing.history_page(snapshot, PROJECT, TASK, body_budget=100)


class NativeWarningContractTests(unittest.TestCase):
    """Warning-producing native output stays out of the success JSON."""

    def test_success_json_is_clean_and_warnings_are_separate(self):
        stdout = json.dumps({'id': 'task-1', 'comments': []}) + '\n'
        warnings = 'warning: beads.role not configured\n'
        output, stderr = native.split(completed(stdout, warnings))
        self.assertEqual(json.loads(output)['id'], 'task-1')
        self.assertNotIn('warning', output)
        self.assertEqual(stderr, warnings)

    def test_empty_warning_channel_produces_empty_stderr(self):
        output, stderr = native.split(completed('{"ok": true}', '', 0))
        self.assertEqual(json.loads(output), {'ok': True})
        self.assertEqual(stderr, '')

    def test_nonzero_is_labelled_bounded_and_does_not_dump_payload(self):
        huge = 'x' * (native.DIAGNOSTIC_LIMIT * 3)
        with self.assertRaises(ValueError) as caught:
            native.split(completed('', huge, 3))
        message = str(caught.exception)
        self.assertTrue(message.startswith('Native command failed (3)'))
        self.assertIn('withheld', message)
        self.assertLess(len(message), native.DIAGNOSTIC_LIMIT + 100)

    def test_native_argv_is_absolute_and_scoped(self):
        root = Path('/srv/state')
        project = Path('/srv/state/projects/p')
        scoped = native.argv(root, project, 'alice/session', ['list', '--json'])
        self.assertEqual(scoped[:3], [str(root / 'bin' / 'bd'), '--directory', str(project)])
        self.assertIn('--actor', scoped)
        unscoped = native.argv(root, project, 'alice/session', ['export', '--all'],
                               scoped=False)
        self.assertNotIn('--actor', unscoped)


class ClientStreamContractTests(unittest.TestCase):
    """The client keeps stdout JSON and stderr warnings in separate streams."""

    def invoke(self, response, action_args):
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / 'config.json'
            config.write_text('{}', encoding='utf-8')
            with patch.object(sys, 'argv', ['client.py', '--config', str(config),
                                            '--project', 'example', '--actor',
                                            'alice/session', '--', *action_args]), \
                    patch.object(client, 'request', return_value=response) as request, \
                    patch('sys.stdout', new_callable=io.StringIO) as output, \
                    patch('sys.stderr', new_callable=io.StringIO) as error:
                code = client.main()
        return code, output.getvalue(), error.getvalue(), request

    def test_warning_stderr_does_not_contaminate_stdout_json(self):
        body = json.dumps({'owner': 'alice', 'total': 0, 'items': [],
                           'next_offset': None, 'coverage': 'fresh'})
        code, output, error, request = self.invoke(
            dict(stdout=body + '\n', stderr='warning: native note\n', returncode=0),
            ['work', '--json'])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(output)['owner'], 'alice')
        self.assertNotIn('warning', output)
        self.assertEqual(error, 'warning: native note\n')
        self.assertEqual(request.call_args.args[3], ['--json'])
        self.assertEqual(request.call_args.args[4], 'work')

    def test_nonzero_error_keeps_stdout_empty_and_names_the_reason(self):
        code, output, error, _ = self.invoke(
            dict(stdout='', stderr='ValueError: --limit must be 1..100\n', returncode=2),
            ['work', '--limit', '0'])
        self.assertEqual(code, 2)
        self.assertEqual(output, '')
        self.assertIn('--limit must be 1..100', error)


class ContractDocumentationTests(unittest.TestCase):
    def test_catalog_and_readme_expose_the_contract_document(self):
        self.assertEqual(onboarding.DOCUMENTS['cli-contract'], 'docs/CLI_CONTRACT.md')
        self.assertTrue((KIT / 'docs' / 'CLI_CONTRACT.md').is_file())
        self.assertIn('docs/CLI_CONTRACT.md', (KIT / 'README.md').read_text(encoding='utf-8'))

    def test_contract_document_states_version_and_warning_stream_rule(self):
        text = (KIT / 'docs' / 'CLI_CONTRACT.md').read_text(encoding='utf-8')
        self.assertIn('cli-contract-v1', text)
        self.assertIn('never', text)
        self.assertIn('stderr', text)

    def test_the_feedback_entries_name_the_orchestra_feedback_stream(self):
        # The stream is about Orchestra itself; the project's own work goes into tasks,
        # comments and requirements (kittrial-5bb.279).
        text = ' '.join((KIT / 'docs' / 'CLI_CONTRACT.md').read_text(encoding='utf-8').split())
        self.assertIn('the Orchestra feedback stream', text)
        self.assertIn('promotes one Orchestra feedback entry', text)
        self.assertIn('The Orchestra feedback journal is read, never changed.', text)
        self.assertIn('Orchestra feedback is about Orchestra itself - the tools, the process and the coordination - '
                      "not about this project's own work, which goes into tasks, comments and requirements.", text)


class NativeFailureBoundaryTests(unittest.TestCase):
    """A nonzero native exit echoes a bounded, redacted label, never a payload."""

    SECRET = 'PRIVATE-BODY-' + 'x' * 700 + '-END'

    def message(self, stdout='', stderr='', returncode=1):
        with self.assertRaises(ValueError) as caught:
            native.split(completed(stdout, stderr, returncode))
        return str(caught.exception)

    def test_long_single_line_payload_is_withheld_not_truncated(self):
        stderr = ('Error: failed writing to /srv/state/projects/trial/.beads/db: '
                  + self.SECRET + '\n')
        message = self.message(stderr=stderr)
        self.assertTrue(message.startswith('Native command failed (1)'))
        self.assertNotIn('PRIVATE-BODY', message)
        self.assertNotIn('/srv/state', message)
        self.assertIn('withheld', message)
        self.assertIn('sha256:', message)
        self.assertLess(len(message), 300)

    def test_short_diagnostic_line_is_echoed_with_paths_removed(self):
        message = self.message(stderr='error: cannot open /srv/state/projects/trial/.beads/db: locked\n',
                               returncode=3)
        self.assertIn('cannot open', message)
        self.assertIn('<path>', message)
        self.assertIn('locked', message)
        self.assertNotIn('/srv/state', message)
        self.assertTrue(message.startswith('Native command failed (3)'))

    def test_multiline_payload_is_withheld_after_a_short_first_line(self):
        message = self.message(stderr='error: native write failed\n' + self.SECRET + '\n')
        self.assertIn('native write failed', message)
        self.assertIn('withheld', message)
        self.assertNotIn('PRIVATE-BODY', message)

    def test_failure_without_detail_is_only_the_label(self):
        self.assertEqual(self.message(returncode=9), 'Native command failed (9)')

    def test_stdout_is_used_when_stderr_is_empty(self):
        message = self.message(stdout=self.SECRET + '\n')
        self.assertNotIn('PRIVATE-BODY', message)
        self.assertIn('withheld', message)


class NativeStdoutBoundaryTests(unittest.TestCase):
    """stdout carries JSON; a stray warning line is labelled, not a decode error."""

    def test_stdout_warning_is_relabelled_and_json_stays_clean(self):
        stdout = 'Warning: native warning on stdout\n{"id": "t", "title": "T"}\n'
        output, stderr = native.split(completed(stdout, '', 0))
        self.assertEqual(json.loads(output)['id'], 't')
        self.assertNotIn('Warning', output)
        self.assertTrue(stderr.startswith('native stdout note: '))
        self.assertIn('native warning on stdout', stderr)

    def test_stdout_without_json_is_a_labelled_error_not_a_decode_error(self):
        with self.assertRaises(ValueError) as caught:
            native.split(completed('Warning: only a warning\n', '', 0))
        message = str(caught.exception)
        self.assertIn('stdout', message)
        self.assertIn('Warning: only a warning', message)
        self.assertNotIn('JSONDecodeError', message)

    def test_long_stdout_contamination_is_withheld(self):
        with self.assertRaises(ValueError) as caught:
            native.split(completed('PRIVATE-BODY-' + 'x' * 700, '', 0))
        message = str(caught.exception)
        self.assertNotIn('PRIVATE-BODY', message)
        self.assertIn('withheld', message)

    def test_json_lines_survive_a_warning_line(self):
        output, stderr = native.split(completed('{"id": 1}\nWarning: mid\n{"id": 2}\n', '', 0))
        self.assertEqual([json.loads(line)['id'] for line in output.splitlines()], [1, 2])
        self.assertIn('native stdout note: Warning: mid', stderr)

    def test_pretty_printed_json_survives_warnings_before_and_after(self):
        stdout = 'Warning: before\n{\n  "id": "t"\n}\nWarning: after\n'
        output, stderr = native.split(completed(stdout, '', 0))
        self.assertEqual(json.loads(output), {'id': 't'})
        self.assertIn('native stdout note: Warning: before', stderr)
        self.assertIn('native stdout note: Warning: after', stderr)

    def test_clean_success_keeps_stderr_warnings_verbatim(self):
        output, stderr = native.split(completed('{"id": 1}\n', 'Warning: stderr note\n', 0))
        self.assertEqual(stderr, 'Warning: stderr note\n')
        self.assertNotIn('native stdout note', stderr)


class NativeDocumentClassificationTests(unittest.TestCase):
    """One policy at the native boundary: decode the whole result document first.

    An indented document wrapped in warning lines must stay one document, JSON
    Lines is line mode only when every data line is a complete object/array, and
    scalars or log-record objects are noise - noted, or rejected when nothing
    else remains.
    """

    WARNING = 'warning: beads.role not configured\n'
    DOC = '''{
  "id": "kittrial-5bb.7",
  "title": "T",
  "description": "PRIVATE-DESC: reviewer-only text",
  "labels": [
    "review-ready",
    "private-label"
  ]
}
'''
    SHOW = '''[
  {
    "id": "kittrial-5bb.7",
    "description": "PRIVATE-DESC: reviewer-only text",
    "labels": [
      "review-ready",
      "private-label"
    ]
  }
]
'''
    OBJECT_TAIL = '''{
  "available": true,
  "holder": null,
  "waiters": [
    {"actor": "carol/session"}
  ]
}
'''
    MERGE = '''{
  "available": true,
  "holder": null,
  "task": "kittrial-5bb.7",
  "description": "PRIVATE-DESC: merge document body",
  "waiters": [
    {"actor": "alice/session"},
    {"available": true, "holder": null}
  ]
}
'''

    def split(self, stdout):
        return native.split(completed(stdout, '', 0))

    def test_indented_document_with_scalar_line_stays_one_document(self):
        output, stderr = self.split(self.WARNING + self.DOC)
        self.assertEqual(json.loads(output), json.loads(self.DOC))
        self.assertNotEqual(output.strip(), '"private-label"')
        self.assertNotIn('PRIVATE-DESC', stderr)
        self.assertEqual(stderr.count(native.NOISE_PREFIX), 1)

    def test_indented_show_document_stays_one_document(self):
        output, stderr = self.split(self.WARNING + self.SHOW)
        rows = json.loads(output)
        self.assertEqual([row['id'] for row in rows], ['kittrial-5bb.7'])
        self.assertIn('private-label', output)
        self.assertNotIn('PRIVATE-DESC', stderr)

    def test_one_line_object_tail_does_not_win_over_the_document(self):
        output, stderr = self.split(self.WARNING + self.OBJECT_TAIL)
        document = json.loads(output)
        self.assertTrue(document['available'])
        self.assertEqual(document['waiters'][0]['actor'], 'carol/session')
        self.assertNotIn('carol/session', stderr)
        self.assertEqual(stderr.count(native.NOISE_PREFIX), 1)

    def test_truncated_document_is_rejected_not_taken_as_a_fragment(self):
        truncated = ('{\n  "id": "t",\n  "labels": [\n'
                     '    "PRIVATE-LABEL"\n')
        with self.assertRaises(ValueError) as caught:
            self.split(self.WARNING + truncated)
        message = str(caught.exception)
        self.assertIn('Native stdout is not JSON', message)
        self.assertNotIn('PRIVATE-LABEL', message)

    def test_malformed_outer_document_cannot_return_an_indented_nested_object(self):
        streams = (
            '{\n  "comments": [\n'
            '    {"id": "nested", "text": "PRIVATE-COMMENT"}\n'
            'WARNING: interrupted\n',
            '[\n  {"id": "nested", "text": "PRIVATE-COMMENT"}\n'
            'WARNING: interrupted\n',
        )
        for index, stdout in enumerate(streams):
            with self.subTest(index=index):
                with self.assertRaises(ValueError) as caught:
                    self.split(stdout)
                message = str(caught.exception)
                self.assertIn('Native stdout is not JSON', message)
                self.assertNotIn('PRIVATE-COMMENT', message)

    def test_json_lines_stream_is_unchanged(self):
        output, stderr = self.split('{"id": 1}\n{"id": 2}\n')
        self.assertEqual([json.loads(line)['id'] for line in output.splitlines()],
                         [1, 2])
        self.assertEqual(stderr, '')

    def test_merge_check_document_reaches_the_caller_whole(self):
        warnings = []

        def run(argv):
            self.assertEqual(argv[:2], ['merge-slot', 'check'])
            stdout, note = native.split(completed(self.WARNING + self.MERGE, '', 0))
            if note:
                warnings.append(note)
            return stdout

        # merge-check only reads the journal path, so a missing directory is fine.
        state = coordination.apply_native({'operation': 'merge-check'},
                                          'alice/session', run,
                                          Path('merge-context-probe'))
        self.assertTrue(state['available'])
        self.assertEqual(state['task'], 'kittrial-5bb.7')
        self.assertNotIn('PRIVATE-DESC', ''.join(warnings))

    def test_two_indented_documents_are_refused_not_silently_picked(self):
        with self.assertRaises(ValueError) as caught:
            self.split(self.DOC + self.MERGE)
        message = str(caught.exception)
        self.assertIn('more than one JSON document', message)
        self.assertIn('withheld', message)
        self.assertNotIn('PRIVATE-DESC', message)
        self.assertNotIn('private-label', message)
        self.assertNotIn('kittrial-5bb.7', message)

    def test_one_line_row_beside_an_indented_document_is_refused(self):
        row = '{"id": "row-1", "text": "PRIVATE-ROW"}\n'
        for stdout in (row + self.DOC, self.DOC + row):
            with self.subTest(stdout=stdout[:12]):
                with self.assertRaises(ValueError) as caught:
                    self.split(stdout)
                message = str(caught.exception)
                self.assertIn('more than one JSON document', message)
                self.assertNotIn('PRIVATE-ROW', message)
                self.assertNotIn('PRIVATE-DESC', message)

    def test_multi_document_refusal_is_bounded(self):
        with self.assertRaises(ValueError) as caught:
            self.split(self.DOC + self.MERGE + self.SHOW)
        message = str(caught.exception)
        self.assertTrue(message.startswith(
            'Native stdout carries more than one JSON document (exit 0)'))
        self.assertIn('sha256:', message)
        self.assertLess(len(message), 300)

    def test_warning_object_beside_one_line_row_is_one_data_line_and_a_note(self):
        row = '{"id": "row-1", "text": "PRIVATE-ROW"}\n'
        notice = '{"warning": "beads.role not configured"}\n'
        for stdout in (row + notice, notice + row):
            with self.subTest(stdout=stdout[:12]):
                output, stderr = self.split(stdout)
                self.assertEqual(json.loads(output), {'id': 'row-1', 'text': 'PRIVATE-ROW'})
                self.assertEqual(len(output.strip().splitlines()), 1)
                self.assertIn(native.NOISE_PREFIX, stderr)
                self.assertIn('beads.role', stderr)
                self.assertNotIn('warning', output)

    def test_multi_line_warning_object_is_a_note_not_a_document(self):
        stdout = ('{\n  "warning": "beads.role not configured",\n  "code": 3\n}\n'
                  '{"id": "row-1"}\n')
        output, stderr = self.split(stdout)
        self.assertEqual(json.loads(output), {'id': 'row-1'})
        self.assertEqual(stderr.count(native.NOISE_PREFIX), 4)
        self.assertNotIn('beads.role', output)

    def test_whole_stream_null_is_kept_for_backward_compatibility(self):
        output, stderr = self.split('null\n')
        self.assertEqual(output, 'null\n')
        self.assertEqual(stderr, '')
        self.assertIsNone(json.loads(output))
        # coordination.py/handoff.py consume this with `or []`.
        self.assertEqual(json.loads(output) or [], [])

    def test_null_beside_a_row_is_a_note_not_a_data_row(self):
        output, stderr = self.split('null\n{"id": 1}\n')
        self.assertEqual(json.loads(output), {'id': 1})
        self.assertIn(native.NOISE_PREFIX + 'null', stderr)

    def test_lone_diagnostic_object_is_refused_as_a_documented_tightening(self):
        for stdout in ('{"message": "nothing happened"}\n',
                       '{"warning": "beads.role not configured"}\n'):
            with self.subTest(stdout=stdout):
                with self.assertRaises(ValueError) as caught:
                    self.split(stdout)
                self.assertIn('Native stdout is not JSON', str(caught.exception))

    def test_every_export_row_survives_a_warning_line(self):
        rows_text = ''.join(json.dumps({'id': number}) + '\n' for number in range(5))
        output, stderr = self.split(self.WARNING + rows_text)
        self.assertEqual([json.loads(line)['id'] for line in output.splitlines()],
                         [0, 1, 2, 3, 4])
        self.assertEqual(stderr.count(native.NOISE_PREFIX), 1)


class NativeNoiseShapeTests(unittest.TestCase):
    """Noise that happens to be valid JSON is still not result data."""

    def split(self, stdout):
        return native.split(completed(stdout, '', 0))

    def test_bare_scalar_stdout_is_rejected(self):
        with self.assertRaises(ValueError) as caught:
            self.split('42\n')
        self.assertIn('Native stdout is not JSON', str(caught.exception))

    def test_scalar_noise_is_noted_not_kept_as_a_data_row(self):
        output, stderr = self.split('42\n{"id": 1}\n')
        self.assertEqual(json.loads(output), {'id': 1})
        self.assertIn(native.NOISE_PREFIX + '42', stderr)

    def test_json_log_record_is_noted_not_kept_as_a_data_row(self):
        output, stderr = self.split('{"level":"warn"}\n{"id": 1}\n')
        self.assertEqual(json.loads(output), {'id': 1})
        self.assertIn('level', stderr)
        self.assertNotIn('level', output)

    def test_lone_json_log_record_is_rejected(self):
        with self.assertRaises(ValueError) as caught:
            self.split('{"level":"warn","msg":"nothing to report"}\n')
        self.assertIn('Native stdout is not JSON', str(caught.exception))

    def test_forwarded_noise_lines_are_capped(self):
        flood = ''.join('native warning line %02d\n' % index
                        for index in range(50))
        output, stderr = self.split('{"id": 1}\n' + flood)
        self.assertEqual(json.loads(output), {'id': 1})
        self.assertEqual(stderr.count(native.NOISE_PREFIX),
                         native.NOISE_LINE_LIMIT + 1)
        self.assertIn('withheld', stderr)
        self.assertLess(len(stderr), 1000)


class RedactionBoundaryTests(unittest.TestCase):
    """The echoed diagnostic line drops whole path-shaped tokens."""

    def test_quoted_windows_path_with_spaces_is_removed_whole(self):
        value = native.redact(
            r'error: cannot open "C:\Users\James Smith\private notes\db.txt": locked')
        self.assertNotIn('Smith', value)
        self.assertNotIn('notes', value)
        self.assertNotIn('private', value)
        self.assertIn('<path>', value)
        self.assertIn('locked', value)

    def test_unquoted_windows_path_with_spaces_keeps_prose(self):
        value = native.redact(
            r'error: cannot open C:\Users\James Smith\private notes\db.txt: locked')
        self.assertNotIn('Smith', value)
        self.assertNotIn('notes', value)
        self.assertIn('locked', value)

    def test_relative_path_prefix_is_removed(self):
        self.assertEqual(native.redact('error: cannot read data/private/tok.txt'),
                         'error: cannot read <path>')

    def test_actor_like_two_segment_token_is_left_alone(self):
        text = 'error: actor alice/session is not the current owner'
        self.assertEqual(native.redact(text), text)

    def test_file_uri_is_removed_whole(self):
        self.assertEqual(
            native.redact('error: cannot read file:///c:/Users/James/private/tok.txt'),
            'error: cannot read <path>')

    def test_posix_absolute_path_is_removed(self):
        value = native.redact(
            'error: cannot open /srv/state/projects/trial/.beads/db: locked')
        self.assertNotIn('/srv/state', value)
        self.assertIn('<path>', value)
        self.assertIn('locked', value)

    def test_unquoted_windows_path_with_trailing_space_segment_is_removed_whole(self):
        value = native.redact(
            r'error: cannot open C:\Users\James Smith\private notes: locked')
        self.assertNotIn('Smith', value)
        self.assertNotIn('notes', value)
        self.assertNotIn('private', value)
        self.assertIn('<path>', value)
        for word in ('cannot', 'open', 'locked'):
            self.assertIn(word, value)

    def test_unquoted_windows_path_prose_survives_when_the_path_has_no_space(self):
        value = native.redact(r'error: cannot open C:\db file is locked')
        self.assertEqual(value, 'error: cannot open <path> file is locked')

    def test_tilde_path_loses_the_tilde_and_every_segment(self):
        self.assertEqual(native.redact('error: cannot read ~/x'),
                         'error: cannot read <path>')
        self.assertEqual(native.redact(r'error: cannot read ~\private\tok.txt'),
                         'error: cannot read <path>')

    def test_space_broken_tilde_path_loses_every_segment(self):
        value = native.redact('error: cannot read ~/private notes/tok.txt')
        for token in ('private', 'notes', 'tok.txt', '~'):
            self.assertNotIn(token, value)
        self.assertIn('<path>', value)


class CheckpointFieldNameBoundTests(unittest.TestCase):
    """Caller-supplied field names in errors are capped in length and count."""

    BIG_KEY = 'PRIVATE-KEY-' + 'k' * 5000

    def message(self, payload):
        with self.assertRaises(ValueError) as caught:
            briefing.validate_checkpoint(payload, TASK)
        return str(caught.exception)

    def test_oversized_top_level_key_is_capped(self):
        bad = checkpoint(rows())
        bad[self.BIG_KEY] = 1
        message = self.message(bad)
        self.assertIn('unknown fields:', message)
        self.assertNotIn(self.BIG_KEY, message)
        self.assertIn(self.BIG_KEY[:briefing.FIELD_NAME_LIMIT] + '...', message)
        self.assertLess(len(message), 300)

    def test_oversized_item_key_is_capped(self):
        bad = checkpoint(rows(), open_items=[dict(id='i1', kind='blocker', text='x',
                                                  source='s', **{self.BIG_KEY: 1})])
        message = self.message(bad)
        self.assertIn('open_items[0]', message)
        self.assertNotIn(self.BIG_KEY, message)
        self.assertIn(self.BIG_KEY[:briefing.FIELD_NAME_LIMIT] + '...', message)
        self.assertLess(len(message), 300)

    def test_many_unknown_keys_are_count_capped(self):
        bad = checkpoint(rows())
        for number in range(30):
            bad['extra-%02d' % number] = 1
        message = self.message(bad)
        self.assertIn('unknown fields:', message)
        self.assertIn('(+%d more)' % (30 - briefing.FIELD_NAME_COUNT), message)
        self.assertEqual(message.count('extra-'), briefing.FIELD_NAME_COUNT)
        self.assertLess(len(message), 400)

    def test_missing_fields_stay_named_and_bounded(self):
        bad = checkpoint(rows())
        for field in ('summary', 'next_action', 'open_items', 'resolved'):
            del bad[field]
        message = self.message(bad)
        self.assertIn('missing fields:', message)
        self.assertIn('open_items', message)
        self.assertLess(len(message), 300)

    def test_short_unknown_field_is_still_named(self):
        bad = checkpoint(rows())
        bad['extra_field'] = 1
        self.assertIn('unknown fields: extra_field', self.message(bad))


def fail_run(argv):
    raise AssertionError('help must not invoke the native command runner: %r' % (argv,))


class HelpConsistencyTests(unittest.TestCase):
    """Help is recognised uniformly and never runs a native command."""

    def test_help_after_a_positional_or_another_flag(self):
        for action, args in (('review', [TASK, '--help']), ('handoff', ['--json', '--help']),
                             ('handoff', [TASK, '-h']), ('review', ['--json', TASK, '--help'])):
            with self.subTest(action=action, args=args):
                payload = work.execute(Path('.'), 'alice/session', action, args, {}, fail_run)
                self.assertEqual(payload['command'], action)
                self.assertTrue(payload['usage'].startswith(action))

    def test_work_help_after_options_is_side_effect_free(self):
        calls = []

        def run(argv):
            calls.append(argv)
            raise AssertionError('work help must not run a native command')

        payload = work.execute(Path('.'), 'alice/session', 'work',
                               ['--state', 'none', '-h'], {}, run)
        self.assertEqual(calls, [])
        self.assertEqual(payload['command'], 'work')

    def test_option_value_h_is_still_an_option_error(self):
        with self.assertRaises(ValueError) as caught:
            work.execute(Path('.'), 'alice/session', 'work', ['--owner', '-h'], {},
                         lambda argv: '')
        message = str(caught.exception)
        self.assertIn('--owner', message)
        self.assertNotIn('"command"', message)

    def test_brief_history_and_checkpoint_expose_help(self):
        for action in ('brief', 'history', 'checkpoint'):
            with self.subTest(action=action):
                output = briefing.execute(Path('.'), Path('.'), 'example', 'alice/session',
                                          action, [TASK, '--help'], {}, fail_run)
                payload = json.loads(output)
                self.assertEqual(payload['command'], action)
                self.assertTrue(payload['usage'].startswith(action))
                self.assertIn('limits', payload)

    def test_help_options_list_help_and_json_for_every_command(self):
        for action in ('work', 'review', 'handoff', 'brief', 'history', 'checkpoint'):
            with self.subTest(action=action):
                flags = [option['flag'] for option in work.help_payload(action)['options']]
                self.assertIn('-h, --help', flags)
                self.assertIn('--json', flags)

    def test_brief_limit_mistake_names_the_correct_option(self):
        with self.assertRaisesRegex(ValueError, 'hint: use --items-limit'):
            briefing.parse_args('brief', [TASK, '--limit', '3'])
        with self.assertRaisesRegex(ValueError, 'hint: use --items-offset'):
            briefing.parse_args('brief', [TASK, '--offset', '2'])
        self.assertEqual(briefing.parse_args('history', [TASK, '--limit', '3']).limit, 3)

    def test_checkpoint_help_documents_the_field_name_bound(self):
        payload = work.help_payload('checkpoint')
        self.assertIn('%d names' % briefing.FIELD_NAME_COUNT,
                      payload['limits']['error field names'])


class CheckpointJsonFlagTests(unittest.TestCase):
    """`checkpoint --json` is accepted in any position, and help says so."""

    def run_checkpoint(self, args):
        data = rows()
        text = canonical_bytes(checkpoint(data)).decode()
        calls = []

        def run(argv):
            calls.append(argv)
            if argv[:1] == ['export']:
                return '\n'.join(json.dumps(row) for row in data) + '\n'
            if argv[:2] == ['comments', 'add']:
                return json.dumps({'id': 'cp-new'}) + '\n'
            raise AssertionError('unexpected native command %r' % (argv,))

        output = briefing.execute(KIT, KIT, PROJECT, 'alice/session', 'checkpoint',
                                  list(args), {'0': {'flag': '--file', 'text': text}}, run)
        return json.loads(output), calls

    def test_json_is_accepted_in_every_position(self):
        positions = ([TASK, '@attachment:0', '--json'],
                     ['--json', TASK, '@attachment:0'],
                     [TASK, '--json', '@attachment:0'])
        for args in positions:
            with self.subTest(args=args):
                result, calls = self.run_checkpoint(args)
                self.assertEqual(result['comment_id'],'cp-new')
                self.assertFalse(result['reconciled'])
                self.assertEqual(result['covered'],0)  # default writer keeps legacy shape/unknown coverage
                self.assertLessEqual(result['bytes'],briefing.CHECKPOINT_MAX_BYTES)
                self.assertEqual(calls[-1][:2], ['comments', 'add'])

    def test_json_does_not_change_the_saved_checkpoint(self):
        self.assertEqual(self.run_checkpoint([TASK, '@attachment:0'])[0],
                         self.run_checkpoint([TASK, '@attachment:0', '--json'])[0])

    def test_json_alone_still_names_the_usable_form(self):
        with self.assertRaisesRegex(ValueError, r'--file checkpoint\.json'):
            briefing.execute(KIT, KIT, PROJECT, 'alice/session', 'checkpoint',
                             [TASK, '--json'], {}, fail_run)

    def test_help_usage_and_option_list_agree_with_the_behaviour(self):
        payload = work.help_payload('checkpoint')
        self.assertIn('--json', payload['usage'])
        self.assertIn('[--json]', payload['usage'])
        option = next(entry for entry in payload['options'] if entry['flag'] == '--json')
        self.assertIn('any position', option['description'])
        self.assertTrue(any('--json' in note for note in payload['notes']))
        # The documented positions are exactly the ones the command accepts.
        self.run_checkpoint([TASK, '@attachment:0', '--json'])


class RawCommentsPassthroughContractTests(unittest.TestCase):
    """`comments list TASK --json` stays a raw, parseable `bd` passthrough."""

    def invoke(self, response, action_args):
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / 'config.json'
            config.write_text('{}', encoding='utf-8')
            with patch.object(sys, 'argv', ['client.py', '--config', str(config),
                                            '--project', 'example', '--actor',
                                            'alice/session', '--', *action_args]), \
                    patch.object(client, 'request', return_value=response) as request, \
                    patch('sys.stdout', new_callable=io.StringIO) as output, \
                    patch('sys.stderr', new_callable=io.StringIO):
                code = client.main()
        return code, output.getvalue(), request

    def test_comments_list_json_is_forwarded_verbatim_and_parses(self):
        body = json.dumps([{'id': '1', 'text': 'a comment'}])
        code, output, request = self.invoke(
            dict(stdout=body + '\n', stderr='', returncode=0),
            ['comments', 'list', TASK, '--json'])
        self.assertEqual(code, 0)
        self.assertEqual(request.call_args.args[3], ['comments', 'list', TASK, '--json'])
        self.assertEqual(request.call_args.args[4], 'bd')
        self.assertEqual(json.loads(output), [{'id': '1', 'text': 'a comment'}])

    def test_comments_task_json_keeps_the_flag_at_the_end(self):
        code, output, request = self.invoke(
            dict(stdout='[]\n', stderr='', returncode=0), ['comments', TASK, '--json'])
        self.assertEqual(code, 0)
        self.assertEqual(request.call_args.args[3], ['comments', TASK, '--json'])
        self.assertEqual(json.loads(output), [])


class ClientCaptureTests(unittest.TestCase):
    """`--out` is a client-owned UTF-8 capture that no shell can re-encode."""

    def invoke(self, response, action_args, out=False):
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / 'config.json'
            config.write_text('{}', encoding='utf-8')
            destination = Path(directory) / 'result.json'
            argv = ['client.py', '--config', str(config), '--project', 'example',
                    '--actor', 'alice/session', *(['--out', str(destination)] if out else []),
                    '--', *action_args]
            with patch.object(sys, 'argv', argv), \
                    patch.object(client, 'request', return_value=response), \
                    patch('sys.stdout', new_callable=io.StringIO) as output, \
                    patch('sys.stderr', new_callable=io.StringIO) as error:
                code = client.main()
            written = destination.read_bytes() if destination.exists() else None
            return code, output.getvalue(), error.getvalue(), written

    def test_out_writes_utf8_without_bom_and_leaves_stdout_empty(self):
        title = 'unicode \u00fcn\u00efcode \u2713'
        body = json.dumps({'title': title, 'total': 1}, ensure_ascii=False)
        code, output, error, written = self.invoke(
            dict(stdout=body + '\n', stderr='warning: note\n', returncode=0),
            ['work', '--json'], out=True)
        self.assertEqual(code, 0)
        self.assertEqual(output, '')
        self.assertEqual(error, 'warning: note\n')
        self.assertIsNotNone(written)
        self.assertFalse(written.startswith(b'\xef\xbb\xbf'))
        self.assertEqual(written.decode('utf-8'), body + '\n')
        self.assertEqual(json.loads(written.decode('utf-8'))['title'], title)

    def test_out_on_failure_writes_no_file_and_keeps_the_error(self):
        code, output, error, written = self.invoke(
            dict(stdout='', stderr='ValueError: --limit must be 1..100\n', returncode=2),
            ['work', '--limit', '0'], out=True)
        self.assertEqual(code, 2)
        self.assertEqual(output, '')
        self.assertIn('--limit must be 1..100', error)
        self.assertIsNone(written)

    def test_without_out_the_client_still_writes_stdout(self):
        code, output, error, written = self.invoke(
            dict(stdout='{"owner": "alice"}\n', stderr='', returncode=0), ['work'])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(output)['owner'], 'alice')
        self.assertIsNone(written)


class CaptureEncodingPolicyTests(unittest.TestCase):
    """The documented BOM mapping decodes every PowerShell capture variant."""

    def test_documented_bom_mapping(self):
        payload = {'title': 'unicode \u00fcn\u00efcode \u2713'}
        text = json.dumps(payload, ensure_ascii=False)
        cases = ((b'\xff\xfe' + text.encode('utf-16-le'), 'utf-16'),
                 (b'\xef\xbb\xbf' + text.encode('utf-8'), 'utf-8-sig'),
                 (text.encode('utf-8'), 'utf-8'))
        for raw, expected in cases:
            with self.subTest(expected=expected):
                encoding = ('utf-16' if raw[:2] in (b'\xff\xfe', b'\xfe\xff')
                            else 'utf-8-sig' if raw[:3] == b'\xef\xbb\xbf' else 'utf-8')
                self.assertEqual(encoding, expected)
                self.assertEqual(json.loads(raw.decode(encoding)), payload)


class RevisionContractDocumentationTests(unittest.TestCase):
    """The contract states the reviewed native boundary and the capture paths."""

    def text(self):
        return (KIT / 'docs' / 'CLI_CONTRACT.md').read_text(encoding='utf-8')

    def test_native_boundary_is_documented(self):
        text = self.text()
        for phrase in ('[native output withheld', 'native stdout note:', 'sha256:',
                       '<path>', 'Native stdout is not JSON'):
            with self.subTest(phrase=phrase):
                self.assertIn(phrase, text)

    def test_raw_passthrough_is_documented_as_intentional(self):
        text = self.text()
        self.assertIn('Raw `bd` passthrough is intentionally unchanged', text)
        self.assertIn('Native stderr on success is forwarded verbatim', text)

    def test_field_name_bound_is_documented(self):
        self.assertIn('| any checkpoint error | listed unknown/missing field names |',
                      self.text())

    def test_help_rule_and_brief_hint_are_documented(self):
        text = self.text()
        self.assertIn('`work --owner -h`', text)
        self.assertIn('hint: use --items-limit for the unresolved-item page size', text)

    def test_capture_paths_and_bom_detection_are_documented(self):
        text = self.text()
        for phrase in ('FF FE', 'EF BB BF', 'utf-8-sig', 'cmd /c', '--out FILE'):
            with self.subTest(phrase=phrase):
                self.assertIn(phrase, text)

    def test_multi_document_and_whole_stream_null_policy_are_documented(self):
        text = self.text()
        for phrase in ('at most one data document per stream',
                       'Native stdout carries more than one JSON document',
                       'whole-stream `null`',
                       'warning/notice shape'):
            with self.subTest(phrase=phrase):
                self.assertIn(phrase, text)

    def test_checkpoint_json_flag_is_documented_with_its_usage(self):
        text = self.text()
        self.assertIn('checkpoint TASK --file checkpoint.json [--json]', text)
        self.assertIn('`--json` is accepted in any position', text)

    def test_tilde_and_space_broken_path_redaction_are_documented(self):
        text = self.text()
        self.assertIn('home-relative `~/`/`~\\` tokens', text)
        self.assertIn('`~/x` becomes', text)


class StreamOrderingAndBdEnvTests(unittest.TestCase):
    """kittrial-5bb.531 bug 4: narrow beads.role env for bd only, and stdout
    flushed before stderr across every client.py stdout+stderr emission site."""

    def test_bd_env_sets_beads_role_narrowly_without_changing_admin_environment(self):
        import admin
        base = {'PATH': '/usr/bin'}
        scoped = native.bd_env(base)
        self.assertNotIn('GIT_CONFIG_COUNT', base)
        self.assertEqual(scoped['GIT_CONFIG_COUNT'], '1')
        self.assertEqual(scoped['GIT_CONFIG_KEY_0'], 'beads.role')
        self.assertEqual(scoped['GIT_CONFIG_VALUE_0'], 'maintainer')

        existing = {
            'GIT_CONFIG_COUNT': '1',
            'GIT_CONFIG_KEY_0': 'user.name',
            'GIT_CONFIG_VALUE_0': 'alice',
        }
        appended = native.bd_env(existing)
        self.assertEqual(appended['GIT_CONFIG_COUNT'], '2')
        self.assertEqual(appended['GIT_CONFIG_KEY_0'], 'user.name')
        self.assertEqual(appended['GIT_CONFIG_VALUE_0'], 'alice')
        self.assertEqual(appended['GIT_CONFIG_KEY_1'], 'beads.role')
        self.assertEqual(appended['GIT_CONFIG_VALUE_1'], 'maintainer')

        preset = {
            'GIT_CONFIG_COUNT': '1',
            'GIT_CONFIG_KEY_0': 'beads.role',
            'GIT_CONFIG_VALUE_0': 'contributor',
        }
        kept = native.bd_env(preset)
        self.assertEqual(kept['GIT_CONFIG_COUNT'], '1')
        self.assertEqual(kept['GIT_CONFIG_VALUE_0'], 'contributor')

        for bad_count in ('abc', '-1'):
            malformed = {
                'GIT_CONFIG_COUNT': bad_count,
                'GIT_CONFIG_KEY_0': 'user.name',
                'GIT_CONFIG_VALUE_0': 'alice',
            }
            untouched = native.bd_env(malformed)
            self.assertEqual(untouched, malformed)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'deployment.private.json').write_text(
                json.dumps({'port': 13307, 'unit': 'u', 'password': 'pw', 'schema': 1}),
                encoding='utf-8',
            )
            env = admin.environment(root)
            self.assertNotIn('GIT_CONFIG_COUNT', env)
            self.assertNotIn('GIT_CONFIG_KEY_0', env)

    def test_client_flushes_stdout_before_stderr_under_merged_pipe(self):
        """Under a block-buffered stdout pipe merged with line-buffered stderr (2>&1),
        every stdout+stderr emission site in client.py must flush stdout before
        writing stderr so JSON always precedes any warning."""
        script = r'''
import json, os, sys, tempfile, types
from pathlib import Path
from unittest import mock

kit = Path(sys.argv[1])
mode = sys.argv[2]
sys.path.insert(0, str(kit))
import client

out_json = '{"ok": true}\n'
warn = 'warning: beads.role not configured\n'

if mode == 'emit':
    raise SystemExit(client._emit(0, out_json, warn, None))
elif mode == 'capability':
    fake_mod = types.SimpleNamespace(run=lambda args: (0, out_json, warn))
    with mock.patch.object(client, '_capabilities_module', return_value=fake_mod):
        raise SystemExit(client._capability(['list'], None))
elif mode == 'files-list':
    with mock.patch.object(client, '_frame_exchange',
                           return_value=({'returncode': 0, 'stdout': out_json, 'stderr': warn}, b'')):
        raise SystemExit(client._files_command(['list', 'demo-1'], {'host': 'x'}, 'demo', 'alice'))
elif mode == 'files-put':
    with tempfile.NamedTemporaryFile('wb', delete=False) as tf:
        tf.write(b'hello')
        path = tf.name
    try:
        with mock.patch.object(client, '_frame_exchange',
                               return_value=({'returncode': 0, 'stdout': out_json, 'stderr': warn}, b'')):
            raise SystemExit(client._files_command(['put', 'demo-1', path, '--direction', 'to-worker'],
                                                   {'host': 'x'}, 'demo', 'alice'))
    finally:
        os.unlink(path)
elif mode == 'main':
    with tempfile.NamedTemporaryFile('w', encoding='utf-8', suffix='.json', delete=False) as cfg:
        json.dump({'host': 'example', 'user': 'u'}, cfg)
        cfg_path = cfg.name
    try:
        sys.argv = ['client.py', '--config', cfg_path, '--project', 'demo',
                    '--actor', 'alice', 'ref', 'list']
        with mock.patch.object(client, 'request',
                               return_value={'returncode': 0, 'stdout': out_json, 'stderr': warn}):
            raise SystemExit(client.main())
    finally:
        os.unlink(cfg_path)
else:
    raise SystemExit(99)
'''
        for mode in ('emit', 'capability', 'files-list', 'files-put', 'main'):
            with self.subTest(mode=mode):
                import os
                env = dict(os.environ)
                env.pop('PYTHONUNBUFFERED', None)
                proc = subprocess.run(
                    [sys.executable, '-c', script, str(KIT), mode],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    encoding='utf-8',
                    env=env,
                    timeout=30,
                )
                self.assertEqual(proc.returncode, 0, proc.stdout)
                self.assertEqual(
                    proc.stdout,
                    '{"ok": true}\nwarning: beads.role not configured\n',
                )

    def _reset_git_version_cache(self):
        saved_cache = dict(native._GIT_VERSION_CACHE)
        saved_warned = set(native._GIT_VERSION_WARNED)
        def restore():
            native._GIT_VERSION_CACHE.clear()
            native._GIT_VERSION_CACHE.update(saved_cache)
            native._GIT_VERSION_WARNED.clear()
            native._GIT_VERSION_WARNED.update(saved_warned)
        self.addCleanup(restore)
        native._GIT_VERSION_CACHE.clear()
        native._GIT_VERSION_WARNED.clear()

    def test_bd_env_git_version_warning_numeric_once_and_caching(self):
        """kittrial-5bb.614: numeric (major, minor) compare (< 2.31 warns once per
        resolved git path per process on sys.stderr, cached per resolved git binary,
        timeout <= 2 s, returned dict unchanged)."""
        import io
        from unittest import mock

        self.assertLessEqual(native._GIT_VERSION_TIMEOUT, 2.0)
        expected_dict = {
            'PATH': '/synthetic/bin',
            'GIT_CONFIG_KEY_0': 'beads.role',
            'GIT_CONFIG_VALUE_0': 'maintainer',
            'GIT_CONFIG_COUNT': '1',
        }
        cases = [
            ('2.4.0', True),
            ('2.30.9', True),
            ('2.31.0', False),
            ('2.100.1', False),
        ]
        for ver_str, should_warn in cases:
            with self.subTest(version=ver_str):
                self._reset_git_version_cache()
                err = io.StringIO()
                with mock.patch.object(native.shutil, 'which', return_value='/synthetic/bin/git'), \
                     mock.patch.object(native, '_run_git_probe', return_value=(0, f'git version {ver_str}\n')) as mock_probe, \
                     mock.patch.object(native.sys, 'stderr', err):
                    first = native.bd_env({'PATH': '/synthetic/bin'})
                    second = native.bd_env({'PATH': '/synthetic/bin'})
                self.assertEqual(first, expected_dict)
                self.assertEqual(second, expected_dict)
                self.assertEqual(mock_probe.call_count, 1, 'git --version must be cached per resolved git path')
                lines = [ln for ln in err.getvalue().splitlines() if ln.strip()]
                if should_warn:
                    self.assertEqual(len(lines), 1, f'expected exactly 1 warning line, got {lines!r}')
                    self.assertIn('2.31', lines[0])
                    self.assertIn('GIT_CONFIG_COUNT', lines[0])
                else:
                    self.assertEqual(lines, [], f'unexpected warning for git {ver_str}: {lines!r}')

    def test_bd_env_git_version_unknown_errors_and_early_return_skip_probe(self):
        """kittrial-5bb.614: missing git, OSError, TimeoutExpired, non-zero rc, and garbage
        output cache 'unknown' silently without raising; early-return paths never probe."""
        import io
        from unittest import mock

        expected_dict = {
            'PATH': '/synthetic/bin',
            'GIT_CONFIG_KEY_0': 'beads.role',
            'GIT_CONFIG_VALUE_0': 'maintainer',
            'GIT_CONFIG_COUNT': '1',
        }

        # 1. Missing git (shutil.which returns None)
        self._reset_git_version_cache()
        err = io.StringIO()
        with mock.patch.object(native.shutil, 'which', return_value=None), \
             mock.patch.object(native, '_run_git_probe', return_value=(0, 'git version 2.40.0\n')) as mock_probe, \
             mock.patch.object(native.sys, 'stderr', err):
            res1 = native.bd_env({'PATH': '/synthetic/bin'})
            res2 = native.bd_env({'PATH': '/synthetic/bin'})
        self.assertEqual(res1, expected_dict)
        self.assertEqual(res2, expected_dict)
        self.assertEqual(mock_probe.call_count, 0)
        self.assertEqual(err.getvalue(), '')
        self.assertEqual(native._GIT_VERSION_CACHE.get(''), 'unknown')

        # 2. Failure / unparseable outputs all cache 'unknown' and stay silent
        failure_modes = [
            ('oserror', mock.Mock(side_effect=OSError('no exec'))),
            ('timeout', mock.Mock(side_effect=subprocess.TimeoutExpired(['git', '--version'], 2.0))),
            ('nonzero', mock.Mock(return_value=(1, 'git version 2.20.0\n'))),
            ('garbage', mock.Mock(return_value=(0, 'not a version\n'))),
        ]
        for label, probe_mock in failure_modes:
            with self.subTest(failure=label):
                self._reset_git_version_cache()
                err = io.StringIO()
                with mock.patch.object(native.shutil, 'which', return_value='/synthetic/bin/git'), \
                     mock.patch.object(native, '_run_git_probe', probe_mock), \
                     mock.patch.object(native.sys, 'stderr', err):
                    r1 = native.bd_env({'PATH': '/synthetic/bin'})
                    r2 = native.bd_env({'PATH': '/synthetic/bin'})
                self.assertEqual(r1, expected_dict)
                self.assertEqual(r2, expected_dict)
                self.assertEqual(probe_mock.call_count, 1)
                self.assertEqual(err.getvalue(), '')
                self.assertEqual(native._GIT_VERSION_CACHE.get('/synthetic/bin/git'), 'unknown')

        # 3. Early-return paths (malformed/negative GIT_CONFIG_COUNT, beads.role already set) MUST NOT probe
        early_envs = [
            {'PATH': '/synthetic/bin', 'GIT_CONFIG_COUNT': 'abc', 'GIT_CONFIG_KEY_0': 'user.name', 'GIT_CONFIG_VALUE_0': 'a'},
            {'PATH': '/synthetic/bin', 'GIT_CONFIG_COUNT': '-1', 'GIT_CONFIG_KEY_0': 'user.name', 'GIT_CONFIG_VALUE_0': 'a'},
            {'PATH': '/synthetic/bin', 'GIT_CONFIG_COUNT': '1', 'GIT_CONFIG_KEY_0': 'beads.role', 'GIT_CONFIG_VALUE_0': 'contributor'},
        ]
        for env_in in early_envs:
            with self.subTest(early=env_in['GIT_CONFIG_COUNT'] + ':' + env_in['GIT_CONFIG_KEY_0']):
                self._reset_git_version_cache()
                err = io.StringIO()
                with mock.patch.object(native.shutil, 'which', return_value='/synthetic/bin/git') as mock_which, \
                     mock.patch.object(native, '_run_git_probe', return_value=(0, 'git version 2.40.0\n')) as mock_probe, \
                     mock.patch.object(native.sys, 'stderr', err):
                    out = native.bd_env(env_in)
                self.assertEqual(out, env_in)
                self.assertEqual(mock_which.call_count, 0)
                self.assertEqual(mock_probe.call_count, 0)
                self.assertEqual(err.getvalue(), '')

    def test_bd_env_git_version_stderr_none_or_closed_never_raises(self):
        """kittrial-5bb.614 r2/r3 (MUST 1 + Opus Note B / X1): unusable sys.stderr
        (None, closed, or BrokenPipeError OSError) never fails bd_env."""
        import errno
        import io
        from unittest import mock

        class _BrokenPipeStderr:
            def write(self, _text):
                raise BrokenPipeError(errno.EPIPE, 'Broken pipe')

        expected_dict = {
            'PATH': '/synthetic/bin',
            'GIT_CONFIG_KEY_0': 'beads.role',
            'GIT_CONFIG_VALUE_0': 'maintainer',
            'GIT_CONFIG_COUNT': '1',
        }
        closed_err = io.StringIO()
        closed_err.close()
        for label, bad_stderr in [('none', None), ('closed', closed_err), ('broken-pipe', _BrokenPipeStderr())]:
            with self.subTest(stderr=label):
                self._reset_git_version_cache()
                with mock.patch.object(native.shutil, 'which', return_value='/synthetic/bin/git'), \
                     mock.patch.object(native, '_run_git_probe', return_value=(0, 'git version 2.4.0\n')), \
                     mock.patch.object(native.sys, 'stderr', bad_stderr):
                    try:
                        out = native.bd_env({'PATH': '/synthetic/bin'})
                    except (OSError, ValueError, AttributeError) as exc:
                        self.fail(f'bd_env raised {type(exc).__name__} with stderr={label}: {exc}')
                self.assertEqual(out, expected_dict)

    def test_bd_env_git_version_anchored_banner_and_concurrent_barrier_lock(self):
        """kittrial-5bb.614 r2/r3 (Opus SHOULD 1 & 2 + Note C / X5): anchor regex to ^git version
        and verify _GIT_VERSION_LOCK serializes concurrent first-probe callers to 1 probe and 1 warning."""
        import io
        import threading
        import time
        from unittest import mock

        expected_dict = {
            'PATH': '/synthetic/bin',
            'GIT_CONFIG_KEY_0': 'beads.role',
            'GIT_CONFIG_VALUE_0': 'maintainer',
            'GIT_CONFIG_COUNT': '1',
        }
        # 1. Anchored banner regex (SHOULD 2 + Opus Note C / X5)
        banner_cases = [
            ('hub-wrapper-new-git', 'hub version 2.14.2\ngit version 2.40.0\n', False, (2, 40)),
            ('warning-prefix-new-git', 'warning: config 1.2 deprecated\ngit version 2.45.0\n', False, (2, 45)),
            ('no-git-banner', 'hub version 2.14.2\n', False, 'unknown'),
            ('text-before-version-same-line', 'wrapper: git version 2.25.1\n', False, 'unknown'),
            ('warning-prefix-old-git', 'warning: config 1.2 deprecated\ngit version 2.30.9\n', True, (2, 30)),
        ]
        for label, stdout_text, should_warn, expected_cached in banner_cases:
            with self.subTest(banner=label):
                self._reset_git_version_cache()
                err = io.StringIO()
                with mock.patch.object(native.shutil, 'which', return_value='/synthetic/bin/git'), \
                     mock.patch.object(native, '_run_git_probe', return_value=(0, stdout_text)), \
                     mock.patch.object(native.sys, 'stderr', err):
                    out = native.bd_env({'PATH': '/synthetic/bin'})
                self.assertEqual(out, expected_dict)
                self.assertEqual(native._GIT_VERSION_CACHE.get('/synthetic/bin/git'), expected_cached)
                lines = [ln for ln in err.getvalue().splitlines() if ln.strip()]
                if should_warn:
                    self.assertEqual(len(lines), 1, lines)
                    self.assertIn('git 2.30', lines[0])
                else:
                    self.assertEqual(lines, [], f'unexpected warning for {label}: {lines!r}')

        # 2. Barrier concurrency test (SHOULD 1): N threads enter bd_env at once -> 1 probe, 1 warning
        self._reset_git_version_cache()
        n_threads = 8
        barrier = threading.Barrier(n_threads)
        calls = []
        call_lock = threading.Lock()
        err = io.StringIO()
        results = []

        def slow_git(*args, **kwargs):
            with call_lock:
                calls.append(1)
            time.sleep(0.05)
            return (0, 'git version 2.4.0\n')

        def worker():
            barrier.wait()
            results.append(native.bd_env({'PATH': '/synthetic/bin'}))

        with mock.patch.object(native.shutil, 'which', return_value='/synthetic/bin/git'), \
             mock.patch.object(native, '_run_git_probe', side_effect=slow_git), \
             mock.patch.object(native.sys, 'stderr', err):
            threads = [threading.Thread(target=worker) for _ in range(n_threads)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=10)
        self.assertEqual(len(results), n_threads)
        self.assertTrue(all(r == expected_dict for r in results))
        self.assertEqual(len(calls), 1, f'expected exactly 1 git probe across {n_threads} threads, got {len(calls)}')
        lines = [ln for ln in err.getvalue().splitlines() if ln.strip()]
        self.assertEqual(len(lines), 1, f'expected exactly 1 warning line across {n_threads} threads, got {lines!r}')

    def test_bd_env_git_probe_does_not_reach_injected_subprocess_fakes(self):
        """kittrial-5bb.614 r3 (MUST probe-breaks-subprocess-seams): bd_env's git --version
        probe must NOT call subprocess.run or monkey-patched subprocess.Popen, and must enforce
        <=2 s timeout with kill+drain on TimeoutExpired."""
        import io
        import os
        import stat
        import tempfile
        from unittest import mock

        # 1. Under injected subprocess.run / subprocess.Popen fakes that forbid unexpected argv,
        #    bd_env never calls either fake (fails on r2 where _probe_git_version called subprocess.run).
        self._reset_git_version_cache()
        def forbid_run(argv, *args, **kwargs):
            raise AssertionError(f'injected subprocess.run saw unexpected argv: {argv!r}')
        def forbid_popen(argv, *args, **kwargs):
            raise AssertionError(f'injected subprocess.Popen saw unexpected argv: {argv!r}')

        if os.name != 'nt':
            with tempfile.TemporaryDirectory() as tmp:
                fake_git = Path(tmp) / 'git'
                fake_git.write_text('#!/bin/sh\necho "git version 2.30.1"\n', encoding='utf-8')
                fake_git.chmod(fake_git.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
                err = io.StringIO()
                with mock.patch.object(subprocess, 'run', side_effect=forbid_run) as run_fake, \
                     mock.patch.object(subprocess, 'Popen', side_effect=forbid_popen) as popen_fake, \
                     mock.patch.object(native.sys, 'stderr', err):
                    out = native.bd_env({'PATH': tmp})
                self.assertEqual(run_fake.call_count, 0)
                self.assertEqual(popen_fake.call_count, 0)
                self.assertEqual(out['GIT_CONFIG_COUNT'], '1')
                self.assertEqual(native._GIT_VERSION_CACHE.get(str(fake_git)), (2, 30))
                lines = [ln for ln in err.getvalue().splitlines() if ln.strip()]
                self.assertEqual(len(lines), 1, lines)
                self.assertIn('git 2.30', lines[0])
        else:
            self._reset_git_version_cache()
            with mock.patch.object(subprocess, 'run', side_effect=forbid_run) as run_fake, \
                 mock.patch.object(subprocess, 'Popen', side_effect=forbid_popen) as popen_fake:
                out = native.bd_env(dict(os.environ))
            self.assertEqual(run_fake.call_count, 0)
            self.assertEqual(popen_fake.call_count, 0)
            self.assertEqual(out['GIT_CONFIG_VALUE_0'], 'maintainer')

        # 2. Verify _run_git_probe enforces timeout <= 2.0 s, passes stdin=DEVNULL,
        # kills timed-out child, closes pipes, and waits with a short bound instead
        # of calling an unbounded proc.communicate().
        self._reset_git_version_cache()
        timeouts = []
        killed = []
        waits = []
        closed_streams = []
        popen_kwargs = []

        class _FakePipe:
            def __init__(self, name):
                self.name = name
            def close(self):
                closed_streams.append(self.name)

        class _HangingProc:
            returncode = -9
            def __init__(self):
                self.stdout = _FakePipe('stdout')
                self.stderr = _FakePipe('stderr')
            def __enter__(self):
                return self
            def __exit__(self, *exc):
                return False
            def communicate(self, timeout=None):
                if timeout is None:
                    raise AssertionError('unbounded proc.communicate() must not be called after kill()')
                timeouts.append(timeout)
                raise subprocess.TimeoutExpired(['/synthetic/bin/git', '--version'], timeout)
            def kill(self):
                killed.append(True)
            def wait(self, timeout=None):
                waits.append(timeout)
                return -9

        def fake_popen(argv, **kwargs):
            popen_kwargs.append((argv, kwargs))
            return _HangingProc()

        with mock.patch.object(native.shutil, 'which', return_value='/synthetic/bin/git'), \
             mock.patch.object(native, '_GIT_PROBE_POPEN', side_effect=fake_popen):
            native.bd_env({'PATH': '/synthetic/bin'})
        self.assertEqual(len(timeouts), 1)
        self.assertLessEqual(timeouts[0], 2.0)
        self.assertEqual(killed, [True])
        self.assertEqual(len(waits), 1)
        self.assertIsNotNone(waits[0])
        self.assertLessEqual(waits[0], 1.0)
        self.assertIn('stdout', closed_streams)
        self.assertIn('stderr', closed_streams)
        self.assertEqual(popen_kwargs[0][1].get('stdin'), subprocess.DEVNULL)
        self.assertEqual(native._GIT_VERSION_CACHE.get('/synthetic/bin/git'), 'unknown')

    def test_git_probe_non_utf8_banner_and_stderr_typeerror(self):
        """Pins Y6 (non-UTF-8 raw bytes decode) and N4 (stderr TypeError guard)."""
        from unittest import mock

        # Y6: non-UTF-8 raw bytes in git --version output decode with replacement, never raise.
        self._reset_git_version_cache()
        class _RawBytesProc:
            returncode = 0
            stdout = None
            stderr = None
            def __enter__(self):
                return self
            def __exit__(self, *exc):
                return False
            def communicate(self, timeout=None):
                return b'\xff\xfe\ngit version 2.30.1\n', b''
        err = io.StringIO()
        with mock.patch.object(native.shutil, 'which', return_value='/synthetic/raw/git'), \
             mock.patch.object(native, '_GIT_PROBE_POPEN', return_value=_RawBytesProc()), \
             mock.patch.object(native.sys, 'stderr', err):
            try:
                native.bd_env({'PATH': '/synthetic/raw'})
            except UnicodeDecodeError as exc:
                self.fail('bd_env raised UnicodeDecodeError on non-UTF-8 git banner: %s' % exc)
        self.assertEqual(native._GIT_VERSION_CACHE.get('/synthetic/raw/git'), (2, 30))
        self.assertIn('git 2.30', err.getvalue())

        # N4: sys.stderr.write raising TypeError never escapes bd_env.
        self._reset_git_version_cache()
        class _BadStderr:
            def write(self, _s):
                raise TypeError('binary stream')
        with mock.patch.object(native.shutil, 'which', return_value='/synthetic/raw/git'), \
             mock.patch.object(native, '_GIT_PROBE_POPEN', return_value=_RawBytesProc()), \
             mock.patch.object(native.sys, 'stderr', _BadStderr()):
            try:
                out = native.bd_env({'PATH': '/synthetic/raw'})
            except TypeError as exc:
                self.fail('bd_env raised TypeError on binary stderr: %s' % exc)
        self.assertEqual(out['GIT_CONFIG_COUNT'], '1')

    def test_git_probe_real_subprocess_timeout_bounded_under_3s(self):
        """Real-subprocess timeout pins (fails on r3: 5-8 s stall) plus Y5 stdin-DEVNULL pin."""
        import os
        import stat
        import time
        from unittest import mock

        if os.name == 'nt':
            return

        # Real-subprocess case 1: sh fake git sleeping 5 s must return in < 3.0 s.
        self._reset_git_version_cache()
        with tempfile.TemporaryDirectory() as tmp:
            fake_git = Path(tmp) / 'git'
            fake_git.write_text('#!/bin/sh\nsleep 5\n', encoding='utf-8')
            fake_git.chmod(fake_git.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
            t0 = time.monotonic()
            native.bd_env({'PATH': tmp})
            elapsed = time.monotonic() - t0
            self.assertLess(elapsed, 3.0, 'slow git probe stalled for %.2fs' % elapsed)
            self.assertEqual(native._GIT_VERSION_CACHE.get(str(fake_git)), 'unknown')

        # Real-subprocess case 2: sh fake git that backgrounds a child inheriting
        # stdout/stderr pipes must still return in < 3.0 s (fails on r3, which blocks ~8 s).
        self._reset_git_version_cache()
        with tempfile.TemporaryDirectory() as tmp:
            fake_git = Path(tmp) / 'git'
            fake_git.write_text('#!/bin/sh\nsleep 8 &\nsleep 8\n', encoding='utf-8')
            fake_git.chmod(fake_git.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
            t0 = time.monotonic()
            native.bd_env({'PATH': tmp})
            elapsed = time.monotonic() - t0
            self.assertLess(elapsed, 3.0, 'wrapper git with background child stalled for %.2fs' % elapsed)
            self.assertEqual(native._GIT_VERSION_CACHE.get(str(fake_git)), 'unknown')

        # Y5 real-subprocess pin: fake git reading stdin returns immediately because stdin=DEVNULL.
        self._reset_git_version_cache()
        with tempfile.TemporaryDirectory() as tmp:
            fake_git = Path(tmp) / 'git'
            fake_git.write_text('#!/bin/sh\ncat >/dev/null\necho "git version 2.30.1"\n', encoding='utf-8')
            fake_git.chmod(fake_git.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
            err = io.StringIO()
            t0 = time.monotonic()
            with mock.patch.object(native.sys, 'stderr', err):
                native.bd_env({'PATH': tmp})
            elapsed = time.monotonic() - t0
            self.assertLess(elapsed, 3.0, 'stdin-reading git stalled for %.2fs' % elapsed)
            self.assertEqual(native._GIT_VERSION_CACHE.get(str(fake_git)), (2, 30))
            self.assertIn('git 2.30', err.getvalue())


if __name__ == '__main__':
    unittest.main()
