"""Decision and requirement lookup against controlled project export fixtures."""
import importlib
import importlib.util
import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import decision_attest
import requirement_governance
import requirement_http
import requirement_owner_records
import test_decision_attest as decisions
from test_requirement_owner_records import ACCOUNT, OwnerNative


class ProjectNative(OwnerNative):
    def __call__(self, args):
        result = super().__call__(args)
        if args[0] == 'create' and '--dry-run' not in args:
            created = json.loads(result)
            if created['id'].startswith('req-'):
                row = self.row(created['id'])
                created['id'] = row['id'] = 'north-' + created['id']
                return json.dumps(created)
        return result


class LookupSourceTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / 'north'
        self.path.mkdir()
        self.authority = decisions.web_state()
        self.native = ProjectNative()
        self.native.row('job-1')['id'] = 'north-job-1'
        requirement_governance.initialize(self.path, 'north', ACCOUNT, 'creation-north')
        self.context = requirement_http.OwnerContext(
            'north', ACCOUNT, requirement_governance.current(self.path, 'north'))
        self.calls = []
        self.extra = ''
        self.over = False
        self.failure = None

    def module(self):
        self.assertIsNotNone(importlib.util.find_spec('lookup_sources'), 'Project lookup sources are unavailable')
        return importlib.import_module('lookup_sources')

    def decision(self, task='north-decision', description='Use the synthetic schedule.', **fields):
        row = decisions.row_of(description, id=task, created_at='2026-12-03T08:45:32-05:00', **fields)
        self.native.rows.append(row)
        return row

    def attest(self, row, project='north', author=decisions.COORD):
        proof = decision_attest.make_record(
            dict(schema_version=1, operation_id='fixture-' + row['id'], decision=row['id'],
                 digest=decision_attest.digest(row)), project=project, author=author,
            via='session', gated=False, at='2026-12-04T03:00:00Z')
        row['comments'].append(dict(id='comment-1', author=author, text=decision_attest.body(proof)))
        decision_attest.publish(self.path, proof)
        return proof

    def requirement(self):
        record = requirement_http.apply(self.path, self.context, 'create', {
            'kind': 'requirement', 'parent': 'north-job-1', 'title': 'Approved synthetic workflow',
            'description': 'Use the approved fixture schedule.'}, 'create-requirement', self.native)
        return requirement_http.apply(self.path, self.context, 'accept', self.expected(record),
                                      'accept-requirement', self.native, task=record['id'])

    @staticmethod
    def expected(record):
        return dict(expected_revision=record['revision'], expected_sha256=record['sha256'])

    def fixture_run(self, argv, max_bytes, timeout):
        self.calls.append((argv, max_bytes, timeout))
        self.assertEqual(['export', '--all'], argv)
        if self.failure:
            raise self.failure
        return subprocess.CompletedProcess(argv, 0, self.native(argv) + self.extra, ''), self.over

    def read(self, kinds=('decision', 'requirement')):
        return self.module().read(self.path, 'north', run=self.fixture_run,
                                  state=self.authority, operators=decisions.OPS, kinds=kinds)

    def test_both_sources_use_one_bounded_export_and_existing_evidence(self):
        self.module()
        proof = self.attest(self.decision())
        req = self.requirement()
        native_writes = list(self.native.writes())
        result = self.read()
        self.assertEqual([(['export', '--all'], 32 * 1024 * 1024, 10)], self.calls)
        self.assertEqual(native_writes, self.native.writes())
        decision, = (row for row in result['decision']['items'] if row['id'] == 'north-decision')
        requirement, = result['requirement']['items']
        self.assertEqual(('north-decision', 'counts', proof['sha256'], True),
                         (decision['id'], decision['authority'], decision['evidence_id'], decision['current']))
        self.assertEqual(('2026-12-04T03:00:00Z', 'attestation'), (decision['date'], decision['date_source']))
        self.assertEqual((req['id'], req['sha256'], 'accepted', True),
                         (requirement['id'], requirement['digest'], requirement['status'], requirement['current']))
        self.assertEqual({'decision': 'complete', 'requirement': 'complete'},
                         {kind: source['status'] for kind, source in result.items()})

    def test_requirement_uses_accepted_text_and_keeps_pending_label_distinct(self):
        self.module()
        req = self.requirement()
        newer = requirement_http.apply(self.path, self.context, 'revise', dict(
            self.expected(req), title='Pending replacement', description='A draft statement.'),
            'revise-requirement', self.native, req['id'])
        self.native.row(req['id']).update(title='Mutable tracker title', description='Mutable tracker body')
        hits = self.read(('requirement',))['requirement']['items']
        accepted, = (row for row in hits if row['current'])
        pending, = (row for row in hits if row['status'] == 'pending')
        self.assertEqual('Approved synthetic workflow', accepted['title'])
        self.assertEqual('Use the approved fixture schedule.', accepted['text'])
        self.assertEqual(newer['revision'], pending['revision'])
        self.assertFalse(pending['current'])
        self.assertNotIn('Mutable tracker', json.dumps(hits))

    def test_incomplete_requirement_evidence_never_produces_hit_or_false_empty(self):
        self.module()
        req = self.requirement()
        row = self.native.row(req['id'])
        row['comments'] = [comment for comment in row['comments']
                           if not comment['text'].startswith(requirement_owner_records.ACCEPTANCE_PREFIX)]
        result = self.read()
        self.assertEqual(('partial', []), (result['requirement']['status'], result['requirement']['items']))
        self.assertEqual('complete', result['decision']['status'])
        self.assertNotIn('approved fixture schedule', json.dumps(result))

    def test_terminal_state_uses_proof_and_keeps_admin_receipt_fields_out(self):
        self.module()
        req = self.requirement()
        requirement_http.apply(self.path, self.context, 'withdraw', dict(
            self.expected(req), expected_state_sha256=None, reason='Fixture private operator reason.'),
            'fixture-operator-receipt-id', self.native, req['id'])
        result = self.read(('requirement',))['requirement']
        retired, = (item for item in result['items'] if item['status'] == 'withdrawn')
        self.assertFalse(retired['current'])
        self.assertEqual('terminal', retired['date_source'])
        self.assertNotIn('fixture-operator-receipt-id', json.dumps(result))
        self.assertNotIn('Fixture private operator reason', json.dumps(result))

    def test_decision_trust_uses_live_standing_and_rejects_hidden_rows(self):
        self.module()
        self.attest(self.decision('north-live'))
        stale = self.decision('north-stale')
        self.attest(stale)
        stale['description'] = 'Modified after attestation'
        self.attest(self.decision('north-wrong-proof'), project='south')
        self.decision('north-anchor', labels=['reference'], comments=[
            {'text': 'Kind: reference-entry-v1\n{}'}])
        self.decision('north-event', issue_type='event', labels=['decision'])
        rows = {row['id']: row for row in self.read(('decision',))['decision']['items']}
        self.assertEqual({'north-live', 'north-stale', 'north-wrong-proof'}, set(rows))
        self.assertEqual('attestation-stale', rows['north-stale']['authority'])
        self.assertEqual('not-attested', rows['north-wrong-proof']['authority'])
        self.assertFalse(rows['north-stale']['current'])
        self.authority['memberships']['north'][decisions.COORD] = 'contributor'
        after = self.read(('decision',))['decision']['items']
        stale = next(row for row in after if row['id'] == 'north-live')
        self.assertEqual('attester-not-authorised', stale['authority'])
        self.assertFalse(stale['current'])

    def test_restored_native_ids_keep_lookup_and_attestations_use_current_project(self):
        self.module()
        old = self.decision('prior-project-22')
        self.attest(old, project='north')
        retained = self.decision('prior-project-25')
        self.attest(retained, project='south')
        result = self.read(('decision',))['decision']
        by_id = {row['id']: row for row in result['items']}
        self.assertEqual('complete', result['status'])
        self.assertEqual('counts', by_id[old['id']]['authority'])
        self.assertEqual('not-attested', by_id[retained['id']]['authority'])
        self.assertFalse(by_id[retained['id']]['current'])

    def test_snapshot_damage_keeps_healthy_results_and_marks_unknown_coverage(self):
        self.module()
        self.decision()
        self.extra = '{"id":"north-opaque","description":' + '[' * 801 + '{}'
        result = self.read()
        self.assertEqual(['north-decision'], [x['id'] for x in result['decision']['items']])
        self.assertEqual(['partial', 'partial'], [source['status'] for source in result.values()])
        self.assertNotIn('north-opaque', json.dumps(result))
        self.assertEqual(1, len(self.calls))

    def test_timeout_and_caps_do_not_look_like_a_complete_empty_export(self):
        module = self.module()
        empty = self.read()
        self.assertEqual(['complete', 'complete'], [source['status'] for source in empty.values()])
        self.failure = subprocess.TimeoutExpired(['fixture-credential-canary'], 10)
        timeout = self.read()
        self.assertEqual(['unavailable', 'unavailable'], [source['status'] for source in timeout.values()])
        self.assertNotIn('fixture-credential-canary', json.dumps(timeout))
        self.failure = None
        self.decision()
        self.over = True
        self.assertEqual('unavailable', self.read()['decision']['status'])
        self.over = False
        with patch.object(module, 'MAX_ROWS', 1):
            result = self.read()
        self.assertEqual('unavailable', result['decision']['status'])
        self.assertEqual([], result['decision']['items'])

    def test_generation_binds_visible_state_but_ignores_input_order_and_hidden_tasks(self):
        self.module()
        attested = self.attest(self.decision('north-first'))
        self.decision('north-second')
        first = self.read(('decision',))['decision']['generation']
        self.native.rows.reverse()
        self.native.seed('north-ordinary-task', 'Not a decision')
        self.assertEqual(first, self.read(('decision',))['decision']['generation'])
        self.authority['memberships']['north'][decisions.COORD] = 'viewer'
        self.assertNotEqual(first, self.read(('decision',))['decision']['generation'])
        self.assertEqual(64, len(attested['sha256']))

    def test_lookup_source_escapes_control_text_and_bounds_proof_reads(self):
        module = self.module()
        row = self.decision(description='Line 1\nLine 2\u202e\x1b' + 'x' * 5000)
        row['title'] = 'Sample\tTitle'
        self.attest(row)
        clean, = self.read(('decision',))['decision']['items']
        self.assertEqual('Sample Title', clean['title'])
        self.assertNotRegex(clean['text'], r'[\n\x1b\u202e]')
        self.assertLessEqual(len(clean['text']), 4096)
        with patch.object(module, 'MAX_DECISION_PROOFS', 0):
            source = self.read(('decision',))['decision']
        self.assertEqual(('partial', []), (source['status'], source['items']))

    def test_pending_terminal_receipt_does_not_start_a_native_recovery_probe(self):
        self.module()
        req = self.requirement()
        self.native.fail_comment_prefix = requirement_owner_records.STATE_PREFIX
        with self.assertRaisesRegex(ValueError, 'native comment failed'):
            requirement_http.apply(self.path, self.context, 'withdraw', dict(
                self.expected(req), expected_state_sha256=None, reason='Pending terminal fixture.'),
                'interrupted-withdrawal', self.native, req['id'])
        answer = self.read(('requirement',))['requirement']
        self.assertEqual(('partial', []), (answer['status'], answer['items']))
        self.assertEqual([(['export', '--all'], 32 * 1024 * 1024, 10)], self.calls)

    def test_requirement_journal_budget_leaves_decision_source_available(self):
        module = self.module()
        self.requirement()
        with patch.object(module, 'MAX_REQUIREMENT_RECEIPTS', 0, create=True):
            result = self.read()
        self.assertEqual(('unavailable', []), (result['requirement']['status'], result['requirement']['items']))
        self.assertIn('requirement-proof-limit', result['requirement']['issues'])
        self.assertEqual('complete', result['decision']['status'])
        self.assertEqual(1, len(self.calls))

    def test_unknown_source_is_refused_before_the_export(self):
        module = self.module()
        with self.assertRaises(ValueError):
            module.read(self.path, 'north', run=self.fixture_run, state=self.authority,
                        operators=decisions.OPS, kinds=('owner-statement',))
        self.assertEqual([], self.calls)

    # -- r2 additions (S1 M-A, M-D; S2 aggregate byte & time caps; S3 lock-free endpoint export) --

    def test_malformed_native_row_is_excluded_from_hits_not_only_flagged_partial(self):
        # S1 / M-A: a malformed decision row with a valid ID must NOT appear in hits.
        self.module()
        self.decision('north-good', title='Healthy Decision')
        malformed_row = {
            'id': 'north-malformed-dec',
            'title': 'Malformed Secret Leak',
            'description': 'Should never appear in lookup hits.',
            'status': 'open',
            'issue_type': 'decision',
            'labels': ['decision'],
            'comments': [],
            'created_at': '2026-12-03T00:00:00Z',
            'malformed': True,
        }
        self.extra = json.dumps(malformed_row)
        result = self.read(('decision',))['decision']
        self.assertEqual('partial', result['status'])
        self.assertIn('unreadable-native-row', result['issues'])
        self.assertEqual(['north-good'], [item['id'] for item in result['items']])
        self.assertNotIn('Malformed Secret Leak', json.dumps(result))
        self.assertNotIn('north-malformed-dec', json.dumps(result))

    def test_requirement_receipt_2048_cap_enforced_with_real_constant(self):
        # S1 / M-D: pin the real 2048-entry cap without monkey-patching MAX_REQUIREMENT_RECEIPTS.
        import requirement_terminal
        module = self.module()
        self.assertEqual(2048, module.MAX_REQUIREMENT_RECEIPTS)
        self.requirement()
        journal = self.path / requirement_terminal.JOURNAL
        journal.mkdir(parents=True, exist_ok=True)
        for index in range(2049):
            (journal / f'pad-{index:04d}.json').write_text('{}', encoding='utf-8')
        result = self.read()
        self.assertEqual(('unavailable', []), (result['requirement']['status'], result['requirement']['items']))
        self.assertIn('requirement-proof-limit', result['requirement']['issues'])
        self.assertEqual('complete', result['decision']['status'])

    def test_requirement_receipt_scan_aggregate_byte_budget_and_deadline(self):
        # S2: aggregate byte budget and monotonic deadline across the requirement receipt scan.
        import requirement_terminal
        module = self.module()
        self.assertTrue(hasattr(module, 'MAX_REQUIREMENT_SCAN_BYTES'))
        self.assertTrue(hasattr(module, 'MAX_REQUIREMENT_SCAN_SECONDS'))
        self.assertGreater(module.MAX_REQUIREMENT_SCAN_BYTES, 0)
        self.assertGreater(module.MAX_REQUIREMENT_SCAN_SECONDS, 0)
        self.requirement()
        journal = self.path / requirement_terminal.JOURNAL
        journal.mkdir(parents=True, exist_ok=True)
        # Three receipts well below per-file 64 KiB cap, exceeding a patched 4 KiB aggregate byte budget.
        for index in range(3):
            (journal / f'bulk-{index}.json').write_text(json.dumps({'pad': 'x' * 2000}), encoding='utf-8')
        with patch.object(module, 'MAX_REQUIREMENT_SCAN_BYTES', 4096):
            res_bytes = self.read()
        self.assertEqual(('unavailable', []), (res_bytes['requirement']['status'], res_bytes['requirement']['items']))
        self.assertIn('requirement-proof-limit', res_bytes['requirement']['issues'])
        self.assertEqual('complete', res_bytes['decision']['status'])

        # Deadline exceeded mid-scan via deterministic stepping monotonic clock.
        ticks = iter([0.0, 0.1, 100.0, 200.0])
        with patch.object(requirement_terminal.time, 'monotonic', side_effect=lambda: next(ticks, 200.0)):
            res_time = self.read()
        self.assertEqual(('unavailable', []), (res_time['requirement']['status'], res_time['requirement']['items']))
        self.assertIn('requirement-proof-limit', res_time['requirement']['issues'])
        self.assertEqual('complete', res_time['decision']['status'])

    def test_endpoint_lookup_sources_runs_outside_coordination_lock_and_rechecks_authority(self):
        # S3: export + scan must not hold the shared coordination lock, and must re-check authority post-read.
        import threading
        try:
            import endpoint
        except ModuleNotFoundError:
            self.skipTest('endpoint requires POSIX fcntl')
        import native
        from http_authority import AuthorityConfig, SCHEMA_VERSION

        scratch = TemporaryDirectory(prefix='s3-lock-')
        self.addCleanup(scratch.cleanup)
        root = Path(scratch.name)
        proj = root / 'projects' / 'north'
        (proj / '.beads').mkdir(parents=True)
        (proj / '.beads' / 'metadata.json').write_text('{}', encoding='utf-8')
        (root / 'bin').mkdir()
        (root / 'bin' / 'bd').write_text('#!/bin/sh\n', encoding='utf-8')
        (root / 'deployment.private.json').write_text(
            '{"operators":["operator"],"password":"x"}', encoding='utf-8'
        )
        store_path = root / 'http-state.json'
        lock_path = root / 'http-state.json.lock'
        store_path.write_text(json.dumps({
            'schema_version': SCHEMA_VERSION,
            'users': {'u-coord': {'id': 'u-coord', 'username': 'coord', 'display_name': 'Coord',
                                  'superuser': False, 'disabled': False}},
            'projects': {'north': {'id': 'north', 'archived': False}},
            'memberships': {'north': {'u-coord': 'coordinator'}},
            'sessions': {'s-hash': {'user_id': 'u-coord', 'revoked': False,
                                    'idle_expires': 9999999999, 'absolute_expires': 9999999999}},
            'credentials': {}, 'credential_tokens': {}, 'agents': {},
        }), encoding='utf-8')
        auth_cfg = AuthorityConfig(str(store_path), str(lock_path))
        req = {
            'project': 'north', 'actor': 'u-coord', 'action': 'lookup-sources',
            'args': ['decision'],
            'authority': {'via': 'session', 'session_hash': 's-hash', 'user_id': 'u-coord',
                          'project': 'north', 'capability': 'read'},
        }

        export_entered = threading.Event()
        release_export = threading.Event()

        def slow_export(argv, env, max_bytes, timeout=10):
            export_entered.set()
            release_export.wait(timeout=5.0)
            return subprocess.CompletedProcess(argv, 0, '', ''), False

        result_holder = {}

        def run_lookup():
            with patch.object(native, 'run_bounded', side_effect=slow_export):
                result_holder['ans'] = endpoint.execute(root, req, authority_config=auth_cfg,
                                                        require_authority=True)

        worker = threading.Thread(target=run_lookup)
        worker.start()
        self.assertTrue(export_entered.wait(timeout=3.0), 'slow export never started')
        # Acquire EXCLUSIVE coordination lock while lookup-sources export is in flight!
        import fcntl
        lock_file = (proj / '.coordination.lock').open('a')
        try:
            try:
                fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired_exclusive = True
                fcntl.flock(lock_file, fcntl.LOCK_UN)
            except BlockingIOError:
                acquired_exclusive = False
        finally:
            lock_file.close()
            release_export.set()
            worker.join(timeout=5.0)

        self.assertTrue(acquired_exclusive, 'exclusive writer was blocked by lookup-sources during export')
        self.assertEqual(0, result_holder['ans']['returncode'], result_holder['ans'])

        # Post-read re-check: revoking membership while export is in flight refuses the answer (403/404, no stdout).
        def revoking_export(argv, env, max_bytes, timeout=10):
            state = json.loads(store_path.read_text(encoding='utf-8'))
            state['memberships']['north'].pop('u-coord', None)
            store_path.write_text(json.dumps(state), encoding='utf-8')
            return subprocess.CompletedProcess(argv, 0, '', ''), False

        with patch.object(native, 'run_bounded', side_effect=revoking_export):
            refused = endpoint.execute(root, req, authority_config=auth_cfg, require_authority=True)
        self.assertEqual(2, refused.get('returncode'), refused)
        self.assertEqual('', refused.get('stdout'), refused)
        self.assertIn(refused.get('lookup_status'), (403, 404), refused)


if __name__ == '__main__':
    unittest.main()
