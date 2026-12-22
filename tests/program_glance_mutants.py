"""Run the glance view's written mutation checks against a disposable checkout (kittrial-5bb.650.5).

In the form of tests/context_find_mutants.py: each mutant is a name, the file, the exact text replaced, the
replacement and the test(s) that must fail. A clean control run of the same test ids comes first, so an import
error is never counted as a kill, and a mutant is killed only when every test named for it fails and the run is
complete. Example from the kit checkout (the output directory must be new)::

    python3 tests/program_glance_mutants.py ~/work/glance-mutants --work-dir ~/work

The checks need no tracker: the endpoint's program read runs over injected export rows.
"""
import argparse
import ast
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

PV = 'program_view.py'
EP = 'endpoint.py'
HS = 'http_service.py'
PURE = 'test_program_glance.'
IN = 'test_program_glance_http.InProcessGlanceTests.'
EN = 'test_program_glance_http.EndpointGlanceTests.'
LANES = 'test_program_lanes.'


def both(name):
    return (IN + name, EN + name)


MUTANTS = {
    # PLAN-6505 section 9.2, the authorization mutants of slice S1
    'G1-readable-set-ignored': (
        EP, "        if loaded is None or (readable is not None and area not in readable):\n"
            "            areas.append(program_view.area_row(area,link))\n            continue\n"
            "        area_path,area_rows,area_governance=loaded\n        import lanes\n        from sessions import read_registry\n"
            "        if view=='glance':",
        "        if loaded is None or (view!='glance' and readable is not None and area not in readable):\n"
        "            areas.append(program_view.area_row(area,link))\n            continue\n"
        "        area_path,area_rows,area_governance=loaded\n        import lanes\n        from sessions import read_registry\n"
        "        if view=='glance':",
        (EN + 'test_a2_an_unreadable_area_is_the_hidden_row_and_nothing_else',
         EN + 'test_a3_no_text_of_an_unreadable_area_is_anywhere_in_the_answer')),
    'G2-program-gate-dropped': (
        HS, "        try:\n            self._project(ctx, CAP_READ)\n        except HttpError as error:\n"
            "            if error.status == 401:\n                raise\n            raise absent from None\n"
            "        reader = getattr(self.backend, 'program', None)",
        "        try:\n            if ctx.query.get('view') != 'glance':\n                self._project(ctx, CAP_READ)\n"
        "        except HttpError as error:\n"
        "            if error.status == 401:\n                raise\n            raise absent from None\n"
        "        reader = getattr(self.backend, 'program', None)",
        both('test_a1_a_non_reader_of_the_program_gets_the_one_404')),
    'G3-hidden-row-keeps-block': (
        HS, "                    hidden = program_view.area_row(row['area'], row['state'])\n"
            "                    row.clear()\n                    row.update(hidden)",
        "                    row.pop('coordinators', None)\n                    row['visible'] = False",
        both('test_a7_a_right_lost_during_the_read_hides_the_row_and_its_block')),
    'G4-everyone-reads-all': (
        PV, "    scope, elevated, actor = given[area]\n    if scope == 'own' and elevated and link == 'linked':",
        "    scope, elevated, actor = given[area]\n    scope = 'all'\n    if scope == 'own' and elevated and link == 'linked':",
        both('test_a5_a_contributor_sees_only_their_own_lanes_waits_and_stalls')),
    'G5-widening-without-a-link': (
        PV, "    if scope == 'own' and elevated and link == 'linked':",
        "    if scope == 'own' and elevated:",
        both('test_a6_a_program_coordinator_reads_a_linked_areas_waits_and_stalls_whole_and_no_other')),
    'G6-waits-ignore-scope': (
        EP, "                       scope=scope,project=area,authority_state=state,identity_names=names)",
        "                       scope='all',project=area,authority_state=state,identity_names=names)",
        (EN + 'test_a5_a_contributor_sees_only_their_own_lanes_waits_and_stalls',)),
    'G6b-waits-ignore-scope-in-process': (
        HS, "                              journal=pdir, scope=scope, project=area, authority_state=self.service.state)",
        "                              journal=pdir, scope='all', project=area, authority_state=self.service.state)",
        (IN + 'test_a5_a_contributor_sees_only_their_own_lanes_waits_and_stalls',)),
    'G7-totals-count-hidden-areas': (
        PV, "    rows_read = sum(row.get('rows_read') or 0 for row in areas if row.get('visible'))\n"
            "    linked = [row for row in areas if row['state'] == 'linked']\n"
            "    readable_linked = sum(1 for row in linked if row['visible'])",
        "    rows_read = sum(row.get('rows_read') or 0 for row in areas if row.get('visible'))\n"
        "    linked = [row for row in areas if row['state'] == 'linked']\n"
        "    readable_linked = len(linked)",
        both('test_a4_counts_and_coverage_cover_readable_areas_only')),
    'G12-grant-list-ignored': (
        'http_auth.py', "            if project_id not in principal.projects:",
        "            if False:",
        both('test_a8_an_agent_credential_reads_only_its_grant_list')),
    'G13-scope-taken-from-the-caller': (
        EP, "    args,lanes_given=program_view.split_lanes_as(args)\n"
            "    if lanes_given is not None and not by_service:raise ValueError(trace_read.READABLE_REFUSED)",
        "    args,lanes_given=program_view.split_lanes_as(args)",
        ('test_program_glance_http.EndpointRefusalTests.'
         'test_a9_only_the_service_may_name_a_readable_set_or_a_scope_with_the_glance_view',)),
    'G14-cursor-not-bound-to-view': (
        HS, "        result['areas']['next_cursor'] = (make_cursor(ctx.principal, pid, ctx.query, following,",
        "        result['areas']['next_cursor'] = (make_cursor(ctx.principal, pid, {k: v for k, v in ctx.query.items() "
        "if k != 'view'}, following,",
        both('test_a11_a_cursor_of_one_view_is_refused_for_the_other')),
    'G15-backend-disagreement': (
        HS, "            if not exists or area not in set(readable or ()):\n"
            "                areas.append(program_view.area_row(area, state))",
        "            if not exists or (view != 'glance' and area not in set(readable or ())):\n"
        "                areas.append(program_view.area_row(area, state))",
        (IN + 'test_a2_an_unreadable_area_is_the_hidden_row_and_nothing_else',
         IN + 'test_a3_no_text_of_an_unreadable_area_is_anywhere_in_the_answer')),
    'G18-widening-removed': (
        PV, "    if scope == 'own' and elevated and link == 'linked':\n        return 'all', actor",
        "    if False:\n        return 'all', actor",
        both('test_a6_a_program_coordinator_reads_a_linked_areas_waits_and_stalls_whole_and_no_other')),
    # one per ruling change (START item 4)
    'R1-stall-label-on-a-third-kind': (
        PV, "            items.append({'kind': 'stale-wait', 'lane': wait.get('lane'), 'actor': wait.get('actor'),",
        "            items.append({'kind': 'stale-wait', 'label': STALL, 'lane': wait.get('lane'), "
        "'actor': wait.get('actor'),",
        (PURE + 'StallTests.test_exactly_two_kinds_carry_the_stall_label',)),
    'R1b-stale-overdue-dropped': (
        PV, "    overdue_waits = int(waiting.get('overdue_count') or 0) + sum(1 for w in stale if w.get('overdue'))",
        "    overdue_waits = int(waiting.get('overdue_count') or 0)",
        (PURE + 'StallTests.test_each_count_equals_its_source',
         PURE + 'StallTests.test_an_overdue_wait_older_than_fourteen_days_is_still_a_stall')),
    'R3-not-linked-ignores-one-sided': (
        PV, "            if states[area] not in ('linked', 'not-checked'):",
        "            if states[area] not in ('linked', 'not-checked', 'one-sided'):",
        (PURE + 'ExpectedAreaTests.test_not_linked_names_each_expected_area_with_no_accepted_link',)
        + both('test_not_linked_names_an_expected_area_with_no_accepted_link')),
    'R3b-not-linked-from-a-draft': (
        PV, "    accepted = [entry for entry in found if entry.get('state') == 'accepted' "
            "and isinstance(entry.get('record'), dict)",
        "    accepted = [entry for entry in found if (entry.get('record') or entry.get('proposed')) "
        "and isinstance(entry.get('record') or entry.get('proposed'), dict)",
        (PURE + 'ExpectedAreaTests.test_the_expected_areas_line_is_read_from_the_accepted_entry_only',)),
    'R4-q13-widening-after-the-link-ends': (
        PV, "    if scope == 'own' and elevated and link == 'linked':",
        "    if scope == 'own' and elevated and link in ('linked', 'one-sided'):",
        both('test_a6_a_program_coordinator_reads_a_linked_areas_waits_and_stalls_whole_and_no_other')),
    # cost (C3): a trace snapshot in the glance view
    'K2-trace-snapshot-in-glance': (
        EP, "        if view=='glance':\n            # kittrial-5bb.650.5: the glance block, built inside",
        "        if view=='glance':\n            trace_read.Snapshot(area_rows,area,now=when,operators=operators,"
        "verifiers=configured_verifiers(root),governance=area_governance)\n"
        "            # kittrial-5bb.650.5: the glance block, built inside",
        ('test_program_glance_cost.NativeGlanceCostTests.test_c3_native_the_glance_view_builds_no_trace_snapshot',)),
}


def test_cases(cases):
    return (cases,) if isinstance(cases, str) else tuple(cases)


def git(repo, *args):
    return subprocess.check_output(['git', *args], cwd=repo, text=True).strip()


def run(repo, output, options, name, cases):
    native = any('Native' in case for case in cases)
    with tempfile.TemporaryDirectory(dir=options.work_dir, prefix='glance-mutant-') as temp:
        root = Path(temp)
        home, tmp = root / 'home', root / 'tmp'
        home.mkdir()
        tmp.mkdir()
        env = dict(os.environ, HOME=str(home), TMPDIR=str(tmp), ORCHESTRA_TEST_TMP=str(tmp),
                   PYTHONDONTWRITEBYTECODE='1', PYTHONPATH=os.pathsep.join((str(repo / 'tests'), str(repo))),
                   ORCHESTRA_BD_BIN=str(options.bd) if (native and options.bd) else '',
                   OMP_NUM_THREADS='1', OPENBLAS_NUM_THREADS='1', MKL_NUM_THREADS='1', NUMEXPR_NUM_THREADS='1')
        result = subprocess.run(
            ['nice', '-n', '10', sys.executable, '-X', 'utf8', '-m', 'unittest', '-v', *cases],
            cwd=str(repo / 'tests'), env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            timeout=900 if native else 600)
    log = result.stdout.decode('utf-8', errors='replace')
    (output / (name + '.log')).write_bytes(result.stdout)
    summary = re.findall(r'^(?:Ran .*|OK.*|FAILED.*)$', log, re.M)
    failures = set(re.findall(r'^(?:FAIL|ERROR): (test_\w+) \(([\w.]+)\)', log, re.M))
    failed = {'%s.%s' % (where, test) for test, where in failures}
    expected = set(cases)
    ran = re.search(r'^Ran (\d+) tests? in ', log, re.M)
    complete = ran is not None and int(ran[1]) == len(cases)
    killed = result.returncode == 1 and complete and failed == expected
    print(name, result.returncode, ' / '.join(summary), 'KILLED' if killed else 'SURVIVED/INCOMPLETE', flush=True)
    return dict(returncode=result.returncode, summary=summary, cases=list(cases), failures=sorted(failed),
                complete=complete, killed=killed, sha256=hashlib.sha256(result.stdout).hexdigest())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('output', type=Path)
    parser.add_argument('--work-dir', type=Path, default=Path.home() / 'work')
    parser.add_argument('--bd', type=Path, default=None, help='the pinned bd, for the native cost mutant (K2)')
    parser.add_argument('--only', action='append', default=None, help='run only these mutants')
    options = parser.parse_args()
    source_repo = Path(__file__).resolve().parents[1]
    if git(source_repo, 'status', '--porcelain'):
        parser.error('The kit checkout must be clean')
    commit = git(source_repo, 'rev-parse', 'HEAD')
    output = options.output.resolve()
    output.mkdir(parents=True)
    chosen = {name: spec for name, spec in MUTANTS.items() if not options.only or name in options.only}
    if options.bd is None:
        chosen = {name: spec for name, spec in chosen.items()
                  if not any('Native' in case for case in test_cases(spec[3]))}
    cases = sorted({case for spec in chosen.values() for case in test_cases(spec[3])})
    report = {'commit': commit, 'mutants': {}}
    with tempfile.TemporaryDirectory(dir=options.work_dir, prefix='glance-mutants-tree-') as temp:
        repo = Path(temp) / 'kit'
        git(source_repo, 'worktree', 'add', '--detach', str(repo), commit)
        try:
            report['control'] = run(repo, output, options, 'mutant-control', cases)
            if report['control']['returncode'] or not report['control']['complete']:
                return 1
            for name, (file, before, after, wanted) in chosen.items():
                path = repo / file
                pristine = path.read_bytes()
                source = pristine.decode('utf-8')
                if source.count(before) != 1:
                    raise ValueError('Mutation must have one source match: ' + name)
                updated = source.replace(before, after)
                ast.parse(updated, filename=file)
                try:
                    path.write_bytes(updated.encode('utf-8'))
                    patch = subprocess.check_output(['git', 'diff', '--', file], cwd=repo)
                    (output / (name + '.patch')).write_bytes(patch)
                    report['mutants'][name] = run(repo, output, options, 'mutant-' + name, test_cases(wanted))
                finally:
                    path.write_bytes(pristine)
            if git(repo, 'status', '--porcelain'):
                raise ValueError('The mutation checkout did not return to its original state')
        finally:
            git(source_repo, 'worktree', 'remove', '--force', str(repo))
            (output / 'mutants.json').write_text(json.dumps(report, indent=2) + '\n')
    return int(not all(row['killed'] for row in report['mutants'].values()))


if __name__ == '__main__':
    raise SystemExit(main())
