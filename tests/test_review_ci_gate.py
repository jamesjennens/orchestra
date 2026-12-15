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
try:
    import endpoint
except ModuleNotFoundError as _err:
    if _err.name != 'fcntl':
        raise
    endpoint = None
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


def run_admin_cli(root, *argv, force_inprocess=False):
    """Run ``admin.py --root <root> ...`` via subprocess on POSIX or in-process on Windows.

    ``admin.root_path`` requires an absolute POSIX path, so Windows uses the same in-process
    ``admin.root_path`` patch used by ``test_authority_changes`` / ``test_backup`` (r3 Windows CI addendum).
    """
    if os.name == 'posix' and not force_inprocess:
        return subprocess.run(
            [sys.executable, str(ROOT / 'admin.py'), '--root', str(root), *argv],
            capture_output=True, text=True,
        )
    import contextlib
    import io
    from unittest.mock import patch
    out, err = io.StringIO(), io.StringIO()
    rc = 0
    with patch.object(sys, 'argv', ['admin.py', '--root', str(root), *argv]), \
            patch.object(admin, 'root_path', return_value=Path(root)), \
            contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            admin.main()
        except SystemExit as exc:
            code = exc.code
            if code in (None, 0):
                rc = 0
            elif isinstance(code, int):
                rc = code
            else:
                err.write(str(code) + '\n')
                rc = 1
        except ValueError as exc:
            err.write(f'ValueError: {exc}\n')
            rc = 1
    return subprocess.CompletedProcess(['admin.py', '--root', str(root), *argv], rc, out.getvalue(), err.getvalue())


def _find_inverted_lock_sites(root, *, extra_sources=None):
    """Static scoped callee-closure scan for deployment->project lock inversions (c7 / o-s1 / s1).

    Closes project-lock takers over same-module and cross-module callees (as lockscan5.py does)
    so one-line wrappers like `_indirect_project_lock` (Z17i / Z22i) are caught alongside direct
    calls and local lock-context variables.
    """
    import ast
    mods = {}
    for p in sorted(Path(root).glob('*.py')):
        mods[p.stem] = ast.parse(p.read_text(encoding='utf-8'), filename=str(p))
    if extra_sources:
        for mod_name, src in extra_sources.items():
            mods[mod_name] = ast.parse(src, filename=f'{mod_name}.py')
    p_direct = {'_project_coordination_lock', '_ci_gate_project_lock', 'held_coordination_lock'}
    d_names = {'deployment_config_lock', 'review_writes_lock'}
    defs = {}
    imports = {}
    for m, t in mods.items():
        imp = {}
        for n in ast.walk(t):
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)):
                defs.setdefault((m, n.name), []).append(n)
            elif isinstance(n, ast.ImportFrom) and n.module in mods:
                for a in n.names:
                    imp[a.asname or a.name] = (n.module, a.name)
            elif isinstance(n, ast.Import):
                for a in n.names:
                    if a.name in mods:
                        imp[a.asname or a.name] = (a.name, None)
        imports[m] = imp

    def call_name(node):
        if not isinstance(node, ast.Call):
            return None
        if isinstance(node.func, ast.Name):
            return node.func.id
        if isinstance(node.func, ast.Attribute):
            return node.func.attr
        return None

    def resolve(m, call):
        f = call.func
        if isinstance(f, ast.Name):
            if (m, f.id) in defs:
                return (m, f.id)
            tgt = imports[m].get(f.id)
            if tgt and tgt[1]:
                return tgt
        elif isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name):
            tgt = imports[m].get(f.value.id)
            if tgt and tgt[1] is None and (tgt[0], f.attr) in defs:
                return (tgt[0], f.attr)
        return None

    def mentions_coord_lock(node):
        return any(
            isinstance(sub, ast.Constant) and isinstance(sub.value, str)
            and sub.value.endswith('.coordination.lock')
            for sub in ast.walk(node)
        )

    def direct_reason(fn):
        doc = fn.body[0].value if fn.body and isinstance(fn.body[0], ast.Expr) else None
        for n in ast.walk(fn):
            if n is doc:
                continue
            if isinstance(n, ast.Call):
                cname = call_name(n)
                if cname in p_direct:
                    return f'calls {cname}'
                if cname in ('open', 'file_lock', 'flock', 'lockf') and mentions_coord_lock(n):
                    return f'{cname}(.coordination.lock)'
        return None

    why = {}
    for key, fns in defs.items():
        for fn in fns:
            reason = direct_reason(fn)
            if reason:
                why[key] = reason
                break

    changed = True
    while changed:
        changed = False
        for key, fns in defs.items():
            if key in why:
                continue
            for fn in fns:
                for n in ast.walk(fn):
                    if isinstance(n, ast.Call):
                        r = resolve(key[0], n)
                        if r in why and r != key:
                            why[key] = f'via {r[0]}.{r[1]}'
                            changed = True
                            break
                if key in why:
                    break

    def is_proj_lock_expr(m, node):
        for sub in ast.walk(node):
            if isinstance(sub, ast.Call):
                cname = call_name(sub)
                if cname in p_direct or cname in ('flock', 'file_lock', 'lockf'):
                    return True
                r = resolve(m, sub)
                if r in why:
                    return True
        return mentions_coord_lock(node)

    hits = []
    for m, t in mods.items():
        scopes = [n for n in ast.walk(t) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]
        scopes.append(t)
        seen_with = set()
        for scope_node in scopes:
            proj_lock_vars = set()
            for sub in ast.walk(scope_node):
                if isinstance(sub, ast.Assign) and is_proj_lock_expr(m, sub.value):
                    for tgt in sub.targets:
                        if isinstance(tgt, ast.Name):
                            proj_lock_vars.add(tgt.id)

            def uses_proj_lock_var_as_ctx(node):
                for sub in ast.walk(node):
                    if isinstance(sub, ast.With):
                        for item in sub.items:
                            if isinstance(item.context_expr, ast.Name) and item.context_expr.id in proj_lock_vars:
                                return True
                return False

            for node in ast.walk(scope_node):
                if not isinstance(node, ast.With) or id(node) in seen_with:
                    continue
                dep_idx = None
                for idx, item in enumerate(node.items):
                    if call_name(item.context_expr) in d_names:
                        dep_idx = idx
                        break
                if dep_idx is None:
                    continue
                seen_with.add(id(node))
                bad = False
                for earlier in node.items[:dep_idx]:
                    if mentions_coord_lock(earlier.context_expr) and call_name(earlier.context_expr) not in p_direct:
                        r = resolve(m, earlier.context_expr) if isinstance(earlier.context_expr, ast.Call) else None
                        if r not in why:
                            bad = True
                for later in node.items[dep_idx + 1:]:
                    ctx = later.context_expr
                    if is_proj_lock_expr(m, ctx) or (isinstance(ctx, ast.Name) and ctx.id in proj_lock_vars):
                        bad = True
                for stmt in node.body:
                    if is_proj_lock_expr(m, stmt) or uses_proj_lock_var_as_ctx(stmt):
                        bad = True
                if bad:
                    hits.append(f'{m}.py:{node.lineno}')
    return sorted(set(hits))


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
            # Valid set succeeds (via admin.py CLI subprocess on POSIX, in-process root_path patch on Windows)
            cli_set = run_admin_cli(
                root, 'ci-gate', 'proja', 'set', '--mode', 'required',
                '--repository', REPO_SLUG, '--workflow', 'Tests',
                '--actor', OPERATOR,
                *[arg for j in REQUIRED_JOBS for arg in ('--required-job', j)],
            )
            self.assertEqual(cli_set.returncode, 0, cli_set.stderr)
            written = json.loads(cli_set.stdout)
            self.assertEqual(written['mode'], 'required')
            cli_show = run_admin_cli(root, 'ci-gate', 'proja', 'show')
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
            dep_path = root / 'deployment.private.json'
            dep_cfg = json.loads(dep_path.read_text(encoding='utf-8'))
            dep_cfg['password'] = 'test-password'
            dep_path.write_text(json.dumps(dep_cfg), encoding='utf-8')
            os.chmod(dep_path, 0o600)
            (projs['proj'] / '.beads').mkdir(exist_ok=True)
            (projs['proj'] / '.beads' / 'metadata.json').write_text('{}', encoding='utf-8')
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


class TestReviewCiGateR2(unittest.TestCase):
    """Cross-platform r2 regression tests (ci1, m2, m3, m4, m6, s1, s2, s3, s4, s5, n1, n2)."""

    def test_m2_repo_identity_normalization_and_ambiguous_remote_refusal(self):
        """m2: normalize GitHub remote forms (https/http/ssh/git@/trailing slash/.git/case);
        refuse ambiguous remote-shaped names in required mode; keep fallback for bare local names."""
        gate = required_gate(repo='Owner-Org/Kittrial-Repo')
        # Valid normalized GitHub forms that match gate repo -> accepted
        matching_forms = [
            'owner-org/kittrial-repo',
            'https://github.com/owner-org/kittrial-repo/',
            'HTTPS://GITHUB.COM/OWNER-ORG/KITTRIAL-REPO.git',
            'https://github.com/owner-org/kittrial-repo.git/',
            'ssh://git@github.com/owner-org/kittrial-repo.git',
            'ssh://git@github.com/owner-org/kittrial-repo/',
            'ssh://git@github.com:22/owner-org/kittrial-repo.git',
            'git@github.com:owner-org/kittrial-repo/',
            'git@github.com:owner-org/kittrial-repo.git',
            'kittrial-local',  # bare local project label fallback
        ]
        for repo_form in matching_forms:
            with self.subTest(matching=repo_form):
                issue = ready_issue(repo=repo_form)
                native = FakeNative(issue)
                res = review_workflow.execute(
                    [issue], TASK, REVIEWER, approve_payload(ci=green_ci(repo='owner-org/kittrial-repo')),
                    native, operators=[OPERATOR], review_writes=True, ci_gate=gate,
                )
                self.assertEqual(res['review_state'], 'awaiting-integration')

        # Mismatched normalized GitHub forms -> refused
        mismatched_forms = [
            'https://github.com/other-org/kittrial-repo/',
            'HTTPS://GITHUB.COM/other-org/kittrial-repo.git',
            'ssh://git@github.com/other-org/kittrial-repo',
            'git@github.com:other-org/kittrial-repo/',
        ]
        for repo_form in mismatched_forms:
            with self.subTest(mismatched=repo_form):
                issue = ready_issue(repo=repo_form)
                native = FakeNative(issue)
                with self.assertRaisesRegex(ValueError, r'repository'):
                    review_workflow.execute(
                        [issue], TASK, REVIEWER, approve_payload(ci=green_ci(repo='owner-org/kittrial-repo')),
                        native, operators=[OPERATOR], review_writes=True, ci_gate=gate,
                    )
                self.assertEqual(native.writes, [])

        # Ambiguous / non-GitHub remote-shaped forms -> refused in required mode
        ambiguous_forms = [
            'https://gitlab.com/owner-org/kittrial-repo',
            'https://github.com/owner-org/kittrial-repo/extra',
            'ssh://git@example.com/owner-org/kittrial-repo.git',
            'owner-org/kittrial-repo/sub',
        ]
        for repo_form in ambiguous_forms:
            with self.subTest(ambiguous=repo_form):
                issue = ready_issue(repo=repo_form)
                native = FakeNative(issue)
                with self.assertRaisesRegex(ValueError, r'repository'):
                    review_workflow.execute(
                        [issue], TASK, REVIEWER, approve_payload(ci=green_ci(repo='owner-org/kittrial-repo')),
                        native, operators=[OPERATOR], review_writes=True, ci_gate=gate,
                    )
                self.assertEqual(native.writes, [])

    def test_m3_duplicate_json_keys_refused_on_cli_and_http(self):
        """m3: duplicate JSON keys in review attachments (work.py) and HTTP review bodies
        (http_service.py) are rejected at the first JSON boundary before conversion to dict."""
        import http.client
        from unittest.mock import patch

        # 1) CLI attachment raw JSON: duplicate top-level 'ci' and duplicate nested job key
        bad_ci_json = json.dumps(green_ci(extra_jobs={'lint': 'failure'}))
        good_ci_json = json.dumps(green_ci())
        dup_top = (
            '{"schema_version":1,"operation":"approve","operation_id":"op-dup-1",'
            f'"task":"{TASK}","previous":"1","contribution":"1","summary":"ok",'
            f'"ci":{bad_ci_json},"ci":{good_ci_json}}}'
        )
        dup_job = (
            '{"schema_version":1,"operation":"approve","operation_id":"op-dup-2",'
            f'"task":"{TASK}","previous":"1","contribution":"1","summary":"ok",'
            f'"ci":{{"run_id":{RUN_ID},"head_sha":"{COMMIT_A}","workflow":"Tests",'
            f'"url":"https://github.com/{REPO_SLUG}/actions/runs/{RUN_ID}",'
            '"jobs":{"unit (ubuntu-latest, 3.10)":"failure","unit (ubuntu-latest, 3.10)":"success",'
            '"unit (ubuntu-latest, 3.13)":"success","unit (windows-latest, 3.10)":"success",'
            '"unit (windows-latest, 3.13)":"success"}}}'
        )
        from export_requirements import _unique
        import record_json
        with tempfile.TemporaryDirectory() as td:
            proj = Path(td) / 'proj'
            proj.mkdir()
            for label, raw_text in (('dup-top-ci', dup_top), ('dup-nested-job', dup_job)):
                with self.subTest(transport='cli', case=label):
                    # Must be syntactically valid JSON under an ordinary decoder, then rejected by _unique (r7)
                    self.assertIsInstance(json.loads(raw_text), dict)
                    with self.assertRaisesRegex(ValueError, r'duplicate'):
                        record_json.loads(raw_text, object_pairs_hook=_unique)
                    issue = ready_issue()
                    native = FakeNative(issue)
                    att = {'0': {'flag': '--file', 'text': raw_text}}
                    with self.assertRaisesRegex(ValueError, r'duplicate'):
                        work.execute(proj, REVIEWER, 'review', [TASK, '@attachment:0'], att, native,
                                     operators=[OPERATOR], review_writes=True, ci_gate=required_gate())
                    self.assertEqual(native.writes, [])

        # 2) HTTP review body raw JSON: duplicate top-level 'ci' and duplicate nested job key -> 422
        with tempfile.TemporaryDirectory() as td:
            store = http_service.Store(Path(td) / 'http-state.json')
            svc = http_service.Service(store)
            backend = http_service.InProcessBackend(svc)
            backend.review_workflow_writes = True
            svc.bootstrap_superuser(store, 'admin', 'admin-password-123')
            login_res = svc.login('admin', 'admin-password-123')
            admin_tok = login_res['session_token']
            admin_p = svc.authenticate(admin_tok)
            svc.state.setdefault('projects', {})['proj'] = {'id': 'proj', 'name': 'Project', 'status': 'active'}
            svc.state.setdefault('memberships', {}).setdefault('proj', {})[admin_p.user_id] = 'coordinator'
            rev_tok = admin_tok
            backend.state.setdefault('tasks', {})[TASK] = {
                'id': TASK, 'project_id': 'proj', 'title': 't', 'status': 'open', 'assignee': AUTHOR, 'version': 1,
            }
            backend.state.setdefault('contributions', {})[TASK] = [{
                'id': 'c-1', 'kind': 'contribution', 'task_id': TASK, 'actor': AUTHOR,
                'commit': COMMIT_A, 'base_commit': BASE_SHA, 'repository': REPO_SLUG,
                'summary': 'done', 'created_at': '2026-12-07T12:00:00Z',
            }]
            httpd = http_service.create_server(svc, backend, host='127.0.0.1', port=0)
            import threading
            t = threading.Thread(target=httpd.serve_forever, daemon=True)
            t.start()
            try:
                port = httpd.server_address[1]
                for idx, (label, raw_body) in enumerate((
                    ('dup-top-ci', (
                        f'{{"operation":"approve","contribution":"c-1","summary":"ok",'
                        f'"operation_id":"op-hdup-1","ci":{bad_ci_json},"ci":{good_ci_json}}}'
                    )),
                    ('dup-nested-job', (
                        f'{{"operation":"approve","contribution":"c-1","summary":"ok",'
                        f'"operation_id":"op-hdup-2","ci":{{"run_id":{RUN_ID},"head_sha":"{COMMIT_A}",'
                        f'"workflow":"Tests","url":"https://github.com/{REPO_SLUG}/actions/runs/{RUN_ID}",'
                        '"jobs":{"unit (ubuntu-latest, 3.10)":"failure","unit (ubuntu-latest, 3.10)":"success"}}}'
                    )),
                )):
                    with self.subTest(transport='http', case=label):
                        # r7: prove syntax is valid under ordinary json.loads before asserting duplicate refusal
                        self.assertIsInstance(json.loads(raw_body), dict)
                        with self.assertRaisesRegex(ValueError, r'duplicate'):
                            record_json.loads(raw_body, object_pairs_hook=_unique)
                        conn = http.client.HTTPConnection('127.0.0.1', port, timeout=10)
                        conn.request(
                            'POST', f'/v1/projects/proj/tasks/{TASK}/reviews',
                            body=raw_body.encode('utf-8'),
                            headers={
                                'Authorization': f'Bearer {rev_tok}',
                                'Content-Type': 'application/json',
                                'Idempotency-Key': f'idem-dup-key-{idx}',
                            },
                        )
                        resp = conn.getresponse()
                        body_out = resp.read().decode('utf-8')
                        conn.close()
                        self.assertEqual(resp.status, 422, body_out)
                        self.assertIn('invalid_payload', body_out, body_out)
            finally:
                httpd.shutdown()
                httpd.server_close()

    def test_m4_ci_gate_audit_history_survives_transitions_and_restart(self):
        """m4: every ci-gate set appends to an operator audit history surviving transitions,
        switch to off, file deletion, and restart."""
        with tempfile.TemporaryDirectory() as td:
            op2 = 'operator-second'
            root, projs = init_deployment(td, review_writes=True, projects=('proj',))
            cfg = json.loads((root / 'deployment.private.json').read_text(encoding='utf-8'))
            cfg['operators'] = [OPERATOR, op2]
            (root / 'deployment.private.json').write_text(json.dumps(cfg), encoding='utf-8')

            admin.ci_gate_set(
                root, 'proj', 'required', OPERATOR,
                repository=REPO_SLUG, workflow='Tests', required_jobs=REQUIRED_JOBS,
            )
            admin.ci_gate_set(root, 'proj', 'off', op2)

            # Simulate restart / fresh read from disk via `admin.py ci-gate proj show`
            # (subprocess on POSIX, in-process root_path patch on Windows)
            proc = run_admin_cli(root, 'ci-gate', 'proj', 'show')
            self.assertEqual(proc.returncode, 0, proc.stderr)
            shown = json.loads(proc.stdout)
            self.assertEqual(shown['mode'], 'off')
            self.assertEqual(shown['audit_records'], 2)
            self.assertTrue(shown['audit_readable'])
            history = admin.ci_gate_audit_history(root, project='proj')
            self.assertEqual(len(history), 2)
            self.assertEqual(history[0]['actor'], OPERATOR)
            self.assertEqual(history[0]['previous_mode'], 'off')
            self.assertEqual(history[0]['mode'], 'required')
            self.assertEqual(history[0]['repository'], REPO_SLUG)
            self.assertEqual(history[0]['workflow'], 'Tests')
            self.assertEqual(history[0]['required_jobs'], REQUIRED_JOBS)
            self.assertEqual(history[1]['actor'], op2)
            self.assertEqual(history[1]['previous_mode'], 'required')
            self.assertEqual(history[1]['mode'], 'off')

            # Even if .ci-gate.json is deleted, the audit history in deployment.private.json survives!
            (projs['proj'] / admin.CI_GATE_FILE).unlink()
            history_after_del = admin.ci_gate_audit_history(root, project='proj')
            self.assertEqual(len(history_after_del), 2)

    @staticmethod
    def _scan_review_execute_omissions(sources):
        """Scan ``[(rel_path, source_text), ...]`` for direct ``review_workflow.execute`` calls
        that omit literal ``ci_gate=``.

        Static backstop only (opusrev NOTE 1): ``functools.partial(...)`` and local variable
        aliases are not resolved here; runtime fail-closed enforcement is guaranteed because both
        ``review_workflow.execute`` and ``work.execute`` default ``ci_gate=None`` (which refuses
        ``approve``).

        The two reviewed call sites exempted here are narrowed by exact enclosing function,
        enclosing command/context, callee, and keyword set, and every exemption must match
        exactly once (r7).
        """
        REVIEWED_SITES = {
            ('admin.py', '_main', 'attest-delivery', 'review_execute',
             frozenset({'operators', 'journal', 'review_writes', 'verifiers', 'owners'})),
            ('tools/demonstrate_review_targeting.py', 'send', None, 'w.execute', frozenset()),
        }
        exemption_hits = {site: 0 for site in REVIEWED_SITES}
        violations = []
        found_work_calls = 0

        def _is_command_branch(test_node, cmd_name):
            return (
                isinstance(test_node, ast.Compare)
                and len(test_node.ops) == 1 and isinstance(test_node.ops[0], ast.Eq)
                and isinstance(test_node.left, ast.Attribute)
                and test_node.left.attr == 'command'
                and len(test_node.comparators) == 1
                and isinstance(test_node.comparators[0], ast.Constant)
                and test_node.comparators[0].value == cmd_name
            )

        for rel, src in sources:
            tree = ast.parse(src, filename=rel)
            direct_names = set()
            mod_aliases = set()
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for a in node.names:
                        if a.name == 'review_workflow':
                            mod_aliases.add(a.asname or a.name)
                elif isinstance(node, ast.ImportFrom) and node.module == 'review_workflow':
                    for a in node.names:
                        if a.name == 'execute':
                            direct_names.add(a.asname or a.name)
            if not direct_names and not mod_aliases:
                continue

            def walk(node, func_name=None, cmd_branch=None):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    func_name = node.name
                if isinstance(node, ast.If):
                    this_cmd = cmd_branch
                    if _is_command_branch(node.test, 'attest-delivery'):
                        this_cmd = 'attest-delivery'
                    walk(node.test, func_name, cmd_branch)
                    for stmt in node.body:
                        walk(stmt, func_name, this_cmd)
                    for stmt in node.orelse:
                        walk(stmt, func_name, cmd_branch)
                    return
                if isinstance(node, ast.Call):
                    callee = None
                    if isinstance(node.func, ast.Name) and node.func.id in direct_names:
                        callee = node.func.id
                    elif (isinstance(node.func, ast.Attribute) and node.func.attr == 'execute'
                          and isinstance(node.func.value, ast.Name) and node.func.value.id in mod_aliases):
                        callee = f'{node.func.value.id}.execute'
                    if callee is not None:
                        if rel == 'work.py':
                            nonlocal found_work_calls
                            found_work_calls += 1
                        kws = frozenset(kw.arg for kw in node.keywords if kw.arg is not None)
                        if 'ci_gate' not in kws:
                            site = (rel, func_name, cmd_branch, callee, kws)
                            if site in REVIEWED_SITES:
                                exemption_hits[site] += 1
                            else:
                                violations.append(
                                    f'{rel}:{node.lineno} ({func_name}/{cmd_branch}) {callee}(...) omits ci_gate='
                                )
                for child in ast.iter_child_nodes(node):
                    walk(child, func_name, cmd_branch)

            walk(tree)
        return violations, exemption_hits, found_work_calls

    def test_m6_omitted_ci_gate_fails_closed_and_repo_wide_ast_pin(self):
        """m6 (narrowed in r7): omitting ci_gate on review_workflow.execute refuses approve (even
        with journal=None); repo-wide AST pin verifies EVERY production review_workflow.execute
        call passes ci_gate= except the two exact reviewed call sites (admin.py main()
        attest-delivery branch and tools/demonstrate_review_targeting.py send()), each matching
        exactly once.

        Note (opusrev NOTE 1): this AST check is a static backstop for direct calls omitting the
        ``ci_gate=`` keyword; it does not resolve ``functools.partial()`` or local variable
        aliases, which remain fail-closed at runtime because both ``review_workflow.execute`` and
        ``work.execute`` default ``ci_gate=None``.
        """
        # 1) Behavioral: omitted ci_gate with journal=None REFUSES approve (kills K5)
        issue = ready_issue()
        native = FakeNative(issue)
        with self.assertRaisesRegex(ValueError, r'CI gate configuration is unreadable or invalid'):
            review_workflow.execute(
                [issue], TASK, REVIEWER, approve_payload(ci=green_ci()),
                native, operators=[OPERATOR], review_writes=True,
            )
        self.assertEqual(native.writes, [])

        # Also omitted ci_gate with journal=proj (even absent .ci-gate.json) refuses approve
        with tempfile.TemporaryDirectory() as td:
            proj = Path(td) / 'proj'
            proj.mkdir()
            with self.assertRaisesRegex(ValueError, r'CI gate configuration is unreadable or invalid'):
                review_workflow.execute(
                    [issue], TASK, REVIEWER, approve_payload(ci=green_ci()),
                    native, operators=[OPERATOR], journal=proj, review_writes=True,
                )
            self.assertEqual(native.writes, [])

        # 2) Repo-wide AST pin over ALL non-test Python files (kills K10; r7 narrowed exemptions)
        sources = []
        for py in sorted(ROOT.rglob('*.py')):
            rel = py.relative_to(ROOT).as_posix()
            if rel.startswith('tests/') or any(part.startswith('.') for part in py.relative_to(ROOT).parts):
                continue
            sources.append((rel, py.read_text(encoding='utf-8')))
        violations, exemption_hits, found_work_calls = self._scan_review_execute_omissions(sources)
        self.assertGreaterEqual(found_work_calls, 5)
        self.assertEqual(violations, [], 'Unreviewed review_workflow.execute call(s) omit ci_gate=: ' + '; '.join(violations))
        for site, hits in exemption_hits.items():
            self.assertEqual(hits, 1, f'Reviewed exemption {site} matched {hits} time(s), expected exactly 1')

    def test_s1_runbook_documents_one_way_emergency_downgrade(self):
        """s1: docs/REVIEWS.md states the emergency downgrade+void+replay runbook is one-way,
        what returns on upgrade back to .680, and what the operator must do."""
        doc = (ROOT / 'docs' / 'REVIEWS.md').read_text(encoding='utf-8').lower()
        self.assertIn('one-way', doc)
        self.assertRegex(doc, r'upgrading back.*restores|restores.*voided')
        self.assertRegex(doc, r'stay on the old binary|fork the chain')

    def test_s2_build_backend_inprocess_non_enforcement_and_guarded_files_root(self):
        """s2: build_backend(inprocess) does not enforce .ci-gate.json (stated in docs & help),
        and when files_root IS configured, the guarded loader is always used (no bypass on symlinked dir)."""
        doc = (ROOT / 'docs' / 'REVIEWS.md').read_text(encoding='utf-8').lower()
        self.assertIn('does not enforce', doc)
        hs_src = (ROOT / 'http_service.py').read_text(encoding='utf-8').lower()
        self.assertIn('does not enforce', hs_src)

        with tempfile.TemporaryDirectory() as td:
            root, projs = init_deployment(td, review_writes=True, projects=('proj',))
            dep_path = root / 'deployment.private.json'
            dep_cfg = json.loads(dep_path.read_text(encoding='utf-8'))
            dep_cfg['password'] = 'test-password'
            dep_path.write_text(json.dumps(dep_cfg), encoding='utf-8')
            os.chmod(dep_path, 0o600)
            (projs['proj'] / '.beads').mkdir(exist_ok=True)
            (projs['proj'] / '.beads' / 'metadata.json').write_text('{}', encoding='utf-8')
            admin.ci_gate_set(
                root, 'proj', 'required', OPERATOR,
                repository=REPO_SLUG, workflow='Tests', required_jobs=REQUIRED_JOBS,
            )
            store = http_service.Store(Path(td) / 'http-state.json')
            svc = http_service.Service(store)
            args = type('Args', (), {'backend': 'inprocess', 'actor_namespace': None})()
            backend = http_service.build_backend(svc, args)
            self.assertIsInstance(backend, http_service.InProcessBackend)
            self.assertIsNone(backend.ci_gate_root)
            self.assertIsNone(backend.files_root)

            principal = http_service.Principal('u-rev', 'Reviewer', True, 'web', REVIEWER)
            svc.state.setdefault('projects', {})['proj'] = {'id': 'proj', 'name': 'proj'}
            backend.state.setdefault('tasks', {})[TASK] = {
                'id': TASK, 'project_id': 'proj', 'title': 't', 'status': 'open', 'assignee': AUTHOR, 'version': 1,
            }
            backend.state.setdefault('contributions', {})[TASK] = [{
                'id': 'c-1', 'kind': 'contribution', 'task_id': TASK, 'actor': AUTHOR,
                'commit': COMMIT_A, 'base_commit': BASE_SHA, 'repository': REPO_SLUG,
                'summary': 'done', 'created_at': '2026-12-07T12:00:00Z',
            }]
            # Exactly as build_backend constructs it: approve without ci is accepted (non-enforcement)
            ans = backend._review_add(principal, 'proj', {
                'task_id': TASK, 'operation': 'approve', 'contribution': 'c-1',
                'summary': 'lgtm', 'operation_id': 'op-inproc-noenforce',
            })
            self.assertEqual(ans['review']['kind'], 'approve')

            # When files_root IS configured with a symlinked project directory (no .ci-gate.json inside),
            # the guarded loader MUST still be invoked and fail closed!
            if os.name == 'posix':
                real_dir = Path(td) / 'real-proj'
                real_dir.mkdir()
                froot = Path(td) / 'froot'
                froot.mkdir()
                (froot / 'proj').symlink_to(real_dir)
                backend2 = http_service.InProcessBackend(svc)
                backend2.files_root = froot
                backend2.state['tasks'][TASK] = dict(backend.state['tasks'][TASK])
                backend2.state['contributions'][TASK] = [dict(backend.state['contributions'][TASK][0])]
                with self.assertRaises(http_service.HttpError) as ctx:
                    backend2._review_add(principal, 'proj', {
                        'task_id': TASK, 'operation': 'approve', 'contribution': 'c-1',
                        'summary': 'lgtm', 'operation_id': 'op-inproc-sym',
                    })
                self.assertEqual(ctx.exception.status, 422)
                self.assertIn('unreadable or invalid', str(ctx.exception))

    def test_s3_inprocess_retry_compares_ci_field(self):
        """s3: InProcessBackend exact-retry shortcut compares ci on approve and request-changes."""
        with tempfile.TemporaryDirectory() as td:
            store = http_service.Store(Path(td) / 'http-state.json')
            svc = http_service.Service(store)
            backend = http_service.InProcessBackend(svc)
            backend.review_workflow_writes = True
            principal = http_service.Principal('u-rev', 'Reviewer', True, 'web', REVIEWER)
            svc.state.setdefault('projects', {})['proj'] = {'id': 'proj', 'name': 'proj'}
            backend.state.setdefault('tasks', {})[TASK] = {
                'id': TASK, 'project_id': 'proj', 'title': 't', 'status': 'open', 'assignee': AUTHOR, 'version': 1,
            }
            backend.state.setdefault('contributions', {})[TASK] = [{
                'id': 'c-1', 'kind': 'contribution', 'task_id': TASK, 'actor': AUTHOR,
                'commit': COMMIT_A, 'base_commit': BASE_SHA, 'repository': REPO_SLUG,
                'summary': 'done', 'created_at': '2026-12-07T12:00:00Z',
            }]

            ci1 = green_ci(run_id=RUN_ID)
            ci2 = green_ci(run_id=RUN_ID + 1)

            # 1) request-changes with ci1, then exact retry (OK), then retry with ci2 (422)
            r1 = backend._review_add(principal, 'proj', {
                'task_id': TASK, 'operation': 'request-changes', 'contribution': 'c-1',
                'summary': 'fix', 'items': [{'id': 'i1', 'text': 'fix it'}],
                'operation_id': 'op-rc-retry', 'ci': ci1,
            })
            r1_again = backend._review_add(principal, 'proj', {
                'task_id': TASK, 'operation': 'request-changes', 'contribution': 'c-1',
                'summary': 'fix', 'items': [{'id': 'i1', 'text': 'fix it'}],
                'operation_id': 'op-rc-retry', 'ci': ci1,
            })
            self.assertEqual(r1['review']['id'], r1_again['review']['id'])
            with self.assertRaises(http_service.HttpError) as ctx:
                backend._review_add(principal, 'proj', {
                    'task_id': TASK, 'operation': 'request-changes', 'contribution': 'c-1',
                    'summary': 'fix', 'items': [{'id': 'i1', 'text': 'fix it'}],
                    'operation_id': 'op-rc-retry', 'ci': ci2,
                })
            self.assertEqual(ctx.exception.status, 422)
            self.assertIn('different payload', str(ctx.exception))

            # 2) approve with ci1 (with move_fields so shortcut runs), exact retry OK, different ci -> 422
            backend.state['contributions'][TASK] = [backend.state['contributions'][TASK][0]]
            a1 = backend._review_add(principal, 'proj', {
                'task_id': TASK, 'operation': 'approve', 'contribution': 'c-1',
                'summary': 'lgtm', 'operation_id': 'op-app-retry', 'ci': ci1,
                'next_actor_id': AUTHOR,
            })
            a1_again = backend._review_add(principal, 'proj', {
                'task_id': TASK, 'operation': 'approve', 'contribution': 'c-1',
                'summary': 'lgtm', 'operation_id': 'op-app-retry', 'ci': ci1,
                'next_actor_id': AUTHOR,
            })
            self.assertEqual(a1['review']['id'], a1_again['review']['id'])
            with self.assertRaises(http_service.HttpError) as ctx:
                backend._review_add(principal, 'proj', {
                    'task_id': TASK, 'operation': 'approve', 'contribution': 'c-1',
                    'summary': 'lgtm', 'operation_id': 'op-app-retry', 'ci': ci2,
                    'next_actor_id': AUTHOR,
                })
            self.assertEqual(ctx.exception.status, 422)
            self.assertIn('different payload', str(ctx.exception))

    def test_s4_http_gate_refusals_not_truncated_at_200_chars(self):
        """s4: none of the CI-gate or review-writes refusals are truncated at DETAIL_LIMIT=200."""
        messages = [
            (f'ValueError: approve refused: this project requires a green CI record '
             f'(ci: {{run_id, head_sha, workflow, url, jobs}}) on delivered commit {COMMIT_A}; '
             f'update your client or payload to include the completed CI run.'),
            (f'ValueError: approve refused: ci.head_sha ({COMMIT_B}) does not match '
             f'contribution 01a252fb-aae8-7020-8e2c-cc53deffe31e commit ({COMMIT_A}); '
             f'run CI on the exact delivered head.'),
            ('ValueError: approve refused: CI run 90000000001 is missing required job(s): '
             + ', '.join(REQUIRED_JOBS)
             + '; all required jobs must succeed before approval.'),
            ('ValueError: ' + review_workflow.new_write_refusal({'operation': 'approve', 'ci': green_ci()})),
        ]
        for msg in messages:
            with self.subTest(msg=msg[:50]):
                self.assertGreater(len(msg), 200)
                with self.assertRaises(http_service.HttpError) as ctx:
                    http_service.EndpointBackend._checked(
                        {'returncode': 2, 'stdout': '', 'stderr': msg + '\n'},
                        action='review',
                    )
                self.assertEqual(ctx.exception.status, 422)
                self.assertEqual(ctx.exception.detail, msg)

    def test_s5_ci_gate_file_vanished_mid_read_returns_damaged(self):
        """s5: a .ci-gate.json file that exists() at check time and raises FileNotFoundError on read
        must return damaged, never off (kills K8)."""
        from unittest.mock import patch
        import regular_file
        with tempfile.TemporaryDirectory() as td:
            root, projs = init_deployment(td, review_writes=True, projects=('proj',))
            dep_path = root / 'deployment.private.json'
            dep_cfg = json.loads(dep_path.read_text(encoding='utf-8'))
            dep_cfg['password'] = 'test-password'
            dep_path.write_text(json.dumps(dep_cfg), encoding='utf-8')
            os.chmod(dep_path, 0o600)
            (projs['proj'] / '.beads').mkdir(exist_ok=True)
            (projs['proj'] / '.beads' / 'metadata.json').write_text('{}', encoding='utf-8')
            admin.ci_gate_set(
                root, 'proj', 'required', OPERATOR,
                repository=REPO_SLUG, workflow='Tests', required_jobs=REQUIRED_JOBS,
            )
            with patch.object(regular_file, 'read_regular_text', side_effect=FileNotFoundError('vanished')):
                got = admin.ci_gate_config(projs['proj'])
            self.assertEqual(got.get('mode'), 'damaged')

    def test_n1_cli_vs_http_ci_null_contract_both_modes(self):
        """n1: document and verify CLI vs HTTP ci:null contract across off and required modes."""
        doc = (ROOT / 'docs' / 'REVIEWS.md').read_text(encoding='utf-8').lower()
        self.assertIn('ci: null', doc)
        # CLI (work.execute) refuses explicit ci:null in BOTH off and required modes
        with tempfile.TemporaryDirectory() as td:
            proj = Path(td) / 'proj'
            proj.mkdir()
            raw_null = json.dumps(approve_payload(ci=None, include_ci_key=True))
            for mode_name, gate in (('off', off_gate()), ('required', required_gate())):
                with self.subTest(ingress='cli', mode=mode_name):
                    issue = ready_issue()
                    native = FakeNative(issue)
                    att = {'0': {'flag': '--file', 'text': raw_null}}
                    with self.assertRaisesRegex(ValueError, r'must be an object or absent, not null'):
                        work.execute(proj, REVIEWER, 'review', [TASK, '@attachment:0'], att, native,
                                     operators=[OPERATOR], review_writes=True, ci_gate=gate)
                    self.assertEqual(native.writes, [])
        # HTTP EndpointBackend._command strips ci:null -> accepted under off, refused under required
        eb = object.__new__(http_service.EndpointBackend)
        _, _, _, att = eb._command(
            'reviews.add', None, 'proj',
            {'schema_version': 1, 'task_id': TASK, 'operation': 'approve', 'contribution': '1',
             'summary': 'ok', 'previous': '1', 'ci': None, 'operation_id': 'op-n1-http'},
            'op-n1-http',
        )
        built = json.loads(att['0']['text'])
        self.assertNotIn('ci', built)
        # Under off mode -> succeeds
        issue_off = ready_issue()
        native_off = FakeNative(issue_off)
        res = review_workflow.execute(
            [issue_off], TASK, REVIEWER, built, native_off,
            operators=[OPERATOR], review_writes=True, ci_gate=off_gate(),
        )
        self.assertEqual(res['review_state'], 'awaiting-integration')
        # Under required mode -> refused as missing ci
        issue_req = ready_issue()
        native_req = FakeNative(issue_req)
        with self.assertRaisesRegex(ValueError, r'requires a green CI record'):
            review_workflow.execute(
                [issue_req], TASK, REVIEWER, built, native_req,
                operators=[OPERATOR], review_writes=True, ci_gate=required_gate(),
            )
        self.assertEqual(native_req.writes, [])

    def test_n2_ci_bearing_verdict_requires_valid_contribution_head(self):
        """n2: any ci-bearing approve or request-changes requires a valid contribution commit SHA."""
        for op, pl in (('approve', approve_payload(ci=green_ci())), ('request-changes', rc_payload(ci=green_ci()))):
            for bad_commit in ('', 'not-a-sha', 'abc123'):
                with self.subTest(op=op, commit=bad_commit):
                    with self.assertRaisesRegex(ValueError, r'commit|head'):
                        review_workflow.check_ci_gate(
                            op, pl, {'id': '1', 'commit': bad_commit, 'repository': REPO_SLUG}, off_gate(),
                        )


@unittest.skipUnless(os.name == 'posix' and endpoint is not None, 'endpoint and fcntl locks require POSIX')
class TestReviewCiGateR2Posix(unittest.TestCase):
    """POSIX-only r2 tests requiring endpoint.py and fcntl coordination locks (m1, m5)."""

    def test_m1_ci_gate_set_waits_for_held_project_coordination_lock(self):
        """m1 / r4: positively prove mutual exclusion on .coordination.lock in BOTH directions:
        (A) writer holds .coordination.lock -> admin.ci_gate_set blocks with .ci-gate.json and
            audit unchanged until release (compared against a fast unlocked control);
        (B) setter holds .coordination.lock -> endpoint.execute approve without ci blocks until
            setter releases, then reads 'required' and refuses with 0 writes.
        Deterministically kills lock mutants O1 (.ci-gate.lock) and O2 (no flock)."""
        import fcntl
        import threading
        import time
        from unittest.mock import patch
        import native as native_mod

        with tempfile.TemporaryDirectory() as td:
            root, projs = init_deployment(td, review_writes=True, projects=('proj',))
            pdir = projs['proj']
            dep_path = root / 'deployment.private.json'
            dep_cfg = json.loads(dep_path.read_text(encoding='utf-8'))
            dep_cfg['password'] = 'test-password'
            dep_path.write_text(json.dumps(dep_cfg), encoding='utf-8')
            os.chmod(dep_path, 0o600)
            (pdir / '.beads').mkdir(exist_ok=True)
            (pdir / '.beads' / 'metadata.json').write_text('{}', encoding='utf-8')

            # Unlocked control (o-notes N3: relative / slow-disk-tolerant ceiling rather than fixed 0.5s)
            t0 = time.monotonic()
            admin.ci_gate_set(root, 'proj', 'off', OPERATOR)
            control_elapsed = time.monotonic() - t0
            self.assertLess(control_elapsed, 10.0, f'unlocked control took {control_elapsed:.3f}s')
            hold_wait = max(0.5, min(2.0, control_elapsed * 4.0 + 0.35))
            self.assertEqual(admin.ci_gate_config(pdir)['mode'], 'off')
            audit_before = admin.ci_gate_audit_history(root, project='proj')

            # Direction A: writer holds .coordination.lock -> setter MUST wait (file & audit unchanged)
            lock_path = pdir / '.coordination.lock'
            started = threading.Event()
            finished = threading.Event()
            setter_err = []

            def run_setter():
                started.set()
                try:
                    admin.ci_gate_set(
                        root, 'proj', 'required', OPERATOR,
                        repository=REPO_SLUG, workflow='Tests', required_jobs=[REQUIRED_JOBS[0]],
                    )
                except BaseException as exc:  # noqa: BLE001
                    setter_err.append(exc)
                finally:
                    finished.set()

            with lock_path.open('a') as lock_file:
                fcntl.flock(lock_file, fcntl.LOCK_EX)
                th = threading.Thread(target=run_setter, daemon=True)
                th.start()
                self.assertTrue(started.wait(timeout=5))
                try:
                    # Wait well past the measured unlocked control time (relative bound, N3)
                    self.assertFalse(
                        finished.wait(timeout=hold_wait),
                        f'ci_gate_set completed while .coordination.lock was held! err={setter_err}',
                    )
                    self.assertTrue(th.is_alive())
                    self.assertEqual(
                        admin.ci_gate_config(pdir)['mode'], 'off',
                        '.ci-gate.json changed while .coordination.lock was held!',
                    )
                    self.assertEqual(
                        len(admin.ci_gate_audit_history(root, project='proj')), len(audit_before),
                        'audit changed while .coordination.lock was held!',
                    )
                finally:
                    fcntl.flock(lock_file, fcntl.LOCK_UN)
                self.assertTrue(finished.wait(timeout=10), 'ci_gate_set did not finish after lock release')
                th.join(timeout=5)
            self.assertEqual(setter_err, [])
            got = admin.ci_gate_config(pdir)
            self.assertEqual(got['mode'], 'required')
            self.assertEqual(got['required_jobs'], [REQUIRED_JOBS[0]])

            # Direction B: setter holds .coordination.lock -> endpoint approve without ci MUST wait,
            # then read 'required' and refuse with 0 writes.
            admin.ci_gate_set(root, 'proj', 'off', OPERATOR)
            setter_in_lock = threading.Event()
            release_setter = threading.Event()
            real_cfg = admin.ci_gate_config

            def paused_cfg(path):
                res = real_cfg(path)
                setter_in_lock.set()
                release_setter.wait(timeout=10)
                return res

            setter_b_err = []
            setter_b_done = threading.Event()

            def run_setter_b():
                try:
                    admin.ci_gate_set(
                        root, 'proj', 'required', OPERATOR,
                        repository=REPO_SLUG, workflow='Tests', required_jobs=[REQUIRED_JOBS[0]],
                    )
                except BaseException as exc:  # noqa: BLE001
                    setter_b_err.append(exc)
                finally:
                    setter_b_done.set()

            writes = []
            writer_done = threading.Event()
            writer_outcome = {}

            def run_writer_b():
                issue = ready_issue()

                def fake_native_run(argv, env):
                    if 'export' in argv and '--all' in argv:
                        return subprocess.CompletedProcess(argv, 0, json.dumps(issue) + '\n', '')
                    if 'comments' in argv and 'add' in argv:
                        writes.append(list(argv))
                        return subprocess.CompletedProcess(argv, 0, json.dumps({'id': '2'}) + '\n', '')
                    raise AssertionError(f'Unexpected native argv: {argv}')

                att = {'0': {'flag': '--file', 'text': json.dumps(approve_payload())}}
                req = {
                    'project': 'proj', 'actor': REVIEWER, 'action': 'review',
                    'args': [TASK, '@attachment:0'], 'attachments': att,
                }
                try:
                    with patch.object(native_mod, 'run', side_effect=fake_native_run), \
                            patch.object(native_mod, 'argv', side_effect=lambda r, p, a, sub: ['bd'] + list(sub)), \
                            patch.object(endpoint, 'environment', return_value={}):
                        writer_outcome['res'] = endpoint.execute(root, req)
                except BaseException as exc:  # noqa: BLE001
                    writer_outcome['exc'] = exc
                finally:
                    writer_done.set()

            with patch.object(admin, 'ci_gate_config', side_effect=paused_cfg):
                ts = threading.Thread(target=run_setter_b, daemon=True)
                ts.start()
                self.assertTrue(setter_in_lock.wait(timeout=5))
                tw = threading.Thread(target=run_writer_b, daemon=True)
                tw.start()
                try:
                    self.assertFalse(
                        writer_done.wait(timeout=0.45),
                        f'endpoint.execute did not wait while setter held .coordination.lock! outcome={writer_outcome}',
                    )
                    self.assertEqual(writes, [], 'verdict wrote while setter held .coordination.lock!')
                finally:
                    release_setter.set()
                self.assertTrue(setter_b_done.wait(timeout=10))
                self.assertTrue(writer_done.wait(timeout=10))
                ts.join(timeout=5)
                tw.join(timeout=5)

            self.assertEqual(setter_b_err, [])
            self.assertEqual(writes, [], f'approve without ci must not write after setter committed required: {writer_outcome}')
            self.assertIsInstance(writer_outcome.get('exc'), ValueError, writer_outcome)
            self.assertRegex(str(writer_outcome['exc']), r'requires a green CI record')

    def test_m5_endpoint_execute_reads_ci_gate_and_fails_closed(self):
        """m5: exercise endpoint.execute (endpoint.py:2045) for approve against a required
        .ci-gate.json and a damaged .ci-gate.json (kills mutant K6)."""
        from unittest.mock import patch
        import native as native_mod

        with tempfile.TemporaryDirectory() as td:
            root, projs = init_deployment(td, review_writes=True, projects=('proj',))
            dep_path = root / 'deployment.private.json'
            dep_cfg = json.loads(dep_path.read_text(encoding='utf-8'))
            dep_cfg['password'] = 'test-password'
            dep_path.write_text(json.dumps(dep_cfg), encoding='utf-8')
            os.chmod(dep_path, 0o600)
            (projs['proj'] / '.beads').mkdir(exist_ok=True)
            (projs['proj'] / '.beads' / 'metadata.json').write_text('{}', encoding='utf-8')
            admin.ci_gate_set(
                root, 'proj', 'required', OPERATOR,
                repository=REPO_SLUG, workflow='Tests', required_jobs=REQUIRED_JOBS,
            )

            def run_endpoint_approve(payload):
                issue = ready_issue()
                writes = []

                def fake_native_run(argv, env):
                    # argv has native prefix; inspect subcommand tail
                    if 'export' in argv and '--all' in argv:
                        return subprocess.CompletedProcess(argv, 0, json.dumps(issue) + '\n', '')
                    if 'comments' in argv and 'add' in argv:
                        writes.append(list(argv))
                        return subprocess.CompletedProcess(argv, 0, json.dumps({'id': '2'}) + '\n', '')
                    raise AssertionError(f'Unexpected native argv: {argv}')

                att = {'0': {'flag': '--file', 'text': json.dumps(payload)}}
                req = {
                    'project': 'proj',
                    'actor': REVIEWER,
                    'action': 'review',
                    'args': [TASK, '@attachment:0'],
                    'attachments': att,
                }
                with patch.object(native_mod, 'run', side_effect=fake_native_run), \
                        patch.object(native_mod, 'argv', side_effect=lambda r, p, a, sub: ['bd'] + list(sub)), \
                        patch.object(endpoint, 'environment', return_value={}):
                    res = endpoint.execute(root, req)
                return res, writes

            # 1) Required gate, approve WITHOUT ci -> refused (ValueError), 0 writes (kills K6!)
            with self.assertRaisesRegex(ValueError, r'requires a green CI record'):
                run_endpoint_approve(approve_payload())

            # 2) Required gate, approve WITH green ci -> succeeds, 1 write
            res, writes = run_endpoint_approve(approve_payload(ci=green_ci()))
            self.assertEqual(res['returncode'], 0, res)
            self.assertEqual(len(writes), 1)

            # 3) Damaged .ci-gate.json, approve WITH green ci -> refused (ValueError), 0 writes (kills K6!)
            (projs['proj'] / admin.CI_GATE_FILE).write_text('{not json', encoding='utf-8')
            with self.assertRaisesRegex(ValueError, r'unreadable or invalid'):
                run_endpoint_approve(approve_payload(ci=green_ci()))


class TestReviewCiGateR3(unittest.TestCase):
    """Cross-platform r3 regressions for kittrial-5bb.680 (r1, r2, r5, r6, r7, r9, n-runbook)."""

    def test_r1_interruption_between_audit_and_policy_reconciles_to_one_transition(self):
        """r1-audit-before-policy: interruption before OR after policy replace leaves no unaudited
        change and recovers/retries to exactly one transition with the true predecessor."""
        from unittest.mock import patch

        # (a) Interruption before .ci-gate.json replacement (os.replace fails): policy unchanged,
        # clean ValueError (no raw OSError), retry leaves exactly one required -> off transition.
        with tempfile.TemporaryDirectory() as td:
            root, projs = init_deployment(td, review_writes=True, projects=('proj',))
            admin.ci_gate_set(
                root, 'proj', 'required', OPERATOR,
                repository=REPO_SLUG, workflow='Tests', required_jobs=REQUIRED_JOBS,
            )
            real_replace = os.replace
            gate_path_str = str(projs['proj'] / admin.CI_GATE_FILE)

            def fail_gate_replace(src, dst):
                if str(dst) == gate_path_str:
                    raise OSError('simulated crash before policy replace')
                return real_replace(src, dst)

            with patch.object(os, 'replace', side_effect=fail_gate_replace):
                with self.assertRaises(ValueError):
                    admin.ci_gate_set(root, 'proj', 'off', OPERATOR)

            # Policy must STILL be required and audit must not claim off
            self.assertEqual(admin.ci_gate_config(projs['proj'])['mode'], 'required')
            hist_mid = admin.ci_gate_audit_history(root, project='proj')
            self.assertEqual(len(hist_mid), 1)
            self.assertEqual(hist_mid[-1]['mode'], 'required')

            # Retry succeeds and records exactly one required -> off transition
            admin.ci_gate_set(root, 'proj', 'off', OPERATOR)
            self.assertEqual(admin.ci_gate_config(projs['proj'])['mode'], 'off')
            hist_after = admin.ci_gate_audit_history(root, project='proj')
            self.assertEqual(len(hist_after), 2)
            self.assertEqual(hist_after[-1]['previous_mode'], 'required')
            self.assertEqual(hist_after[-1]['mode'], 'off')

        # (b) Interruption AFTER .ci-gate.json replacement, BEFORE audit finalize:
        # audit intent was persisted BEFORE policy replace, so show/history already see the
        # required -> off transition, and retrying the same set reconciles to EXACTLY ONE
        # required -> off transition (never an off -> off wrong predecessor or duplicate).
        with tempfile.TemporaryDirectory() as td:
            root, projs = init_deployment(td, review_writes=True, projects=('proj',))
            admin.ci_gate_set(
                root, 'proj', 'required', OPERATOR,
                repository=REPO_SLUG, workflow='Tests', required_jobs=REQUIRED_JOBS,
            )
            real_apw = admin.atomic_private_write
            calls = {'n': 0}

            def fail_second_audit_write(path, text):
                calls['n'] += 1
                if calls['n'] == 2:
                    raise OSError('simulated crash after policy replace before finalize')
                return real_apw(path, text)

            with patch.object(admin, 'atomic_private_write', side_effect=fail_second_audit_write):
                with self.assertRaises(ValueError):
                    admin.ci_gate_set(root, 'proj', 'off', OPERATOR)

            # Two writes must have been attempted (intent persisted BEFORE policy replace, then finalize)
            self.assertGreaterEqual(calls['n'], 2, 'audit intent was not persisted before policy replace!')
            self.assertEqual(admin.ci_gate_config(projs['proj'])['mode'], 'off')
            shown_mid = admin.ci_gate_show(root, 'proj')
            self.assertEqual(shown_mid['mode'], 'off')
            self.assertEqual(shown_mid['audit_records'], 2)
            self.assertEqual(shown_mid['audit']['previous_mode'], 'required')
            self.assertEqual(shown_mid['audit']['mode'], 'off')

            # Retry after restart reconciles to EXACTLY ONE required -> off transition
            admin.ci_gate_set(root, 'proj', 'off', OPERATOR)
            hist_reconciled = admin.ci_gate_audit_history(root, project='proj')
            self.assertEqual(len(hist_reconciled), 2, hist_reconciled)
            self.assertEqual(hist_reconciled[0]['mode'], 'required')
            self.assertEqual(hist_reconciled[1]['previous_mode'], 'required')
            self.assertEqual(hist_reconciled[1]['mode'], 'off')

    def test_r2_audit_retention_boundary_keeps_deployment_under_ssh_limit(self):
        """r2-audit-size: 205 max-size ci-gate transitions keep deployment.private.json well below
        the 1 MiB limit enforced by both admin.bound_keys_only (admin.py:1815) and
        ssh_forced_command.bound_keys_only (ssh_forced_command.py:280), while the separate
        bounded audit store stays readable at and over the 200-entry retention boundary."""
        import ssh_forced_command

        with tempfile.TemporaryDirectory() as td:
            root, projs = init_deployment(td, review_writes=True, projects=('proj',))
            # 24 valid 120-char plain-text jobs (with escaped UTF-8/quotes so 200 entries > 1.23 MiB in JSON)
            max_jobs = [f'job-{i:02d}-' + ('é' * 35) + ('x' * 78) for i in range(24)]
            max_wf = 'W' * review_workflow.CI_WORKFLOW_MAX
            max_repo = ('o' * 50) + '/' + ('r' * 50)
            for idx in range(205):
                admin.ci_gate_set(
                    root, 'proj', 'required', OPERATOR,
                    repository=max_repo, workflow=f'{max_wf[:72]}-{idx:03d}', required_jobs=max_jobs,
                )

            dep_path = root / 'deployment.private.json'
            self.assertLess(
                dep_path.stat().st_size, admin.BOUND_KEYS_ONLY_MAX_BYTES,
                f'deployment.private.json grew to {dep_path.stat().st_size} bytes (>1 MiB)!',
            )
            self.assertLess(dep_path.stat().st_size, ssh_forced_command.SETTINGS_MAX_BYTES)
            # Both the admin reader AND the SSH forced command reader succeed!
            self.assertFalse(admin.bound_keys_only(root))
            self.assertFalse(ssh_forced_command.bound_keys_only(str(root)))

            # Separate bounded audit store stays readable and capped at CI_GATE_AUDIT_MAX (200)
            audit_path = root / admin.CI_GATE_AUDIT_FILE
            self.assertTrue(audit_path.is_file(), 'expected separate bounded ci-gate audit file')
            self.assertLessEqual(audit_path.stat().st_size, admin.CI_GATE_AUDIT_MAX_BYTES)
            shown = admin.ci_gate_show(root, 'proj')
            self.assertTrue(shown['audit_readable'])
            self.assertEqual(shown['audit_records'], admin.CI_GATE_AUDIT_MAX)
            hist = admin.ci_gate_audit_history(root, project='proj')
            self.assertEqual(len(hist), admin.CI_GATE_AUDIT_MAX)
            self.assertEqual(hist[-1]['mode'], 'required')

            # Oversized audit file (> CI_GATE_AUDIT_MAX_BYTES) degrades cleanly to unreadable
            audit_path.write_text(' ' * (admin.CI_GATE_AUDIT_MAX_BYTES + 64), encoding='utf-8')
            shown_over = admin.ci_gate_show(root, 'proj')
            self.assertFalse(shown_over['audit_readable'])
            self.assertEqual(shown_over['audit_records'], 0)

    def test_r5_repository_positive_classification_and_malformed_refusal(self):
        """r5-repo-fallback: positively recognise bare local label, canonical slug, or supported
        GitHub remote; validate ORIGINAL value without str coercion; refuse empty, absent,
        non-string, backslash paths, and double trailing separators in required mode."""
        gate = required_gate()

        # Positive valid local labels -> accepted in required mode (run URL still binds gate repo)
        for local_label in ('origin', 'kittrial', 'my_project-1.2'):
            with self.subTest(valid_local=local_label):
                review_workflow.check_ci_gate(
                    'approve', approve_payload(ci=green_ci()),
                    {'id': '1', 'commit': COMMIT_A, 'repository': local_label}, gate,
                )

        # Positive canonical slug and supported GitHub remotes (at most one trailing / or .git)
        for valid_remote in (
            REPO_SLUG,
            REPO_SLUG + '/',
            REPO_SLUG + '.git',
            f'https://github.com/{REPO_SLUG}',
            f'https://github.com/{REPO_SLUG}/',
            f'https://github.com/{REPO_SLUG}.git',
            f'https://github.com/{REPO_SLUG}.git/',
            f'git@github.com:{REPO_SLUG}.git',
        ):
            with self.subTest(valid_remote=valid_remote):
                review_workflow.check_ci_gate(
                    'approve', approve_payload(ci=green_ci()),
                    {'id': '1', 'commit': COMMIT_A, 'repository': valid_remote}, gate,
                )

        # Every malformed, empty, absent, wrong-type, backslash, or double-suffix value MUST refuse
        bad_cases = [
            ('absent-key', {'id': '1', 'commit': COMMIT_A}),
            ('none', {'id': '1', 'commit': COMMIT_A, 'repository': None}),
            ('empty', {'id': '1', 'commit': COMMIT_A, 'repository': ''}),
            ('spaces', {'id': '1', 'commit': COMMIT_A, 'repository': '   '}),
            ('int', {'id': '1', 'commit': COMMIT_A, 'repository': 12345}),
            ('bool', {'id': '1', 'commit': COMMIT_A, 'repository': True}),
            ('list', {'id': '1', 'commit': COMMIT_A, 'repository': [REPO_SLUG]}),
            ('dict', {'id': '1', 'commit': COMMIT_A, 'repository': {'slug': REPO_SLUG}}),
            ('win-drive-backslash', {'id': '1', 'commit': COMMIT_A, 'repository': r'C:\repos\kittrial'}),
            ('rel-backslash', {'id': '1', 'commit': COMMIT_A, 'repository': r'owner-org\kittrial-repo'}),
            ('unc-backslash', {'id': '1', 'commit': COMMIT_A, 'repository': r'\\server\share\repo'}),
            ('slash-dot-git', {'id': '1', 'commit': COMMIT_A, 'repository': f'https://github.com/{REPO_SLUG}/.git'}),
            ('slash-dot-git-slash', {'id': '1', 'commit': COMMIT_A, 'repository': f'https://github.com/{REPO_SLUG}/.git/'}),
            ('double-slash', {'id': '1', 'commit': COMMIT_A, 'repository': f'https://github.com/{REPO_SLUG}//'}),
            ('double-dot-git', {'id': '1', 'commit': COMMIT_A, 'repository': f'https://github.com/{REPO_SLUG}.git.git'}),
            ('dotdot', {'id': '1', 'commit': COMMIT_A, 'repository': '..'}),
            ('spaces-inside', {'id': '1', 'commit': COMMIT_A, 'repository': 'my local repo'}),
        ]
        for label, contrib in bad_cases:
            with self.subTest(refused=label):
                with self.assertRaisesRegex(ValueError, r'repository'):
                    review_workflow.check_ci_gate('approve', approve_payload(ci=green_ci()), contrib, gate)

    def test_r6_bounded_refusals_max_jobs_long_repo_and_unrelated_limit(self):
        """r6-refusal-bound: maximum-size (24 and 32) job lists and long (919-char) repositories
        produce bounded CiGateRefusal messages <= 800 chars preserving count, gate repository,
        and remedy unclipped through HTTP EndpointBackend._checked; unrelated review diagnostics
        keep the default 200-char DETAIL_LIMIT."""
        # (a) 24-job and 32-job (max CI_JOBS_MAX) policies missing all jobs
        for count in (24, review_workflow.CI_JOBS_MAX):
            with self.subTest(missing_jobs=count):
                big_jobs = [f'matrix-job-{i:02d}-' + ('j' * 105) for i in range(count)]
                gate = required_gate(jobs=big_jobs)
                ci_one = dict(green_ci(), jobs={'unrelated-pass': 'success'})
                with self.assertRaises(ValueError) as ctx:
                    review_workflow.check_ci_gate(
                        'approve', approve_payload(ci=ci_one),
                        {'id': '1', 'commit': COMMIT_A, 'repository': REPO_SLUG}, gate,
                    )
                self.assertIsInstance(ctx.exception, getattr(review_workflow, 'CiGateRefusal', type(None)))
                line = f'ValueError: {ctx.exception}'
                self.assertLessEqual(len(line), http_service.EndpointBackend.CI_GATE_REFUSAL_LIMIT, line)
                self.assertIn(str(count), line)
                self.assertIn('all required jobs must succeed', line)
                with self.assertRaises(http_service.HttpError) as hctx:
                    http_service.EndpointBackend._checked(
                        {'returncode': 2, 'stdout': '', 'stderr': line + '\n', 'refused': 'ci-gate'},
                        action='review',
                    )
                self.assertEqual(hctx.exception.detail, line)

        # (b) 32-job failing-jobs refusal stays <= 800 chars with remedy preserved
        fail_jobs = [f'fail-job-{i:02d}-' + ('f' * 107) for i in range(review_workflow.CI_JOBS_MAX)]
        gate_fail = required_gate(jobs=fail_jobs)
        ci_fail = dict(green_ci(), jobs={j: 'failure' for j in fail_jobs})
        with self.assertRaises(ValueError) as ctx:
            review_workflow.check_ci_gate(
                'approve', approve_payload(ci=ci_fail),
                {'id': '1', 'commit': COMMIT_A, 'repository': REPO_SLUG}, gate_fail,
            )
        self.assertIsInstance(ctx.exception, getattr(review_workflow, 'CiGateRefusal', type(None)))
        fail_line = f'ValueError: {ctx.exception}'
        self.assertLessEqual(len(fail_line), http_service.EndpointBackend.CI_GATE_REFUSAL_LIMIT, fail_line)
        self.assertIn('no failing jobs', fail_line)

        # (c) 919-char remote-shaped repository: <= 800 chars, gate_repo named BEFORE echoed repo, echoed repo bounded
        long_remote = 'https://evil.example.invalid/' + ('a' * 890)
        self.assertEqual(len(long_remote), 919)
        with self.assertRaises(ValueError) as ctx:
            review_workflow.check_ci_gate(
                'approve', approve_payload(ci=green_ci()),
                {'id': '1', 'commit': COMMIT_A, 'repository': long_remote}, required_gate(),
            )
        self.assertIsInstance(ctx.exception, getattr(review_workflow, 'CiGateRefusal', type(None)))
        repo_line = f'ValueError: {ctx.exception}'
        self.assertLessEqual(len(repo_line), http_service.EndpointBackend.CI_GATE_REFUSAL_LIMIT, repo_line)
        self.assertIn(REPO_SLUG, repo_line)
        self.assertLess(repo_line.index(REPO_SLUG), repo_line.index('https://evil.example.invalid/'))
        self.assertNotIn('a' * 150, repo_line)
        with self.assertRaises(http_service.HttpError) as hctx:
            http_service.EndpointBackend._checked(
                {'returncode': 2, 'stdout': '', 'stderr': repo_line + '\n', 'refused': 'ci-gate'},
                action='review',
            )
        self.assertEqual(hctx.exception.detail, repo_line)

        # (d) Unrelated review diagnostic that happens to start with broad words keeps DETAIL_LIMIT (200)
        for unrelated in (
            'ValueError: approve refused: caller-echoed diagnostic ' + ('x' * 500),
            'ValueError: Review workflow diagnostic echoed caller text: ' + ('y' * 500),
        ):
            with self.subTest(unrelated=unrelated[:45]):
                with self.assertRaises(http_service.HttpError) as hctx:
                    http_service.EndpointBackend._checked(
                        {'returncode': 2, 'stdout': '', 'stderr': unrelated + '\n'},
                        action='review',
                    )
                self.assertEqual(
                    len(hctx.exception.detail),
                    http_service.EndpointBackend.DETAIL_LIMIT,
                    f'unrelated diagnostic was not kept at 200 chars: len={len(hctx.exception.detail)}',
                )

    def test_r7_m6_ast_pin_rejects_second_admin_review_execute_call(self):
        """r7-vacuous-tests: narrowed AST pin rejects a second omitted review_execute() call in
        admin.py even when it reuses the same alias."""
        synthetic_admin = (
            'from review_workflow import execute as review_execute\n'
            'def _main(args):\n'
            '    if args.command == "attest-delivery":\n'
            '        review_execute(rows, task, actor, payload, run, operators=authority,\n'
            '                       journal=path, review_writes=rw, verifiers=vs, owners=ow)\n'
            '    elif args.command == "rogue-approve":\n'
            '        review_execute(rows, task, actor, payload, run, operators=authority)\n'
        )
        violations, hits, _ = TestReviewCiGateR2._scan_review_execute_omissions([
            ('admin.py', synthetic_admin),
            ('tools/demonstrate_review_targeting.py',
             (ROOT / 'tools' / 'demonstrate_review_targeting.py').read_text(encoding='utf-8')),
        ])
        self.assertEqual(len(violations), 1, violations)
        self.assertIn('rogue-approve', violations[0] + synthetic_admin)
        self.assertIn('admin.py:', violations[0])
        for site, count in hits.items():
            self.assertEqual(count, 1, site)

    def test_r9_n1_ci_free_request_changes_and_n2_non_string_head_refused(self):
        """r9-n1-n2: (n1) docs/REVIEWS.md qualifies refused-as-missing to approve only and HTTP
        ci:null request-changes succeeds in required mode while CLI explicit ci:null is refused;
        (n2) non-string 40- or 64-digit contribution commit is refused before shape match."""
        # (n1) Doc qualification + contract test for ci-free request-changes in required mode
        doc = (ROOT / 'docs' / 'REVIEWS.md').read_text(encoding='utf-8').lower()
        self.assertRegex(doc, r'refused as missing.*`?approve`?|on `?approve`?.*required mode')
        self.assertRegex(doc, r'allowed on `?request-changes`? in both `?off`? and `?required`? modes')

        # HTTP strips ci:null -> request-changes succeeds in required mode
        eb = object.__new__(http_service.EndpointBackend)
        _, _, _, att = eb._command(
            'reviews.add', None, 'proj',
            {'schema_version': 1, 'task_id': TASK, 'operation': 'request-changes', 'contribution': '1',
             'summary': 'fix', 'items': [{'id': 'i1', 'text': 'fix it'}], 'previous': '1',
             'ci': None, 'operation_id': 'op-r9-rc-http'},
            'op-r9-rc-http',
        )
        built = json.loads(att['0']['text'])
        self.assertNotIn('ci', built)
        issue = ready_issue()
        native = FakeNative(issue)
        res = review_workflow.execute(
            [issue], TASK, REVIEWER, built, native,
            operators=[OPERATOR], review_writes=True, ci_gate=required_gate(),
        )
        self.assertEqual(res['review_state'], 'changes-requested')

        # CLI raw explicit ci:null on request-changes -> refused in required mode
        with tempfile.TemporaryDirectory() as td:
            proj = Path(td) / 'proj'
            proj.mkdir()
            raw_rc_null = json.dumps(rc_payload(ci=None, include_ci_key=True))
            issue_cli = ready_issue()
            native_cli = FakeNative(issue_cli)
            with self.assertRaisesRegex(ValueError, r'must be an object or absent, not null'):
                work.execute(
                    proj, REVIEWER, 'review', [TASK, '@attachment:0'],
                    {'0': {'flag': '--file', 'text': raw_rc_null}}, native_cli,
                    operators=[OPERATOR], review_writes=True, ci_gate=required_gate(),
                )
            self.assertEqual(native_cli.writes, [])

        # (n2) Non-string 40-digit and 64-digit numeric commits MUST be refused even if str(n) == head_sha
        sha40 = '1' * 40
        sha64 = '2' * 64
        for op, pl_fn in (('approve', approve_payload), ('request-changes', rc_payload)):
            for label, bad_head, ci_head in (
                ('int-40', int(sha40), sha40),
                ('int-64', int(sha64), sha64),
                ('none', None, COMMIT_A),
                ('list', [COMMIT_A], COMMIT_A),
            ):
                with self.subTest(op=op, head=label):
                    with self.assertRaisesRegex(ValueError, r'no valid commit SHA'):
                        review_workflow.check_ci_gate(
                            op, pl_fn(ci=green_ci(head_sha=ci_head)),
                            {'id': '1', 'commit': bad_head, 'repository': REPO_SLUG}, off_gate(),
                        )

    def test_n_runbook_notes_ungated_fork_and_voided_downstream_responses(self):
        """n-runbook: docs/REVIEWS.md notes that a forking record on the old binary is never gated
        and that downstream non-ci responses stay voided while the ci record they answered returns."""
        doc = (ROOT / 'docs' / 'REVIEWS.md').read_text(encoding='utf-8').lower()
        self.assertRegex(doc, r'never gated|not gated')
        self.assertRegex(doc, r'downstream.*non-`?ci`?.*stay voided|downstream.*remain voided')


@unittest.skipUnless(os.name == 'posix' and endpoint is not None, 'endpoint and fcntl locks require POSIX')
class TestReviewCiGateR3Posix(unittest.TestCase):
    """POSIX-only r3 regressions (r1 non-writable root, r3 authz revocation + lock timeout, r8 SSH envelope)."""

    def test_r1_nonwritable_root_fails_cleanly_without_changing_policy(self):
        """r1-audit-before-policy (opusrev AUD2): chmod 0555 runtime root fails cleanly with NO
        traceback, leaves .ci-gate.json at 'required', and approve without ci remains refused."""
        import stat as stat_mod

        with tempfile.TemporaryDirectory() as td:
            root, projs = init_deployment(td, review_writes=True, projects=('proj',))
            pdir = projs['proj']
            first = subprocess.run(
                [
                    sys.executable, str(ROOT / 'admin.py'), '--root', str(root),
                    'ci-gate', 'proj', 'set', '--mode', 'required',
                    '--repository', REPO_SLUG, '--workflow', 'Tests',
                    *sum((['--required-job', j] for j in REQUIRED_JOBS), []),
                    '--actor', OPERATOR,
                ],
                capture_output=True, text=True, check=True,
            )
            self.assertEqual(first.returncode, 0)
            mode_before = root.stat().st_mode
            os.chmod(root, stat_mod.S_IRUSR | stat_mod.S_IXUSR | stat_mod.S_IRGRP | stat_mod.S_IXGRP
                     | stat_mod.S_IROTH | stat_mod.S_IXOTH)
            try:
                second = subprocess.run(
                    [
                        sys.executable, str(ROOT / 'admin.py'), '--root', str(root),
                        'ci-gate', 'proj', 'set', '--mode', 'off', '--actor', OPERATOR,
                    ],
                    capture_output=True, text=True,
                )
            finally:
                os.chmod(root, mode_before)

            self.assertNotEqual(second.returncode, 0, second.stdout + second.stderr)
            self.assertNotIn('Traceback', second.stderr)
            self.assertIn('ValueError:', second.stderr)
            # Gate MUST still be required, audit MUST still have 1 entry ('required')
            gate = admin.ci_gate_config(pdir)
            self.assertEqual(gate['mode'], 'required')
            hist = admin.ci_gate_audit_history(root, project='proj')
            self.assertEqual(len(hist), 1)
            self.assertEqual(hist[0]['mode'], 'required')
            # Approve without ci MUST still be refused!
            issue = ready_issue()
            native = FakeNative(issue)
            with self.assertRaisesRegex(ValueError, r'requires a green CI record'):
                review_workflow.execute(
                    [issue], TASK, REVIEWER, approve_payload(), native,
                    operators=[OPERATOR], review_writes=True, ci_gate=gate,
                )
            self.assertEqual(native.writes, [])

    def test_r3_operator_revocation_while_queued_and_project_lock_timeout(self):
        """r3-setter-authz-deadline: (a) operator removed from allowlist while setter waits on
        deployment lock is refused under the lock with neither file changed; (b) busy project
        .coordination.lock times out cleanly with neither file changed."""
        import fcntl
        import threading
        import time
        from unittest.mock import patch

        # (a) Revocation while queued on review_writes_lock
        with tempfile.TemporaryDirectory() as td:
            root, projs = init_deployment(td, review_writes=True, projects=('proj',))
            op2 = 'operator-revoked'
            dep_path = root / 'deployment.private.json'
            cfg = json.loads(dep_path.read_text(encoding='utf-8'))
            cfg['operators'] = [OPERATOR, op2]
            dep_path.write_text(json.dumps(cfg), encoding='utf-8')
            admin.ci_gate_set(root, 'proj', 'off', OPERATOR)
            audit_before = admin.ci_gate_audit_history(root, project='proj')
            gate_before = (projs['proj'] / admin.CI_GATE_FILE).read_text(encoding='utf-8')

            lock_path = root / admin.REVIEW_WRITES_LOCK
            started = threading.Event()
            done = threading.Event()
            err = []

            def queued_setter():
                started.set()
                try:
                    admin.ci_gate_set(
                        root, 'proj', 'required', op2,
                        repository=REPO_SLUG, workflow='Tests', required_jobs=[REQUIRED_JOBS[0]],
                    )
                except BaseException as exc:  # noqa: BLE001
                    err.append(exc)
                finally:
                    done.set()

            with lock_path.open('a') as lock_file:
                fcntl.flock(lock_file, fcntl.LOCK_EX)
                th = threading.Thread(target=queued_setter, daemon=True)
                th.start()
                self.assertTrue(started.wait(timeout=5))
                # Let setter pass pre-lock checks and block on deployment lock
                self.assertFalse(done.wait(timeout=0.35), f'setter did not queue on deployment lock: {err}')
                # Revoke op2 while holding deployment lock
                cfg2 = json.loads(dep_path.read_text(encoding='utf-8'))
                cfg2['operators'] = [OPERATOR]
                dep_path.write_text(json.dumps(cfg2), encoding='utf-8')
                fcntl.flock(lock_file, fcntl.LOCK_UN)
                self.assertTrue(done.wait(timeout=10))
                th.join(timeout=5)

            self.assertEqual(len(err), 1, f'revoked operator committed! err={err}')
            self.assertIsInstance(err[0], ValueError)
            self.assertRegex(str(err[0]), r'operator allowlist')
            self.assertEqual((projs['proj'] / admin.CI_GATE_FILE).read_text(encoding='utf-8'), gate_before)
            self.assertEqual(admin.ci_gate_audit_history(root, project='proj'), audit_before)

        # (b) Project .coordination.lock timeout -> clean ValueError, neither file changed
        with tempfile.TemporaryDirectory() as td:
            root, projs = init_deployment(td, review_writes=True, projects=('proj',))
            admin.ci_gate_set(root, 'proj', 'off', OPERATOR)
            audit_before = admin.ci_gate_audit_history(root, project='proj')
            gate_before = (projs['proj'] / admin.CI_GATE_FILE).read_text(encoding='utf-8')

            lock_path = projs['proj'] / '.coordination.lock'
            t_done = threading.Event()
            t_err = []

            def run_timeout_setter():
                try:
                    admin.ci_gate_set(
                        root, 'proj', 'required', OPERATOR,
                        repository=REPO_SLUG, workflow='Tests', required_jobs=[REQUIRED_JOBS[0]],
                    )
                except BaseException as exc:  # noqa: BLE001
                    t_err.append(exc)
                finally:
                    t_done.set()

            with lock_path.open('a') as lock_file:
                fcntl.flock(lock_file, fcntl.LOCK_EX)
                t0 = time.monotonic()
                try:
                    with patch.object(admin, 'DEPLOYMENT_LOCK_WAIT_SECONDS', 0.25):
                        th = threading.Thread(target=run_timeout_setter, daemon=True)
                        th.start()
                        finished_in_time = t_done.wait(timeout=2.5)
                finally:
                    fcntl.flock(lock_file, fcntl.LOCK_UN)
                elapsed = time.monotonic() - t0
                t_done.wait(timeout=5)
                th.join(timeout=5)
            self.assertTrue(finished_in_time, f'project lock wait did not time out within 2.5s ({elapsed:.2f}s)')
            self.assertEqual(len(t_err), 1, f'expected timeout ValueError, got err={t_err}')
            self.assertIsInstance(t_err[0], ValueError)
            self.assertRegex(str(t_err[0]), r'\.coordination\.lock|Nothing was changed')
            self.assertEqual((projs['proj'] / admin.CI_GATE_FILE).read_text(encoding='utf-8'), gate_before)
            self.assertEqual(admin.ci_gate_audit_history(root, project='proj'), audit_before)

    def test_r8_ssh_stdin_envelope_and_framed_header_reject_duplicate_keys(self):
        """r8-ssh-envelope-dups (opusrev S2): endpoint.py rejects duplicate JSON keys in both
        the regular stdin envelope (doubled attachment '0' or doubled 'text') and framed headers."""
        with tempfile.TemporaryDirectory() as td:
            root, projs = init_deployment(td, review_writes=True, projects=('proj',))
            good_text = json.dumps(approve_payload(ci=green_ci(), op_id='op-env-good'))
            bad_text = json.dumps(approve_payload(ci=green_ci(extra_jobs={'lint': 'failure'}), op_id='op-env-bad'))

            # 1) Doubled attachment "0" (failing first, green second) -> refused by endpoint.py subprocess
            env_dup_att = (
                '{"project":"proj","actor":"' + REVIEWER + '","action":"review",'
                '"args":["' + TASK + '","@attachment:0"],"attachments":{'
                '"0":{"flag":"--file","text":' + json.dumps(bad_text) + '},'
                '"0":{"flag":"--file","text":' + json.dumps(good_text) + '}}}'
            )
            # 2) Doubled "text" inside attachment "0" -> refused by endpoint.py subprocess
            env_dup_text = (
                '{"project":"proj","actor":"' + REVIEWER + '","action":"review",'
                '"args":["' + TASK + '","@attachment:0"],"attachments":{'
                '"0":{"flag":"--file","text":' + json.dumps(good_text) + ',"text":' + json.dumps(bad_text) + '}}}'
            )
            for label, raw_env in (('dup-attachment-0', env_dup_att), ('dup-text', env_dup_text)):
                with self.subTest(envelope=label):
                    # Syntactically valid JSON under ordinary decoder
                    self.assertIsInstance(json.loads(raw_env), dict)
                    proc = subprocess.run(
                        [sys.executable, str(ROOT / 'endpoint.py'), '--root', str(root)],
                        input=raw_env, capture_output=True, text=True, timeout=30,
                    )
                    lines = [ln for ln in proc.stdout.splitlines() if ln.strip()]
                    self.assertTrue(lines, proc.stderr)
                    ans = json.loads(lines[-1])
                    self.assertEqual(ans.get('returncode'), 2, ans)
                    self.assertIn('duplicate', (ans.get('stderr') or '').lower(), ans)

            # 3) Framed header (file-put) with duplicate key + binary body -> read_request raises ValueError
            framed_dup = (
                b'{"project":"proj","actor":"' + REVIEWER.encode('utf-8')
                + b'","action":"file-put","action":"file-put","task":"' + TASK.encode('utf-8')
                + b'","name":"a.bin","size":4}\n\x00\x01\x02\x03'
            )
            r_fd, w_fd = os.pipe()
            try:
                os.write(w_fd, framed_dup)
                os.close(w_fd)
                w_fd = -1
                with self.assertRaisesRegex(ValueError, r'duplicate'):
                    endpoint.read_request(r_fd)
            finally:
                os.close(r_fd)
                if w_fd != -1:
                    os.close(w_fd)


class TestReviewCiGateR4(unittest.TestCase):
    """Cross-platform r4 invariant tests for kittrial-5bb.680 (inv-c migration, inv-d bounds, X09, X12)."""

    @staticmethod
    def _build_r2_upgraded_fixture(td, count=200):
        """Create a real r2-format deployment.private.json with ``count`` in-deployment audit entries
        exceeding 1 MiB (reproducing codexrev Finding 2 / inv-c-migration)."""
        root, projs = init_deployment(td, review_writes=True, projects=('proj',))
        # 24 valid 120-char plain-text jobs with non-ASCII -> ~6.2 KiB per entry, >1.23 MiB at 200 entries
        max_jobs = [f'job-{i:02d}-' + ('é' * 30) + ('x' * 83) for i in range(24)]
        max_repo = ('o' * 50) + '/' + ('r' * 50)
        entries = []
        for idx in range(count):
            entries.append({
                'at': f'2026-12-07T12:{idx // 60:02d}:{idx % 60:02d}Z',
                'actor': OPERATOR,
                'project': 'proj',
                'previous_mode': 'off' if idx == 0 else 'required',
                'mode': 'required',
                'repository': max_repo,
                'workflow': f'Tests-{idx:03d}',
                'required_jobs': list(max_jobs),
            })
        dep_path = root / 'deployment.private.json'
        cfg = json.loads(dep_path.read_text(encoding='utf-8'))
        cfg[admin.CI_GATE_AUDIT_KEY] = entries
        dep_path.write_text(json.dumps(cfg), encoding='utf-8')
        # Also write matching live .ci-gate.json as r2 left it
        live_doc = {
            'schema_version': 1,
            'mode': 'required',
            'repository': max_repo,
            'workflow': f'Tests-{count - 1:03d}',
            'required_jobs': list(max_jobs),
            'set_by': OPERATOR,
            'set_at': entries[-1]['at'],
        }
        (projs['proj'] / admin.CI_GATE_FILE).write_text(
            json.dumps(live_doc, indent=2, sort_keys=True) + '\n', encoding='utf-8',
        )
        return root, projs, entries

    def test_inv_c_r2_migration_idempotent_and_under_1mib(self):
        """inv-c-migration / c2-migration: one-time idempotent migration moves 200 real r2 entries
        from deployment.private.json into ci-gate.audit.json under the deployment lock (new store
        durable BEFORE old key shrinks); interrupted migration + retry preserves every entry
        exactly once; after migration BOTH admin.bound_keys_only and ssh_forced_command.bound_keys_only
        accept deployment.private.json under 1 MiB."""
        import ssh_forced_command
        from unittest.mock import patch

        # (1) Interrupted migration (crash AFTER ci-gate.audit.json written, BEFORE deployment.private.json shrunk)
        with tempfile.TemporaryDirectory() as td:
            root, projs, legacy_entries = self._build_r2_upgraded_fixture(td, count=200)
            dep_path = root / 'deployment.private.json'
            self.assertGreater(dep_path.stat().st_size, admin.BOUND_KEYS_ONLY_MAX_BYTES)
            # Before migration, BOTH readers refuse the >1 MiB deployment.private.json
            with self.assertRaises(admin.ConfigurationUnreadable):
                admin.bound_keys_only(root)
            with self.assertRaises(ValueError):
                ssh_forced_command.bound_keys_only(str(root))

            # Even BEFORE migration writes anything (read-only effective view), all 200 legacy transitions are visible
            self.assertEqual(len(admin._ci_gate_effective_entries(root, [], {}, None)), 200)

            # Fail the second atomic_private_write (shrinking deployment.private.json) AFTER new store is durable
            real_apw = admin.atomic_private_write
            write_targets = []

            def fail_marker_shrink(path, text):
                name = Path(path).name
                write_targets.append(name)
                if name == 'deployment.private.json':
                    raise OSError('simulated crash before shrinking deployment.private.json')
                return real_apw(path, text)

            with patch.object(admin, 'atomic_private_write', side_effect=fail_marker_shrink):
                with self.assertRaises(ValueError):
                    admin.ci_gate_migrate_audit(root)

            # New store MUST have been written BEFORE attempting to shrink deployment.private.json
            self.assertEqual(write_targets, [admin.CI_GATE_AUDIT_FILE, 'deployment.private.json'])
            self.assertTrue((root / admin.CI_GATE_AUDIT_FILE).is_file())
            # Retry migration: idempotent -> preserves each of the 200 transitions EXACTLY ONCE
            admin.ci_gate_migrate_audit(root)
            self.assertLess(dep_path.stat().st_size, admin.BOUND_KEYS_ONLY_MAX_BYTES)
            self.assertNotIn(admin.CI_GATE_AUDIT_KEY, json.loads(dep_path.read_text(encoding='utf-8')))
            self.assertFalse(admin.bound_keys_only(root))
            self.assertFalse(ssh_forced_command.bound_keys_only(str(root)))
            hist = admin.ci_gate_audit_history(root, project='proj')
            self.assertEqual(len(hist), 200)
            self.assertEqual([e['workflow'] for e in hist], [e['workflow'] for e in legacy_entries])

        # (2) Automatic migration during a normal r4 ci_gate_set on an upgraded r2 fixture
        with tempfile.TemporaryDirectory() as td:
            root, projs, legacy_entries = self._build_r2_upgraded_fixture(td, count=200)
            dep_path = root / 'deployment.private.json'
            self.assertGreater(dep_path.stat().st_size, admin.BOUND_KEYS_ONLY_MAX_BYTES)
            admin.ci_gate_set(root, 'proj', 'off', OPERATOR)
            self.assertLess(dep_path.stat().st_size, admin.BOUND_KEYS_ONLY_MAX_BYTES)
            self.assertNotIn(admin.CI_GATE_AUDIT_KEY, json.loads(dep_path.read_text(encoding='utf-8')))
            self.assertFalse(admin.bound_keys_only(root))
            self.assertFalse(ssh_forced_command.bound_keys_only(str(root)))
            hist = admin.ci_gate_audit_history(root, project='proj')
            self.assertEqual(len(hist), 200)
            # Oldest 1 dropped by 200-cap; entries[0..198] are legacy[1..199], entries[199] is the new off transition
            self.assertEqual(hist[0]['workflow'], legacy_entries[1]['workflow'])
            self.assertEqual(hist[-2]['workflow'], legacy_entries[-1]['workflow'])
            self.assertEqual(hist[-1]['previous_mode'], 'required')
            self.assertEqual(hist[-1]['mode'], 'off')

    def test_inv_d_serialized_policy_cap_and_store_read_invariants(self):
        """inv-d-bounds / c4-invariants-on-read / c5-setter-readback / o-n-pins (X09, X12):
        (1) 32 x 120-char Unicode jobs (~23 KiB serialized) refused BEFORE writing any intent or file;
        (2) accepted near-16 KiB policy reads back cleanly via ci_gate_config (never damaged);
        (3) cross-field mismatches and out-of-bound entries rejected on read (never credited to wrong project);
        (4) byte cap enforced even at 0-1 entries AND pinned against near-16 KiB entries (kills X09);
        (5) damaged store is kept aside as .damaged-<stamp> with original bytes (kills X12)."""
        with tempfile.TemporaryDirectory() as td:
            root, projs = init_deployment(td, review_writes=True, projects=('proj', 'other'))
            audit_path = root / admin.CI_GATE_AUDIT_FILE

            # (1) c5-setter-readback: 32 x 120-char Unicode jobs serialize to ~23 KiB > 16 KiB -> refused BEFORE any write
            unicode_jobs_32 = [f'j{i:02d}-' + ('é' * 116) for i in range(32)]
            with self.assertRaisesRegex(ValueError, r'16384|byte'):
                admin.ci_gate_set(
                    root, 'proj', 'required', OPERATOR,
                    repository=REPO_SLUG, workflow='Tests', required_jobs=unicode_jobs_32,
                )
            self.assertFalse((projs['proj'] / admin.CI_GATE_FILE).exists(), 'oversized policy was written!')
            self.assertFalse(audit_path.exists(), 'intent/audit was written for oversized policy!')

            # (2) Valid near-16 KiB policy (accepted by setter AND reads back cleanly via ci_gate_config)
            # 20 x 120-char jobs with 40 Unicode chars each -> ~6.9 KiB serialized ASCII, ~3.4 KiB UTF-8
            ok_jobs = [f'ok{i:02d}-' + ('é' * 40) + ('x' * 75) for i in range(20)]
            written_doc = admin.ci_gate_set(
                root, 'proj', 'required', OPERATOR,
                repository=REPO_SLUG, workflow='Tests', required_jobs=ok_jobs,
            )
            readback = admin.ci_gate_config(projs['proj'])
            self.assertEqual(readback, written_doc)
            self.assertEqual(readback['mode'], 'required')

            # (3) c4-invariants-on-read: cross-field mismatch & oversized fields rejected on read
            good_entry = {
                'at': '2026-12-08T00:00:00Z',
                'actor': OPERATOR,
                'project': 'proj',
                'previous_mode': 'off',
                'mode': 'required',
                'repository': REPO_SLUG,
                'workflow': 'Tests',
                'required_jobs': list(REQUIRED_JOBS),
            }
            good_doc = {
                'schema_version': 1,
                'mode': 'required',
                'repository': REPO_SLUG,
                'workflow': 'Tests',
                'required_jobs': list(REQUIRED_JOBS),
                'set_by': OPERATOR,
                'set_at': '2026-12-08T00:00:00Z',
            }
            # Also publish matching live doc on proj so a buggy reader WOULD credit it if not rejected!
            (projs['proj'] / admin.CI_GATE_FILE).write_text(json.dumps(good_doc), encoding='utf-8')

            bad_stores = {
                'pending-entry-wrong-project': {
                    'schema_version': 1, 'entries': [],
                    'pending': {'proj': {'project': 'proj', 'proposed_doc': good_doc,
                                         'entry': dict(good_entry, project='other')}},
                },
                'pending-key-mismatch': {
                    'schema_version': 1, 'entries': [],
                    'pending': {'other': {'project': 'proj', 'proposed_doc': good_doc, 'entry': good_entry}},
                },
                'pending-actor-mismatch': {
                    'schema_version': 1, 'entries': [],
                    'pending': {'proj': {'project': 'proj', 'proposed_doc': good_doc,
                                         'entry': dict(good_entry, actor='impostor')}},
                },
                'pending-mode-mismatch': {
                    'schema_version': 1, 'entries': [],
                    'pending': {'proj': {'project': 'proj', 'proposed_doc': good_doc,
                                         'entry': dict(good_entry, mode='off')}},
                },
                'pending-workflow-mismatch': {
                    'schema_version': 1, 'entries': [],
                    'pending': {'proj': {'project': 'proj', 'proposed_doc': good_doc,
                                         'entry': dict(good_entry, workflow='OtherWF')}},
                },
                'entry-count-over-max': {
                    'schema_version': 1, 'entries': [good_entry] * (admin.CI_GATE_AUDIT_MAX + 1),
                    'pending': {},
                },
                'entry-actor-over-200': {
                    'schema_version': 1, 'entries': [dict(good_entry, actor='a' * 201)],
                    'pending': {},
                },
            }
            for label, bad_payload in bad_stores.items():
                with self.subTest(bad_store=label):
                    audit_path.write_text(json.dumps(bad_payload), encoding='utf-8')
                    shown_other = admin.ci_gate_show(root, 'other')
                    self.assertFalse(shown_other['audit_readable'], f'{label} was accepted as readable!')
                    self.assertEqual(shown_other['audit_records'], 0)
                    self.assertEqual(admin.ci_gate_audit_history(root, project='other'), [])

            # (4a) c4: encoder enforces 2 MiB byte cap even at 0-1 entries
            huge_entry = dict(good_entry, actor='x' * (admin.CI_GATE_AUDIT_MAX_BYTES - 200))
            pending_one = {'proj': {'project': 'proj', 'proposed_doc': good_doc, 'entry': good_entry}}
            encoded_trimmed = admin._encode_ci_gate_audit_store([huge_entry], pending=pending_one)
            self.assertLessEqual(len(encoded_trimmed.encode('utf-8')), admin.CI_GATE_AUDIT_MAX_BYTES)
            self.assertEqual(json.loads(encoded_trimmed)['entries'], [])
            # Even 0 entries + impossible pending > 2 MiB raises ValueError instead of exceeding limit
            impossible_pending = {'proj': {'project': 'proj', 'proposed_doc': good_doc,
                                           'entry': dict(good_entry, actor='y' * (admin.CI_GATE_AUDIT_MAX_BYTES + 100))}}
            with self.assertRaisesRegex(ValueError, r'byte|limit'):
                admin._encode_ci_gate_audit_store([], pending=impossible_pending)

            # (4b) o-n-pins (X09): pin 2 MiB store budget with near-16 KiB entries (>2 MiB total for 200 entries)
            # 32 x 120-char 4-byte Unicode jobs would exceed 16 KiB in ASCII; 32 x 120-char 3-byte UTF-8 CJK/symbol
            # or 32 x 120-char UTF-8 entries (~11.6 KiB each in UTF-8 JSON -> 200 * 11.6 KiB = ~2.32 MiB > 2 MiB!)
            # Use valid 3-byte plain-text letter '\u0905' (Devanagari A, 3 UTF-8 bytes) x 116 chars -> 348 B/job * 32 = 11,400 B/entry
            big_utf8_jobs = [f'j{i:02d}-' + ('\u0905' * 116) for i in range(32)]
            big_entries = [
                {
                    'at': f'2026-12-08T01:{i // 60:02d}:{i % 60:02d}Z',
                    'actor': OPERATOR,
                    'project': 'proj',
                    'previous_mode': 'required',
                    'mode': 'required',
                    'repository': REPO_SLUG,
                    'workflow': f'WF-{i:03d}',
                    'required_jobs': list(big_utf8_jobs),
                }
                for i in range(200)
            ]
            raw_untrimmed = json.dumps({'schema_version': 1, 'entries': big_entries, 'pending': {}}, ensure_ascii=False)
            self.assertGreater(len(raw_untrimmed.encode('utf-8')), admin.CI_GATE_AUDIT_MAX_BYTES)
            encoded_budget = admin._encode_ci_gate_audit_store(big_entries, pending={})
            self.assertLessEqual(len(encoded_budget.encode('utf-8')), admin.CI_GATE_AUDIT_MAX_BYTES)
            audit_path.write_text(encoded_budget, encoding='utf-8')
            shown_budget = admin.ci_gate_show(root, 'proj')
            self.assertTrue(shown_budget['audit_readable'])
            self.assertLess(shown_budget['audit_records'], 200)
            self.assertGreater(shown_budget['audit_records'], 100)

            # (5) o-n-pins (X12): damaged store is kept aside as .damaged-<stamp> preserving original bytes
            corrupt_text = '{"schema_version": 1, "entries": "broken-for-x12"}'
            audit_path.write_text(corrupt_text, encoding='utf-8')
            self.assertFalse(admin.ci_gate_show(root, 'proj')['audit_readable'])
            before_damaged = {p.name for p in root.iterdir() if '.damaged-' in p.name}
            admin.ci_gate_set(root, 'proj', 'off', OPERATOR)
            after_damaged = sorted({p.name for p in root.iterdir() if '.damaged-' in p.name} - before_damaged)
            self.assertEqual(len(after_damaged), 1, f'expected 1 .damaged- copy, got {after_damaged}')
            self.assertEqual((root / after_damaged[0]).read_text(encoding='utf-8'), corrupt_text)


@unittest.skipUnless(os.name == 'posix' and endpoint is not None, 'endpoint, SIGKILL and fcntl locks require POSIX')
class TestReviewCiGateR4Posix(unittest.TestCase):
    """POSIX-only r4 invariant tests (inv-a write order + dir fsync + SIGKILL X02, inv-b cross-project + lock order, X07/X08)."""

    _KILLER_SCRIPT = (
        'import os, signal\n'
        '_real = os.replace\n'
        '_n = {"audit": 0}\n'
        '_point = os.environ.get("KILL_AT", "")\n'
        'def _replace(src, dst, *a, **k):\n'
        '    _real(src, dst, *a, **k)\n'
        '    name = os.path.basename(os.fspath(dst))\n'
        '    if name == "ci-gate.audit.json":\n'
        '        _n["audit"] += 1\n'
        '        if (_point == "after-phase1" and _n["audit"] == 1) or (_point == "after-phase3" and _n["audit"] == 2):\n'
        '            os.kill(os.getpid(), signal.SIGKILL)\n'
        '    if name == ".ci-gate.json" and _point == "after-phase2":\n'
        '        os.kill(os.getpid(), signal.SIGKILL)\n'
        'os.replace = _replace\n'
    )

    def _run_admin_with_kill(self, root, killer_dir, kill_at, *args):
        env = dict(os.environ, PYTHONPATH=str(killer_dir) if kill_at else '')
        if kill_at:
            env['KILL_AT'] = kill_at
        return subprocess.run(
            [sys.executable, str(ROOT / 'admin.py'), '--root', str(root), *args],
            capture_output=True, text=True, timeout=60, cwd=str(ROOT), env=env,
        )

    def test_inv_a_write_order_and_project_dir_fsync(self):
        """inv-a-write-order / c3-dir-fsync / o-s1-phase1-pin (X02):
        (1) exact write order: audit intent durable -> policy replaced -> project dir fsynced -> audit finalized;
        (2) project dir fsync failure keeps pending intact and fails cleanly, then retry reconciles to 1 transition;
        (3) real SIGKILL after phase 1 + same-policy retry by another operator changes the gate and records
            ONLY the retrier's entry (kills X02), and real SIGKILL after phase 2 reconciles to 1 transition."""
        from unittest.mock import patch

        # (1) Observe exact write order including project-directory fsync
        with tempfile.TemporaryDirectory() as td:
            root, projs = init_deployment(td, review_writes=True, projects=('proj',))
            pdir = projs['proj']
            events = []
            real_apw = admin.atomic_private_write
            real_replace = os.replace
            real_fsync_dir = getattr(admin, '_fsync_dir', None)
            self.assertIsNotNone(real_fsync_dir, 'admin._fsync_dir is missing (c3-dir-fsync)!')

            def trace_apw(path, text):
                if Path(path).name == admin.CI_GATE_AUDIT_FILE:
                    doc = json.loads(text)
                    pend = doc.get('pending') or {}
                    if not pend:
                        events.append('audit-finalize')
                    elif any(isinstance(v, dict) and v.get('finalizing') is True for v in pend.values()):
                        events.append('audit-finalizing')
                    else:
                        events.append('audit-intent')
                return real_apw(path, text)

            def trace_replace(src, dst):
                if Path(dst) == pdir / admin.CI_GATE_FILE:
                    events.append('policy-replace')
                return real_replace(src, dst)

            def trace_fsync_dir(d):
                if Path(d).resolve() == pdir.resolve():
                    events.append('project-dir-fsync')
                return real_fsync_dir(d)

            with patch.object(admin, 'atomic_private_write', side_effect=trace_apw), \
                    patch.object(os, 'replace', side_effect=trace_replace), \
                    patch.object(admin, '_fsync_dir', side_effect=trace_fsync_dir):
                admin.ci_gate_set(
                    root, 'proj', 'required', OPERATOR,
                    repository=REPO_SLUG, workflow='Tests', required_jobs=[REQUIRED_JOBS[0]],
                )
            self.assertEqual(
                events,
                ['audit-intent', 'policy-replace', 'project-dir-fsync', 'audit-finalizing', 'audit-finalize'],
            )

            # (2) c3-dir-fsync failure: pending MUST remain intact (NOT cleared!) and call fails cleanly
            def fail_pdir_fsync(d):
                if Path(d).resolve() == pdir.resolve():
                    raise OSError('simulated EIO on project dir fsync')
                return real_fsync_dir(d)

            with patch.object(admin, '_fsync_dir', side_effect=fail_pdir_fsync):
                with self.assertRaises(ValueError):
                    admin.ci_gate_set(root, 'proj', 'off', OPERATOR)

            raw_store = json.loads((root / admin.CI_GATE_AUDIT_FILE).read_text(encoding='utf-8'))
            self.assertIn('proj', raw_store.get('pending') or {}, 'pending cleared after project dir fsync failure!')
            self.assertEqual(admin.ci_gate_config(pdir)['mode'], 'off')
            # Retry reconciles to exactly one required -> off transition
            admin.ci_gate_set(root, 'proj', 'off', OPERATOR)
            hist = admin.ci_gate_audit_history(root, project='proj')
            self.assertEqual([(e['previous_mode'], e['mode']) for e in hist], [('off', 'required'), ('required', 'off')])

        # (3) Real SIGKILL after phase 1 + same-policy retry by op2 (o-s1-phase1-pin, kills X02!)
        with tempfile.TemporaryDirectory() as td:
            root, projs = init_deployment(td, review_writes=True, projects=('proj',))
            op2 = 'operator-two'
            dep_path = root / 'deployment.private.json'
            cfg = json.loads(dep_path.read_text(encoding='utf-8'))
            cfg['operators'] = [OPERATOR, op2]
            dep_path.write_text(json.dumps(cfg), encoding='utf-8')
            killer = Path(td) / 'killer'
            killer.mkdir()
            (killer / 'sitecustomize.py').write_text(self._KILLER_SCRIPT, encoding='utf-8')

            admin.ci_gate_set(
                root, 'proj', 'required', OPERATOR,
                repository=REPO_SLUG, workflow='Tests', required_jobs=[REQUIRED_JOBS[0]],
            )
            killed1 = self._run_admin_with_kill(root, killer, 'after-phase1', 'ci-gate', 'proj', 'set',
                                                '--mode', 'off', '--actor', OPERATOR)
            self.assertLess(killed1.returncode, 0, 'child was not killed by SIGKILL after phase 1')
            # Gate is STILL required after phase-1 kill
            self.assertEqual(admin.ci_gate_config(projs['proj'])['mode'], 'required')
            # Same-policy retry by op2 MUST actually change gate to off and attribute transition to op2!
            retry = self._run_admin_with_kill(root, killer, None, 'ci-gate', 'proj', 'set',
                                              '--mode', 'off', '--actor', op2)
            self.assertEqual(retry.returncode, 0, retry.stderr)
            self.assertEqual(admin.ci_gate_config(projs['proj'])['mode'], 'off',
                             'X02 bug: same-policy retry after phase-1 kill returned early without changing gate!')
            hist = admin.ci_gate_audit_history(root, project='proj')
            self.assertEqual([(e['actor'], e['previous_mode'], e['mode']) for e in hist],
                             [(OPERATOR, 'off', 'required'), (op2, 'required', 'off')])

            # Real SIGKILL after phase 2 + same-policy set by op2 (d1-early-ack-actor, r8):
            # MUST finalize OPERATOR's live transition AND record op2's own entry separately!
            admin.ci_gate_set(
                root, 'proj', 'required', OPERATOR,
                repository=REPO_SLUG, workflow='Tests', required_jobs=[REQUIRED_JOBS[0]],
            )
            killed2 = self._run_admin_with_kill(root, killer, 'after-phase2', 'ci-gate', 'proj', 'set',
                                                '--mode', 'off', '--actor', OPERATOR)
            self.assertLess(killed2.returncode, 0)
            self.assertEqual(admin.ci_gate_config(projs['proj'])['mode'], 'off')
            retry2 = self._run_admin_with_kill(root, killer, None, 'ci-gate', 'proj', 'set',
                                               '--mode', 'off', '--actor', op2)
            self.assertEqual(retry2.returncode, 0, retry2.stderr)
            self.assertEqual(admin.ci_gate_config(projs['proj'])['set_by'], op2)
            hist2 = admin.ci_gate_audit_history(root, project='proj')
            self.assertEqual([(e['actor'], e['previous_mode'], e['mode']) for e in hist2[-3:]],
                             [(OPERATOR, 'off', 'required'), (OPERATOR, 'required', 'off'), (op2, 'off', 'off')])

    def test_inv_b_indeterminate_per_project_pending_and_lock_order(self):
        """inv-b-indeterminate / c1-cross-project / o-notes N1:
        (1) CrossProject with other's .coordination.lock held (opusrev M1 / codexrev 1): other's live
            pending transition is NOT discarded when proj is set; proj succeeds without taking other's lock;
        (2) CrossProject with other Phase-1 pending: setting proj NEVER clears other's pending slot;
        (3) CrossProject with other unreadable/damaged: setting proj fails retryably with
            'nothing was changed: project other has an unreconciled ci-gate transition' and preserves intent;
        (4) Same-project damaged policy while pending: fails retryably and preserves intent;
        (5) ONE lock order (N1): ci_gate_set acquires project lock BEFORE deployment lock (matching
            endpoint.py:2688), avoiding the 10 s inversion stall."""
        import fcntl
        import stat as stat_mod
        import threading
        import time

        # (1) CrossProject with other's .coordination.lock held after real SIGKILL at phase 2
        with tempfile.TemporaryDirectory() as td:
            root, projs = init_deployment(td, review_writes=True, projects=('proj', 'other'))
            op2 = 'operator-two'
            dep_path = root / 'deployment.private.json'
            cfg = json.loads(dep_path.read_text(encoding='utf-8'))
            cfg['operators'] = [OPERATOR, op2]
            dep_path.write_text(json.dumps(cfg), encoding='utf-8')
            killer = Path(td) / 'killer'
            killer.mkdir()
            (killer / 'sitecustomize.py').write_text(self._KILLER_SCRIPT, encoding='utf-8')

            admin.ci_gate_set(
                root, 'other', 'required', OPERATOR,
                repository=REPO_SLUG, workflow='Tests', required_jobs=[REQUIRED_JOBS[0]],
            )
            killed = self._run_admin_with_kill(root, killer, 'after-phase2', 'ci-gate', 'other', 'set',
                                               '--mode', 'off', '--actor', OPERATOR)
            self.assertLess(killed.returncode, 0)
            self.assertEqual(admin.ci_gate_config(projs['other'])['mode'], 'off')

            # Hold other's .coordination.lock exclusively while setting proj
            with (projs['other'] / '.coordination.lock').open('a') as other_lock:
                fcntl.flock(other_lock, fcntl.LOCK_EX)
                t0 = time.monotonic()
                try:
                    admin.ci_gate_set(
                        root, 'proj', 'required', op2,
                        repository=REPO_SLUG, workflow='Tests', required_jobs=[REQUIRED_JOBS[0]],
                    )
                finally:
                    fcntl.flock(other_lock, fcntl.LOCK_UN)
                elapsed = time.monotonic() - t0

            self.assertLess(elapsed, 5.0, f'proj set stalled waiting on other project lock ({elapsed:.2f}s)!')
            self.assertEqual(admin.ci_gate_config(projs['proj'])['mode'], 'required')
            # other's required -> off transition MUST NOT be discarded!
            other_hist = admin.ci_gate_audit_history(root, project='other')
            self.assertEqual([(e['actor'], e['previous_mode'], e['mode']) for e in other_hist],
                             [(OPERATOR, 'off', 'required'), (OPERATOR, 'required', 'off')])
            shown_other = admin.ci_gate_show(root, 'other')
            self.assertEqual(shown_other['mode'], 'off')
            self.assertEqual(shown_other['audit']['previous_mode'], 'required')
            self.assertEqual(shown_other['audit']['mode'], 'off')

        # (2) CrossProject with other Phase-1 pending -> proj set NEVER clears other's pending slot
        with tempfile.TemporaryDirectory() as td:
            root, projs = init_deployment(td, review_writes=True, projects=('proj', 'other'))
            killer = Path(td) / 'killer'
            killer.mkdir()
            (killer / 'sitecustomize.py').write_text(self._KILLER_SCRIPT, encoding='utf-8')
            admin.ci_gate_set(
                root, 'other', 'required', OPERATOR,
                repository=REPO_SLUG, workflow='Tests', required_jobs=[REQUIRED_JOBS[0]],
            )
            killed = self._run_admin_with_kill(root, killer, 'after-phase1', 'ci-gate', 'other', 'set',
                                               '--mode', 'off', '--actor', OPERATOR)
            self.assertLess(killed.returncode, 0)
            admin.ci_gate_set(
                root, 'proj', 'required', OPERATOR,
                repository=REPO_SLUG, workflow='Tests', required_jobs=[REQUIRED_JOBS[0]],
            )
            raw_store = json.loads((root / admin.CI_GATE_AUDIT_FILE).read_text(encoding='utf-8'))
            self.assertIsInstance(raw_store.get('pending'), dict)
            self.assertIn('other', raw_store['pending'], 'proj set cleared other project pending slot!')
            self.assertNotIn('proj', raw_store['pending'])

        # (3) CrossProject with other unreadable (0000) -> o-m1: proj set proceeds without blocking on
        # other's unresolvable slot, warns on stderr, and preserves other's pending slot intact.
        with tempfile.TemporaryDirectory() as td:
            import contextlib
            import io
            root, projs = init_deployment(td, review_writes=True, projects=('proj', 'other'))
            killer = Path(td) / 'killer'
            killer.mkdir()
            (killer / 'sitecustomize.py').write_text(self._KILLER_SCRIPT, encoding='utf-8')
            admin.ci_gate_set(
                root, 'other', 'required', OPERATOR,
                repository=REPO_SLUG, workflow='Tests', required_jobs=[REQUIRED_JOBS[0]],
            )
            killed = self._run_admin_with_kill(root, killer, 'after-phase2', 'ci-gate', 'other', 'set',
                                               '--mode', 'off', '--actor', OPERATOR)
            self.assertLess(killed.returncode, 0)
            mode_before = projs['other'].stat().st_mode
            os.chmod(projs['other'], 0)
            err_buf = io.StringIO()
            try:
                with contextlib.redirect_stderr(err_buf):
                    admin.ci_gate_set(
                        root, 'proj', 'required', OPERATOR,
                        repository=REPO_SLUG, workflow='Tests', required_jobs=[REQUIRED_JOBS[0]],
                    )
            finally:
                os.chmod(projs['other'], mode_before)
            self.assertEqual(admin.ci_gate_config(projs['proj'])['mode'], 'required')
            self.assertIn('other', err_buf.getvalue())
            raw_store = json.loads((root / admin.CI_GATE_AUDIT_FILE).read_text(encoding='utf-8'))
            self.assertIn('other', raw_store.get('pending') or {}, 'other pending was discarded on unreadable dir!')

        # (4) Same-project damaged policy while pending -> indeterminate, fails retryably & preserves pending
        with tempfile.TemporaryDirectory() as td:
            root, projs = init_deployment(td, review_writes=True, projects=('proj',))
            killer = Path(td) / 'killer'
            killer.mkdir()
            (killer / 'sitecustomize.py').write_text(self._KILLER_SCRIPT, encoding='utf-8')
            admin.ci_gate_set(
                root, 'proj', 'required', OPERATOR,
                repository=REPO_SLUG, workflow='Tests', required_jobs=[REQUIRED_JOBS[0]],
            )
            killed = self._run_admin_with_kill(root, killer, 'after-phase2', 'ci-gate', 'proj', 'set',
                                               '--mode', 'off', '--actor', OPERATOR)
            self.assertLess(killed.returncode, 0)
            (projs['proj'] / admin.CI_GATE_FILE).write_text('{damaged', encoding='utf-8')
            with self.assertRaisesRegex(ValueError, r'nothing was changed: project proj has an unreconciled ci-gate transition'):
                admin.ci_gate_set(root, 'proj', 'off', OPERATOR)
            raw_store = json.loads((root / admin.CI_GATE_AUDIT_FILE).read_text(encoding='utf-8'))
            self.assertIn('proj', raw_store.get('pending') or {})

        # (5) ONE lock order (o-notes N1): project lock -> deployment lock (no 10 s inversion stall with interface-like holder)
        with tempfile.TemporaryDirectory() as td:
            root, projs = init_deployment(td, review_writes=True, projects=('proj',))
            admin.ci_gate_set(
                root, 'proj', 'required', OPERATOR,
                repository=REPO_SLUG, workflow='Tests', required_jobs=[REQUIRED_JOBS[0]],
            )
            have_project = threading.Event()
            holder_out = {}

            def interface_like_holder():
                with (projs['proj'] / '.coordination.lock').open('a') as h:
                    fcntl.flock(h, fcntl.LOCK_EX)
                    have_project.set()
                    time.sleep(0.35)
                    with admin.deployment_config_lock(root):
                        holder_out['ok'] = True

            th = threading.Thread(target=interface_like_holder, daemon=True)
            th.start()
            self.assertTrue(have_project.wait(timeout=5))
            t0 = time.monotonic()
            admin.ci_gate_set(root, 'proj', 'off', OPERATOR)
            elapsed = time.monotonic() - t0
            th.join(timeout=10)
            self.assertTrue(holder_out.get('ok'))
            self.assertLess(elapsed, 4.0, f'lock-order inversion stall observed ({elapsed:.2f}s)!')
            self.assertEqual(admin.ci_gate_config(projs['proj'])['mode'], 'off')

    def test_o_s2_envelope_multiline_and_textstream_reject_duplicates(self):
        """o-s2-envelope-pins (X07, X08): duplicate JSON keys are rejected on BOTH the multi-line
        whole-text pipe decoder (endpoint.py:4589, kills X07) AND the in-process non-descriptor
        text-stream decoder in endpoint.main() (endpoint.py:4649, kills X08)."""
        import contextlib
        import io
        from unittest.mock import patch

        dup_cases = [
            ('top-level', '{"project": "proj", "project": "proj", "actor": "a-1", "action": "show", "args": ["x"]}'),
            ('nested-att', '{"project": "proj", "actor": "a-1", "action": "review", "args": ["x", "@attachment:0"], '
                           '"attachments": {"0": {"flag": "--file", "text": "{}"}, "0": {"flag": "--file", "text": "{}"}}}'),
            ('after-decode', '{"project": "proj", "\\u0070roject": "proj", "actor": "a-1", "action": "show", "args": ["x"]}'),
        ]
        with tempfile.TemporaryDirectory() as td:
            root, _ = init_deployment(td, review_writes=True, projects=('proj',))
            for label, single in dup_cases:
                self.assertIsInstance(json.loads(single), dict)
                # (1) Multi-line pipe envelope (line 1 is incomplete JSON -> forces whole-text parse, kills X07)
                multiline = single.replace(', "', ',\n "') + '\n'
                with self.subTest(boundary='multiline-pipe', case=label):
                    proc = subprocess.run(
                        [sys.executable, str(ROOT / 'endpoint.py'), '--root', str(root)],
                        input=multiline, capture_output=True, text=True, timeout=30,
                    )
                    lines = [ln for ln in proc.stdout.splitlines() if ln.strip()]
                    self.assertTrue(lines, proc.stderr)
                    ans = json.loads(lines[-1])
                    self.assertEqual(ans.get('returncode'), 2, ans)
                    self.assertIn('duplicate', (ans.get('stderr') or '').lower(), ans)

                # (2) In-process endpoint.main() with io.StringIO stdin (no fileno -> forces text-stream parse, kills X08)
                with self.subTest(boundary='text-stream', case=label):
                    out = io.StringIO()
                    with patch.object(sys, 'argv', ['endpoint.py', '--root', str(root)]), \
                            patch.object(sys, 'stdin', io.StringIO(single)), \
                            contextlib.redirect_stdout(out):
                        endpoint.main()
                    lines = [ln for ln in out.getvalue().splitlines() if ln.strip()]
                    self.assertTrue(lines, out.getvalue())
                    ans = json.loads(lines[-1])
                    self.assertEqual(ans.get('returncode'), 2, ans)
                    self.assertIn('duplicate', (ans.get('stderr') or '').lower(), ans)


class TestReviewCiGateR5(unittest.TestCase):
    """Fail-first tests for kittrial-5bb.680 r5 (cross-platform):
    c2 (transient read error), c4 (migration retry durability), c5 (r3 singleton upgrade),
    c6 (exact measured UTF-8 LF bytes / CRLF edge), c8 (field types before membership),
    o-s2 (migration from every ci-gate entry point + r2 kept-aside damaged audit),
    o-s3 (killing surviving Y02, Y03, Y04, Y07, Y08, Y16)."""

    @staticmethod
    def _build_policy_of_exact_size(target_bytes, *, stamp='2026-12-09T12:00:00Z'):
        e = chr(0xe9)
        for n_full in range(31, -1, -1):
            base = ['%02d' % i + e * 118 for i in range(n_full)]

            def size(js):
                doc = {
                    'schema_version': 1, 'mode': 'required', 'repository': REPO_SLUG,
                    'workflow': 'Tests', 'required_jobs': js, 'set_by': OPERATOR, 'set_at': stamp,
                }
                return len((json.dumps(doc, indent=2, sort_keys=True) + '\n').encode('utf-8'))

            s0 = size(base + ['f'])
            if s0 > target_bytes:
                continue
            need = target_bytes - s0
            k = min(need // 6, 119)
            m = need - 6 * k
            if 1 + k + m <= 120 and size(base + ['f' + e * k + 'x' * m]) == target_bytes:
                return base + ['f' + e * k + 'x' * m]
        raise AssertionError(f'Could not synthesize policy of exact size {target_bytes}')

    @staticmethod
    def _make_legacy_entries(count, *, project='proj', pad_len=40, jobs_per_entry=12, pad_char='x'):
        entries = []
        for idx in range(count):
            entries.append({
                'at': f'2026-12-08T10:{idx // 60:02d}:{idx % 60:02d}Z',
                'actor': OPERATOR,
                'project': project,
                'previous_mode': 'off' if idx == 0 else 'required',
                'mode': 'required',
                'repository': REPO_SLUG,
                'workflow': f'Tests-{idx:03d}',
                'required_jobs': [f'job-{idx:03d}-{j:02d}-' + (pad_char * pad_len) for j in range(jobs_per_entry)],
            })
        return entries

    def test_c2_transient_audit_read_error_leaves_store_intact_and_fails_retryably(self):
        """c2-transient-read-not-damage (inv-b): a transient EIO reading a valid ci-gate.audit.json
        must NOT archive the store or wipe other projects' history/pending; both ci_gate_set and
        ci_gate_migrate_audit leave the file in place and fail retryably."""
        import errno
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as td:
            root, projs = init_deployment(td, review_writes=True, projects=('proj', 'other'))
            admin.ci_gate_set(
                root, 'other', 'required', OPERATOR,
                repository=REPO_SLUG, workflow='Tests', required_jobs=[REQUIRED_JOBS[0]],
            )
            audit_path = root / admin.CI_GATE_AUDIT_FILE
            # Seed a valid pending slot for 'other' as well
            store = json.loads(audit_path.read_text(encoding='utf-8'))
            off_doc = {
                'schema_version': 1, 'mode': 'off', 'repository': '', 'workflow': '',
                'required_jobs': [], 'set_by': OPERATOR, 'set_at': '2026-12-09T01:00:00Z',
            }
            store['pending'] = {
                'other': {
                    'project': 'other',
                    'proposed_doc': off_doc,
                    'entry': {
                        'at': off_doc['set_at'], 'actor': OPERATOR, 'project': 'other',
                        'previous_mode': 'required', 'mode': 'off', 'repository': '',
                        'workflow': '', 'required_jobs': [],
                    },
                },
            }
            original_bytes = json.dumps(store).encode('utf-8')
            audit_path.write_bytes(original_bytes)

            real_read = admin.read_regular_text

            def transient_eio(path, *args, **kwargs):
                if Path(path).name == admin.CI_GATE_AUDIT_FILE:
                    raise OSError(errno.EIO, 'temporary read failure')
                return real_read(path, *args, **kwargs)

            with patch.object(admin, 'read_regular_text', side_effect=transient_eio):
                with self.assertRaises(ValueError):
                    admin.ci_gate_set(
                        root, 'proj', 'required', OPERATOR,
                        repository=REPO_SLUG, workflow='Tests', required_jobs=[REQUIRED_JOBS[0]],
                    )
                with self.assertRaises(ValueError):
                    admin.ci_gate_migrate_audit(root)
                # Read views still degrade cleanly without traceback and never turn gate off
                shown = admin.ci_gate_show(root, 'other')
                self.assertEqual(shown['mode'], 'required')
                self.assertFalse(shown['audit_readable'])

            # Store file MUST still be in place untouched, with ZERO .damaged-* archives created
            self.assertEqual(audit_path.read_bytes(), original_bytes)
            self.assertEqual(list(root.glob(f'{admin.CI_GATE_AUDIT_FILE}.damaged-*')), [])
            self.assertEqual(admin.ci_gate_config(projs['proj'])['mode'], 'off')
            # On next healthy read, 'other' retains its full history AND pending slot
            hist_other = admin.ci_gate_audit_history(root, project='other')
            self.assertEqual(len(hist_other), 1)
            self.assertIn('other', json.loads(audit_path.read_text(encoding='utf-8'))['pending'])

    def test_c4_migration_retry_establishes_store_durability_before_shrinking_marker(self):
        """c4-migration-durability (inv-c): if the migrated store rename became visible on disk
        but its root-directory sync failed, a retry with a matching digest MUST still fsync the
        store file and root directory BEFORE replacing deployment.private.json; if sync still
        fails on retry, deployment.private.json MUST NOT be shrunk."""
        import errno
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as td:
            root, projs = init_deployment(td, review_writes=True, projects=('proj',))
            dep_path = root / 'deployment.private.json'
            cfg = json.loads(dep_path.read_text(encoding='utf-8'))
            cfg[admin.CI_GATE_AUDIT_KEY] = self._make_legacy_entries(5, pad_len=10)
            dep_path.write_text(json.dumps(cfg), encoding='utf-8')

            # Pass 1: let ci-gate.audit.json rename succeed, then fail _fsync_dir(root)
            real_fsync_dir = admin._fsync_dir
            calls = {'n': 0}

            def fail_first_root_sync(d):
                if Path(d).resolve() == root.resolve():
                    calls['n'] += 1
                    if calls['n'] == 1:
                        raise OSError(errno.EIO, 'simulated store root-dir sync failure')
                return real_fsync_dir(d)

            with patch.object(admin, '_fsync_dir', side_effect=fail_first_root_sync):
                with self.assertRaises(ValueError):
                    admin.ci_gate_migrate_audit(root)

            # Store exists with matching migrated_legacy_sha256, and legacy key is still intact
            self.assertTrue((root / admin.CI_GATE_AUDIT_FILE).is_file())
            self.assertIn(admin.CI_GATE_AUDIT_KEY, json.loads(dep_path.read_text(encoding='utf-8')))

            # Pass 2 (retry with root sync STILL failing): MUST refuse BEFORE shrinking deployment.private.json!
            def fail_all_root_sync(d):
                if Path(d).resolve() == root.resolve():
                    raise OSError(errno.EIO, 'persistent root-dir sync failure on retry')
                return real_fsync_dir(d)

            real_apw = admin.atomic_private_write
            marker_writes = []

            def track_apw(path, text):
                if Path(path).name == 'deployment.private.json':
                    marker_writes.append(Path(path).name)
                return real_apw(path, text)

            with patch.object(admin, '_fsync_dir', side_effect=fail_all_root_sync), \
                    patch.object(admin, 'atomic_private_write', side_effect=track_apw):
                with self.assertRaises(ValueError):
                    admin.ci_gate_migrate_audit(root)

            self.assertEqual(marker_writes, [], 'c4 bug: retry replaced deployment.private.json without durable store sync!')
            self.assertIn(admin.CI_GATE_AUDIT_KEY, json.loads(dep_path.read_text(encoding='utf-8')))

            # Pass 3 (healthy retry): records store durability barriers BEFORE shrinking deployment.private.json
            events = []
            real_fsync_file = getattr(admin, '_fsync_file', None)
            self.assertIsNotNone(real_fsync_file, 'admin._fsync_file missing for c4!')

            def trace_fsync_file(p):
                if Path(p).name == admin.CI_GATE_AUDIT_FILE:
                    events.append('store-file-fsync')
                return real_fsync_file(p)

            def trace_fsync_dir(d):
                if Path(d).resolve() == root.resolve():
                    events.append('root-dir-fsync')
                return real_fsync_dir(d)

            def trace_apw(path, text):
                if Path(path).name == 'deployment.private.json':
                    events.append('marker-replace')
                return real_apw(path, text)

            with patch.object(admin, '_fsync_file', side_effect=trace_fsync_file), \
                    patch.object(admin, '_fsync_dir', side_effect=trace_fsync_dir), \
                    patch.object(admin, 'atomic_private_write', side_effect=trace_apw):
                admin.ci_gate_migrate_audit(root)

            self.assertIn('marker-replace', events)
            marker_idx = events.index('marker-replace')
            self.assertIn('store-file-fsync', events[:marker_idx])
            self.assertIn('root-dir-fsync', events[:marker_idx])
            self.assertNotIn(admin.CI_GATE_AUDIT_KEY, json.loads(dep_path.read_text(encoding='utf-8')))
            self.assertEqual(len(admin.ci_gate_audit_history(root, project='proj')), 5)

    def test_c5_r3_singleton_pending_store_upgrades_cleanly_without_damage(self):
        """c5-r3-singleton-upgrade (inv-c): a valid r3 schema-1 store with a singleton pending
        record (committed entry + already-live pending record) MUST NOT read as damaged; read
        views show both transitions, and a set on another project converts it to a per-project
        map under the deployment lock and reconciles cleanly with zero .damaged-* archives."""
        with tempfile.TemporaryDirectory() as td:
            root, projs = init_deployment(td, review_writes=True, projects=('proj', 'other'))
            admin.ci_gate_set(
                root, 'other', 'required', OPERATOR,
                repository=REPO_SLUG, workflow='Tests', required_jobs=[REQUIRED_JOBS[0]],
            )
            audit_path = root / admin.CI_GATE_AUDIT_FILE
            r4_store = json.loads(audit_path.read_text(encoding='utf-8'))
            committed_entry = r4_store['entries'][0]
            # Write live off policy for 'other' and an r3 singleton pending record in ci-gate.audit.json
            off_doc = {
                'schema_version': 1, 'mode': 'off', 'repository': '', 'workflow': '',
                'required_jobs': [], 'set_by': OPERATOR, 'set_at': '2026-12-09T02:00:00Z',
            }
            (projs['other'] / admin.CI_GATE_FILE).write_bytes(
                (json.dumps(off_doc, indent=2, sort_keys=True) + '\n').encode('utf-8')
            )
            r3_store = {
                'schema_version': 1,
                'entries': [committed_entry],
                'pending': {
                    'project': 'other',
                    'proposed_doc': off_doc,
                    'entry': {
                        'at': off_doc['set_at'], 'actor': OPERATOR, 'project': 'other',
                        'previous_mode': 'required', 'mode': 'off', 'repository': '',
                        'workflow': '', 'required_jobs': [],
                    },
                },
            }
            audit_path.write_text(json.dumps(r3_store), encoding='utf-8')

            # Read views MUST read the r3 singleton without damage and include both transitions
            shown = admin.ci_gate_show(root, 'other')
            self.assertTrue(shown['audit_readable'], 'c5 bug: r3 singleton pending store read as damaged!')
            self.assertEqual(shown['audit_records'], 2)
            hist_before = admin.ci_gate_audit_history(root, project='other')
            self.assertEqual([(e['previous_mode'], e['mode']) for e in hist_before],
                             [('off', 'required'), ('required', 'off')])

            # Set on 'proj' upgrades r3 singleton under lock and reconciles 'other' without archiving
            admin.ci_gate_set(
                root, 'proj', 'required', OPERATOR,
                repository=REPO_SLUG, workflow='Tests', required_jobs=[REQUIRED_JOBS[0]],
            )
            self.assertEqual(list(root.glob(f'{admin.CI_GATE_AUDIT_FILE}.damaged-*')), [])
            hist_after = admin.ci_gate_audit_history(root, project='other')
            self.assertEqual([(e['previous_mode'], e['mode']) for e in hist_after],
                             [('off', 'required'), ('required', 'off')])
            upgraded = json.loads(audit_path.read_text(encoding='utf-8'))
            self.assertEqual(upgraded['pending'], {})

    def test_c6_exact_measured_bytes_no_crlf_expansion_at_16kib_edge(self):
        """c6 (inv-d): ci_gate_set MUST write the exact UTF-8 LF bytes measured by preflight
        (binary mode, no text-mode CRLF translation), so a ~16,345-byte policy within one
        document's newline expansion of 16,384 stays within 16 KiB and reads back required."""
        from unittest.mock import patch

        jobs = self._build_policy_of_exact_size(16345)
        with tempfile.TemporaryDirectory() as td:
            root, projs = init_deployment(td, review_writes=True, projects=('proj',))
            real_fdopen = os.fdopen

            def crlf_text_fdopen(fd, mode='r', *args, **kwargs):
                # Emulate Windows default text-mode CRLF translation whenever opened in text mode
                if 'w' in mode and 'b' not in mode and kwargs.get('newline') is None:
                    kwargs = dict(kwargs, newline='\r\n')
                return real_fdopen(fd, mode, *args, **kwargs)

            with patch.object(os, 'fdopen', side_effect=crlf_text_fdopen):
                admin.ci_gate_set(
                    root, 'proj', 'required', OPERATOR,
                    repository=REPO_SLUG, workflow='Tests', required_jobs=jobs,
                )

            raw_bytes = (projs['proj'] / admin.CI_GATE_FILE).read_bytes()
            self.assertNotIn(b'\r\n', raw_bytes, 'c6 bug: policy file had CRLF newline translation!')
            self.assertEqual(len(raw_bytes), 16345)
            readback = admin.ci_gate_config(projs['proj'])
            self.assertEqual(readback['mode'], 'required', f'c6 bug: readback was {readback}')

    def test_c8_invalid_audit_field_types_report_damaged_never_raise_typeerror(self):
        """c8 (inv-d): unhashable or non-string field types (e.g. list/dict in previous_mode or
        mode) MUST report damaged cleanly in ci_gate_show and ci_gate_audit_history, never raise TypeError."""
        with tempfile.TemporaryDirectory() as td:
            root, projs = init_deployment(td, review_writes=True, projects=('proj',))
            admin.ci_gate_set(
                root, 'proj', 'required', OPERATOR,
                repository=REPO_SLUG, workflow='Tests', required_jobs=[REQUIRED_JOBS[0]],
            )
            audit_path = root / admin.CI_GATE_AUDIT_FILE
            good = json.loads(audit_path.read_text(encoding='utf-8'))
            base_entry = good['entries'][0]

            bad_mutations = [
                ('previous_mode_list', dict(base_entry, previous_mode=['off'])),
                ('previous_mode_dict', dict(base_entry, previous_mode={'m': 'off'})),
                ('mode_list', dict(base_entry, mode=['required'])),
                ('mode_dict', dict(base_entry, mode={'m': 'required'})),
                ('mode_int', dict(base_entry, mode=1)),
                ('repo_list', dict(base_entry, repository=['a/b'])),
                ('workflow_dict', dict(base_entry, workflow={'w': 'Tests'})),
            ]
            for label, bad_entry in bad_mutations:
                with self.subTest(case=label):
                    audit_path.write_text(json.dumps(dict(good, entries=[bad_entry])), encoding='utf-8')
                    shown = admin.ci_gate_show(root, 'proj')
                    self.assertFalse(shown['audit_readable'])
                    self.assertEqual(shown['mode'], 'required')
                    self.assertEqual(admin.ci_gate_audit_history(root, project='proj'), [])

    def test_o_s2_migration_from_every_entry_point_and_r2_damaged_audit_keys(self):
        """o-s2 (inv-c): migration runs from every ci-gate entry point (show, history,
        migrate-audit CLI, and set) AND moves r2's kept-aside ci_gate_audit_damaged_* keys out
        of deployment.private.json durable-first so both admin and SSH readers accept it."""
        import ssh_forced_command

        def seed_r2_with_damaged_aside(td):
            root, projs = init_deployment(td, review_writes=True, projects=('proj',))
            dep_path = root / 'deployment.private.json'
            cfg = json.loads(dep_path.read_text(encoding='utf-8'))
            entries = self._make_legacy_entries(200, pad_len=45, jobs_per_entry=28, pad_char='\u00e9')
            cfg[admin.CI_GATE_AUDIT_KEY] = entries
            # Exact r2 kept-aside damaged key shape (e1fafe3a admin.py:956-961), > 1 MiB on its own
            cfg['ci_gate_audit_damaged_20261208T100000Z'] = entries + [{'bad': True}]
            dep_path.write_text(json.dumps(cfg), encoding='utf-8')
            self.assertGreater(dep_path.stat().st_size, 2 * admin.BOUND_KEYS_ONLY_MAX_BYTES)
            return root, projs, dep_path, entries

        for entry_point in ('show', 'history', 'cli-migrate-audit', 'set'):
            with self.subTest(entry_point=entry_point), tempfile.TemporaryDirectory() as td:
                root, projs, dep_path, entries = seed_r2_with_damaged_aside(td)
                with self.assertRaises(admin.ConfigurationUnreadable):
                    admin.bound_keys_only(root)
                with self.assertRaises(ValueError):
                    ssh_forced_command.bound_keys_only(str(root))

                if entry_point == 'show':
                    shown = admin.ci_gate_show(root, 'proj')
                    self.assertTrue(shown['audit_readable'])
                    self.assertEqual(shown['audit_records'], 200)
                elif entry_point == 'history':
                    hist = admin.ci_gate_audit_history(root, project='proj')
                    self.assertEqual(len(hist), 200)
                elif entry_point == 'cli-migrate-audit':
                    proc = run_admin_cli(root, 'ci-gate', 'migrate-audit')
                    self.assertEqual(proc.returncode, 0, proc.stderr)
                else:
                    admin.ci_gate_set(root, 'proj', 'off', OPERATOR)

                # Both ci_gate_audit AND ci_gate_audit_damaged_* MUST be removed from deployment.private.json
                dep_after = json.loads(dep_path.read_text(encoding='utf-8'))
                remaining = [k for k in dep_after if k.startswith('ci_gate_audit')]
                self.assertEqual(remaining, [], f'{entry_point} left legacy keys in deployment.private.json: {remaining}')
                self.assertLess(dep_path.stat().st_size, admin.BOUND_KEYS_ONLY_MAX_BYTES)
                self.assertFalse(admin.bound_keys_only(root))
                self.assertFalse(ssh_forced_command.bound_keys_only(str(root)))
                # Kept-aside damaged payload MUST be preserved outside deployment.private.json
                asides = list(root.glob(f'{admin.CI_GATE_AUDIT_FILE}.legacy-damaged*'))
                self.assertEqual(len(asides), 1, f'expected kept-aside legacy damaged file under {root}')

    def test_o_s3_kill_six_surviving_y_mutants(self):
        """o-s3: dedicated tests killing every surviving opusrev r4 Y mutant:
        Y02 (views ignore migrated sha below cap), Y03 (16384 accepted / 16385 refused),
        Y04 (intent root-dir fsync EIO), Y07 (pending entry jobs mismatch),
        Y08 (migration retry below cap skips re-import), Y16 (migration store root-dir fsync EIO)."""
        import errno
        from unittest.mock import patch

        # Y03: exact 16,384-byte policy accepted & read back required; 16,385-byte refused before any write
        jobs_16384 = self._build_policy_of_exact_size(admin.CI_GATE_MAX_BYTES)
        jobs_16385 = self._build_policy_of_exact_size(admin.CI_GATE_MAX_BYTES + 1)
        with tempfile.TemporaryDirectory() as td:
            root, projs = init_deployment(td, review_writes=True, projects=('proj',))
            with self.assertRaises(ValueError):
                admin.ci_gate_set(
                    root, 'proj', 'required', OPERATOR,
                    repository=REPO_SLUG, workflow='Tests', required_jobs=jobs_16385,
                )
            self.assertFalse((projs['proj'] / admin.CI_GATE_FILE).exists(), 'Y03: 16385-byte policy was written!')
            self.assertEqual(admin.ci_gate_audit_history(root, project='proj'), [])
            admin.ci_gate_set(
                root, 'proj', 'required', OPERATOR,
                repository=REPO_SLUG, workflow='Tests', required_jobs=jobs_16384,
            )
            self.assertEqual(len((projs['proj'] / admin.CI_GATE_FILE).read_bytes()), admin.CI_GATE_MAX_BYTES)
            self.assertEqual(admin.ci_gate_config(projs['proj'])['mode'], 'required')

        # Y07: pending entry required_jobs differs from proposed_doc required_jobs -> damaged
        with tempfile.TemporaryDirectory() as td:
            root, projs = init_deployment(td, review_writes=True, projects=('proj',))
            admin.ci_gate_set(
                root, 'proj', 'required', OPERATOR,
                repository=REPO_SLUG, workflow='Tests', required_jobs=list(REQUIRED_JOBS),
            )
            audit_path = root / admin.CI_GATE_AUDIT_FILE
            store = json.loads(audit_path.read_text(encoding='utf-8'))
            live_doc = {k: v for k, v in admin.ci_gate_config(projs['proj']).items() if k in admin.CI_GATE_KEYS}
            bad_entry = dict(store['entries'][-1], required_jobs=list(REQUIRED_JOBS[:1]))
            store['pending'] = {'proj': {'project': 'proj', 'proposed_doc': live_doc, 'entry': bad_entry}}
            audit_path.write_text(json.dumps(store), encoding='utf-8')
            self.assertFalse(admin.ci_gate_show(root, 'proj')['audit_readable'], 'Y07: jobs mismatch accepted!')

        # Y04: EIO on root-dir fsync right after Phase 1 intent write refuses before updating policy
        with tempfile.TemporaryDirectory() as td:
            root, projs = init_deployment(td, review_writes=True, projects=('proj',))
            admin.ci_gate_set(
                root, 'proj', 'required', OPERATOR,
                repository=REPO_SLUG, workflow='Tests', required_jobs=[REQUIRED_JOBS[0]],
            )
            real_fsync_dir = admin._fsync_dir
            calls = {'n': 0}

            def fail_intent_root_fsync(d):
                if Path(d).resolve() == root.resolve():
                    calls['n'] += 1
                    if calls['n'] == 1:
                        raise OSError(errno.EIO, 'simulated EIO on Phase-1 root dir fsync')
                return real_fsync_dir(d)

            with patch.object(admin, '_fsync_dir', side_effect=fail_intent_root_fsync):
                with self.assertRaises(ValueError):
                    admin.ci_gate_set(root, 'proj', 'off', OPERATOR)
            self.assertEqual(admin.ci_gate_config(projs['proj'])['mode'], 'required', 'Y04: policy changed despite Phase-1 root fsync EIO!')

        # Y16 + Y02 + Y08: below-cap (5 entries) migration crash window + retry
        with tempfile.TemporaryDirectory() as td:
            root, projs = init_deployment(td, review_writes=True, projects=('proj',))
            dep_path = root / 'deployment.private.json'
            cfg = json.loads(dep_path.read_text(encoding='utf-8'))
            entries5 = self._make_legacy_entries(5, pad_len=10)
            cfg[admin.CI_GATE_AUDIT_KEY] = entries5
            dep_path.write_text(json.dumps(cfg), encoding='utf-8')

            # Y16: EIO on root-dir fsync after migrated store write leaves legacy key in deployment.private.json
            real_fsync_dir = admin._fsync_dir
            calls = {'n': 0}

            def fail_mig_root_fsync(d):
                if Path(d).resolve() == root.resolve():
                    calls['n'] += 1
                    if calls['n'] == 1:
                        raise OSError(errno.EIO, 'simulated EIO on migration root dir fsync')
                return real_fsync_dir(d)

            with patch.object(admin, '_fsync_dir', side_effect=fail_mig_root_fsync):
                with self.assertRaises(ValueError):
                    admin.ci_gate_migrate_audit(root)
            self.assertIn(admin.CI_GATE_AUDIT_KEY, json.loads(dep_path.read_text(encoding='utf-8')),
                          'Y16: legacy key removed despite migration root-dir fsync EIO!')

            # Y02: inside the crash window (both ci-gate.audit.json with migrated_sha AND legacy key present),
            # read-only _ci_gate_effective_entries MUST NOT double the 5 entries into 10!
            store_win = json.loads((root / admin.CI_GATE_AUDIT_FILE).read_text(encoding='utf-8'))
            eff = admin._ci_gate_effective_entries(
                root, store_win['entries'], store_win['pending'], store_win.get('migrated_legacy_sha256'),
            )
            self.assertEqual(len(eff), 5, f'Y02: read view doubled migrated entries in crash window ({len(eff)})!')

            # Y08: retry migration below cap MUST NOT re-import (5 stays 5, NOT 10!)
            admin.ci_gate_migrate_audit(root)
            self.assertNotIn(admin.CI_GATE_AUDIT_KEY, json.loads(dep_path.read_text(encoding='utf-8')))
            hist_final = admin.ci_gate_audit_history(root, project='proj')
            self.assertEqual(len(hist_final), 5, f'Y08: retry duplicated legacy entries ({len(hist_final)})!')
            self.assertEqual([e['workflow'] for e in hist_final], [e['workflow'] for e in entries5])


@unittest.skipIf(os.name == 'nt', 'POSIX fsync, flock, and SIGKILL tests')
class TestReviewCiGateR5Posix(unittest.TestCase):
    """Fail-first POSIX tests for kittrial-5bb.680 r5:
    c1 (reconcile project-dir sync), c3 (final sync retry identity across both post-crash images),
    c7 / o-s1 (ONE lock order across ALL admin writers), o-m1 (unresolvable foreign slot + retire-project +
    explicit audited resolve-pending / --discard), and codexrev's policy-file fsync pin."""

    def _run_admin_with_kill(self, root, killer_dir, kill_at, *args):
        env = dict(os.environ, PYTHONPATH=str(killer_dir) if kill_at else '')
        if kill_at:
            env['KILL_AT'] = kill_at
        return subprocess.run(
            [sys.executable, str(ROOT / 'admin.py'), '--root', str(root), *args],
            capture_output=True, text=True, timeout=60, cwd=str(ROOT), env=env,
        )

    def test_c1_reconciliation_syncs_matching_project_dir_and_retains_slot_on_failure(self):
        """c1-reconcile-dir-sync (inv-a): after a project-dir sync failure leaves B pending with a
        matching live policy, BOTH B's own retry and a set on A MUST attempt _fsync_dir(B) before
        finalizing B; while _fsync_dir(B) still fails, B's slot stays pending and B's committed
        history does NOT record 'off'."""
        import contextlib
        import errno
        import io
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as td:
            root, projs = init_deployment(td, review_writes=True, projects=('proj', 'other'))
            admin.ci_gate_set(
                root, 'other', 'required', OPERATOR,
                repository=REPO_SLUG, workflow='Tests', required_jobs=[REQUIRED_JOBS[0]],
            )
            real_fsync_dir = admin._fsync_dir
            b_sync_attempts = []

            def fail_b_sync(d):
                if Path(d).resolve() == projs['other'].resolve():
                    b_sync_attempts.append(str(d))
                    raise OSError(errno.EIO, 'persistent EIO on other project dir sync')
                return real_fsync_dir(d)

            # Initial set on 'other' fails on project dir sync -> 'other' stays pending
            with patch.object(admin, '_fsync_dir', side_effect=fail_b_sync):
                with self.assertRaises(ValueError):
                    admin.ci_gate_set(root, 'other', 'off', OPERATOR)
                self.assertEqual(len(b_sync_attempts), 1)

                # (1) Own retry on 'other' while B's dir sync STILL fails MUST fail & keep 'other' pending!
                with self.assertRaises(ValueError):
                    admin.ci_gate_set(root, 'other', 'off', OPERATOR)
                self.assertGreaterEqual(len(b_sync_attempts), 2, 'c1 bug: own retry did not retry _fsync_dir(B)!')
                store_after_own = json.loads((root / admin.CI_GATE_AUDIT_FILE).read_text(encoding='utf-8'))
                self.assertIn('other', store_after_own['pending'])
                self.assertEqual([e['mode'] for e in store_after_own['entries'] if e['project'] == 'other'], ['required'])

                # (2) Cross-project set on 'proj' while B's dir sync STILL fails MUST retry _fsync_dir(B),
                # keep 'other' pending (never finalize un-synced B!), and NOT commit 'off' for 'other'.
                before_cross = len(b_sync_attempts)
                err_buf = io.StringIO()
                with contextlib.redirect_stderr(err_buf):
                    admin.ci_gate_set(
                        root, 'proj', 'required', OPERATOR,
                        repository=REPO_SLUG, workflow='Tests', required_jobs=[REQUIRED_JOBS[0]],
                    )
                self.assertGreater(len(b_sync_attempts), before_cross, 'c1 bug: cross-project reconcile skipped _fsync_dir(B)!')
                store_after_cross = json.loads((root / admin.CI_GATE_AUDIT_FILE).read_text(encoding='utf-8'))
                self.assertIn('other', store_after_cross['pending'], 'c1 bug: cross-project set cleared unsynced B pending!')
                self.assertEqual([e['mode'] for e in store_after_cross['entries'] if e['project'] == 'other'], ['required'])

            # (3) Once B's dir sync recovers, B's retry syncs B and finalizes exactly once
            admin.ci_gate_set(root, 'other', 'off', OPERATOR)
            store_final = json.loads((root / admin.CI_GATE_AUDIT_FILE).read_text(encoding='utf-8'))
            self.assertEqual(store_final['pending'], {})
            self.assertEqual([(e['previous_mode'], e['mode']) for e in store_final['entries'] if e['project'] == 'other'],
                             [('off', 'required'), ('required', 'off')])

    def test_c3_final_root_sync_failure_retry_is_idempotent_on_both_post_crash_images(self):
        """c3-final-sync-retry-identity (inv-a/inv-b): when _fsync_dir(root) fails right after the
        Phase-3 final audit rename, retrying MUST NOT append a duplicate transition under EITHER
        possible post-crash directory image (Image 1: pre-rename store restored; Image 2: post-rename
        store visible on disk), while a subsequent intentional identical set still appends."""
        import errno
        from unittest.mock import patch

        for image in ('post-rename-visible', 'pre-rename-restored'):
            with self.subTest(post_crash_image=image), tempfile.TemporaryDirectory() as td:
                root, projs = init_deployment(td, review_writes=True, projects=('proj',))
                audit_path = root / admin.CI_GATE_AUDIT_FILE
                real_fsync_dir = admin._fsync_dir
                real_apw = admin.atomic_private_write
                pre_final_bytes = {'data': None}
                root_syncs = {'n': 0}

                def capture_pre_final(path, text):
                    if Path(path).name == admin.CI_GATE_AUDIT_FILE and audit_path.is_file():
                        pre_final_bytes['data'] = audit_path.read_bytes()
                    return real_apw(path, text)

                def fail_phase3_root_sync(d):
                    if Path(d).resolve() == root.resolve():
                        root_syncs['n'] += 1
                        # 1st root sync = Phase 1 intent; 2nd root sync = Phase 3a finalization
                        if root_syncs['n'] == 2:
                            raise OSError(errno.EIO, 'modeled final directory sync failure')
                    return real_fsync_dir(d)

                with patch.object(admin, 'atomic_private_write', side_effect=capture_pre_final), \
                        patch.object(admin, '_fsync_dir', side_effect=fail_phase3_root_sync):
                    with self.assertRaisesRegex(ValueError, r'rerun to reconcile'):
                        admin.ci_gate_set(
                            root, 'proj', 'required', OPERATOR,
                            repository=REPO_SLUG, workflow='Tests', required_jobs=[REQUIRED_JOBS[0]],
                        )

                if image == 'pre-rename-restored':
                    self.assertIsNotNone(pre_final_bytes['data'])
                    audit_path.write_bytes(pre_final_bytes['data'])

                # Retry as instructed: MUST reconcile to EXACTLY ONE transition [('off', 'required')]
                admin.ci_gate_set(
                    root, 'proj', 'required', OPERATOR,
                    repository=REPO_SLUG, workflow='Tests', required_jobs=[REQUIRED_JOBS[0]],
                )
                hist = admin.ci_gate_audit_history(root, project='proj')
                self.assertEqual([(e['previous_mode'], e['mode']) for e in hist], [('off', 'required')],
                                 f'c3 bug ({image}): retry duplicated transition: {hist}')
                self.assertEqual(json.loads(audit_path.read_text(encoding='utf-8'))['pending'], {})

                # A later INTENTIONAL identical set after clean completion still records a second entry
                admin.ci_gate_set(
                    root, 'proj', 'required', OPERATOR,
                    repository=REPO_SLUG, workflow='Tests', required_jobs=[REQUIRED_JOBS[0]],
                )
                hist2 = admin.ci_gate_audit_history(root, project='proj')
                self.assertEqual([(e['previous_mode'], e['mode']) for e in hist2],
                                 [('off', 'required'), ('required', 'required')])

    def test_c7_o_s1_one_lock_order_across_all_admin_writers_and_no_inversion_stall(self):
        """c7 / o-s1: EVERY admin writer that holds both a project .coordination.lock and
        deployment_config_lock MUST acquire the project lock FIRST and deployment_config_lock SECOND
        (zero inverted `with open(.coordination.lock), deployment_config_lock:` patterns anywhere in
        admin.py, and live race with adopt-actor / admin writer completes with no 10 s stall)."""
        import ast
        import fcntl
        import threading
        import time

        # (1) Static callee-closed AST check over all top-level *.py modules (kills Z17, Z18, Z19,
        # Z22, Z17i, Z22i): for EVERY `with` acquiring deployment_config_lock / review_writes_lock,
        # neither a later item in the same `with` header nor any body statement may reach a project
        # coordination lock directly, through a callee wrapper, or via a local lock-context variable.
        inverted_sites = _find_inverted_lock_sites(ROOT)
        self.assertEqual(inverted_sites, [],
                         f'c7/o-s1: inverted deployment->project lock sites found: {inverted_sites}')

        # (2) Live concurrent race: real admin.adopt_actor racing ci_gate_set on the SAME project
        # must NEVER hit a 10 s DeploymentLockBusy inversion stall!
        with tempfile.TemporaryDirectory() as td:
            root, projs = init_deployment(td, review_writes=True, projects=('proj',))
            pdir = projs['proj']
            (pdir / '.beads').mkdir(exist_ok=True)
            (pdir / '.beads' / 'metadata.json').write_text('{}', encoding='utf-8')
            (pdir / '.sessions.json').write_text(json.dumps({
                'schema_version': 1,
                'records': {},
                'owners': {},
            }), encoding='utf-8')
            admin.ci_gate_set(
                root, 'proj', 'required', OPERATOR,
                repository=REPO_SLUG, workflow='Tests', required_jobs=[REQUIRED_JOBS[0]],
            )

            errors = []
            from unittest.mock import patch

            # Let ci_gate_set race adopt_actor repeatedly with staggered timing
            def run_adopt():
                try:
                    with patch.object(admin, 'project_actor_names', return_value={'legacy-a'}):
                        admin.adopt_actor(root, 'proj', 'legacy-a', 'person:alice', OPERATOR, 'lock order test')
                except Exception as exc:
                    errors.append(('adopt', exc))

            def run_set():
                try:
                    admin.ci_gate_set(root, 'proj', 'off', OPERATOR)
                except Exception as exc:
                    errors.append(('set', exc))

            t0 = time.monotonic()
            th1 = threading.Thread(target=run_adopt)
            th2 = threading.Thread(target=run_set)
            th1.start()
            th2.start()
            th1.join(timeout=15)
            th2.join(timeout=15)
            elapsed = time.monotonic() - t0
            self.assertEqual(errors, [], f'c7/o-s1 race errors: {errors}')
            self.assertLess(elapsed, 5.0, f'c7/o-s1 lock inversion stall ({elapsed:.2f}s)!')

    def test_o_m1_unresolvable_foreign_slot_after_sigkill_and_retire_plus_audited_resolve_discard(self):
        """o-m1 (inv-b, CrossProjectR4.test_3 shape): SIGKILL after phase 1 and phase 2 followed by
        real retire-project --force (and also garbage/symlink/0000 policy):
        (1) ci-gate set on another project SUCCEEDS, reports the unresolvable foreign slot on stderr,
            and keeps it pending;
        (2) explicit `admin.py ci-gate PROJECT resolve-pending --actor OP --discard --reason ...`
            clears the stale slot and writes an audited `discarded` entry;
        (3) `resolve-pending --discard` refuses if the pending transition is actually live on disk,
            while `resolve-pending` without `--discard` syncs the project dir and commits it."""
        import contextlib
        import io

        for crash_point in ('after-phase1', 'after-phase2'):
            with self.subTest(crash_point=crash_point), tempfile.TemporaryDirectory() as td:
                root, projs = init_deployment(td, review_writes=True, projects=('proj', 'other'))
                killer = Path(td) / 'killer'
                killer.mkdir()
                (killer / 'sitecustomize.py').write_text(TestReviewCiGateR4Posix._KILLER_SCRIPT, encoding='utf-8')
                admin.ci_gate_set(
                    root, 'other', 'required', OPERATOR,
                    repository=REPO_SLUG, workflow='Tests', required_jobs=[REQUIRED_JOBS[0]],
                )
                killed = self._run_admin_with_kill(
                    root, killer, crash_point, 'ci-gate', 'other', 'set', '--mode', 'off', '--actor', OPERATOR,
                )
                self.assertLess(killed.returncode, 0)
                # Real retire-project --force moves projects/other -> retired/
                (projs['other'] / '.beads').mkdir(exist_ok=True)
                (projs['other'] / '.beads' / 'metadata.json').write_text('{}', encoding='utf-8')
                ret = subprocess.run(
                    [sys.executable, str(ROOT / 'admin.py'), '--root', str(root),
                     'retire-project', 'other', '--actor', OPERATOR, '--reason', 'drill done', '--force'],
                    capture_output=True, text=True, timeout=60, cwd=str(ROOT),
                )
                self.assertEqual(ret.returncode, 0, ret.stderr)
                self.assertFalse(projs['other'].exists())

                # (1) Set on 'proj' MUST SUCCEED, report 'other' on stderr, and KEEP 'other' pending!
                err_buf = io.StringIO()
                with contextlib.redirect_stderr(err_buf):
                    admin.ci_gate_set(
                        root, 'proj', 'required', OPERATOR,
                        repository=REPO_SLUG, workflow='Tests', required_jobs=[REQUIRED_JOBS[0]],
                    )
                self.assertEqual(admin.ci_gate_config(projs['proj'])['mode'], 'required')
                self.assertIn('other', err_buf.getvalue())
                store_mid = json.loads((root / admin.CI_GATE_AUDIT_FILE).read_text(encoding='utf-8'))
                self.assertIn('other', store_mid['pending'])

                # (2) resolve-pending without --discard refuses (project dir gone)
                res_nodiscard = subprocess.run(
                    [sys.executable, str(ROOT / 'admin.py'), '--root', str(root),
                     'ci-gate', 'other', 'resolve-pending', '--actor', OPERATOR],
                    capture_output=True, text=True, timeout=60, cwd=str(ROOT),
                )
                self.assertNotEqual(res_nodiscard.returncode, 0)

                # (3) resolve-pending --discard --reason clears the stale slot AND records an audited entry
                res_discard = subprocess.run(
                    [sys.executable, str(ROOT / 'admin.py'), '--root', str(root),
                     'ci-gate', 'other', 'resolve-pending', '--actor', OPERATOR,
                     '--discard', '--reason', 'project retired after crash'],
                    capture_output=True, text=True, timeout=60, cwd=str(ROOT),
                )
                self.assertEqual(res_discard.returncode, 0, res_discard.stderr)
                out = json.loads(res_discard.stdout)
                self.assertEqual(out['resolution'], 'discarded_pending')
                store_after = json.loads((root / admin.CI_GATE_AUDIT_FILE).read_text(encoding='utf-8'))
                self.assertEqual(store_after['pending'], {})
                other_hist = admin.ci_gate_audit_history(root, project='other')
                self.assertEqual(other_hist[-1]['mode'], 'discarded')
                self.assertEqual(other_hist[-1]['actor'], OPERATOR)
                self.assertEqual(other_hist[-1].get('resolution'), 'discarded_pending')
                self.assertEqual(other_hist[-1].get('reason'), 'project retired after crash')

        # (4) When a pending transition IS live on disk, --discard refuses and resolve-pending commits it!
        with tempfile.TemporaryDirectory() as td:
            root, projs = init_deployment(td, review_writes=True, projects=('other',))
            killer = Path(td) / 'killer'
            killer.mkdir()
            (killer / 'sitecustomize.py').write_text(TestReviewCiGateR4Posix._KILLER_SCRIPT, encoding='utf-8')
            admin.ci_gate_set(
                root, 'other', 'required', OPERATOR,
                repository=REPO_SLUG, workflow='Tests', required_jobs=[REQUIRED_JOBS[0]],
            )
            killed = self._run_admin_with_kill(
                root, killer, 'after-phase2', 'ci-gate', 'other', 'set', '--mode', 'off', '--actor', OPERATOR,
            )
            self.assertLess(killed.returncode, 0)
            bad_discard = subprocess.run(
                [sys.executable, str(ROOT / 'admin.py'), '--root', str(root),
                 'ci-gate', 'other', 'resolve-pending', '--actor', OPERATOR,
                 '--discard', '--reason', 'should fail on live'],
                capture_output=True, text=True, timeout=60, cwd=str(ROOT),
            )
            self.assertNotEqual(bad_discard.returncode, 0)
            good_resolve = subprocess.run(
                [sys.executable, str(ROOT / 'admin.py'), '--root', str(root),
                 'ci-gate', 'other', 'resolve-pending', '--actor', OPERATOR],
                capture_output=True, text=True, timeout=60, cwd=str(ROOT),
            )
            self.assertEqual(good_resolve.returncode, 0, good_resolve.stderr)
            self.assertEqual(json.loads(good_resolve.stdout)['resolution'], 'committed')
            self.assertEqual(
                [(e['previous_mode'], e['mode']) for e in admin.ci_gate_audit_history(root, project='other')],
                [('off', 'required'), ('required', 'off')],
            )

    def test_inv_a_policy_file_fd_fsync_precedes_replace(self):
        """codexrev inv-a mutant pin: os.fsync on the policy temp file fd MUST run BEFORE
        os.replace(tmp, .ci-gate.json), which MUST run BEFORE _fsync_dir(pdir)."""
        import stat as stat_mod
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as td:
            root, projs = init_deployment(td, review_writes=True, projects=('proj',))
            pdir = projs['proj']
            events = []
            real_fsync = os.fsync
            real_replace = os.replace
            real_fsync_dir = admin._fsync_dir
            policy_tmp_ino = set()
            real_mkstemp = tempfile.mkstemp

            def track_mkstemp(*args, **kwargs):
                fd, name = real_mkstemp(*args, **kwargs)
                if kwargs.get('prefix') == '.ci-gate.':
                    policy_tmp_ino.add(os.fstat(fd).st_ino)
                return fd, name

            def track_fsync(fd):
                try:
                    st = os.fstat(fd)
                    if stat_mod.S_ISREG(st.st_mode) and st.st_ino in policy_tmp_ino:
                        events.append('policy-file-fsync')
                except OSError:
                    pass
                return real_fsync(fd)

            def track_replace(src, dst):
                if Path(dst) == pdir / admin.CI_GATE_FILE:
                    events.append('policy-replace')
                return real_replace(src, dst)

            def track_fsync_dir(d):
                if Path(d).resolve() == pdir.resolve():
                    events.append('project-dir-fsync')
                return real_fsync_dir(d)

            with patch.object(tempfile, 'mkstemp', side_effect=track_mkstemp), \
                    patch.object(os, 'fsync', side_effect=track_fsync), \
                    patch.object(os, 'replace', side_effect=track_replace), \
                    patch.object(admin, '_fsync_dir', side_effect=track_fsync_dir):
                admin.ci_gate_set(
                    root, 'proj', 'required', OPERATOR,
                    repository=REPO_SLUG, workflow='Tests', required_jobs=[REQUIRED_JOBS[0]],
                )
            self.assertEqual(events, ['policy-file-fsync', 'policy-replace', 'project-dir-fsync'])


class TestReviewCiGateR6(unittest.TestCase):
    """Fail-first cross-platform tests for kittrial-5bb.680 r6:
    - d2-cap-trims-new-entry (inv-a/inv-d): reserve room for finalizing marker + committed entry
      BEFORE publishing .ci-gate.json; never trim away the newly committed entry;
    - m1-d3-discard-live (inv-b): refuse resolve-pending --discard on indeterminate policy read
      (EIO) or unretired missing dir; allow on confirmed parse damage; record acting resolver on
      manual commit and finalize;
    - d4-foreign-metadata (o-m1): foreign directory-inspection OSError never blocks A; symlinked
      and unreadable-policy foreign warnings do not recommend --discard;
    - s1-surviving-mutants: kill Z01, Z11, Z23, Z25, Z31 cross-platform."""

    @staticmethod
    def _seed_live_pending_slot(root, pdir, project='other', *, finalizing=False):
        """Seed `project` transitioning required -> off with live `.ci-gate.json` == `off` and
        a matching pending slot (plain or finalizing) in ci-gate.audit.json."""
        admin.ci_gate_set(
            root, project, 'required', OPERATOR,
            repository=REPO_SLUG, workflow='Tests', required_jobs=[REQUIRED_JOBS[0]],
        )
        off_doc = {
            'schema_version': 1, 'mode': 'off', 'repository': '', 'workflow': '',
            'required_jobs': [], 'set_by': OPERATOR, 'set_at': '2026-12-10T01:00:00Z',
        }
        off_entry = {
            'at': off_doc['set_at'], 'actor': OPERATOR, 'project': project,
            'previous_mode': 'required', 'mode': 'off', 'repository': '',
            'workflow': '', 'required_jobs': [],
        }
        (pdir / admin.CI_GATE_FILE).write_bytes(
            (json.dumps(off_doc, indent=2, sort_keys=True) + '\n').encode('utf-8')
        )
        audit_path = root / admin.CI_GATE_AUDIT_FILE
        store = json.loads(audit_path.read_text(encoding='utf-8'))
        pend_rec = {'project': project, 'proposed_doc': off_doc, 'entry': off_entry}
        if finalizing:
            store['entries'].append(off_entry)
            pend_rec['finalizing'] = True
        store['pending'] = {project: pend_rec}
        audit_path.write_text(json.dumps(store), encoding='utf-8')
        return off_doc, off_entry

    def test_d2_cap_reserves_room_before_publishing_never_empty_history(self):
        """d2-cap-trims-new-entry (inv-a/inv-d): under a tight audit byte cap (codexrev's 529-byte
        cap) where Phase 3a cannot fit BOTH the finalizing pending marker and the new committed
        entry, ci_gate_set MUST refuse BEFORE publishing .ci-gate.json — never returning success
        with policy 'required' and empty history (even when Phase 3b cleanup fails)."""
        import errno
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as td:
            root, projs = init_deployment(td, review_writes=True, projects=('proj',))
            audit_path = root / admin.CI_GATE_AUDIT_FILE
            real_apw = admin.atomic_private_write
            audit_writes = {'n': 0}

            def fail_phase3b_cleanup(path, text):
                if Path(path).name == admin.CI_GATE_AUDIT_FILE:
                    audit_writes['n'] += 1
                    # 1 = Phase 1 intent, 2 = Phase 3a finalizing, 3 = Phase 3b cleanup
                    if audit_writes['n'] == 3:
                        raise OSError(errno.EIO, 'simulated Phase 3b cleanup failure')
                return real_apw(path, text)

            # Compute the exact codexrev boundary cap: large enough for Phase 1 AND Phase 3a with
            # entries=[] (finalizing marker alone), but too small for Phase 3a with entries=[entry].
            sample_doc = {
                'schema_version': 1, 'mode': 'required', 'repository': REPO_SLUG,
                'workflow': 'Tests', 'required_jobs': [REQUIRED_JOBS[0]],
                'set_by': OPERATOR, 'set_at': '2026-12-10T00:00:00Z',
            }
            sample_entry = {
                'at': sample_doc['set_at'], 'actor': OPERATOR, 'project': 'proj',
                'previous_mode': 'off', 'mode': 'required', 'repository': REPO_SLUG,
                'workflow': 'Tests', 'required_jobs': [REQUIRED_JOBS[0]],
            }
            phase3a_empty_bytes = len(json.dumps({
                'schema_version': 1, 'entries': [],
                'pending': {'proj': {'project': 'proj', 'proposed_doc': sample_doc,
                                     'entry': sample_entry, 'finalizing': True}},
            }, ensure_ascii=False).encode('utf-8'))
            phase3a_full_bytes = len(json.dumps({
                'schema_version': 1, 'entries': [sample_entry],
                'pending': {'proj': {'project': 'proj', 'proposed_doc': sample_doc,
                                     'entry': sample_entry, 'finalizing': True}},
            }, ensure_ascii=False).encode('utf-8'))
            tight_cap = phase3a_empty_bytes + 16
            self.assertLess(tight_cap, phase3a_full_bytes)

            with patch.object(admin, 'CI_GATE_AUDIT_MAX_BYTES', tight_cap), \
                    patch.object(admin, 'atomic_private_write', side_effect=fail_phase3b_cleanup):
                with self.assertRaisesRegex(ValueError, r'byte|limit|fit|room'):
                    admin.ci_gate_set(
                        root, 'proj', 'required', OPERATOR,
                        repository=REPO_SLUG, workflow='Tests', required_jobs=[REQUIRED_JOBS[0]],
                    )

            # Policy MUST NOT have been published and history must remain consistent with live policy ('off')
            self.assertEqual(admin.ci_gate_config(projs['proj'])['mode'], 'off',
                             'd2 bug: .ci-gate.json was published despite insufficient Phase 3a audit budget!')
            self.assertFalse(audit_path.exists(),
                             'd2 bug: Phase 1 intent was written despite insufficient Phase 3a audit budget!')

        # Also pin: if a broken/pre-r6 store has finalizing=True with entries==[], readers MUST NOT
        # suppress the live transition and cleanup MUST NOT drop the marker leaving empty history.
        with tempfile.TemporaryDirectory() as td:
            root, projs = init_deployment(td, review_writes=True, projects=('proj',))
            req_doc = {
                'schema_version': 1, 'mode': 'required', 'repository': REPO_SLUG,
                'workflow': 'Tests', 'required_jobs': [REQUIRED_JOBS[0]],
                'set_by': OPERATOR, 'set_at': '2026-12-10T01:05:00Z',
            }
            req_entry = {
                'at': req_doc['set_at'], 'actor': OPERATOR, 'project': 'proj',
                'previous_mode': 'off', 'mode': 'required', 'repository': REPO_SLUG,
                'workflow': 'Tests', 'required_jobs': [REQUIRED_JOBS[0]],
            }
            (projs['proj'] / admin.CI_GATE_FILE).write_bytes(
                (json.dumps(req_doc, indent=2, sort_keys=True) + '\n').encode('utf-8')
            )
            broken_store = {
                'schema_version': 1,
                'entries': [],
                'pending': {
                    'proj': {
                        'project': 'proj',
                        'proposed_doc': req_doc,
                        'entry': req_entry,
                        'finalizing': True,
                    },
                },
            }
            (root / admin.CI_GATE_AUDIT_FILE).write_text(json.dumps(broken_store), encoding='utf-8')
            # Reader must NOT report empty history while live policy matches finalizing slot missing from entries
            hist = admin.ci_gate_audit_history(root, project='proj')
            self.assertEqual([(e['previous_mode'], e['mode']) for e in hist], [('off', 'required')],
                             f'd2 bug: reader suppressed finalizing slot missing from entries: {hist}')
            # Retry must commit the missing entry rather than deleting the marker leaving empty history
            admin.ci_gate_set(
                root, 'proj', 'required', OPERATOR,
                repository=REPO_SLUG, workflow='Tests', required_jobs=[REQUIRED_JOBS[0]],
            )
            hist_after = admin.ci_gate_audit_history(root, project='proj')
            self.assertEqual([(e['previous_mode'], e['mode']) for e in hist_after], [('off', 'required')],
                             f'd2 bug: cleanup dropped marker leaving empty history: {hist_after}')

    def test_m1_d3_discard_refuses_indeterminate_read_and_records_resolver(self):
        """m1-d3-discard-live (inv-b):
        (1) Transient EIO reading .ci-gate.json on a LIVE pending slot -> resolve-pending --discard
            MUST REFUSE ('cannot tell whether the transition is live'), preserving the slot; plain
            resolve-pending MUST NOT suggest --discard; once EIO clears, resolve-pending as a SECOND
            operator commits it and records BOTH original setter AND acting resolver;
        (2) Missing project directory that is NOT retired -> --discard MUST REFUSE preserving slot;
        (3) Confirmed parse corruption ({damaged) -> --discard SUCCEEDS and records proposed_mode;
        (4) Manual resolve-pending on a finalizing slot as a SECOND operator records resolved_by."""
        import errno
        import regular_file
        from unittest.mock import patch

        op2 = 'operator-two'

        # (1) Transient EIO on live pending slot + second-operator commit attribution
        with tempfile.TemporaryDirectory() as td:
            root, projs = init_deployment(td, review_writes=True, projects=('other',))
            dep_path = root / 'deployment.private.json'
            cfg = json.loads(dep_path.read_text(encoding='utf-8'))
            cfg['operators'] = [OPERATOR, op2]
            dep_path.write_text(json.dumps(cfg), encoding='utf-8')
            self._seed_live_pending_slot(root, projs['other'], 'other', finalizing=False)

            real_read = regular_file.read_regular_text

            def transient_policy_eio(path, *args, **kwargs):
                if Path(path).name == admin.CI_GATE_FILE:
                    raise OSError(errno.EIO, 'temporary I/O error reading policy')
                return real_read(path, *args, **kwargs)

            with patch.object(regular_file, 'read_regular_text', side_effect=transient_policy_eio):
                with self.assertRaisesRegex(ValueError, r'cannot tell|live|unreadable|read'):
                    admin.ci_gate_resolve_pending(
                        root, 'other', op2, discard=True, reason='attempt discard during EIO',
                    )
                with self.assertRaises(ValueError) as no_disc_ctx:
                    admin.ci_gate_resolve_pending(root, 'other', op2, discard=False)
                self.assertNotIn('--discard', str(no_disc_ctx.exception),
                                 'm1 bug: unreadable-policy resolve error still recommended --discard!')

            # Slot MUST remain intact and gate still 'off'
            store_mid = json.loads((root / admin.CI_GATE_AUDIT_FILE).read_text(encoding='utf-8'))
            self.assertIn('other', store_mid['pending'], 'm1 bug: --discard dropped live slot during EIO!')

            # Once EIO clears, --discard MUST still refuse specifically as already live (kills Z02),
            # and resolve-pending as op2 commits once AND records op2 separately from OPERATOR
            with self.assertRaisesRegex(ValueError, r'already live on disk'):
                admin.ci_gate_resolve_pending(
                    root, 'other', op2, discard=True, reason='live slot cannot be discarded',
                )
            out = admin.ci_gate_resolve_pending(root, 'other', op2, discard=False)
            self.assertEqual(out['resolution'], 'committed')
            self.assertEqual(out.get('resolved_by'), op2)
            hist = admin.ci_gate_audit_history(root, project='other')
            self.assertEqual([(e['previous_mode'], e['mode']) for e in hist],
                             [('off', 'required'), ('required', 'off')])
            self.assertEqual(hist[-1]['actor'], OPERATOR, 'original setter attribution lost!')
            self.assertEqual(hist[-1].get('resolved_by'), op2,
                             f'd3 bug: acting resolver {op2} not recorded on committed entry: {hist[-1]}')
            self.assertEqual(hist[-1].get('resolution'), 'committed')
            self.assertTrue(hist[-1].get('resolved_at'))

        # (2) Missing project directory that is NOT retired (moved away) -> --discard MUST REFUSE
        with tempfile.TemporaryDirectory() as td:
            root, projs = init_deployment(td, review_writes=True, projects=('other',))
            dep_path = root / 'deployment.private.json'
            cfg = json.loads(dep_path.read_text(encoding='utf-8'))
            cfg['operators'] = [OPERATOR, op2]
            dep_path.write_text(json.dumps(cfg), encoding='utf-8')
            self._seed_live_pending_slot(root, projs['other'], 'other', finalizing=False)
            moved = root / 'moved-other'
            projs['other'].rename(moved)
            try:
                with self.assertRaisesRegex(ValueError, r'cannot tell|retired|missing|live'):
                    admin.ci_gate_resolve_pending(
                        root, 'other', op2, discard=True, reason='moved away temporarily',
                    )
                store_mid = json.loads((root / admin.CI_GATE_AUDIT_FILE).read_text(encoding='utf-8'))
                self.assertIn('other', store_mid['pending'], 'm1 bug: --discard dropped unretired missing dir!')
            finally:
                moved.rename(projs['other'])
            # Restoring the directory lets resolve-pending commit cleanly
            out = admin.ci_gate_resolve_pending(root, 'other', op2, discard=False)
            self.assertEqual(out['resolution'], 'committed')
            self.assertEqual(admin.ci_gate_audit_history(root, project='other')[-1].get('resolved_by'), op2)

        # (3) Confirmed parse corruption ({damaged) -> --discard SUCCEEDS and records proposed_mode
        with tempfile.TemporaryDirectory() as td:
            root, projs = init_deployment(td, review_writes=True, projects=('other',))
            dep_path = root / 'deployment.private.json'
            cfg = json.loads(dep_path.read_text(encoding='utf-8'))
            cfg['operators'] = [OPERATOR, op2]
            dep_path.write_text(json.dumps(cfg), encoding='utf-8')
            self._seed_live_pending_slot(root, projs['other'], 'other', finalizing=False)
            (projs['other'] / admin.CI_GATE_FILE).write_text('{not-valid-json', encoding='utf-8')
            out = admin.ci_gate_resolve_pending(
                root, 'other', op2, discard=True, reason='confirmed corrupt policy file',
            )
            self.assertEqual(out['resolution'], 'discarded_pending')
            hist = admin.ci_gate_audit_history(root, project='other')
            self.assertEqual(hist[-1]['mode'], 'discarded')
            self.assertEqual(hist[-1]['actor'], op2)
            self.assertEqual(hist[-1].get('proposed_mode'), 'off')

        # (4) Manual finalize on a finalizing slot as op2 records resolved_by (d3) AND kills Z25
        with tempfile.TemporaryDirectory() as td:
            root, projs = init_deployment(td, review_writes=True, projects=('other',))
            dep_path = root / 'deployment.private.json'
            cfg = json.loads(dep_path.read_text(encoding='utf-8'))
            cfg['operators'] = [OPERATOR, op2]
            dep_path.write_text(json.dumps(cfg), encoding='utf-8')
            self._seed_live_pending_slot(root, projs['other'], 'other', finalizing=True)
            out = admin.ci_gate_resolve_pending(root, 'other', op2, discard=False)
            self.assertEqual(out['resolution'], 'finalized')
            self.assertEqual(out.get('resolved_by'), op2)
            hist = admin.ci_gate_audit_history(root, project='other')
            self.assertEqual([(e['previous_mode'], e['mode']) for e in hist],
                             [('off', 'required'), ('required', 'off')],
                             f'Z25 bug: resolve-pending duplicated finalizing entry: {hist}')
            self.assertEqual(hist[-1]['actor'], OPERATOR)
            self.assertEqual(hist[-1].get('resolved_by'), op2,
                             f'd3 bug: acting resolver {op2} not recorded on finalized entry: {hist[-1]}')
            self.assertEqual(hist[-1].get('resolution'), 'finalized')

    def test_d4_foreign_metadata_error_does_not_block_a_and_symlink_guidance(self):
        """d4-foreign-metadata (o-m1):
        (1) An OSError checking whether foreign project B's directory exists (or inside project_dir)
            MUST NOT escape the foreign loop or block A's set; A succeeds, B stays pending, and stderr
            warns naming B without recommending --discard;
        (2) A foreign unreadable policy (EIO) warns naming B WITHOUT recommending --discard;
        (3) On POSIX, a symlinked foreign project directory warns naming B WITHOUT recommending
            --discard (since resolve-pending rejects symlinked project dirs before discard)."""
        import contextlib
        import errno
        import io
        import regular_file
        from unittest.mock import patch

        # (1a) OSError in Path.is_dir() on foreign project B
        with tempfile.TemporaryDirectory() as td:
            root, projs = init_deployment(td, review_writes=True, projects=('proj', 'other'))
            self._seed_live_pending_slot(root, projs['other'], 'other', finalizing=False)
            real_is_dir = Path.is_dir
            other_str = str(projs['other'])

            def fail_other_is_dir(path_self):
                if str(path_self) == other_str:
                    raise OSError(errno.EIO, 'simulated metadata EIO on foreign project dir')
                return real_is_dir(path_self)

            err_buf = io.StringIO()
            with patch.object(Path, 'is_dir', fail_other_is_dir), contextlib.redirect_stderr(err_buf):
                admin.ci_gate_set(
                    root, 'proj', 'required', OPERATOR,
                    repository=REPO_SLUG, workflow='Tests', required_jobs=[REQUIRED_JOBS[0]],
                )
            self.assertEqual(admin.ci_gate_config(projs['proj'])['mode'], 'required')
            self.assertIn('other', err_buf.getvalue())
            self.assertNotIn('--discard', err_buf.getvalue())
            store = json.loads((root / admin.CI_GATE_AUDIT_FILE).read_text(encoding='utf-8'))
            self.assertIn('other', store['pending'])

        # (1b) OSError inside project_dir(root, 'other')
        with tempfile.TemporaryDirectory() as td:
            root, projs = init_deployment(td, review_writes=True, projects=('proj', 'other'))
            self._seed_live_pending_slot(root, projs['other'], 'other', finalizing=False)
            real_pdir = admin.project_dir

            def fail_other_pdir(r, name):
                if name == 'other':
                    raise OSError(errno.EIO, 'simulated EIO in project_dir lookup')
                return real_pdir(r, name)

            err_buf = io.StringIO()
            with patch.object(admin, 'project_dir', side_effect=fail_other_pdir), contextlib.redirect_stderr(err_buf):
                admin.ci_gate_set(
                    root, 'proj', 'required', OPERATOR,
                    repository=REPO_SLUG, workflow='Tests', required_jobs=[REQUIRED_JOBS[0]],
                )
            self.assertEqual(admin.ci_gate_config(projs['proj'])['mode'], 'required')
            self.assertIn('other', err_buf.getvalue())
            self.assertNotIn('--discard', err_buf.getvalue())

        # (2) Foreign unreadable policy (EIO) warns WITHOUT recommending --discard (m1/d4)
        with tempfile.TemporaryDirectory() as td:
            root, projs = init_deployment(td, review_writes=True, projects=('proj', 'other'))
            self._seed_live_pending_slot(root, projs['other'], 'other', finalizing=False)
            real_read = regular_file.read_regular_text

            def fail_other_policy(path, *args, **kwargs):
                if Path(path) == projs['other'] / admin.CI_GATE_FILE:
                    raise OSError(errno.EIO, 'temporary EIO reading other policy')
                return real_read(path, *args, **kwargs)

            err_buf = io.StringIO()
            with patch.object(regular_file, 'read_regular_text', side_effect=fail_other_policy), \
                    contextlib.redirect_stderr(err_buf):
                admin.ci_gate_set(
                    root, 'proj', 'required', OPERATOR,
                    repository=REPO_SLUG, workflow='Tests', required_jobs=[REQUIRED_JOBS[0]],
                )
            self.assertEqual(admin.ci_gate_config(projs['proj'])['mode'], 'required')
            self.assertIn('other', err_buf.getvalue())
            self.assertNotIn('--discard', err_buf.getvalue(),
                             'm1/d4 bug: unreadable foreign policy warning still recommended --discard!')

        # (2b) Confirmed parse-damaged foreign policy ({corrupt) does NOT block A (kills Z10)
        with tempfile.TemporaryDirectory() as td:
            root, projs = init_deployment(td, review_writes=True, projects=('proj', 'other'))
            self._seed_live_pending_slot(root, projs['other'], 'other', finalizing=False)
            (projs['other'] / admin.CI_GATE_FILE).write_text('{corrupt-json', encoding='utf-8')
            err_buf = io.StringIO()
            with contextlib.redirect_stderr(err_buf):
                admin.ci_gate_set(
                    root, 'proj', 'required', OPERATOR,
                    repository=REPO_SLUG, workflow='Tests', required_jobs=[REQUIRED_JOBS[0]],
                )
            self.assertEqual(admin.ci_gate_config(projs['proj'])['mode'], 'required')
            self.assertIn('other', err_buf.getvalue())
            store = json.loads((root / admin.CI_GATE_AUDIT_FILE).read_text(encoding='utf-8'))
            self.assertIn('other', store['pending'])

        # (3) Symlinked foreign project dir warns naming B WITHOUT recommending --discard
        if os.name == 'posix':
            with tempfile.TemporaryDirectory() as td:
                root, projs = init_deployment(td, review_writes=True, projects=('proj', 'other'))
                self._seed_live_pending_slot(root, projs['other'], 'other', finalizing=False)
                real_other = root / 'other-real'
                projs['other'].rename(real_other)
                projs['other'].symlink_to(real_other)
                err_buf = io.StringIO()
                with contextlib.redirect_stderr(err_buf):
                    admin.ci_gate_set(
                        root, 'proj', 'required', OPERATOR,
                        repository=REPO_SLUG, workflow='Tests', required_jobs=[REQUIRED_JOBS[0]],
                    )
                self.assertEqual(admin.ci_gate_config(projs['proj'])['mode'], 'required')
                self.assertIn('other', err_buf.getvalue())
                self.assertNotIn('--discard', err_buf.getvalue(),
                                 'd4 bug: symlinked-project warning still recommended --discard!')
                # Confirm resolver itself rejects symlinked project dir
                with self.assertRaisesRegex(ValueError, r'symlink'):
                    admin.ci_gate_resolve_pending(root, 'other', OPERATOR, discard=True, reason='symlink')

    def test_s1_kill_cross_platform_z_mutants_z01_z11_z23_z25_z31(self):
        """s1-surviving-mutants (cross-platform): kills Z01 (resolve-pending operator checks before
        AND under lock), Z11 (views must not double-count finalizing slot), Z23 (views degrade
        gracefully when migration cannot write), Z25 (resolve-pending finalizing does not recommit),
        and Z31 (public ci_gate_audit_history exposes unmigrated legacy entries when migration cannot run)."""
        import errno
        from unittest.mock import patch

        # Z01: non-operator refused BEFORE lock AND under lock (TOCTOU) with store byte-identical
        with tempfile.TemporaryDirectory() as td:
            root, projs = init_deployment(td, review_writes=True, projects=('other',))
            self._seed_live_pending_slot(root, projs['other'], 'other', finalizing=False)
            audit_path = root / admin.CI_GATE_AUDIT_FILE
            before_bytes = audit_path.read_bytes()
            with self.assertRaisesRegex(ValueError, r'allowlist|operator'):
                admin.ci_gate_resolve_pending(root, 'other', 'intruder-not-operator')
            self.assertEqual(audit_path.read_bytes(), before_bytes, 'Z01: non-operator modified audit store!')
            # Also test under-lock recheck (TOCTOU: actor removed between pre-lock and under-lock check)
            op_calls = {'n': 0}
            real_ops = admin.operators

            def revoke_under_lock(r, strict=False):
                op_calls['n'] += 1
                if op_calls['n'] == 1:
                    return real_ops(r, strict=strict)
                return []

            with patch.object(admin, 'operators', side_effect=revoke_under_lock):
                with self.assertRaisesRegex(ValueError, r'allowlist|operator'):
                    admin.ci_gate_resolve_pending(root, 'other', OPERATOR)
            self.assertEqual(audit_path.read_bytes(), before_bytes, 'Z01 under-lock: revoked actor modified store!')

        # Z11: public ci_gate_show and ci_gate_audit_history MUST NOT double-count a finalizing slot
        with tempfile.TemporaryDirectory() as td:
            root, projs = init_deployment(td, review_writes=True, projects=('other',))
            self._seed_live_pending_slot(root, projs['other'], 'other', finalizing=True)
            hist = admin.ci_gate_audit_history(root, project='other')
            self.assertEqual([(e['previous_mode'], e['mode']) for e in hist],
                             [('off', 'required'), ('required', 'off')],
                             f'Z11 bug: ci_gate_audit_history double-counted finalizing slot: {hist}')
            shown = admin.ci_gate_show(root, 'other')
            self.assertEqual(shown['audit_records'], 2,
                             f'Z11 bug: ci_gate_show double-counted finalizing slot: {shown}')

        # Z23 + Z31: public show & history degrade gracefully on read-only runtime / failed migration
        # AND still return all unmigrated legacy r2 entries!
        with tempfile.TemporaryDirectory() as td:
            root, projs = init_deployment(td, review_writes=True, projects=('proj',))
            dep_path = root / 'deployment.private.json'
            cfg = json.loads(dep_path.read_text(encoding='utf-8'))
            legacy5 = TestReviewCiGateR5._make_legacy_entries(5, project='proj', pad_len=8)
            cfg[admin.CI_GATE_AUDIT_KEY] = legacy5
            dep_path.write_text(json.dumps(cfg), encoding='utf-8')

            def fail_migration_write(r):
                raise ValueError('ci-gate audit migration failed: filesystem error (Permission denied)')

            with patch.object(admin, 'ci_gate_migrate_audit', side_effect=fail_migration_write):
                shown = admin.ci_gate_show(root, 'proj')
                hist = admin.ci_gate_audit_history(root, project='proj')
            self.assertTrue(shown['audit_readable'], 'Z23: show failed to degrade gracefully')
            self.assertEqual(shown['audit_records'], 5, f'Z23/Z31: show lost legacy entries: {shown}')
            self.assertEqual(len(hist), 5, f'Z31 bug: public history hid unmigrated legacy entries: {hist}')
            self.assertEqual([e['workflow'] for e in hist], [e['workflow'] for e in legacy5])

            # On POSIX non-root, also exercise real chmod 0o555 runtime dir (opusrev ReadOnlyViewsR5)
            if os.name == 'posix' and os.geteuid() != 0:
                mode_before = root.stat().st_mode
                os.chmod(root, 0o555)
                try:
                    shown_ro = admin.ci_gate_show(root, 'proj')
                    hist_ro = admin.ci_gate_audit_history(root, project='proj')
                finally:
                    os.chmod(root, mode_before)
                self.assertTrue(shown_ro['audit_readable'])
                self.assertEqual(shown_ro['audit_records'], 5)
                self.assertEqual(len(hist_ro), 5)


@unittest.skipIf(os.name == 'nt', 'POSIX fsync, flock, chmod, and real retire-project tests')
class TestReviewCiGateR6Posix(unittest.TestCase):
    """Fail-first POSIX tests for kittrial-5bb.680 r6:
    - d1-c3-retry-identity (inv-a): B fails Phase 3a root-dir sync -> A sets -> B retries identically
      -> B has single off->required (NOT required->required), while later intentional repeat appends;
    - m1-d3-discard-live (inv-b): mode-000 .ci-gate.json refuses --discard; real retire-project allows
      --discard and records proposed_mode;
    - s1-surviving-mutants: kill Z04, Z07, Z19 (runtime lock-order race), Z29, Z30."""

    def test_d1_c3_retry_identity_survives_foreign_cleanup_and_intentional_repeat_appends(self):
        """d1-c3-retry-identity (inv-a): codexrev exact interleaving:
        (1) Fail B's Phase 3a root-dir sync after B's finalizing entry is visible on disk;
        (2) Run a successful ci_gate_set on project A (which cleans B's finalizing slot — also kills Z07!);
        (3) Retry B identically -> B's history MUST be [('off', 'required')] (NOT required->required);
        (4) A subsequent intentional identical set on B DOES append ('required', 'required');
        (5) Also verify the same when B failed after Phase 2 (plain live pending) -> A sets -> B retries."""
        import errno
        from unittest.mock import patch

        # (1)-(4) Exact codexrev Phase-3a finalizing interleaving
        with tempfile.TemporaryDirectory() as td:
            root, projs = init_deployment(td, review_writes=True, projects=('proj', 'other'))
            real_fsync_dir = admin._fsync_dir
            root_syncs = {'n': 0}

            def fail_b_phase3a_root_sync(d):
                if Path(d).resolve() == root.resolve():
                    root_syncs['n'] += 1
                    # 1 = Phase 1 intent; 2 = Phase 3a finalizing
                    if root_syncs['n'] == 2:
                        raise OSError(errno.EIO, 'simulated root-dir sync EIO on B Phase 3a')
                return real_fsync_dir(d)

            with patch.object(admin, '_fsync_dir', side_effect=fail_b_phase3a_root_sync):
                with self.assertRaisesRegex(ValueError, r'rerun to reconcile'):
                    admin.ci_gate_set(
                        root, 'other', 'required', OPERATOR,
                        repository=REPO_SLUG, workflow='Tests', required_jobs=[REQUIRED_JOBS[0]],
                    )

            store_after_b = json.loads((root / admin.CI_GATE_AUDIT_FILE).read_text(encoding='utf-8'))
            self.assertTrue(store_after_b['pending'].get('other', {}).get('finalizing') is True)

            # Step 2: unrelated successful set on A cleans B's finalizing slot (also kills Z07!)
            admin.ci_gate_set(
                root, 'proj', 'required', OPERATOR,
                repository=REPO_SLUG, workflow='Tests', required_jobs=[REQUIRED_JOBS[0]],
            )
            hist_b_mid = admin.ci_gate_audit_history(root, project='other')
            self.assertEqual([(e['previous_mode'], e['mode']) for e in hist_b_mid], [('off', 'required')],
                             f'Z07 bug: foreign set duplicated B finalizing entry: {hist_b_mid}')

            # Step 3: identical retry of B MUST NOT write a second required->required transition!
            admin.ci_gate_set(
                root, 'other', 'required', OPERATOR,
                repository=REPO_SLUG, workflow='Tests', required_jobs=[REQUIRED_JOBS[0]],
            )
            hist_b = admin.ci_gate_audit_history(root, project='other')
            self.assertEqual([(e['previous_mode'], e['mode']) for e in hist_b], [('off', 'required')],
                             f'd1 bug: foreign cleanup erased B retry identity -> duplicate transition: {hist_b}')
            self.assertEqual([(e['previous_mode'], e['mode']) for e in admin.ci_gate_audit_history(root, project='proj')],
                             [('off', 'required')])

            # Step 4: a subsequent INTENTIONAL identical set on B still records required->required
            admin.ci_gate_set(
                root, 'other', 'required', OPERATOR,
                repository=REPO_SLUG, workflow='Tests', required_jobs=[REQUIRED_JOBS[0]],
            )
            hist_b2 = admin.ci_gate_audit_history(root, project='other')
            self.assertEqual([(e['previous_mode'], e['mode']) for e in hist_b2],
                             [('off', 'required'), ('required', 'required')])

        # (5) Also: B fails Phase 2 project-dir sync (plain live pending) -> A sets (finalizing B) -> B retries
        with tempfile.TemporaryDirectory() as td:
            root, projs = init_deployment(td, review_writes=True, projects=('proj', 'other'))
            real_fsync_dir = admin._fsync_dir

            def fail_b_pdir_sync(d):
                if Path(d).resolve() == projs['other'].resolve():
                    raise OSError(errno.EIO, 'simulated B project-dir sync EIO')
                return real_fsync_dir(d)

            with patch.object(admin, '_fsync_dir', side_effect=fail_b_pdir_sync):
                with self.assertRaises(ValueError):
                    admin.ci_gate_set(
                        root, 'other', 'required', OPERATOR,
                        repository=REPO_SLUG, workflow='Tests', required_jobs=[REQUIRED_JOBS[0]],
                    )
            # Storage recovers; A sets (reconciling and finalizing B's live pending slot)
            admin.ci_gate_set(
                root, 'proj', 'required', OPERATOR,
                repository=REPO_SLUG, workflow='Tests', required_jobs=[REQUIRED_JOBS[0]],
            )
            # B retries identically -> MUST NOT append required->required
            admin.ci_gate_set(
                root, 'other', 'required', OPERATOR,
                repository=REPO_SLUG, workflow='Tests', required_jobs=[REQUIRED_JOBS[0]],
            )
            hist_b = admin.ci_gate_audit_history(root, project='other')
            self.assertEqual([(e['previous_mode'], e['mode']) for e in hist_b], [('off', 'required')],
                             f'd1 bug (Phase-2 foreign finalize): duplicate transition on B retry: {hist_b}')

    def test_m1_d3_mode_000_policy_refuses_discard_and_retired_allows_discard(self):
        """m1-d3-discard-live (POSIX): .ci-gate.json chmod 0000 (EACCES) on a live pending slot
        refuses --discard and preserves the slot until readable; real retire-project --force
        allows --discard and records proposed_mode."""
        if os.geteuid() == 0:
            self.skipTest('chmod 0000 EACCES requires non-root user')
        with tempfile.TemporaryDirectory() as td:
            root, projs = init_deployment(td, review_writes=True, projects=('other',))
            TestReviewCiGateR6._seed_live_pending_slot(root, projs['other'], 'other', finalizing=False)
            gate_path = projs['other'] / admin.CI_GATE_FILE
            mode_before = gate_path.stat().st_mode
            os.chmod(gate_path, 0)
            try:
                with self.assertRaisesRegex(ValueError, r'cannot tell|live|unreadable|read'):
                    admin.ci_gate_resolve_pending(root, 'other', OPERATOR, discard=True, reason='eacces discard')
                store_mid = json.loads((root / admin.CI_GATE_AUDIT_FILE).read_text(encoding='utf-8'))
                self.assertIn('other', store_mid['pending'], 'm1 bug: --discard dropped mode-000 live slot!')
            finally:
                os.chmod(gate_path, mode_before)
            out = admin.ci_gate_resolve_pending(root, 'other', OPERATOR, discard=False)
            self.assertEqual(out['resolution'], 'committed')

    def test_s1_kill_posix_z_mutants_z04_z19_z29_z30(self):
        """s1-surviving-mutants (POSIX):
        - Z04: resolve-pending commit MUST fsync project dir BEFORE Phase 3a write;
        - Z19: resolve-pending acquires project lock BEFORE deployment lock (runtime race vs interface-like holder);
        - Z29: own finalizing retry MUST fsync project dir, audit file, and root dir BEFORE cleanup write;
        - Z30: foreign finalizing cleanup MUST fsync foreign project dir BEFORE cleanup write."""
        import contextlib
        import errno
        import fcntl
        import io
        import threading
        import time
        from unittest.mock import patch

        # Z04: resolve-pending commit fsync trace
        with tempfile.TemporaryDirectory() as td:
            root, projs = init_deployment(td, review_writes=True, projects=('other',))
            TestReviewCiGateR6._seed_live_pending_slot(root, projs['other'], 'other', finalizing=False)
            events = []
            real_fsync_dir = admin._fsync_dir
            real_apw = admin.atomic_private_write

            def trace_dir(d):
                if Path(d).resolve() == projs['other'].resolve():
                    events.append('other-dir-fsync')
                return real_fsync_dir(d)

            def trace_apw(path, text):
                if Path(path).name == admin.CI_GATE_AUDIT_FILE:
                    events.append('audit-write')
                return real_apw(path, text)

            with patch.object(admin, '_fsync_dir', side_effect=trace_dir), \
                    patch.object(admin, 'atomic_private_write', side_effect=trace_apw):
                admin.ci_gate_resolve_pending(root, 'other', OPERATOR, discard=False)
            self.assertIn('other-dir-fsync', events, f'Z04 bug: resolve-pending skipped project-dir fsync: {events}')
            self.assertLess(events.index('other-dir-fsync'), events.index('audit-write'),
                            f'Z04 bug: project-dir fsync did not precede audit write: {events}')

        # Z19: runtime lock-order race on resolve-pending against interface-like holder (project -> deployment)
        with tempfile.TemporaryDirectory() as td:
            root, projs = init_deployment(td, review_writes=True, projects=('other',))
            TestReviewCiGateR6._seed_live_pending_slot(root, projs['other'], 'other', finalizing=False)
            have_project = threading.Event()
            holder_out = {}

            def interface_like_holder():
                with (projs['other'] / '.coordination.lock').open('a') as h:
                    fcntl.flock(h, fcntl.LOCK_EX)
                    have_project.set()
                    time.sleep(0.35)
                    with admin.deployment_config_lock(root):
                        holder_out['ok'] = True

            th = threading.Thread(target=interface_like_holder, daemon=True)
            th.start()
            self.assertTrue(have_project.wait(timeout=5))
            t0 = time.monotonic()
            out = admin.ci_gate_resolve_pending(root, 'other', OPERATOR, discard=False)
            elapsed = time.monotonic() - t0
            th.join(timeout=10)
            self.assertTrue(holder_out.get('ok'))
            self.assertEqual(out['resolution'], 'committed')
            self.assertLess(elapsed, 4.0, f'Z19 bug: resolve-pending lock inversion stall ({elapsed:.2f}s)!')

        # Z29: own retry of finalizing slot MUST run all 3 fsyncs (pdir, audit_path, root) BEFORE cleanup write
        with tempfile.TemporaryDirectory() as td:
            root, projs = init_deployment(td, review_writes=True, projects=('other',))
            TestReviewCiGateR6._seed_live_pending_slot(root, projs['other'], 'other', finalizing=True)
            events = []
            real_fsync_dir = admin._fsync_dir
            real_fsync_file = admin._fsync_file
            real_apw = admin.atomic_private_write

            def trace_dir(d):
                if Path(d).resolve() == projs['other'].resolve():
                    events.append('pdir-fsync')
                elif Path(d).resolve() == root.resolve():
                    events.append('root-fsync')
                return real_fsync_dir(d)

            def trace_file(p):
                if Path(p).name == admin.CI_GATE_AUDIT_FILE:
                    events.append('audit-file-fsync')
                return real_fsync_file(p)

            def trace_apw(path, text):
                if Path(path).name == admin.CI_GATE_AUDIT_FILE:
                    events.append('audit-cleanup-write')
                return real_apw(path, text)

            with patch.object(admin, '_fsync_dir', side_effect=trace_dir), \
                    patch.object(admin, '_fsync_file', side_effect=trace_file), \
                    patch.object(admin, 'atomic_private_write', side_effect=trace_apw):
                admin.ci_gate_set(root, 'other', 'off', OPERATOR)

            self.assertIn('audit-cleanup-write', events, f'Z29: missing cleanup write: {events}')
            w_idx = events.index('audit-cleanup-write')
            self.assertIn('pdir-fsync', events[:w_idx], f'Z29 bug: own finalizing retry skipped pdir fsync: {events}')
            self.assertIn('audit-file-fsync', events[:w_idx], f'Z29 bug: own finalizing retry skipped audit fsync: {events}')
            self.assertIn('root-fsync', events[:w_idx], f'Z29 bug: own finalizing retry skipped root fsync: {events}')

        # Z30: foreign finalizing cleanup MUST fsync foreign project dir BEFORE cleanup write (and keep pending on EIO)
        with tempfile.TemporaryDirectory() as td:
            root, projs = init_deployment(td, review_writes=True, projects=('proj', 'other'))
            TestReviewCiGateR6._seed_live_pending_slot(root, projs['other'], 'other', finalizing=True)
            events = []
            real_fsync_dir = admin._fsync_dir
            real_apw = admin.atomic_private_write

            def fail_other_dir_sync(d):
                if Path(d).resolve() == projs['other'].resolve():
                    events.append('other-dir-fsync-eio')
                    raise OSError(errno.EIO, 'simulated EIO on foreign finalizing pdir fsync')
                return real_fsync_dir(d)

            err_buf = io.StringIO()
            with patch.object(admin, '_fsync_dir', side_effect=fail_other_dir_sync), \
                    contextlib.redirect_stderr(err_buf):
                admin.ci_gate_set(
                    root, 'proj', 'required', OPERATOR,
                    repository=REPO_SLUG, workflow='Tests', required_jobs=[REQUIRED_JOBS[0]],
                )
            self.assertIn('other-dir-fsync-eio', events, 'Z30 bug: foreign finalizing cleanup skipped other_pdir fsync!')
            store_mid = json.loads((root / admin.CI_GATE_AUDIT_FILE).read_text(encoding='utf-8'))
            self.assertIn('other', store_mid['pending'], 'Z30 bug: foreign finalizing dropped despite other_pdir fsync EIO!')

            # Now let other_pdir fsync succeed and verify it precedes cleanup write
            events.clear()

            def trace_dir_ok(d):
                if Path(d).resolve() == projs['other'].resolve():
                    events.append('other-dir-fsync')
                return real_fsync_dir(d)

            def trace_apw_ok(path, text):
                if Path(path).name == admin.CI_GATE_AUDIT_FILE:
                    events.append('audit-write')
                return real_apw(path, text)

            with patch.object(admin, '_fsync_dir', side_effect=trace_dir_ok), \
                    patch.object(admin, 'atomic_private_write', side_effect=trace_apw_ok):
                admin.ci_gate_set(root, 'proj', 'off', OPERATOR)
            self.assertIn('other-dir-fsync', events)
            self.assertLess(events.index('other-dir-fsync'), events.index('audit-write'),
                            f'Z30 bug: foreign finalizing dir fsync did not precede cleanup write: {events}')


class TestReviewCiGateR7(unittest.TestCase):
    """Fail-first cross-platform tests for kittrial-5bb.680 r7:
    - d1-receipt-consumed-early (inv-a): receipt survives acknowledgement root-dir sync failure
      AND transient policy-read EIO while matching, so directed retry never appends a duplicate;
    - d1-receipt-bind-operation (inv-a/inv-d): receipt binds (project, actor, at, proposed_doc);
      another operator's identical set writes its own entry instead of consuming the receipt;
    - d3-inode-change-is-read-error (inv-b): inode change while opening .ci-gate.json (real
      regular_file.open_regular and ValueError('... changed while opening')) classifies as
      read_error (NOT damaged) and refuses --discard preserving the slot;
    - s1-receipt-and-marker-tests: kills R6D1e, R6D1f, R6D1c, R6D1d;
    - s1-reservation-and-c7-tests: kills R6D2b, R6D2f, R6D2h, Z17i, Z22i;
    - ci-windows-red: verifies in-process run_admin_cli('ci-gate', 'migrate-audit')."""

    @staticmethod
    def _seed_reconciled_receipt_via_foreign_set(td, projects=('proja', 'projb')):
        """Create a real reconciled receipt for `projb` (required transition by OPERATOR)
        by failing projb's Phase-2 project-dir sync and letting proja's set finalize it."""
        import errno
        from unittest.mock import patch
        root, projs = init_deployment(td, review_writes=True, projects=projects)
        real_sync = admin._fsync_dir

        def fail_b_pdir(path):
            if Path(path).resolve() == projs['projb'].resolve():
                raise OSError(errno.EIO, 'interrupted project sync')
            return real_sync(path)

        with patch.object(admin, '_fsync_dir', side_effect=fail_b_pdir):
            try:
                admin.ci_gate_set(
                    root, 'projb', 'required', OPERATOR,
                    repository=REPO_SLUG, workflow='Build', required_jobs=['unit'],
                )
            except ValueError:
                pass
        admin.ci_gate_set(
            root, 'proja', 'required', OPERATOR,
            repository=REPO_SLUG, workflow='Build', required_jobs=['unit'],
        )
        return root, projs

    def test_d1_receipt_preserved_on_ack_sync_failure_and_indeterminate_read(self):
        """d1-receipt-consumed-early (inv-a):
        (1) Codexrev surface.py exact fault: fail ONLY the post-delete root-dir sync when clearing
            B's receipt -> command reports failure, receipt MUST remain present on disk, and the
            directed retry MUST record [('off', 'required')] (NOT append ('required', 'required'));
        (2) Unconditional root-dir sync EIO and project-dir sync EIO on B's retry MUST also
            preserve the receipt so retry records once;
        (3) Codexrev own_retry.py exact fault: one transient EIO reading B's .ci-gate.json while
            matching the receipt MUST return an error WITHOUT removing the receipt, and the next
            retry MUST record [('off', 'required')] once."""
        import errno
        import regular_file
        from unittest.mock import patch

        def set_b(root):
            return admin.ci_gate_set(
                root, 'projb', 'required', OPERATOR,
                repository=REPO_SLUG, workflow='Build', required_jobs=['unit'],
            )

        def raw_store(root):
            return json.loads((root / admin.CI_GATE_AUDIT_FILE).read_bytes())

        # (1) Exact surface.py fault: fail _fsync_dir(root) when 'projb' is absent from reconciled
        with tempfile.TemporaryDirectory() as td:
            root, projs = self._seed_reconciled_receipt_via_foreign_set(td)
            self.assertIn('projb', raw_store(root).get('reconciled', {}))
            real_sync = admin._fsync_dir

            def fail_ack_sync(path):
                if Path(path).resolve() == root.resolve() and 'projb' not in raw_store(root).get('reconciled', {}):
                    raise OSError(errno.EIO, 'receipt acknowledgement sync failed')
                return real_sync(path)

            with patch.object(admin, '_fsync_dir', side_effect=fail_ack_sync):
                with self.assertRaisesRegex(ValueError, r'rerun to reconcile'):
                    set_b(root)

            self.assertIn(
                'projb', raw_store(root).get('reconciled', {}),
                'd1-receipt-consumed-early bug: receipt was lost when acknowledgement sync failed!',
            )
            set_b(root)
            hist = [(e['previous_mode'], e['mode']) for e in admin.ci_gate_audit_history(root, 'projb')]
            self.assertEqual(hist, [('off', 'required')],
                             f'd1-receipt-consumed-early bug: directed retry duplicated transition: {hist}')
            self.assertNotIn('projb', raw_store(root).get('reconciled', {}))

        # (2) Unconditional root-dir sync EIO on B's retry -> fails BEFORE deleting receipt;
        #     also project-dir sync EIO on B's retry -> fails BEFORE deleting receipt.
        for target_kind in ('root', 'pdir'):
            with self.subTest(sync_fault=target_kind), tempfile.TemporaryDirectory() as td:
                root, projs = self._seed_reconciled_receipt_via_foreign_set(td)
                real_sync = admin._fsync_dir
                target = root if target_kind == 'root' else projs['projb']
                writes_seen = []
                real_apw = admin.atomic_private_write

                def trace_apw(path, text):
                    if Path(path).name == admin.CI_GATE_AUDIT_FILE:
                        writes_seen.append(path)
                    return real_apw(path, text)

                def fail_target_sync(path):
                    if Path(path).resolve() == target.resolve():
                        raise OSError(errno.EIO, f'{target_kind} sync failed')
                    return real_sync(path)

                with patch.object(admin, '_fsync_dir', side_effect=fail_target_sync), \
                        patch.object(admin, 'atomic_private_write', side_effect=trace_apw):
                    with self.assertRaisesRegex(ValueError, r'rerun to reconcile'):
                        set_b(root)

                self.assertEqual(writes_seen, [],
                                 f'd1 bug: audit store was rewritten before pre-delete {target_kind} sync!')
                self.assertIn('projb', raw_store(root).get('reconciled', {}))
                set_b(root)
                hist = [(e['previous_mode'], e['mode']) for e in admin.ci_gate_audit_history(root, 'projb')]
                self.assertEqual(hist, [('off', 'required')])
                self.assertNotIn('projb', raw_store(root).get('reconciled', {}))

        # (3) Exact own_retry.py fault: one transient policy-read EIO while matching receipt
        with tempfile.TemporaryDirectory() as td:
            root, projs = self._seed_reconciled_receipt_via_foreign_set(td)
            self.assertIn('projb', raw_store(root).get('reconciled', {}))
            real_read = regular_file.read_regular_text
            once = [True]

            def one_read_fault(path, *args, **kwargs):
                if Path(path).resolve() == (projs['projb'] / admin.CI_GATE_FILE).resolve() and once[0]:
                    once[0] = False
                    raise OSError(errno.EIO, 'one temporary read error')
                return real_read(path, *args, **kwargs)

            with patch.object(regular_file, 'read_regular_text', side_effect=one_read_fault):
                with self.assertRaisesRegex(ValueError, r'cannot read|storage|retry|reconcile'):
                    set_b(root)

            self.assertFalse(once[0], 'transient read fault was not exercised')
            self.assertIn(
                'projb', raw_store(root).get('reconciled', {}),
                'd1-receipt-consumed-early bug: transient read error removed the receipt!',
            )
            hist_mid = [(e['previous_mode'], e['mode']) for e in admin.ci_gate_audit_history(root, 'projb')]
            self.assertEqual(hist_mid, [('off', 'required')],
                             f'd1-receipt-consumed-early bug: transient read error appended duplicate: {hist_mid}')

            # Once storage recovers, directed retry consumes the receipt cleanly with no duplicate
            set_b(root)
            hist_after = [(e['previous_mode'], e['mode']) for e in admin.ci_gate_audit_history(root, 'projb')]
            self.assertEqual(hist_after, [('off', 'required')])
            self.assertNotIn('projb', raw_store(root).get('reconciled', {}))

    def test_d1_receipt_bound_to_operator_and_operation_identity(self):
        """d1-receipt-bind-operation (inv-a/inv-d):
        (1) Reconciled receipt stores original entry's actor and at matching proposed_doc;
        (2) Another operator's identical set MUST NOT consume the orphaned receipt: it writes
            its own history entry and updates set_by to the second operator;
        (3) The original operator's identical retry consumes its own receipt once, and a second
            identical set by the same operator appends;
        (4) Receipts missing actor/at or disagreeing with proposed_doc are rejected as damage."""
        op2 = 'operator-two'

        # (1) & (2) Orphaned receipt from OPERATOR + identical set by op2 -> op2 writes its own entry
        with tempfile.TemporaryDirectory() as td:
            root, projs = self._seed_reconciled_receipt_via_foreign_set(td)
            dep_path = root / 'deployment.private.json'
            cfg = json.loads(dep_path.read_text(encoding='utf-8'))
            cfg['operators'] = [OPERATOR, op2]
            dep_path.write_text(json.dumps(cfg), encoding='utf-8')

            store = json.loads((root / admin.CI_GATE_AUDIT_FILE).read_text(encoding='utf-8'))
            rec = store['reconciled']['projb']
            self.assertEqual(rec.get('actor'), OPERATOR, f'receipt missing original actor: {rec}')
            self.assertEqual(rec.get('at'), rec['proposed_doc']['set_at'],
                             f'receipt missing/mismatched original at: {rec}')
            self.assertEqual(rec.get('actor'), rec['proposed_doc']['set_by'])

            out = admin.ci_gate_set(
                root, 'projb', 'required', op2,
                repository=REPO_SLUG, workflow='Build', required_jobs=['unit'],
            )
            self.assertEqual(out['set_by'], op2,
                             f'd1-receipt-bind-operation bug: op2 consumed OPERATOR receipt: {out}')
            self.assertEqual(admin.ci_gate_config(projs['projb'])['set_by'], op2)
            hist = [(e['actor'], e['previous_mode'], e['mode'])
                    for e in admin.ci_gate_audit_history(root, 'projb')]
            self.assertEqual(
                hist, [(OPERATOR, 'off', 'required'), (op2, 'required', 'required')],
                f'd1-receipt-bind-operation bug: op2 identical set was swallowed: {hist}',
            )
            store_after = json.loads((root / admin.CI_GATE_AUDIT_FILE).read_text(encoding='utf-8'))
            self.assertNotIn('projb', store_after.get('reconciled', {}))

        # (3) Original operator's identical retry consumes its receipt once; next repeat appends
        with tempfile.TemporaryDirectory() as td:
            root, projs = self._seed_reconciled_receipt_via_foreign_set(td)
            out1 = admin.ci_gate_set(
                root, 'projb', 'required', OPERATOR,
                repository=REPO_SLUG, workflow='Build', required_jobs=['unit'],
            )
            self.assertEqual(out1['set_by'], OPERATOR)
            hist1 = [(e['actor'], e['previous_mode'], e['mode'])
                     for e in admin.ci_gate_audit_history(root, 'projb')]
            self.assertEqual(hist1, [(OPERATOR, 'off', 'required')])
            # Second intentional repeat appends
            admin.ci_gate_set(
                root, 'projb', 'required', OPERATOR,
                repository=REPO_SLUG, workflow='Build', required_jobs=['unit'],
            )
            hist2 = [(e['actor'], e['previous_mode'], e['mode'])
                     for e in admin.ci_gate_audit_history(root, 'projb')]
            self.assertEqual(hist2, [(OPERATOR, 'off', 'required'), (OPERATOR, 'required', 'required')])

        # (4) Reader validation rejects half-formed/extra-key receipts or cross-field mismatch
        #     (valid r6 {project, proposed_doc} receipts are upgraded per receipt-shape-damages-store)
        with tempfile.TemporaryDirectory() as td:
            root, projs = self._seed_reconciled_receipt_via_foreign_set(td)
            audit_path = root / admin.CI_GATE_AUDIT_FILE
            good_store = json.loads(audit_path.read_text(encoding='utf-8'))
            for label, mutator in (
                ('missing at only', lambda r: {'project': r['project'], 'actor': r['actor'],
                                               'proposed_doc': r['proposed_doc']}),
                ('extra key', lambda r: dict(r, extra='unexpected')),
                ('actor mismatch', lambda r: dict(r, actor=op2)),
                ('at mismatch', lambda r: dict(r, at='2020-01-01T00:00:00Z')),
            ):
                bad = json.loads(json.dumps(good_store))
                bad['reconciled']['projb'] = mutator(bad['reconciled']['projb'])
                audit_path.write_text(json.dumps(bad), encoding='utf-8')
                _, _, _, _, damage, read_error, _ = admin._ci_gate_audit_store_read_full(root)
                self.assertIsNotNone(damage, f'reader accepted invalid receipt ({label})')
                self.assertIsNone(read_error)

    def test_d3_inode_change_while_opening_classified_as_read_error_and_preserves_slot(self):
        """d3-inode-change-is-read-error (inv-b):
        An inode/device change while opening .ci-gate.json (regular_file.py:28-29) MUST classify
        as read_error (NOT confirmed damage) and refuse resolve-pending --discard preserving the
        pending slot. Verified alongside absent, valid, malformed, missing-dir, symlink-dir, EIO,
        and audit-store read."""
        import errno
        import regular_file
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as td:
            root, projs = init_deployment(td, review_writes=True, projects=('projb',))
            pdir = projs['projb']
            policy = pdir / admin.CI_GATE_FILE

            # Fixture table: absent, missing-dir, symlink-dir (POSIX), malformed, valid, EIO, inode change
            self.assertEqual(admin._ci_gate_config_inspect(pdir)[1], 'ok')
            self.assertEqual(admin._ci_gate_config_inspect(pdir.parent / 'uncreated')[1], 'missing_dir')
            if os.name == 'posix':
                link = pdir.parent / 'link-projb'
                link.symlink_to(pdir, target_is_directory=True)
                self.assertEqual(admin._ci_gate_config_inspect(link)[1], 'symlink_dir')
            policy.write_text('{}', encoding='utf-8')
            self.assertEqual(admin._ci_gate_config_inspect(pdir)[1], 'damaged')
            policy.unlink()

            TestReviewCiGateR6._seed_live_pending_slot(root, pdir, 'projb', finalizing=False)
            self.assertEqual(admin._ci_gate_config_inspect(pdir)[1], 'ok')

            with patch.object(regular_file, 'read_regular_text', side_effect=OSError(errno.EIO, 'read error')):
                self.assertEqual(admin._ci_gate_config_inspect(pdir)[1], 'read_error')

            # (a) Exact codexrev inspect_check.py fixture: ValueError('policy changed while opening')
            real_read = regular_file.read_regular_text

            def changed_policy_read(path, *args, **kwargs):
                if Path(path).resolve() == policy.resolve():
                    raise ValueError('policy changed while opening')
                return real_read(path, *args, **kwargs)

            with patch.object(regular_file, 'read_regular_text', side_effect=changed_policy_read):
                doc, state = admin._ci_gate_config_inspect(pdir)
                self.assertEqual(state, 'read_error',
                                 f'd3 bug: changed-while-opening classified as {state!r} instead of read_error')
                self.assertEqual(doc['mode'], 'damaged')
                with self.assertRaisesRegex(ValueError, r'cannot tell whether the transition is live'):
                    admin.ci_gate_resolve_pending(
                        root, 'projb', OPERATOR, discard=True, reason='inode race must not discard',
                    )
            store = json.loads((root / admin.CI_GATE_AUDIT_FILE).read_text(encoding='utf-8'))
            self.assertIn('projb', store['pending'], 'd3 bug: --discard dropped slot on inode change!')

            # (b) Real regular_file.open_regular inode change at regular_file.py:28-29 via os.fstat
            real_fstat = os.fstat
            policy_ino = os.lstat(policy).st_ino
            audit_ino = os.lstat(root / admin.CI_GATE_AUDIT_FILE).st_ino

            def changed_ino_fstat(target_ino):
                def _wrap(fd):
                    st = real_fstat(fd)
                    if st.st_ino == target_ino:
                        vals = list(st)
                        vals[1] = st.st_ino + 1  # st_ino mismatch vs os.lstat(path)
                        return os.stat_result(vals)
                    return st
                return _wrap

            with patch.object(regular_file.os, 'fstat', side_effect=changed_ino_fstat(policy_ino)):
                doc_real, state_real = admin._ci_gate_config_inspect(pdir)
                self.assertEqual(state_real, 'read_error',
                                 f'd3 bug: real open_regular inode change classified as {state_real!r}')
                self.assertEqual(doc_real['mode'], 'damaged')
                with self.assertRaisesRegex(ValueError, r'cannot tell whether the transition is live'):
                    admin.ci_gate_resolve_pending(
                        root, 'projb', OPERATOR, discard=True, reason='real inode change',
                    )

            with patch.object(regular_file.os, 'fstat', side_effect=changed_ino_fstat(audit_ino)):
                # Audit store read must ALSO treat inode change as read_error (NOT confirmed damage)
                _, _, _, _, audit_damage, audit_read_err, _ = admin._ci_gate_audit_store_read_full(root)
                self.assertIsNone(audit_damage,
                                  f'd3 bug: audit store inode change classified as confirmed damage: {audit_damage}')
                self.assertIsNotNone(audit_read_err)

            store_after = json.loads((root / admin.CI_GATE_AUDIT_FILE).read_text(encoding='utf-8'))
            self.assertIn('projb', store_after['pending'])

            # Once transient inode change clears, resolve-pending commits cleanly
            out = admin.ci_gate_resolve_pending(root, 'projb', OPERATOR, discard=False)
            self.assertEqual(out['resolution'], 'committed')

    def test_s1_receipt_safety_checks_and_resolve_pending_receipts(self):
        """s1-receipt-and-marker-tests (inv-a): kills opusrev r6 survivors R6D1e, R6D1f, R6D1c, R6D1d."""
        op2 = 'operator-two'

        def setup_with_off_receipt(td):
            root, projs = init_deployment(td, review_writes=True, projects=('proj', 'other'))
            dep_path = root / 'deployment.private.json'
            cfg = json.loads(dep_path.read_text(encoding='utf-8'))
            cfg['operators'] = [OPERATOR, op2]
            dep_path.write_text(json.dumps(cfg), encoding='utf-8')
            TestReviewCiGateR6._seed_live_pending_slot(root, projs['other'], 'other', finalizing=True)
            # Foreign set on proj cleans other's finalizing slot and records a receipt for other -> off
            admin.ci_gate_set(
                root, 'proj', 'required', OPERATOR,
                repository=REPO_SLUG, workflow='Tests', required_jobs=[REQUIRED_JOBS[0]],
            )
            store = json.loads((root / admin.CI_GATE_AUDIT_FILE).read_text(encoding='utf-8'))
            self.assertIn('other', store.get('reconciled', {}))
            return root, projs

        # R6D1e: receipt for 'off' + out-of-band valid 'required' policy, then identical set 'off' -> MUST write
        with tempfile.TemporaryDirectory() as td:
            root, projs = setup_with_off_receipt(td)
            oob_doc = {
                'schema_version': 1, 'mode': 'required', 'repository': REPO_SLUG,
                'workflow': 'Tests', 'required_jobs': [REQUIRED_JOBS[0]],
                'set_by': 'restored-by-hand', 'set_at': '2026-12-01T00:00:00Z',
            }
            (projs['other'] / admin.CI_GATE_FILE).write_text(
                json.dumps(oob_doc, indent=2, sort_keys=True) + '\n', encoding='utf-8',
            )
            self.assertEqual(admin.ci_gate_config(projs['other'])['mode'], 'required')
            admin.ci_gate_set(root, 'other', 'off', OPERATOR)
            self.assertEqual(admin.ci_gate_config(projs['other'])['mode'], 'off',
                             'R6D1e bug: stale receipt swallowed set after out-of-band policy change!')
            hist = [(e['previous_mode'], e['mode']) for e in admin.ci_gate_audit_history(root, 'other')]
            self.assertEqual(hist[-1], ('required', 'off'))
            self.assertEqual(len(hist), 3)

        # R6D1f: receipt for 'off' + different set ('required') -> MUST write
        with tempfile.TemporaryDirectory() as td:
            root, projs = setup_with_off_receipt(td)
            admin.ci_gate_set(
                root, 'other', 'required', OPERATOR,
                repository=REPO_SLUG, workflow='Tests', required_jobs=[REQUIRED_JOBS[0]],
            )
            self.assertEqual(admin.ci_gate_config(projs['other'])['mode'], 'required',
                             'R6D1f bug: receipt for off swallowed a different set (required)!')
            hist = [(e['previous_mode'], e['mode']) for e in admin.ci_gate_audit_history(root, 'other')]
            self.assertEqual(hist[-1], ('off', 'required'))
            self.assertEqual(len(hist), 3)

        # R6D1c (commit) and R6D1d (finalize): resolve-pending then original operator's identical retry -> once
        for finalizing, label in ((False, 'commit-R6D1c'), (True, 'finalize-R6D1d')):
            with self.subTest(path=label), tempfile.TemporaryDirectory() as td:
                root, projs = init_deployment(td, review_writes=True, projects=('other',))
                dep_path = root / 'deployment.private.json'
                cfg = json.loads(dep_path.read_text(encoding='utf-8'))
                cfg['operators'] = [OPERATOR, op2]
                dep_path.write_text(json.dumps(cfg), encoding='utf-8')
                TestReviewCiGateR6._seed_live_pending_slot(root, projs['other'], 'other', finalizing=finalizing)

                out = admin.ci_gate_resolve_pending(root, 'other', op2, discard=False)
                self.assertEqual(out['resolution'], 'finalized' if finalizing else 'committed')
                store_mid = json.loads((root / admin.CI_GATE_AUDIT_FILE).read_text(encoding='utf-8'))
                self.assertIn('other', store_mid.get('reconciled', {}),
                              f'{label}: resolve-pending failed to record retry receipt!')

                # Original operator retries identically -> MUST NOT append an extra off->off
                admin.ci_gate_set(root, 'other', 'off', OPERATOR)
                hist = [(e['previous_mode'], e['mode']) for e in admin.ci_gate_audit_history(root, 'other')]
                self.assertEqual(hist, [('off', 'required'), ('required', 'off')],
                                 f'{label}: original retry duplicated transition after resolve-pending: {hist}')
                store_after = json.loads((root / admin.CI_GATE_AUDIT_FILE).read_text(encoding='utf-8'))
                self.assertNotIn('other', store_after.get('reconciled', {}))

    def test_s1_reservation_marker_boundary_broken_store_and_callee_closed_c7(self):
        """s1-reservation-and-c7-tests (inv-a/inv-b/inv-d): kills opusrev r6 survivors
        R6D2b (reservation boundary with finalizing marker), R6D2f (foreign loop on broken pre-r6
        finalizing marker), R6D2h (resolve-pending on broken pre-r6 finalizing marker), and
        Z17i/Z22i (callee-closed c7 lock-order scan)."""
        from unittest.mock import patch

        # R6D2b: exact boundary cap where [entry] + plain pending fits, but [entry] + finalizing marker does NOT
        with tempfile.TemporaryDirectory() as td:
            root, projs = init_deployment(td, review_writes=True, projects=('proj',))
            sample_doc = {
                'schema_version': 1, 'mode': 'required', 'repository': REPO_SLUG,
                'workflow': 'Tests', 'required_jobs': [REQUIRED_JOBS[0]],
                'set_by': OPERATOR, 'set_at': '2026-12-10T00:00:00Z',
            }
            sample_entry = {
                'at': sample_doc['set_at'], 'actor': OPERATOR, 'project': 'proj',
                'previous_mode': 'off', 'mode': 'required', 'repository': REPO_SLUG,
                'workflow': 'Tests', 'required_jobs': [REQUIRED_JOBS[0]],
            }
            plain_bytes = len(json.dumps({
                'schema_version': 1, 'entries': [sample_entry],
                'pending': {'proj': {'project': 'proj', 'proposed_doc': sample_doc, 'entry': sample_entry}},
            }, ensure_ascii=False).encode('utf-8'))
            finalizing_bytes = len(json.dumps({
                'schema_version': 1, 'entries': [sample_entry],
                'pending': {'proj': {'project': 'proj', 'proposed_doc': sample_doc,
                                     'entry': sample_entry, 'finalizing': True}},
            }, ensure_ascii=False).encode('utf-8'))
            boundary_cap = plain_bytes + 4
            self.assertGreaterEqual(boundary_cap, plain_bytes)
            self.assertLess(boundary_cap, finalizing_bytes)

            with patch.object(admin, 'CI_GATE_AUDIT_MAX_BYTES', boundary_cap):
                with self.assertRaisesRegex(ValueError, r'byte|limit|fit|room'):
                    admin.ci_gate_set(
                        root, 'proj', 'required', OPERATOR,
                        repository=REPO_SLUG, workflow='Tests', required_jobs=[REQUIRED_JOBS[0]],
                    )
            self.assertEqual(admin.ci_gate_config(projs['proj'])['mode'], 'off',
                             'R6D2b bug: .ci-gate.json published before refusing at finalizing-marker boundary!')
            self.assertFalse((root / admin.CI_GATE_AUDIT_FILE).exists(),
                             'R6D2b bug: audit store written despite finalizing-marker boundary refusal!')

        # R6D2f & R6D2h: pre-r6 finalizing marker whose entry was trimmed away from `entries`
        op2 = 'operator-two'
        for path_kind in ('foreign-set-R6D2f', 'resolve-pending-R6D2h'):
            with self.subTest(path=path_kind), tempfile.TemporaryDirectory() as td:
                root, projs = init_deployment(td, review_writes=True, projects=('proj', 'other'))
                dep_path = root / 'deployment.private.json'
                cfg = json.loads(dep_path.read_text(encoding='utf-8'))
                cfg['operators'] = [OPERATOR, op2]
                dep_path.write_text(json.dumps(cfg), encoding='utf-8')
                _, off_entry = TestReviewCiGateR6._seed_live_pending_slot(
                    root, projs['other'], 'other', finalizing=True,
                )
                # Remove the committed entry while keeping finalizing=True (pre-r6 trimmed store)
                audit_path = root / admin.CI_GATE_AUDIT_FILE
                broken = json.loads(audit_path.read_text(encoding='utf-8'))
                broken['entries'] = [e for e in broken['entries'] if e != off_entry]
                audit_path.write_text(json.dumps(broken), encoding='utf-8')

                if path_kind == 'foreign-set-R6D2f':
                    admin.ci_gate_set(
                        root, 'proj', 'required', OPERATOR,
                        repository=REPO_SLUG, workflow='Tests', required_jobs=[REQUIRED_JOBS[0]],
                    )
                else:
                    out = admin.ci_gate_resolve_pending(root, 'other', op2, discard=False)
                    self.assertEqual(out['resolution'], 'committed')

                raw_after = json.loads(audit_path.read_text(encoding='utf-8'))
                self.assertNotIn('other', raw_after.get('pending', {}))
                other_stored = [(e['previous_mode'], e['mode'])
                                for e in raw_after['entries'] if e.get('project') == 'other']
                self.assertEqual(
                    other_stored, [('off', 'required'), ('required', 'off')],
                    f'{path_kind} bug: finalizing marker dropped without committing missing entry: {other_stored}',
                )

        # Z17i & Z22i (cross-platform): callee-closed c7 scan over all top-level *.py modules
        self.assertEqual(_find_inverted_lock_sites(ROOT), [])
        synthetic_wrapper = (
            'import contextlib\n'
            '@contextlib.contextmanager\n'
            'def _indirect_project_lock(pdir, project=None):\n'
            '    with _project_coordination_lock(pdir, project=project):\n'
            '        yield\n'
            'def bad_writer(root, path, project):\n'
            '    with deployment_config_lock(root), _indirect_project_lock(path, project=project):\n'
            '        pass\n'
        )
        synthetic_hits = _find_inverted_lock_sites(ROOT, extra_sources={'_synthetic_inv': synthetic_wrapper})
        self.assertEqual(synthetic_hits, ['_synthetic_inv.py:7'],
                         f'callee-closed c7 scan failed to detect wrapper inversion: {synthetic_hits}')

    def test_ci_windows_inprocess_cli_migrate_audit(self):
        """ci-windows-red: verify the in-process admin.main() + root_path patch codepath used on
        Windows by run_admin_cli(root, 'ci-gate', 'migrate-audit')."""
        with tempfile.TemporaryDirectory() as td:
            root, projs = init_deployment(td, review_writes=True, projects=('proj',))
            dep_path = root / 'deployment.private.json'
            cfg = json.loads(dep_path.read_text(encoding='utf-8'))
            entries = TestReviewCiGateR5._make_legacy_entries(
                200, project='proj', pad_len=45, jobs_per_entry=28, pad_char='\u00e9',
            )
            cfg[admin.CI_GATE_AUDIT_KEY] = entries
            cfg['ci_gate_audit_damaged_20261208T100000Z'] = entries + [{'bad': True}]
            dep_path.write_text(json.dumps(cfg), encoding='utf-8')
            self.assertGreater(dep_path.stat().st_size, 2 * admin.BOUND_KEYS_ONLY_MAX_BYTES)

            proc = run_admin_cli(root, 'ci-gate', 'migrate-audit', force_inprocess=True)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            dep_after = json.loads(dep_path.read_text(encoding='utf-8'))
            self.assertEqual([k for k in dep_after if k.startswith('ci_gate_audit')], [])
            self.assertEqual(len(list(root.glob(f'{admin.CI_GATE_AUDIT_FILE}.legacy-damaged*'))), 1)


class TestReviewCiGateR8(unittest.TestCase):
    """Fail-first cross-platform tests for kittrial-5bb.680 r8:
    - d1-early-ack-actor (inv-a): early returns from BOTH pending and finalizing states check
      the requesting actor; a different operator's identical set finalizes A's transition and
      records B's set as its own entry;
    - d1-rollback-failure-indeterminate (inv-a): when acknowledgement root-dir sync fails AND
      restoring the receipt also fails (write or rollback dir-sync), report outcome as
      INDETERMINATE directing the operator to inspect show/history before retrying (never
      'rerun to reconcile');
    - receipt-shape-damages-store (inv-a/inv-d): valid r6-shape receipts ({project, proposed_doc})
      upgrade from proposed_doc['set_by']/['set_at'] without classifying the store as damaged
      or archiving history."""

    def test_d1_early_ack_checks_actor_in_both_pending_and_finalizing_states(self):
        """d1-early-ack-actor (inv-a): test BOTH pending (live match) and finalizing states on
        the same project with two operators (OPERATOR and operator-two)."""
        op2 = 'operator-two'

        for finalizing, label in ((False, 'pending'), (True, 'finalizing')):
            # (1) Different operator runs an identical set -> finalizes OPERATOR, then records op2
            with self.subTest(state=label, case='different-operator'), tempfile.TemporaryDirectory() as td:
                root, projs = init_deployment(td, review_writes=True, projects=('projb',))
                dep_path = root / 'deployment.private.json'
                cfg = json.loads(dep_path.read_text(encoding='utf-8'))
                cfg['operators'] = [OPERATOR, op2]
                dep_path.write_text(json.dumps(cfg), encoding='utf-8')
                TestReviewCiGateR6._seed_live_pending_slot(root, projs['projb'], 'projb', finalizing=finalizing)

                out = admin.ci_gate_set(root, 'projb', 'off', op2)
                self.assertEqual(
                    out['set_by'], op2,
                    f'd1-early-ack-actor bug ({label}): op2 identical set returned {out["set_by"]!r}!',
                )
                self.assertEqual(admin.ci_gate_config(projs['projb'])['set_by'], op2)
                hist = [(e['actor'], e['previous_mode'], e['mode'])
                        for e in admin.ci_gate_audit_history(root, 'projb')]
                self.assertEqual(
                    hist,
                    [(OPERATOR, 'off', 'required'), (OPERATOR, 'required', 'off'), (op2, 'off', 'off')],
                    f'd1-early-ack-actor bug ({label}): op2 entry missing from audit: {hist}',
                )
                store = json.loads((root / admin.CI_GATE_AUDIT_FILE).read_text(encoding='utf-8'))
                self.assertEqual(store.get('pending', {}), {})

            # (2) Control: original operator retries identically -> early return with no duplicate
            with self.subTest(state=label, case='same-operator'), tempfile.TemporaryDirectory() as td:
                root, projs = init_deployment(td, review_writes=True, projects=('projb',))
                TestReviewCiGateR6._seed_live_pending_slot(root, projs['projb'], 'projb', finalizing=finalizing)

                out = admin.ci_gate_set(root, 'projb', 'off', OPERATOR)
                self.assertEqual(out['set_by'], OPERATOR)
                hist = [(e['actor'], e['previous_mode'], e['mode'])
                        for e in admin.ci_gate_audit_history(root, 'projb')]
                self.assertEqual(
                    hist, [(OPERATOR, 'off', 'required'), (OPERATOR, 'required', 'off')],
                    f'same-operator retry ({label}) unexpectedly duplicated: {hist}',
                )

    def test_d1_ack_sync_plus_rollback_write_double_fault_reports_indeterminate(self):
        """d1-rollback-failure-indeterminate (inv-a):
        (1) Double fault: ack root-dir sync fails AND rollback write restoring receipt fails ->
            MUST report outcome as indeterminate, direct operator to check show and history
            before retrying, and MUST NOT advise 'rerun to reconcile';
        (2) Double fault variant: ack root-dir sync fails AND rollback root-dir sync fails ->
            MUST also report outcome as indeterminate (not 'rerun to reconcile');
        (3) Control: single fault (ack root-dir sync fails, rollback succeeds) restores receipt
            and advises 'rerun to reconcile'."""
        import errno
        from unittest.mock import patch

        def set_b(root):
            return admin.ci_gate_set(
                root, 'projb', 'required', OPERATOR,
                repository=REPO_SLUG, workflow='Build', required_jobs=['unit'],
            )

        def raw_store(root):
            return json.loads((root / admin.CI_GATE_AUDIT_FILE).read_bytes())

        # (1) Ack sync fails AND rollback atomic_private_write fails
        with tempfile.TemporaryDirectory() as td:
            root, projs = TestReviewCiGateR7._seed_reconciled_receipt_via_foreign_set(td)
            self.assertIn('projb', raw_store(root).get('reconciled', {}))
            real_sync = admin._fsync_dir
            real_apw = admin.atomic_private_write
            ack_sync_failed = [False]

            def fail_ack_sync(path):
                if Path(path).resolve() == root.resolve() and 'projb' not in raw_store(root).get('reconciled', {}):
                    ack_sync_failed[0] = True
                    raise OSError(errno.EIO, 'ack root sync failed')
                return real_sync(path)

            def fail_rollback_write(path, text):
                if Path(path).name == admin.CI_GATE_AUDIT_FILE and ack_sync_failed[0]:
                    parsed = json.loads(text)
                    if 'projb' in parsed.get('reconciled', {}):
                        raise OSError(errno.EIO, 'rollback write failed')
                return real_apw(path, text)

            with patch.object(admin, '_fsync_dir', side_effect=fail_ack_sync), \
                    patch.object(admin, 'atomic_private_write', side_effect=fail_rollback_write):
                with self.assertRaises(ValueError) as ctx:
                    set_b(root)

            msg = str(ctx.exception)
            self.assertIn('indeterminate', msg.lower(),
                          f'd1-rollback-failure-indeterminate bug: expected indeterminate error, got: {msg}')
            self.assertIn('show', msg.lower())
            self.assertIn('history', msg.lower())
            self.assertNotIn('rerun to reconcile', msg.lower(),
                             f'd1-rollback-failure-indeterminate bug: still advised rerun to reconcile: {msg}')
            self.assertNotIn('projb', raw_store(root).get('reconciled', {}))

        # (2) Ack sync fails AND rollback root-dir sync also fails -> indeterminate
        with tempfile.TemporaryDirectory() as td:
            root, projs = TestReviewCiGateR7._seed_reconciled_receipt_via_foreign_set(td)
            real_sync = admin._fsync_dir
            root_sync_calls = [0]

            def fail_ack_and_rollback_sync(path):
                if Path(path).resolve() == root.resolve():
                    root_sync_calls[0] += 1
                    # 1 = pre-delete durability sync, 2 = post-delete ack sync, 3 = rollback dir sync
                    if root_sync_calls[0] >= 2:
                        raise OSError(errno.EIO, 'persistent root sync failure')
                return real_sync(path)

            with patch.object(admin, '_fsync_dir', side_effect=fail_ack_and_rollback_sync):
                with self.assertRaises(ValueError) as ctx:
                    set_b(root)

            msg = str(ctx.exception)
            self.assertIn('indeterminate', msg.lower(),
                          f'd1 rollback-sync fault must report indeterminate, got: {msg}')
            self.assertNotIn('rerun to reconcile', msg.lower())

        # (3) Single-fault control: ack sync fails, rollback write & sync succeed -> rerun to reconcile
        with tempfile.TemporaryDirectory() as td:
            root, projs = TestReviewCiGateR7._seed_reconciled_receipt_via_foreign_set(td)
            real_sync = admin._fsync_dir

            def fail_only_ack_sync(path):
                if Path(path).resolve() == root.resolve() and 'projb' not in raw_store(root).get('reconciled', {}):
                    raise OSError(errno.EIO, 'transient ack sync failure')
                return real_sync(path)

            with patch.object(admin, '_fsync_dir', side_effect=fail_only_ack_sync):
                with self.assertRaisesRegex(ValueError, r'rerun to reconcile'):
                    set_b(root)
            self.assertIn('projb', raw_store(root).get('reconciled', {}))
            set_b(root)
            hist = [(e['previous_mode'], e['mode']) for e in admin.ci_gate_audit_history(root, 'projb')]
            self.assertEqual(hist, [('off', 'required')])

    def test_r6_receipt_shape_upgrades_without_damaging_or_archiving_store(self):
        """receipt-shape-damages-store (inv-a/inv-d): a store containing an r6-shape receipt
        ({project, proposed_doc}) MUST NOT be classified as damaged or archived by the next set;
        it upgrades in-memory from proposed_doc's set_by/set_at, preserves all entries, enforces
        operator binding, and rewrites as the r7 shape on the next write."""
        op2 = 'operator-two'

        def seed_r6_receipt_store(td):
            root, projs = TestReviewCiGateR7._seed_reconciled_receipt_via_foreign_set(td)
            dep_path = root / 'deployment.private.json'
            cfg = json.loads(dep_path.read_text(encoding='utf-8'))
            cfg['operators'] = [OPERATOR, op2]
            dep_path.write_text(json.dumps(cfg), encoding='utf-8')
            audit_path = root / admin.CI_GATE_AUDIT_FILE
            store = json.loads(audit_path.read_text(encoding='utf-8'))
            rec = store['reconciled']['projb']
            # Rewrite projb's receipt in exact r6 shape ({project, proposed_doc})
            store['reconciled']['projb'] = {
                'project': 'projb',
                'proposed_doc': rec['proposed_doc'],
            }
            audit_path.write_text(json.dumps(store), encoding='utf-8')
            return root, projs, audit_path

        # (1) Reader upgrades r6 receipt with damage=None and preserves all entries; unrelated set
        #     on proja does NOT archive the store and persists the upgraded receipt with actor/at.
        with tempfile.TemporaryDirectory() as td:
            root, projs, audit_path = seed_r6_receipt_store(td)
            entries, pending, _, reconciled, damage, read_error, _ = admin._ci_gate_audit_store_read_full(root)
            self.assertIsNone(damage, f'r6 receipt damaged whole store: {damage}')
            self.assertIsNone(read_error)
            self.assertEqual(len(entries), 2)
            self.assertIn('projb', reconciled)
            self.assertEqual(reconciled['projb']['actor'], OPERATOR)
            self.assertEqual(reconciled['projb']['at'], reconciled['projb']['proposed_doc']['set_at'])

            admin.ci_gate_set(root, 'proja', 'off', OPERATOR)
            self.assertEqual(list(root.glob(f'{admin.CI_GATE_AUDIT_FILE}.damaged*')), [],
                             'receipt-shape-damages-store bug: r6 receipt caused audit store archiving!')
            hist_all = admin.ci_gate_audit_history(root)
            self.assertEqual(len(hist_all), 3)
            raw_after = json.loads(audit_path.read_text(encoding='utf-8'))
            self.assertEqual(raw_after['reconciled']['projb']['actor'], OPERATOR)
            self.assertEqual(raw_after['reconciled']['projb']['at'],
                             raw_after['reconciled']['projb']['proposed_doc']['set_at'])

        # (2) Operator binding holds on upgraded r6 receipt: op2 writes its own entry; OPERATOR consumes once
        with tempfile.TemporaryDirectory() as td:
            root, projs, _ = seed_r6_receipt_store(td)
            out = admin.ci_gate_set(
                root, 'projb', 'required', op2,
                repository=REPO_SLUG, workflow='Build', required_jobs=['unit'],
            )
            self.assertEqual(out['set_by'], op2)
            self.assertEqual(list(root.glob(f'{admin.CI_GATE_AUDIT_FILE}.damaged*')), [])
            hist_b = [(e['actor'], e['previous_mode'], e['mode'])
                      for e in admin.ci_gate_audit_history(root, 'projb')]
            self.assertEqual(hist_b, [(OPERATOR, 'off', 'required'), (op2, 'required', 'required')])

        with tempfile.TemporaryDirectory() as td:
            root, projs, _ = seed_r6_receipt_store(td)
            out = admin.ci_gate_set(
                root, 'projb', 'required', OPERATOR,
                repository=REPO_SLUG, workflow='Build', required_jobs=['unit'],
            )
            self.assertEqual(out['set_by'], OPERATOR)
            self.assertEqual(list(root.glob(f'{admin.CI_GATE_AUDIT_FILE}.damaged*')), [])
            hist_b = [(e['actor'], e['previous_mode'], e['mode'])
                      for e in admin.ci_gate_audit_history(root, 'projb')]
            self.assertEqual(hist_b, [(OPERATOR, 'off', 'required')])


class TestReviewCiGateR9(unittest.TestCase):
    """Fail-first cross-platform tests for kittrial-5bb.680 r9:
    - r6-receipt-at-bound (MUST, inv-d): r6-derived actor/at run through the exact r7 checks
      (length bounds <= 64 for at, <= 200 for actor, plus plain_text), so 65- and 100-char set_at
      r6 receipts read as damage at first read, while every valid upgrade (including 64-char set_at)
      re-reads valid after one write without archiving the store;
    - mutant-gaps-r8m04-r8m09 (SHOULD, inv-a/inv-d): kills R8M04 (pre-replace receipt-delete fault
      reports 'rerun to reconcile', not 'indeterminate') and R8M09 ('r6, project mismatch' reads as
      damage);
    - note-restore-wording (NOTE, inv-a): when post-delete sync fails and restore write succeeds
      but restore sync fails, reports 'could not confirm the restore' instead of 'restoring the
      receipt also failed'."""

    def test_r6_receipt_at_bound_plain_text_and_project_mismatch(self):
        """r6-receipt-at-bound (MUST) + R8M09 (SHOULD):
        (1) Malformed r6 receipt shapes (65-char set_at, 100-char set_at, project mismatch,
            non-plain-text set_at/set_by) MUST read as confirmed damage at first read;
        (2) Defense-in-depth: _normalize_ci_gate_reconciled_record enforces plain_text on r6-derived
            actor/at even if _validate_ci_gate_doc were bypassed;
        (3) Every successful r6 upgrade (20-char and 64-char boundary set_at) MUST re-read valid
            after one write (and a subsequent write) without archiving the audit store."""
        from unittest.mock import patch

        set_at_64 = '2026-12-10T12:00:00Z' + 'x' * 44
        set_at_65 = '2026-12-10T12:00:00Z' + 'x' * 45
        set_at_100 = '2026-12-10T12:00:00Z' + '-' * 80
        self.assertEqual(len(set_at_64), 64)
        self.assertEqual(len(set_at_65), 65)
        self.assertEqual(len(set_at_100), 100)

        # (1) Malformed r6 shapes -> confirmed damage at first read
        with tempfile.TemporaryDirectory() as td:
            root, projs = TestReviewCiGateR7._seed_reconciled_receipt_via_foreign_set(td)
            audit_path = root / admin.CI_GATE_AUDIT_FILE
            good_store = json.loads(audit_path.read_text(encoding='utf-8'))
            live = good_store['reconciled']['projb']['proposed_doc']

            bad_cases = (
                ('r6, 65-char set_at', {'project': 'projb', 'proposed_doc': dict(live, set_at=set_at_65)}),
                ('r6, 100-char set_at', {'project': 'projb', 'proposed_doc': dict(live, set_at=set_at_100)}),
                ('r6, project mismatch', {'project': 'proja', 'proposed_doc': live}),
                ('r6, non-plain-text set_at', {'project': 'projb',
                                               'proposed_doc': dict(live, set_at='2026-12-10T12:00:00Z\u202e')}),
                ('r6, non-plain-text set_by', {'project': 'projb',
                                               'proposed_doc': dict(live, set_by=OPERATOR + '\x1b')}),
            )
            for label, rec in bad_cases:
                with self.subTest(case=label):
                    bad = json.loads(json.dumps(good_store))
                    bad['reconciled']['projb'] = rec
                    audit_path.write_text(json.dumps(bad), encoding='utf-8')
                    _, _, _, reconciled, damage, read_error, _ = admin._ci_gate_audit_store_read_full(root)
                    self.assertIsNotNone(damage, f'reader accepted invalid receipt ({label})')
                    self.assertIsNone(read_error)
                    self.assertEqual(reconciled, {})

            # (2) Direct normalizer defense-in-depth plain_text check on the r6 branch
            for field, bad_val in (('set_at', '2026-12-10T12:00:00Z\u202e'), ('set_by', OPERATOR + '\x1b')):
                with self.subTest(normalizer_plain_text=field):
                    bad_doc = dict(live, **{field: bad_val})
                    with patch.object(admin, '_validate_ci_gate_doc', return_value=bad_doc):
                        norm = admin._normalize_ci_gate_reconciled_record(
                            'projb', {'project': 'projb', 'proposed_doc': bad_doc},
                        )
                    self.assertIsNone(
                        norm,
                        f'r6 normalizer accepted non-plain-text {field} without running plain_text check!',
                    )

        # (3) Every successful r6 upgrade (20-char and 64-char set_at) re-reads valid after one write
        for label, set_at_val in (('20-char', '2026-12-10T12:00:00Z'), ('64-char', set_at_64)):
            with self.subTest(valid_upgrade=label), tempfile.TemporaryDirectory() as td:
                root, projs = TestReviewCiGateR7._seed_reconciled_receipt_via_foreign_set(td)
                audit_path = root / admin.CI_GATE_AUDIT_FILE
                store = json.loads(audit_path.read_text(encoding='utf-8'))
                doc_r6 = dict(store['reconciled']['projb']['proposed_doc'], set_at=set_at_val)
                store['reconciled']['projb'] = {'project': 'projb', 'proposed_doc': doc_r6}
                audit_path.write_text(json.dumps(store), encoding='utf-8')

                # Read 0: valid upgrade and idempotent under _normalize_ci_gate_reconciled_record
                entries0, _, _, rec0, damage0, rerr0, _ = admin._ci_gate_audit_store_read_full(root)
                self.assertIsNone(damage0, f'valid r6 receipt ({label}) flagged as damage: {damage0}')
                self.assertIsNone(rerr0)
                self.assertIn('projb', rec0)
                self.assertEqual(
                    admin._normalize_ci_gate_reconciled_record('projb', rec0['projb']),
                    rec0['projb'],
                )

                # One unrelated write rewrites the store in r7 shape
                admin.ci_gate_set(root, 'proja', 'off', OPERATOR)
                self.assertEqual(list(root.glob(f'{admin.CI_GATE_AUDIT_FILE}.damaged*')), [])

                # Read 1 after one write: MUST still read as valid with canonical r7 shape
                entries1, _, _, rec1, damage1, rerr1, _ = admin._ci_gate_audit_store_read_full(root)
                self.assertIsNone(damage1, f'upgraded r6 receipt ({label}) became damage after one write: {damage1}')
                self.assertIsNone(rerr1)
                self.assertIn('projb', rec1)
                self.assertEqual(len(entries1), len(entries0) + 1)
                raw_after = json.loads(audit_path.read_text(encoding='utf-8'))
                self.assertEqual(set(raw_after['reconciled']['projb']), set(admin._CI_GATE_RECONCILED_KEYS))
                self.assertEqual(raw_after['reconciled']['projb']['at'], set_at_val)

                # Second unrelated write MUST NOT archive the store or lose projb history
                admin.ci_gate_set(root, 'proja', 'off', OPERATOR)
                self.assertEqual(list(root.glob(f'{admin.CI_GATE_AUDIT_FILE}.damaged*')), [])
                self.assertEqual(len(admin.ci_gate_audit_history(root, 'projb')), 1)

    def test_r8m04_pre_replace_receipt_delete_fault_reports_rerun_not_indeterminate(self):
        """mutant-gaps-r8m04-r8m09 (SHOULD, R8M04): a single failure of the receipt-deleting write
        BEFORE its os.replace leaves the receipt intact on disk and MUST report 'rerun to reconcile'
        (NOT 'indeterminate' / 'restoring the receipt also failed')."""
        import errno
        from unittest.mock import patch

        def set_b(root):
            return admin.ci_gate_set(
                root, 'projb', 'required', OPERATOR,
                repository=REPO_SLUG, workflow='Build', required_jobs=['unit'],
            )

        with tempfile.TemporaryDirectory() as td:
            root, projs = TestReviewCiGateR7._seed_reconciled_receipt_via_foreign_set(td)
            audit_path = root / admin.CI_GATE_AUDIT_FILE
            raw_before = json.loads(audit_path.read_bytes())
            self.assertIn('projb', raw_before.get('reconciled', {}))

            real_replace = admin.os.replace
            fired = [0]

            def fail_once_before_replace(src, dst, *args, **kwargs):
                if Path(dst).name == admin.CI_GATE_AUDIT_FILE and fired[0] == 0:
                    fired[0] += 1
                    raise OSError(errno.EIO, 'injected pre-replace EIO')
                return real_replace(src, dst, *args, **kwargs)

            with patch.object(admin.os, 'replace', side_effect=fail_once_before_replace):
                with self.assertRaises(ValueError) as ctx:
                    set_b(root)

            self.assertEqual(fired[0], 1, 'pre-replace fault did not trigger')
            msg = str(ctx.exception)
            self.assertIn('rerun to reconcile', msg.lower(),
                          f'R8M04 bug: pre-replace fault should advise rerun to reconcile, got: {msg}')
            self.assertNotIn('indeterminate', msg.lower(),
                             f'R8M04 bug: pre-replace fault falsely reported indeterminate: {msg}')
            self.assertNotIn('restoring the receipt', msg.lower())

            # Receipt is intact on disk, and the retry consumes it cleanly with no duplicate
            raw_mid = json.loads(audit_path.read_bytes())
            self.assertIn('projb', raw_mid.get('reconciled', {}))
            set_b(root)
            raw_after = json.loads(audit_path.read_bytes())
            self.assertNotIn('projb', raw_after.get('reconciled', {}))
            hist = [(e['previous_mode'], e['mode']) for e in admin.ci_gate_audit_history(root, 'projb')]
            self.assertEqual(hist, [('off', 'required')])

    def test_note_restore_wording_distinguishes_write_failure_from_unconfirmed_sync(self):
        """note-restore-wording (NOTE, opusrev NOTE-D):
        (1) When post-delete ack sync fails AND restore write succeeds but restore sync fails,
            the indeterminate message says 'could not confirm the restore' (NOT 'restoring the
            receipt also failed');
        (2) When post-delete ack sync fails AND restore write itself fails, the indeterminate
            message still says 'restoring the receipt also failed'."""
        import errno
        from unittest.mock import patch

        def set_b(root):
            return admin.ci_gate_set(
                root, 'projb', 'required', OPERATOR,
                repository=REPO_SLUG, workflow='Build', required_jobs=['unit'],
            )

        def raw_store(root):
            return json.loads((root / admin.CI_GATE_AUDIT_FILE).read_bytes())

        # (1) Restore write succeeds, restore dir-sync fails -> 'could not confirm the restore'
        with tempfile.TemporaryDirectory() as td:
            root, projs = TestReviewCiGateR7._seed_reconciled_receipt_via_foreign_set(td)
            real_sync = admin._fsync_dir
            root_sync_calls = [0]

            def fail_ack_and_restore_sync(path):
                if Path(path).resolve() == root.resolve():
                    root_sync_calls[0] += 1
                    if root_sync_calls[0] >= 2:
                        raise OSError(errno.EIO, 'persistent root sync failure')
                return real_sync(path)

            with patch.object(admin, '_fsync_dir', side_effect=fail_ack_and_restore_sync):
                with self.assertRaises(ValueError) as ctx:
                    set_b(root)

            msg = str(ctx.exception)
            self.assertIn('indeterminate', msg.lower())
            self.assertIn('could not confirm the restore', msg.lower(),
                          f'NOTE-D: expected "could not confirm the restore", got: {msg}')
            self.assertNotIn('restoring the receipt also failed', msg.lower())
            self.assertNotIn('rerun to reconcile', msg.lower())
            self.assertIn('show', msg.lower())
            self.assertIn('history', msg.lower())
            # Receipt was written before sync failed; subsequent retry is acknowledged cleanly
            self.assertIn('projb', raw_store(root).get('reconciled', {}))
            set_b(root)
            self.assertEqual(
                [(e['previous_mode'], e['mode']) for e in admin.ci_gate_audit_history(root, 'projb')],
                [('off', 'required')],
            )

        # (2) Restore write itself fails -> 'restoring the receipt also failed'
        with tempfile.TemporaryDirectory() as td:
            root, projs = TestReviewCiGateR7._seed_reconciled_receipt_via_foreign_set(td)
            real_sync = admin._fsync_dir
            real_apw = admin.atomic_private_write
            ack_sync_failed = [False]

            def fail_ack_sync(path):
                if Path(path).resolve() == root.resolve() and 'projb' not in raw_store(root).get('reconciled', {}):
                    ack_sync_failed[0] = True
                    raise OSError(errno.EIO, 'ack root sync failed')
                return real_sync(path)

            def fail_restore_write(path, text):
                if Path(path).name == admin.CI_GATE_AUDIT_FILE and ack_sync_failed[0]:
                    if 'projb' in json.loads(text).get('reconciled', {}):
                        raise OSError(errno.EIO, 'rollback write failed')
                return real_apw(path, text)

            with patch.object(admin, '_fsync_dir', side_effect=fail_ack_sync), \
                    patch.object(admin, 'atomic_private_write', side_effect=fail_restore_write):
                with self.assertRaises(ValueError) as ctx:
                    set_b(root)

            msg = str(ctx.exception)
            self.assertIn('indeterminate', msg.lower())
            self.assertIn('restoring the receipt also failed', msg.lower())
            self.assertNotIn('could not confirm the restore', msg.lower())
            self.assertNotIn('rerun to reconcile', msg.lower())


if __name__ == '__main__':
    unittest.main()
