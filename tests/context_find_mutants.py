"""Run the written find mutation checks against a disposable checkout.

Example from the kit checkout (the output directory must be new)::

    python3 tests/context_find_mutants.py ~/work/find-mutants-r4 --bd /opt/orchestra-bd/bin/bd

Pass `--work-dir` and `--native-scratch-dir` to use your authorized scratch roots.
The native checks use their own test project and the runner executes every case serially.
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


FIND = 'context_find.py'
ENDPOINT = 'endpoint.py'
ATTEST = 'decision_attest.py'
SEARCH = 'test_context_find.SearchTests.'
REF = 'test_context_find.ReferenceReaderTests.'
READER = 'test_context_find_readers.ReaderEnvelopeTests.'
ROUTE = 'test_context_find_endpoint.EndpointFindTests.'
NATIVE = 'test_context_find_native.NativeFindTests.'
SIBLINGS = REF + 'test_complete_sibling_is_not_selected_when_an_anchor_is_excluded'
STANDING = ROUTE + 'test_web_attestation_is_unknown_with_unavailable_or_malformed_authority'
DECISION_SKIP = "if decision and 'decision' not in selected and not _may_have_selected_comments(original, decision_comments):"

MUTANTS = {
    'extracted-key-withholding': (FIND, 'withheld_keys[kind].update(labels)', 'pass', SIBLINGS),
    'unreadable-label-withholding': (
        FIND, 'if unknown_kind:\n                    withheld_kinds.update(protected)',
        'if unknown_kind:\n                    pass', SIBLINGS),
    'row-cutoff-withholding': (
        FIND, "coverage['cutoffs'].add('rows')\n                withheld_kinds.update(protected)",
        "coverage['cutoffs'].add('rows')", READER + 'test_limited_rows_cannot_prove_decision_standing'),
    'unreadable-requirement-withholding': (
        FIND, 'withheld_kinds.add(kind)\n\n    def add', "if kind != 'requirement':\n            withheld_kinds.add(kind)\n\n    def add",
        READER + 'test_unreadable_requirement_sibling_with_no_lookup_key_withholds_kind'),
    'missing-opening-fragment': (
        FIND, 'if not permitted(source_kind) and not (missing_opening and visible_comments):',
        'if not permitted(source_kind):', READER + 'test_incomplete_capability_sibling_withholds_its_key_and_replacement'),
    'default-ignorable-property': (
        FIND, "if IGNORABLE_OR_FORMAT.fullmatch(char) or char == '\\u2800':",
        "if char == '\\u2800':", READER + 'test_all_named_invisible_codepoints_escape_in_json_and_text_fields'),
    'match-window-byte-backoff': (
        FIND, "prefix = text[max(0, match - back):match].encode('utf-8')[-back:] if back else b''",
        "prefix = text[max(0, match - 500):match].encode('utf-8')", SEARCH + 'test_title_window_contains_late_match_after_multibyte_text'),
    'web-authority-unknown': (
        ATTEST, "if web_authority_unknown and any(record['via'] in ('session', 'agent') for record in run):",
        'if False:', STANDING),
    'over-nested-authority': (
        ENDPOINT, 'except (AuthorityDenied, UnicodeError, RecursionError):',
        'except (AuthorityDenied, UnicodeError):', STANDING),
    'non-dict-authority': (
        ENDPOINT, "for value in views[field].values())\n                    or any(not isinstance(value, dict) for value in grants.values())):",
        "for value in views[field].values() if field != 'users')\n                    or any(not isinstance(value, dict) for value in grants.values())):", STANDING),
    'decision-final-live-authority': (
        ENDPOINT, 'fresh_state = authority_state()', 'fresh_state = decision_states[0]', STANDING),
    'unselected-task-budget': (
        FIND, "('comment', 'checkpoint', 'review')) and not malformed:",
        "('comment', 'checkpoint', 'review', 'decision')) and not malformed:", SEARCH + 'test_unselected_tasks_do_not_exhaust_decision_only_rows'),
    'unselected-comment-budget': (
        FIND, 'row[\'comments\'] = _comments(original, coverage, budget, accepted_comments, record_kind)',
        'row[\'comments\'] = _comments(original, coverage, budget, allowed, record_kind)', SEARCH + 'test_unselected_prose_does_not_exhaust_task_only_comments'),
    'N2-preserve-partial': (
        ENDPOINT, "if answer['stale'] == 'current':\n                    answer['stale'] = 'unknown' if checked['stale'] == 'unknown' else 'lagging'",
        "answer['stale'] = 'unknown' if checked['stale'] == 'unknown' else 'lagging'", ROUTE + 'test_incomplete_projection_stays_partial_when_source_also_changes'),
    'N10-incomplete-decision': (
        FIND, "'decision' not in withheld_kinds and not incomplete:", "'decision' not in withheld_kinds:",
        READER + 'test_incomplete_decision_comments_are_not_read_as_standing'),
    'N14-clip-supplementary': (
        FIND, r'|U[0-9a-fA-F]{8}', '', SEARCH + 'test_display_clipping_preserves_whole_supplementary_escape'),
    'N15-incomplete-reference-catalog': (
        FIND, "coverage['skipped_malformed'] += len(incomplete)", 'pass', REF + 'test_incomplete_reference_catalog_has_partial_coverage'),
    'M07-bound-title-display': (
        FIND, '_flat(text[:1200])', '_flat(text)', SEARCH + 'test_title_display_does_not_escape_the_whole_source'),
    'M18-cutoff-confirms-lexical-matches': (
        FIND, "(unweighted_terms and not unweighted_terms.isdisjoint(doc['bm25']['terms']))",
        '(unweighted_terms is not None)', SEARCH + 'test_cutoff_keeps_matches_in_prepared_documents'),
    'M19-bound-excerpt-suffix': (
        FIND, 'last = min(len(text), match + 200)', 'last = len(text)',
        SEARCH + 'test_start_of_long_comment_does_not_escape_the_remaining_suffix'),
    'M21-partial-recheck-discards-cursor': (
        ENDPOINT, "within the budget.')\n                answer['cursor'] = None", "within the budget.')",
        ROUTE + 'test_partial_source_recheck_discards_an_initial_cursor_and_marks_lower_bound'),
    'M24-partial-recheck-lower-bound': (
        ENDPOINT, "answer['stale'] = 'partial'\n                answer['total_is_lower_bound'] = True",
        "answer['stale'] = 'partial'", ROUTE + 'test_partial_source_recheck_discards_an_initial_cursor_and_marks_lower_bound'),
    'M13-trim-partial-escape': (
        FIND, '        if partial:\n            end = partial.start()\n', '',
        SEARCH + 'test_display_clip_drops_literal_partial_escape_at_boundary'),
    'M17-check-scope-before-export': (
        ENDPOINT, "if token['scope'] != context_find.scope_digest(scope) or token['project'] != name:",
        'if False:', ROUTE + 'test_cursor_binds_actor_but_omits_operator_authority'),
    'event-before-withholding': (
        FIND, 'if excluded:\n                    budget.check()', 'if False:\n                    budget.check()',
        (REF + 'test_event_or_gate_anchor_withholds_only_its_lookup_key',
         READER + 'test_event_requirement_withholds_the_kind_with_no_lookup_key',
         NATIVE + 'test_event_reference_conflict_is_withheld_on_native_snapshot',
         NATIVE + 'test_event_requirement_without_lookup_key_withholds_native_kind')),
    'missing-comments-are-not-damage': (
        FIND, "comments = original.get('comments')\n                if comments is None:\n                    comments = ()",
        "comments = original.get('comments')\n                if comments is None:\n                    pass",
        (SEARCH + 'test_excluded_rows_without_comments_preserve_readable_protected_records',
         NATIVE + 'test_commentless_native_merge_slot_preserves_protected_hits')),
    'authority-keep-counting-after-revocation': (
        ENDPOINT, "if view['attestation'] != 'counts' and task in visible_decisions:",
        "if view['attestation'] == 'unknown' and task in visible_decisions:",
        ROUTE + 'test_decision_grant_is_read_again_before_returning_a_cursor'),
    'authority-upgrade-on-one-read': (
        ENDPOINT, "if view['attestation'] != 'counts' and task in visible_decisions:",
        'if task in visible_decisions:', ROUTE + 'test_decision_grant_is_read_again_before_returning_a_cursor'),
    'authority-race-reports-unknown-instead-of-lagging': (
        ENDPOINT, "if generation_known and answer['stale'] != 'partial':\n                    answer['stale'] = 'lagging'",
        "if generation_known and answer['stale'] != 'partial':\n                    answer['stale'] = 'unknown'",
        ROUTE + 'test_decision_grant_is_read_again_before_returning_a_cursor'),
    'authority-keep-stamp-for-original-row': (
        ENDPOINT, 'decision_stamps[task] = (row, decision_stamps[task][1])',
        'decision_stamps[task] = (row, decision_stamp(read_decision(row, decision_states[0])))',
        ROUTE + 'test_authority_recheck_uses_the_fresh_decision_after_source_change'),
    'malformed-decision-row-counted': (
        FIND, DECISION_SKIP, DECISION_SKIP[:-1] + ' and valid_labels:',
        SEARCH + 'test_malformed_unselected_decisions_do_not_change_task_coverage'),
    'unreadable-decision-exhausts-row-budget': (
        FIND, DECISION_SKIP, DECISION_SKIP[:-1] + " and 'decision' in allowed:",
        SEARCH + 'test_unselected_decisions_do_not_exhaust_task_rows'),
    'B14-authority-race-overwrites-partial': (
        ENDPOINT, "if generation_known and answer['stale'] != 'partial':", 'if generation_known:',
        ROUTE + 'test_partial_find_stays_partial_when_decision_authority_changes'),
    'B04-unreadable-requirement-reader-item': (
        FIND, "if item.get('unreadable'):\n                    withhold('requirement', {})",
        "if item.get('unreadable'):\n                    pass",
        READER + 'test_unreadable_requirement_reader_item_withholds_the_kind'),
    'O07-duplicate-requirement-key': (
        FIND, "if (item.get('current') or {}).get('key') in duplicates:\n                    continue", '',
        READER + 'test_duplicate_requirement_keys_withhold_both_readable_anchors'),
    'O09-earlier-duplicate-native-row': (
        FIND, "withhold(row['_find_record_kind'], row)", 'pass',
        REF + 'test_earlier_duplicate_native_id_withholds_the_earlier_anchor_key'),
    'O12-unattributed-non-object-row': (
        FIND, 'withheld_kinds.update(protected)\n                continue\n            # Own-kind',
        'continue\n            # Own-kind', REF + 'test_non_object_row_withholds_unattributed_protected_kinds'),
    'NEON-6-unselected-anchor-budget': (
        FIND, '            if record_kind is not None and record_kind not in selected:\n                continue\n', '',
        SEARCH + 'test_unselected_anchors_do_not_exhaust_task_rows'),
    'merge-slot-before-withholding': (
        FIND, "if is_merge_slot(original) or original.get('issue_type') in ('event', 'gate'):",
        "if is_merge_slot(original):\n                continue\n"
        "            if original.get('issue_type') in ('event', 'gate'):",
        (SEARCH + 'test_merge_slot_reference_capability_and_requirement_rows_are_withheld',
         SEARCH + 'test_merge_slot_and_event_malformed_comments_mark_coverage_partial',
         NATIVE + 'test_merge_slot_reference_capability_and_requirement_rows_are_withheld_on_native_snapshot')),
    'duplicate-id-after-decision-selection': (
        FIND, "            budget.check()\n            if original['id'] in known_ids:\n"
        "                ambiguous_ids.add(original['id'])\n            known_ids.add(original['id'])\n"
        "            if decision and 'decision' not in selected and not _may_have_selected_comments(original, decision_comments):\n"
        "                continue",
        "            if decision and 'decision' not in selected and not _may_have_selected_comments(original, decision_comments):\n"
        "                continue\n            budget.check()\n            if original['id'] in known_ids:\n"
        "                ambiguous_ids.add(original['id'])\n            known_ids.add(original['id'])",
        SEARCH + 'test_unselected_decision_duplicate_native_id_marks_visible_task_ambiguous'),
    'fresh-source-uses-original-decision': (
        ENDPOINT, 'decision_stamps[task] = (row, decision_stamps[task][1])',
        'decision_stamps[task] = (decision_stamps[task][0], decision_stamps[task][1])',
        ROUTE + 'test_fresh_source_decision_is_used_for_final_authority_recheck'),
    'P07-unselected-decision-fragment': (
        FIND, "return any(not isinstance(comment, dict) or 'body_offset' in comment\n"
        "               or _comment_read_kind(comment.get('text')) in kinds for comment in comments)",
        "return any(not isinstance(comment, dict)\n"
        "               or _comment_read_kind(comment.get('text')) in kinds for comment in comments)",
        SEARCH + 'test_fragment_comments_on_unselected_decisions_are_partial'),
    'P09-drop-generation-known': (
        ENDPOINT, "if generation_known and answer['stale'] != 'partial':\n                    answer['stale'] = 'lagging'",
        "if answer['stale'] != 'partial':\n                    answer['stale'] = 'lagging'",
        ROUTE + 'test_unknown_generation_has_no_cursor'),
    'P15-unselected-decision-malformed-comments': (
        FIND, 'if not isinstance(comments, (list, tuple)):\n        return True',
        'if not isinstance(comments, (list, tuple)):\n        return False',
        SEARCH + 'test_non_list_comments_on_unselected_decisions_are_partial'),
    'disallowed-decision-before-identity': (
        FIND, "if decision and not allowed.intersection(('decision', 'comment', 'checkpoint', 'review')):\n                continue", '',
        SEARCH + 'test_disallowed_decision_rows_do_not_change_task_projection'),
    'M6-protected-kind-damage-guard': (
        FIND, 'if protected:\n                        budget.check()',
        'if True:\n                        budget.check()',
        SEARCH + 'test_damaged_excluded_rows_do_not_change_task_only_projection'),
}


def test_cases(cases):
    return (cases,) if isinstance(cases, str) else cases


def git(repo, *args):
    return subprocess.check_output(['git', *args], cwd=repo, text=True).strip()


def run(repo, output, options, name, cases):
    native = any(case.startswith(NATIVE) for case in cases)
    scratch_dir = options.native_scratch_dir if native else options.work_dir
    with tempfile.TemporaryDirectory(dir=scratch_dir, prefix='find-mutant-') as temp:
        root = Path(temp)
        home, tmp = root / 'home', root / 'tmp'
        home.mkdir()
        tmp.mkdir()
        env = dict(os.environ, HOME=str(home), TMPDIR=str(tmp), ORCHESTRA_TEST_TMP=str(tmp),
                   PYTHONDONTWRITEBYTECODE='1', PYTHONPATH=os.pathsep.join(('tests', '.')),
                   ORCHESTRA_BD_BIN=str(options.bd) if native else '',
                   OMP_NUM_THREADS='1', OPENBLAS_NUM_THREADS='1', MKL_NUM_THREADS='1',
                   NUMEXPR_NUM_THREADS='1')
        result = subprocess.run(
            ['nice', '-n', '10', 'sh', '-c', 'ulimit -v 8388608; exec "$@"', 'find-mutant',
             sys.executable, '-X', 'utf8', '-m', 'unittest', '-v', *cases],
            cwd=repo, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            timeout=300 if native else 90)
    log = result.stdout.decode('utf-8', errors='replace')
    (output / (name + '.log')).write_bytes(result.stdout)
    summary = re.findall(r'^(?:Ran .*|OK.*|FAILED.*)$', log, re.M)
    failures = set(re.findall(r'^(?:FAIL|ERROR): (test_\w+)', log, re.M))
    expected_cases = {case.rsplit('.', 1)[-1] for case in cases}
    ran_cases = re.search(r'^Ran (\d+) tests? in ', log, re.M)
    complete = ran_cases is not None and int(ran_cases[1]) == len(cases)
    killed = result.returncode == 1 and complete and failures == expected_cases
    print(name, result.returncode, ' / '.join(summary), flush=True)
    return dict(returncode=result.returncode, summary=summary, cases=list(cases),
                failures=sorted(failures), complete=complete, killed=killed,
                sha256=hashlib.sha256(result.stdout).hexdigest())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('output', type=Path)
    parser.add_argument('--bd', type=Path, required=True)
    parser.add_argument('--work-dir', type=Path, default=Path.home() / 'work')
    parser.add_argument('--native-scratch-dir', type=Path, default=Path('/dev/shm'))
    options = parser.parse_args()
    options.bd = options.bd.resolve()
    if not options.bd.is_file() or not os.access(options.bd, os.X_OK):
        parser.error('--bd requires the executable pinned Beads binary')
    if float(Path('/proc/loadavg').read_text().split()[0]) >= 20:
        parser.exit(75, 'Host load must be below 20 before starting.\n')
    source_repo = Path(__file__).resolve().parents[1]
    if git(source_repo, 'status', '--porcelain'):
        parser.error('The kit checkout must be clean')
    commit = git(source_repo, 'rev-parse', 'HEAD')
    output = options.output.resolve()
    output.mkdir(parents=True)
    cases = sorted({case for spec in MUTANTS.values() for case in test_cases(spec[3])})
    report = {'commit': commit, 'mutants': {}}
    with tempfile.TemporaryDirectory(dir=options.work_dir, prefix='find-mutants-tree-') as temp:
        repo = Path(temp) / 'kit'
        git(source_repo, 'worktree', 'add', '--detach', str(repo), commit)
        try:
            report['control'] = run(repo, output, options, 'mutant-control', cases)
            if report['control']['returncode'] or not report['control']['complete']:
                return 1
            for name, (file, before, after, cases) in MUTANTS.items():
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
                    report['mutants'][name] = run(repo, output, options, 'mutant-' + name, test_cases(cases))
                finally:
                    path.write_bytes(pristine)
            if git(repo, 'status', '--porcelain'):
                raise ValueError('The mutation checkout did not return to its original state')
        finally:
            git(source_repo, 'worktree', 'remove', str(repo))
            (output / 'mutants.json').write_text(json.dumps(report, indent=2) + '\n')
    return int(not all(row['killed'] for row in report['mutants'].values()))


if __name__ == '__main__':
    raise SystemExit(main())
