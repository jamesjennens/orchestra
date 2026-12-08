"""Tests for kittrial-5bb.680: CI-attested review verdicts and per-project CI gate.

Covers:
- Plan tests 1-11 (killing mutants K1-K16);
- Build conditions G2 (fail-closed missing gate + AST check of all 5 work.py
  forwarded review() sites), G1 (InProcessBackend._review_add enforcement),
  C1 (new kit refuses void-record on valid ci-bearing record; emergency runbook
  order), C2 (base-commit worktree oracle for records/apply_void/chain),
  C3 (one-way floor wording), I4(a/b/c) (refuse --mode required when
  review_workflow_writes is off; 5 sites; symlink+size only, no 0600 check).
"""
import ast
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import admin
import briefing
import endpoint
import http_service
import recovery
import review_workflow
import web_lifecycle
import work

BASE_COMMIT = '5f8c1714d76e06647281dc9265937cea384cba84'
TASK = 'kittrial-5bb.680'
AUTHOR = 'worker-session'
REVIEWER = 'reviewer-session'
OPERATOR = 'operator-main'
COMMIT_A = 'a' * 40
COMMIT_B = 'b' * 40
BASE_SHA = 'c' * 40
RUN_ID = 90000000001
REPO_SLUG = 'owner-org/kittrial-repo'
REQUIRED_JOBS = [
    'unit (ubuntu-latest, 3.10)',
    'unit (ubuntu-latest, 3.13)',
    'unit (windows-latest, 3.10)',
    'unit (windows-latest, 3.13)',
]


def green_ci(head_sha=COMMIT_A, *, run_id=RUN_ID, repo=REPO_SLUG, workflow='Tests', extra_jobs=None):
    jobs = {name: 'success' for name in REQUIRED_JOBS}
    if extra_jobs:
        jobs.update(extra_jobs)
    ci = {
        'run_id': run_id,
        'head_sha': head_sha,
        'workflow': workflow,
        'url': f'https://github.com/{repo}/actions/runs/{run_id}',
        'jobs': jobs,
    }
    return ci


def required_gate(repo=REPO_SLUG, workflow='Tests', jobs=None):
    return {
        'schema_version': 1,
        'mode': 'required',
        'repository': repo,
        'workflow': workflow,
        'required_jobs': list(REQUIRED_JOBS if jobs is None else jobs),
        'set_by': OPERATOR,
        'set_at': '2026-12-07T12:00:00Z',
    }


def off_gate():
    return {'mode': 'off'}


def make_issue(comments=None, assignee=AUTHOR):
    return {
        'id': TASK,
        'title': 'CI gate test task',
        'status': 'open',
        'issue_type': 'task',
        'assignee': assignee,
        'description': '',
        'labels': [],
        'comments': list(comments or []),
    }


def make_comment(cid, author, payload, created_at='2026-12-07T12:00:00Z'):
    return {
        'id': str(cid),
        'author': author,
        'created_at': created_at,
        'text': review_workflow.PREFIX + review_workflow.canonical_bytes(payload).decode('utf-8'),
    }


def contribute_payload(commit=COMMIT_A, op_id='op-contrib-1', previous=None, repo=REPO_SLUG):
    return {
        'schema_version': 1,
        'operation': 'contribute',
        'operation_id': op_id,
        'task': TASK,
        'previous': previous,
        'repository': repo,
        'commit': commit,
        'base_commit': BASE_SHA,
        'supersedes': None,
        'delivery': {'kind': 'remote', 'remote': f'https://github.com/{repo}.git', 'branch': 'review/test'},
        'summary': 'Delivered revision for CI gate test.',
    }


def approve_payload(contrib_id='1', previous='1', op_id='op-approve-1', ci=None, include_ci_key=False):
    p = {
        'schema_version': 1,
        'operation': 'approve',
        'operation_id': op_id,
        'task': TASK,
        'previous': previous,
        'contribution': contrib_id,
        'summary': 'Reviewed and verified.',
    }
    if ci is not None or include_ci_key:
        p['ci'] = ci
    return p


def rc_payload(contrib_id='1', previous='1', op_id='op-rc-1', ci=None, include_ci_key=False):
    p = {
        'schema_version': 1,
        'operation': 'request-changes',
        'operation_id': op_id,
        'task': TASK,
        'previous': previous,
        'contribution': contrib_id,
        'items': [{'id': 'i1', 'text': 'Fix failing check'}],
    }
    if ci is not None or include_ci_key:
        p['ci'] = ci
    return p


def respond_payload(contrib_id='1', previous='2', op_id='op-resp-1'):
    return {
        'schema_version': 1,
        'operation': 'respond',
        'operation_id': op_id,
        'task': TASK,
        'previous': previous,
        'contribution': contrib_id,
        'resolutions': [{'request': previous, 'item': 'i1', 'reason': 'Fixed in test', 'evidence': 'Verified locally'}],
    }


class FakeNative:
    def __init__(self, issue):
        self.issue = issue
        self.writes = []
        self._next_id = len(issue['comments']) + 1

    def __call__(self, argv):
        if argv[:2] == ['export', '--all']:
            return json.dumps(self.issue) + '\n'
        if argv[:2] == ['comments', 'add']:
            cid = str(self._next_id)
            self._next_id += 1
            self.writes.append(argv)
            self.issue['comments'].append({
                'id': cid,
                'author': REVIEWER,
                'created_at': '2026-12-07T12:05:00Z',
                'text': argv[3],
            })
            return json.dumps({'id': cid})
        if argv[:1] == ['update']:
            return json.dumps(self.issue)
        if argv[:2] == ['merge-slot', 'check']:
            return json.dumps({'available': True})
        if argv[:1] == ['show']:
            return json.dumps([])
        raise AssertionError(f'Unexpected native argv: {argv}')


def ready_issue(commit=COMMIT_A, repo=REPO_SLUG):
    c1 = make_comment('1', AUTHOR, contribute_payload(commit=commit, repo=repo))
    return make_issue([c1])


def init_deployment(tmp_dir, *, review_writes=False, projects=('proj',)):
    root = Path(tmp_dir) / 'runtime'
    root.mkdir(parents=True, exist_ok=True)
    cfg = {
        'operators': [OPERATOR],
        'review_workflow_writes': review_writes,
    }
    (root / 'deployment.private.json').write_text(json.dumps(cfg), encoding='utf-8')
    proj_dirs = {}
    for name in projects:
        pd = root / 'projects' / name
        pd.mkdir(parents=True, exist_ok=True)
        proj_dirs[name] = pd
    return root, proj_dirs


class TestReviewCiGateCore(unittest.TestCase):
    """Plan tests 1-6: head match, missing/non-green jobs, skipped release, request-changes, repo/workflow."""

    def test_1_head_mismatch_refused_on_approve_and_request_changes(self):
        issue = ready_issue(commit=COMMIT_A)
        native = FakeNative(issue)
        with self.assertRaisesRegex(ValueError, r'ci\.head_sha.*does not match'):
            review_workflow.execute(
                [issue], TASK, REVIEWER,
                approve_payload(ci=green_ci(head_sha=COMMIT_B)),
                native, operators=[OPERATOR], review_writes=True, ci_gate=required_gate(),
            )
        self.assertEqual(native.writes, [])

        # Also refused on request-changes when ci is supplied (even with gate off).
        with self.assertRaisesRegex(ValueError, r'ci\.head_sha.*does not match'):
            review_workflow.execute(
                [issue], TASK, REVIEWER,
                rc_payload(ci=green_ci(head_sha=COMMIT_B)),
                native, operators=[OPERATOR], review_writes=True, ci_gate=off_gate(),
            )
        self.assertEqual(native.writes, [])

    def test_2_missing_required_job_refused(self):
        issue = ready_issue()
        native = FakeNative(issue)
        ci = green_ci()
        missing_job = REQUIRED_JOBS[-1]
        del ci['jobs'][missing_job]
        with self.assertRaisesRegex(ValueError, r'missing required job'):
            review_workflow.execute(
                [issue], TASK, REVIEWER,
                approve_payload(ci=ci),
                native, operators=[OPERATOR], review_writes=True, ci_gate=required_gate(),
            )
        self.assertEqual(native.writes, [])

    def test_3_non_green_required_and_failing_extra_jobs_refused(self):
        for bad_conclusion in ('failure', 'cancelled', 'timed_out', 'skipped'):
            issue = ready_issue()
            native = FakeNative(issue)
            ci = green_ci()
            ci['jobs'][REQUIRED_JOBS[0]] = bad_conclusion
            with self.assertRaisesRegex(ValueError, r'is not green'):
                review_workflow.execute(
                    [issue], TASK, REVIEWER,
                    approve_payload(ci=ci),
                    native, operators=[OPERATOR], review_writes=True, ci_gate=required_gate(),
                )
            self.assertEqual(native.writes, [])

        # Failing extra job refused too.
        issue = ready_issue()
        native = FakeNative(issue)
        ci = green_ci(extra_jobs={'release': 'failure'})
        with self.assertRaisesRegex(ValueError, r'is not green.*release=failure'):
            review_workflow.execute(
                [issue], TASK, REVIEWER,
                approve_payload(ci=ci),
                native, operators=[OPERATOR], review_writes=True, ci_gate=required_gate(),
            )
        self.assertEqual(native.writes, [])

    def test_4_skipped_or_absent_release_job_accepted(self):
        for extra in ({'release': 'skipped'}, None):
            issue = ready_issue()
            native = FakeNative(issue)
            res = review_workflow.execute(
                [issue], TASK, REVIEWER,
                approve_payload(ci=green_ci(extra_jobs=extra)),
                native, operators=[OPERATOR], review_writes=True, ci_gate=required_gate(),
            )
            self.assertEqual(res['review_state'], 'awaiting-integration')
            self.assertEqual(len(native.writes), 1)

    def test_5_request_changes_optional_and_allows_red_ci(self):
        # Accepted without ci even when gate is required.
        issue = ready_issue()
        native = FakeNative(issue)
        res = review_workflow.execute(
            [issue], TASK, REVIEWER,
            rc_payload(),
            native, operators=[OPERATOR], review_writes=False, ci_gate=required_gate(),
        )
        self.assertEqual(res['review_state'], 'changes-requested')

        # Accepted with red ci on matching head_sha when review_writes=True.
        issue2 = ready_issue()
        native2 = FakeNative(issue2)
        red_ci = green_ci()
        red_ci['jobs'][REQUIRED_JOBS[1]] = 'failure'
        res2 = review_workflow.execute(
            [issue2], TASK, REVIEWER,
            rc_payload(ci=red_ci),
            native2, operators=[OPERATOR], review_writes=True, ci_gate=required_gate(),
        )
        self.assertEqual(res2['review_state'], 'changes-requested')
        self.assertEqual(len(native2.writes), 1)

    def test_6_repository_and_workflow_binding_enforced(self):
        # Wrong repo URL
        issue = ready_issue()
        native = FakeNative(issue)
        with self.assertRaisesRegex(ValueError, r'repository.*does not match'):
            review_workflow.execute(
                [issue], TASK, REVIEWER,
                approve_payload(ci=green_ci(repo='other-org/wrong-repo')),
                native, operators=[OPERATOR], review_writes=True, ci_gate=required_gate(),
            )
        # Missing url under required
        ci_no_url = green_ci()
        del ci_no_url['url']
        with self.assertRaisesRegex(ValueError, r'repository.*does not match'):
            review_workflow.execute(
                [issue], TASK, REVIEWER,
                approve_payload(ci=ci_no_url),
                native, operators=[OPERATOR], review_writes=True, ci_gate=required_gate(),
            )
        # Wrong workflow
        with self.assertRaisesRegex(ValueError, r'workflow.*does not match'):
            review_workflow.execute(
                [issue], TASK, REVIEWER,
                approve_payload(ci=green_ci(workflow='Docs')),
                native, operators=[OPERATOR], review_writes=True, ci_gate=required_gate(),
            )
        # Missing workflow under required
        ci_no_wf = green_ci()
        del ci_no_wf['workflow']
        with self.assertRaisesRegex(ValueError, r'workflow.*does not match'):
            review_workflow.execute(
                [issue], TASK, REVIEWER,
                approve_payload(ci=ci_no_wf),
                native, operators=[OPERATOR], review_writes=True, ci_gate=required_gate(),
            )
        # Contribution repository slug mismatch against gate repository (kills K11)
        wrong_contrib_issue = ready_issue(repo='other-org/wrong-contrib')
        wrong_contrib_native = FakeNative(wrong_contrib_issue)
        with self.assertRaisesRegex(ValueError, r'repository.*does not match'):
            review_workflow.execute(
                [wrong_contrib_issue], TASK, REVIEWER,
                approve_payload(ci=green_ci()),
                wrong_contrib_native, operators=[OPERATOR], review_writes=True, ci_gate=required_gate(),
            )
        self.assertEqual(wrong_contrib_native.writes, [])
        self.assertEqual(native.writes, [])


class TestRollbackAndOracle(unittest.TestCase):
    """Plan tests 7, 8, 9 + Conditions C1, C2, C3, C4."""

    def test_7a_and_7c_switch_off_refuses_ci_and_legacy_retry_succeeds(self):
        # 7a: review_writes=False refuses ci on both approve and request-changes
        issue = ready_issue()
        native = FakeNative(issue)
        with self.assertRaisesRegex(ValueError, r'kittrial-5bb\.680'):
            review_workflow.execute(
                [issue], TASK, REVIEWER,
                approve_payload(ci=green_ci()),
                native, operators=[OPERATOR], review_writes=False, ci_gate=off_gate(),
            )
        with self.assertRaisesRegex(ValueError, r'kittrial-5bb\.680'):
            review_workflow.execute(
                [issue], TASK, REVIEWER,
                rc_payload(ci=green_ci()),
                native, operators=[OPERATOR], review_writes=False, ci_gate=off_gate(),
            )
        self.assertEqual(native.writes, [])

        # 7c: pre-.680 stored approve without ci replays cleanly and exact retry succeeds even under mode=required
        legacy_approve = approve_payload(op_id='op-legacy-approve')
        c1 = make_comment('1', AUTHOR, contribute_payload())
        c2 = make_comment('2', REVIEWER, dict(legacy_approve))
        issue_legacy = make_issue([c1, c2])
        native_legacy = FakeNative(issue_legacy)
        res = review_workflow.execute(
            [issue_legacy], TASK, REVIEWER,
            legacy_approve,
            native_legacy, operators=[OPERATOR], review_writes=True, ci_gate=required_gate(),
        )
        self.assertTrue(res['reconciled'])
        self.assertEqual(res['review_state'], 'awaiting-integration')
        self.assertEqual(native_legacy.writes, [])

    def test_7b_base_commit_worktree_oracle_and_c1_void_order(self):
        """Condition C2 + C1: run ACTUAL base commit review_workflow (records, apply_void, chain)
        from a git worktree of BASE_COMMIT against fixtures written by the new .680 code."""
        check = subprocess.run(
            ['git', '-C', str(ROOT), 'cat-file', '-t', BASE_COMMIT],
            capture_output=True, text=True,
        )
        if check.returncode != 0:
            self.skipTest(f'Base commit {BASE_COMMIT} not available in shallow checkout')

        # 1) Build tip-approve fixture using NEW .680 code
        tip_issue = ready_issue()
        tip_native = FakeNative(tip_issue)
        res = review_workflow.execute(
            [tip_issue], TASK, REVIEWER,
            approve_payload(ci=green_ci()),
            tip_native, operators=[OPERATOR], review_writes=True, ci_gate=required_gate(),
        )
        self.assertEqual(res['review_state'], 'awaiting-integration')
        approve_cid = res['comment_id']

        # C1 check: on .680+, apply_void REFUSES a still-valid ci-bearing approve record!
        raw_approve = recovery.target_text(tip_issue, approve_cid)
        void_tip = {
            'schema_version': 1, 'operation': 'void-record', 'operation_id': 'op-void-1',
            'task': TASK, 'target': approve_cid, 'target_kind': 'contribution-review',
            'target_sha256': recovery.digest(raw_approve), 'original': raw_approve,
            'reason': 'rollback test', 'disposition': 'void', 'operator': OPERATOR,
        }
        with self.assertRaisesRegex(ValueError, r'part of the contribution history'):
            review_workflow.apply_void(
                [tip_issue], TASK, OPERATOR, void_tip, tip_native,
                operator=True, operators=[OPERATOR],
            )

        # 2) Build interior request-changes-with-ci + respond fixture using NEW .680 code
        interior_issue = ready_issue()
        interior_native = FakeNative(interior_issue)
        rc_res = review_workflow.execute(
            [interior_issue], TASK, REVIEWER,
            rc_payload(ci=green_ci()),
            interior_native, operators=[OPERATOR], review_writes=True, ci_gate=off_gate(),
        )
        rc_cid = rc_res['comment_id']
        # Fix author on rc comment and run respond as AUTHOR
        interior_issue['comments'][-1]['author'] = REVIEWER
        resp_native = FakeNative(interior_issue)
        resp_res = review_workflow.execute(
            [interior_issue], TASK, AUTHOR,
            respond_payload(contrib_id='1', previous=rc_cid),
            resp_native, operators=[OPERATOR], review_writes=True, ci_gate=off_gate(),
        )
        resp_cid = resp_res['comment_id']
        interior_issue['comments'][-1]['author'] = AUTHOR

        with tempfile.TemporaryDirectory() as td:
            wt = Path(td) / 'base-wt'
            subprocess.run(
                ['git', '-C', str(ROOT), 'worktree', 'add', '--detach', str(wt), BASE_COMMIT],
                check=True, capture_output=True, text=True,
            )
            try:
                fixture_path = Path(td) / 'fixtures.json'
                fixture_path.write_text(json.dumps({
                    'tip_issue': tip_issue,
                    'approve_cid': approve_cid,
                    'interior_issue': interior_issue,
                    'rc_cid': rc_cid,
                    'resp_cid': resp_cid,
                }), encoding='utf-8')
                oracle_script = r'''
import json, sys
import recovery
import review_workflow as rw

data = json.load(open(sys.argv[1], encoding="utf-8"))
tip_issue = data["tip_issue"]
approve_cid = data["approve_cid"]
interior_issue = data["interior_issue"]
rc_cid = data["rc_cid"]
resp_cid = data["resp_cid"]
TASK = tip_issue["id"]
OPERATOR = "operator-main"

# (1) Base records() rejects unvoided ci-bearing approve as Malformed
try:
    rw.records(tip_issue)
    raise SystemExit("ERROR: base records() unexpectedly accepted ci-bearing approve")
except ValueError as exc:
    assert "Malformed contribution-review history" in str(exc), str(exc)
    assert approve_cid in str(exc), str(exc)

# (2) Base apply_void() ACCEPTS voiding the ci-bearing approve (pre-.680 emergency path)
added = []
def run_tip(argv):
    if argv[:2] == ["comments", "add"]:
        cid = "99"
        added.append(argv)
        tip_issue["comments"].append({"id": cid, "author": OPERATOR, "created_at": "2026-12-07T13:00:00Z", "text": argv[3]})
        return json.dumps({"id": cid})
    raise AssertionError(argv)

raw_approve = recovery.target_text(tip_issue, approve_cid)
void_p = {
    "schema_version": 1, "operation": "void-record", "operation_id": "op-base-void-tip",
    "task": TASK, "target": approve_cid, "target_kind": "contribution-review",
    "target_sha256": recovery.digest(raw_approve), "original": raw_approve,
    "reason": "emergency downgrade", "disposition": "void", "operator": OPERATOR,
}
rw.apply_void([tip_issue], TASK, OPERATOR, void_p, run_tip, operator=True, operators=[OPERATOR])
assert len(added) == 1
ordered, voids, *_ = rw.history(tip_issue, operators=[OPERATOR])
state = rw.projection(ordered, voids)
assert state["review_state"] == "awaiting-review", state["review_state"]

# (3) Interior ci-bearing request-changes + respond: voiding only rc_cid fails chain(), voiding both replays cleanly
try:
    rw.records(interior_issue, voided={rc_cid})
    raise SystemExit("ERROR: base chain() did not reject dangling respond")
except ValueError as exc:
    assert "still reference voided record(s)" in str(exc), str(exc)

ordered_int = rw.records(interior_issue, voided={rc_cid, resp_cid})
assert len(ordered_int) == 1 and ordered_int[0][0]["operation"] == "contribute"
print("BASE_ORACLE_OK")
'''
                proc = subprocess.run(
                    [sys.executable, '-c', oracle_script, str(fixture_path)],
                    cwd=str(wt), capture_output=True, text=True,
                )
                self.assertEqual(proc.returncode, 0, f'stdout={proc.stdout}\nstderr={proc.stderr}')
                self.assertIn('BASE_ORACLE_OK', proc.stdout)
            finally:
                subprocess.run(
                    ['git', '-C', str(ROOT), 'worktree', 'remove', '--force', str(wt)],
                    capture_output=True, text=True,
                )

    def test_8_write_time_strict_vs_tolerant_replay_reader(self):
        # Write-time rejects malformed ci (0 writes)
        issue = ready_issue()
        native = FakeNative(issue)
        bad_ci = dict(green_ci(), unknown_key='nope')
        with self.assertRaisesRegex(ValueError, r'Invalid review ci field'):
            review_workflow.execute(
                [issue], TASK, REVIEWER,
                approve_payload(ci=bad_ci),
                native, operators=[OPERATOR], review_writes=True, ci_gate=off_gate(),
            )
        self.assertEqual(native.writes, [])

        # Stored corrupted/malformed ci (non-dict, bad conclusion, unknown key, null) replays cleanly
        for bad in ('not-a-dict', {'run_id': 1, 'head_sha': COMMIT_A, 'jobs': {'u': 'bogus'}},
                    dict(green_ci(), extra_bad=1), None):
            c1 = make_comment('1', AUTHOR, contribute_payload())
            p2 = dict(approve_payload(ci=bad, include_ci_key=True))
            c2 = make_comment('2', REVIEWER, p2)
            iss = make_issue([c1, c2])
            ordered = review_workflow.records(iss)
            state = review_workflow.projection(ordered)
            self.assertEqual(state['review_state'], 'awaiting-integration')
            self.assertIsNone(state.get('ci'))
            self.assertTrue(state.get('ci_malformed'))
            self.assertTrue(any('2' in w and 'ci' in w.lower() for w in state['warnings']))

    def test_9_client_attested_provenance_visible_in_readers(self):
        c1 = make_comment('1', AUTHOR, contribute_payload())
        p2 = dict(approve_payload(ci=green_ci()))
        c2 = make_comment('2', REVIEWER, p2)
        iss = make_issue([c1, c2])
        ordered = review_workflow.records(iss)
        proj = review_workflow.projection(ordered)
        self.assertEqual(proj['ci']['attested'], 'client')
        self.assertIn('client-attested', proj['ci']['attested_label'])

        # briefing.brief() and format_brief()
        br = briefing.brief([iss], 'proj', TASK, operators=[OPERATOR])
        self.assertEqual(br['review']['ci']['attested'], 'client')
        txt = briefing.format_brief(br)
        self.assertIn('client-attested', txt)

        # web_lifecycle.integration_check()
        with tempfile.TemporaryDirectory() as td:
            proj = Path(td) / 'proj'
            proj.mkdir()
            native = FakeNative(iss)
            ic = web_lifecycle.integration_check(
                TASK, OPERATOR, native, project=proj, operators=[OPERATOR],
                parties=lambda a: {a} if a else set(),
            )
            approval_check = next(c for c in ic['checks'] if c['check'] == 'approval')
            self.assertTrue(approval_check['allowed'])
            self.assertEqual(approval_check['ci']['attested'], 'client')


class TestGateConfigConditionsAndParity(unittest.TestCase):
    """Plan tests 10, 11 + Conditions G1, G2, I4(a/b/c), C1/C3/C4 docs."""

    def test_10_per_project_switch_fail_closed_and_admin_cli(self):
        with tempfile.TemporaryDirectory() as td:
            root, projs = init_deployment(td, review_writes=False, projects=('proja', 'projb'))
            # Absent .ci-gate.json -> off
            self.assertEqual(admin.ci_gate_config(projs['proja'])['mode'], 'off')
            self.assertEqual(admin.ci_gate_config(projs['projb'])['mode'], 'off')

            # I4(a): admin.py ci-gate set --mode required while review_workflow_writes is OFF is REFUSED
            with self.assertRaisesRegex(ValueError, r'review_workflow_writes is off'):
                admin.ci_gate_set(
                    root, 'proja', 'required', OPERATOR,
                    repository=REPO_SLUG, workflow='Tests', required_jobs=REQUIRED_JOBS,
                )
            self.assertFalse((projs['proja'] / '.ci-gate.json').exists())

            # Enable review_workflow_writes, then configure proja required (projb stays off)
            (root / 'deployment.private.json').write_text(
                json.dumps({'operators': [OPERATOR], 'review_workflow_writes': True}), encoding='utf-8'
            )
            # Empty required_jobs refused
            with self.assertRaisesRegex(ValueError, r'required_job'):
                admin.ci_gate_set(root, 'proja', 'required', OPERATOR,
                                  repository=REPO_SLUG, workflow='Tests', required_jobs=[])
            # Non-operator refused
            with self.assertRaisesRegex(ValueError, r'operator allowlist'):
                admin.ci_gate_set(root, 'proja', 'required', 'random-worker',
                                  repository=REPO_SLUG, workflow='Tests', required_jobs=REQUIRED_JOBS)
            # Valid set succeeds (via admin.py CLI subprocess too)
            cli_set = subprocess.run(
                [
                    sys.executable, str(ROOT / 'admin.py'), '--root', str(root),
                    'ci-gate', 'proja', 'set', '--mode', 'required',
                    '--repository', REPO_SLUG, '--workflow', 'Tests',
                    '--actor', OPERATOR,
                ] + [arg for j in REQUIRED_JOBS for arg in ('--required-job', j)],
                capture_output=True, text=True,
            )
            self.assertEqual(cli_set.returncode, 0, cli_set.stderr)
            written = json.loads(cli_set.stdout)
            self.assertEqual(written['mode'], 'required')
            cli_show = subprocess.run(
                [sys.executable, str(ROOT / 'admin.py'), '--root', str(root), 'ci-gate', 'proja', 'show'],
                capture_output=True, text=True,
            )
            self.assertEqual(cli_show.returncode, 0, cli_show.stderr)
            self.assertEqual(json.loads(cli_show.stdout)['mode'], 'required')
            self.assertEqual(admin.ci_gate_config(projs['proja'])['mode'], 'required')
            self.assertEqual(admin.ci_gate_config(projs['projb'])['mode'], 'off')

            # I4(c): 0644 permissions accepted (no owner/mode 0600 restriction)
            gate_file = projs['proja'] / '.ci-gate.json'
            if os.name == 'posix':
                os.chmod(gate_file, 0o644)
                self.assertEqual(admin.ci_gate_config(projs['proja'])['mode'], 'required')

            # Empty required_jobs in file fails CLOSED (M3 / K14)
            bad_doc = dict(written, required_jobs=[])
            gate_file.write_text(json.dumps(bad_doc), encoding='utf-8')
            self.assertEqual(admin.ci_gate_config(projs['proja'])['mode'], 'damaged')

            # Unknown key fails CLOSED
            gate_file.write_text(json.dumps(dict(written, extra='x')), encoding='utf-8')
            self.assertEqual(admin.ci_gate_config(projs['proja'])['mode'], 'damaged')

            # Duplicate JSON key fails CLOSED (record_json.loads + object_pairs_hook)
            dup_json = '{"schema_version":1,"mode":"required","mode":"off","repository":"a/b","workflow":"Tests","required_jobs":["u"],"set_by":"op","set_at":"2026-12-07T00:00:00Z"}'
            gate_file.write_text(dup_json, encoding='utf-8')
            self.assertEqual(admin.ci_gate_config(projs['proja'])['mode'], 'damaged')

            # Oversized (> 16 KiB) fails CLOSED
            gate_file.write_text(' ' * 17000 + json.dumps(written), encoding='utf-8')
            self.assertEqual(admin.ci_gate_config(projs['proja'])['mode'], 'damaged')

            # Symlink fails CLOSED (K9)
            if os.name == 'posix':
                real_target = Path(td) / 'elsewhere.json'
                real_target.write_text(json.dumps(written), encoding='utf-8')
                gate_file.unlink()
                gate_file.symlink_to(real_target)
                self.assertEqual(admin.ci_gate_config(projs['proja'])['mode'], 'damaged')

            # Damaged config refuses approve
            issue = ready_issue()
            native = FakeNative(issue)
            with self.assertRaisesRegex(ValueError, r'CI gate configuration is unreadable or invalid'):
                review_workflow.execute(
                    [issue], TASK, REVIEWER,
                    approve_payload(ci=green_ci()),
                    native, operators=[OPERATOR], review_writes=True,
                    ci_gate=admin.ci_gate_config(projs['proja']),
                )
            self.assertEqual(native.writes, [])

            # No web PUT /v1/projects/<pid>/ci-gate route (Q2 CLI-only)
            src = (ROOT / 'http_service.py').read_text(encoding='utf-8')
            self.assertNotIn('/ci-gate', src)

    def test_11_hardening_null_handling_and_cli_http_parity(self):
        issue = ready_issue()
        native = FakeNative(issue)
        # Bool run_id rejected (K10)
        bad_bool = green_ci()
        bad_bool['run_id'] = True
        with self.assertRaisesRegex(ValueError, r'Invalid review ci field'):
            review_workflow.execute(
                [issue], TASK, REVIEWER, approve_payload(ci=bad_bool),
                native, operators=[OPERATOR], review_writes=True, ci_gate=off_gate(),
            )
        # URL run_id mismatch rejected
        bad_url = green_ci()
        bad_url['url'] = f'https://github.com/{REPO_SLUG}/actions/runs/{RUN_ID + 1}'
        with self.assertRaisesRegex(ValueError, r'Invalid review ci field'):
            review_workflow.execute(
                [issue], TASK, REVIEWER, approve_payload(ci=bad_url),
                native, operators=[OPERATOR], review_writes=True, ci_gate=off_gate(),
            )
        # >32 jobs rejected
        too_many = green_ci()
        too_many['jobs'] = {f'job-{i}': 'success' for i in range(33)}
        with self.assertRaisesRegex(ValueError, r'Invalid review ci field'):
            review_workflow.execute(
                [issue], TASK, REVIEWER, approve_payload(ci=too_many),
                native, operators=[OPERATOR], review_writes=True, ci_gate=off_gate(),
            )
        # Control / bidi chars in job name rejected
        bidi = green_ci()
        bidi['jobs'] = {'unit \u202e evil': 'success'}
        with self.assertRaisesRegex(ValueError, r'ci job name must be plain text'):
            review_workflow.execute(
                [issue], TASK, REVIEWER, approve_payload(ci=bidi),
                native, operators=[OPERATOR], review_writes=True, ci_gate=off_gate(),
            )

        # Null handling parity (M7):
        # CLI raw `"ci": null` refused even with mode=off
        with self.assertRaisesRegex(ValueError, r'approve ci must be an object or absent, not null'):
            review_workflow.execute(
                [issue], TASK, REVIEWER, approve_payload(ci=None, include_ci_key=True),
                native, operators=[OPERATOR], review_writes=True, ci_gate=off_gate(),
            )
        # HTTP EndpointBackend._command drops `"ci": null` (kittrial-5bb.110), then under mode=required
        # endpoint refuses as missing ci — identical refusal outcome across CLI and HTTP!
        self.assertIn('ci', http_service.EndpointBackend.REVIEW_OPTIONAL_FIELDS['approve'])
        self.assertIn('ci', http_service.EndpointBackend.REVIEW_OPTIONAL_FIELDS['request-changes'])
        eb = object.__new__(http_service.EndpointBackend)
        action, _, _, att = eb._command(
            'reviews.add', None, 'proj',
            {
                'schema_version': 1, 'task_id': TASK, 'operation': 'approve', 'contribution': '1',
                'summary': 'ok', 'previous': '1', 'ci': None, 'operation_id': 'op-http-null',
            },
            'op-http-null',
        )
        self.assertEqual(action, 'review')
        built_body = json.loads(att['0']['text'])
        self.assertNotIn('ci', built_body)
        # Non-null ci IS forwarded by EndpointBackend._command (kills K13)
        _, _, _, att_ci = eb._command(
            'reviews.add', None, 'proj',
            {
                'schema_version': 1, 'task_id': TASK, 'operation': 'approve', 'contribution': '1',
                'summary': 'ok', 'previous': '1', 'ci': green_ci(), 'operation_id': 'op-http-ci',
            },
            'op-http-ci',
        )
        self.assertEqual(json.loads(att_ci['0']['text'])['ci']['run_id'], RUN_ID)
        # Feeding HTTP's built body into review_workflow under required_gate refuses!
        with self.assertRaisesRegex(ValueError, r'requires a green CI record'):
            review_workflow.execute(
                [issue], TASK, REVIEWER, built_body,
                native, operators=[OPERATOR], review_writes=True, ci_gate=required_gate(),
            )

    def test_g2_fail_closed_missing_gate_and_all_five_work_call_sites(self):
        """Condition G2 (BINDING): missing/None ci_gate fails closed; AST check counts all 5
        forwarded review(...) call sites in work.py and fails if any stops forwarding."""
        # 1) AST check on work.py: exactly 5 review(...) call sites inside execute(), ALL pass ci_gate=
        work_src = (ROOT / 'work.py').read_text(encoding='utf-8')
        tree = ast.parse(work_src)
        exec_fn = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == 'execute')
        review_calls = [
            node for node in ast.walk(exec_fn)
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == 'review'
        ]
        self.assertEqual(len(review_calls), 5, f'Expected 5 review(...) call sites in work.execute, got {len(review_calls)}')
        for call in review_calls:
            kw_names = {kw.arg for kw in call.keywords}
            self.assertIn('ci_gate', kw_names, f'work.py:{call.lineno} review(...) call does not forward ci_gate=')

        # 2) AST check on endpoint.py: work_execute(...) forwards ci_gate=
        ep_src = (ROOT / 'endpoint.py').read_text(encoding='utf-8')
        ep_tree = ast.parse(ep_src)
        we_calls = [
            node for node in ast.walk(ep_tree)
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == 'work_execute'
        ]
        self.assertGreaterEqual(len(we_calls), 1)
        for call in we_calls:
            self.assertIn('ci_gate', {kw.arg for kw in call.keywords}, f'endpoint.py:{call.lineno} omits ci_gate=')

        # 3) Behavioral: work.execute on approve with ci_gate=None (or omitted) FAILS CLOSED
        with tempfile.TemporaryDirectory() as td:
            proj = Path(td) / 'proj'
            proj.mkdir()
            issue = ready_issue()
            native = FakeNative(issue)
            att = {'0': {'flag': '--file', 'text': json.dumps(approve_payload())}}
            with self.assertRaisesRegex(ValueError, r'CI gate'):
                work.execute(proj, REVIEWER, 'review', [TASK, '@attachment:0'], att, native,
                             operators=[OPERATOR], review_writes=True, ci_gate=None)
            with self.assertRaisesRegex(ValueError, r'CI gate'):
                work.execute(proj, REVIEWER, 'review', [TASK, '@attachment:0'], att, native,
                             operators=[OPERATOR], review_writes=True)
            self.assertEqual(native.writes, [])

        # 4) Behavioral: review_workflow.execute on approve with explicit ci_gate=None FAILS CLOSED
        issue = ready_issue()
        native = FakeNative(issue)
        with self.assertRaisesRegex(ValueError, r'CI gate configuration is unreadable or invalid'):
            review_workflow.execute(
                [issue], TASK, REVIEWER, approve_payload(),
                native, operators=[OPERATOR], review_writes=True, ci_gate=None,
            )
        self.assertEqual(native.writes, [])

    def test_g1_inprocess_backend_enforces_ci_gate(self):
        """Condition G1 (preferred): InProcessBackend._review_add enforces .ci-gate.json."""
        with tempfile.TemporaryDirectory() as td:
            root, projs = init_deployment(td, review_writes=True, projects=('proj',))
            admin.ci_gate_set(
                root, 'proj', 'required', OPERATOR,
                repository=REPO_SLUG, workflow='Tests', required_jobs=REQUIRED_JOBS,
            )
            store = http_service.Store(Path(td) / 'http-state.json')
            svc = http_service.Service(store)
            backend = http_service.InProcessBackend(svc)
            backend.ci_gate_root = root / 'projects'
            backend.review_workflow_writes = True

            principal = http_service.Principal(
                'u-rev', 'Reviewer', True, 'web', REVIEWER,
            )
            svc.state.setdefault('projects', {})['proj'] = {'id': 'proj', 'name': 'proj'}
            backend.state.setdefault('tasks', {})[TASK] = {
                'id': TASK, 'project_id': 'proj', 'title': 't', 'status': 'open', 'assignee': AUTHOR, 'version': 1,
            }
            backend.state.setdefault('contributions', {})[TASK] = [{
                'id': 'c-1', 'kind': 'contribution', 'task_id': TASK, 'actor': AUTHOR,
                'commit': COMMIT_A, 'base_commit': BASE_SHA, 'repository': REPO_SLUG,
                'summary': 'done', 'created_at': '2026-12-07T12:00:00Z',
            }]

            # Approve without ci is refused (422)
            with self.assertRaises(http_service.HttpError) as ctx:
                backend._review_add(principal, 'proj', {
                    'task_id': TASK, 'operation': 'approve', 'contribution': 'c-1',
                    'summary': 'lgtm', 'operation_id': 'op-inproc-1',
                })
            self.assertEqual(ctx.exception.status, 422)

            # Approve with green ci succeeds
            ans = backend._review_add(principal, 'proj', {
                'task_id': TASK, 'operation': 'approve', 'contribution': 'c-1',
                'summary': 'lgtm', 'operation_id': 'op-inproc-2', 'ci': green_ci(),
            })
            self.assertEqual(ans['review']['kind'], 'approve')
            self.assertEqual(ans['review']['ci']['run_id'], RUN_ID)

    def test_c1_c3_c4_runbook_docs(self):
        """Conditions C1, C3, C4: docs/REVIEWS.md records exact floor wording, preferred rollback,
        and emergency downgrade order (downgrade first, then pre-.680 void-record, then replay)."""
        doc = (ROOT / 'docs' / 'REVIEWS.md').read_text(encoding='utf-8')
        self.assertIn('ci-gate', doc)
        self.assertIn('review-writes on', doc)
        # C3: floor comes from review-writes on (any gate mode) + one ci-bearing write
        self.assertRegex(doc, r'review-writes on.*any gate mode.*ci-bearing write')
        # C1: emergency downgrade order: downgrade -> pre-.680 void-record -> replay
        idx_down = doc.lower().find('downgrade to the pre-`.680` binary')
        idx_void = doc.lower().find('pre-`.680` `admin.py void-record`')
        idx_replay = doc.lower().find('replay', idx_void if idx_void != -1 else 0)
        self.assertNotEqual(idx_down, -1, 'C1 downgrade step missing from docs/REVIEWS.md')
        self.assertNotEqual(idx_void, -1, 'C1 pre-.680 void-record step missing from docs/REVIEWS.md')
        self.assertGreater(idx_void, idx_down)
        self.assertGreater(idx_replay, idx_void)


if __name__ == '__main__':
    unittest.main()
