"""Run the stage lint mutants (kittrial-5bb.749, M1-M32, R1, R5, W01a/b) against a disposable clone.

Example from the kit checkout (the output folder must be new)::

    nice -n 10 python3 tests/stage_lint_mutants.py ~/work/k749-mutants [--only M15,M30a] [--timeout 300]

The committed HEAD of this checkout is cloned (a local path: no network) into OUTDIR/checkout, so uncommitted edits
are neither used nor touched. Each mutant replaces exact text in one file (every old string must occur exactly once),
runs its named tests in one process with PYTHONDONTWRITEBYTECODE=1, PYTHONPATH=.:tests and HOME and TMPDIR under
OUTDIR, then restores the file's bytes. A mutant is KILLED only when the run fails, nothing ERRORs, at least one named
test FAILs, and an AssertionError of a failing test names the mutant's property (for example "P15"). The control run
(every named test, no mutant) must be OK first. Results go to OUTDIR/results.json and a table on stdout.
"""
import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path

KIT = Path(__file__).resolve().parents[1]
LINT = 'tools/stage_lint.py'
T = 'tests.test_stage_lint.'

#: id: (property, [(old, new), ...], [test ids]). The plan's section 8 (M1-M28), agy's M29-M32, and from
#: 749-rc-r1.md: agy's R1 and R5 (F1), M21c (F3.2) and W01a/b (W-01).
MUTANTS = {
    'M1': ('P1', [('        if actual != digest:\n',
                   '        if actual != digest and index != len(stage.entries) - 1:\n')],
           [T + 'SumsTests.test_p01_every_listed_file_changed_by_one_byte_is_refused']),
    'M2': ('P2', [('        if rel != stage.sums_name and rel not in listed:\n', '        if False:\n')],
           [T + 'SumsTests.test_p02_every_file_dropped_from_the_list_is_refused']),
    'M3': ('P3', [("    if not stat.S_ISREG(info.st_mode):\n        os.close(handle)\n"
                   "        raise Refused('%s (%s when opened)' % (NOT_REGULAR, _kind(info.st_mode)))\n", '')],
           [T + 'FifoTests.test_p03_p16_a_file_swapped_for_a_fifo_before_it_is_opened']),
    'M4': ('P4', [("    if bundle.prereqs:\n        report.find('L3'", "    if False:\n        report.find('L3'")],
           [T + 'BaseTests.test_p04_a_thin_base_bundle_is_refused']),
    'M5': ('P5', [("for sha in bundle.prereqs):", "for sha in bundle.prereqs[:1]):")],
           [T + 'ResolveTests.test_p05_p19_a_missing_prerequisite_is_named_and_git_never_sees_the_bundle']),
    'M6': ('P6', [("    if not git.is_ancestor(base, head, 'L5', rel):",
                   "    if not git.is_ancestor(head, base, 'L5', rel):")],
           [T + 'ChainTests.test_p06_the_base_must_be_an_ancestor_of_the_head']),
    'M7': ('P7', [('    if (head, ref) not in bundle.heads:', '    if head not in [sha for sha, _ in bundle.heads]:')],
           [T + 'ChainTests.test_p07_the_head_must_be_advertised_under_its_branch']),
    'M8a': ('P8', [("    if heads:\n        result = git.run(['fsck'", "    if False:\n        result = git.run(['fsck'")],
            [T + 'ChainTests.test_p08_a_missing_blob_in_the_head_bundle']),
    'M8b': ('P8', [("['fsck', '--connectivity-only', '--no-dangling'] + heads",
                    "['fsck', '--connectivity-only', '--no-dangling']")],
            [T + 'ChainTests.test_p08_a_missing_blob_in_the_head_bundle']),
    'M9': ('P9', [("ALLOWED_GIT = frozenset(['--version', 'init', 'bundle',",
                   "ALLOWED_GIT = frozenset(['fetch', '--version', 'init', 'bundle',"),
                  ("    if result.code != 0:\n        stage.report.find('L4', bundle.rel, 'git bundle unbundle failed",
                   "    if result.code != 0:\n        git.run(['fetch', bundle.copy, '+refs/*:refs/*'], 'L4', bundle.rel)\n"
                   "        stage.report.find('L4', bundle.rel, 'git bundle unbundle failed")],
           [T + 'OfflineTests.test_p09_p26_every_git_call_is_confined']),
    'M10': ('P10', [('int(count) != int(commits)', 'int(count) < int(commits)')],
            [T + 'ChainTests.test_p10_a_commit_count_off_by_one']),
    'M11a': ('P11', [('    elif kind not in KINDS:', '    elif False:')],
             [T + 'BriefFieldTests.test_p11_a_kind_outside_the_five']),
    'M11b': ('P11', [('    if kind in HEAD_KINDS:\n        for key in HEAD_FIELDS:',
                      '    if False:\n        for key in HEAD_FIELDS:')],
             [T + 'BriefFieldTests.test_p11_head_fields_on_the_head_kinds_only']),
    'M11c': ('P11', [('        if key in fields and not HEX_SHA.match(fields[key]):', '        if False:')],
             [T + 'BriefFieldTests.test_p11_sha_and_count_syntax']),
    'M11d': ('P11', [("    if 'builder-vendor' not in fields:\n        find('builder-vendor is missing')\n"
                      "    elif builder not in VENDORS:",
                      "    if 'builder-vendor' in fields and builder not in VENDORS:"),
                     ("    if 'security' not in fields:\n        find('security is missing')\n"
                      "    elif fields['security']", "    if 'security' in fields and fields['security']")],
             [T + 'BriefFieldTests.test_p11_each_always_required_field_removed']),
    'M11e': ('P11', [("    elif not (loopback == 'no' or (loopback.startswith('yes:') and loopback[4:].strip())):",
                      "    elif not (loopback == 'no' or loopback.startswith('yes')):")],
             [T + 'BriefFieldTests.test_p11_needs_loopback_names_modules']),
    'M11f': ('P11', [("    elif loopback != 'no' and kind in HALF_KINDS and not any(sockets for _, sockets, _ in halves):",
                      '    elif False:')],
             [T + 'BriefFieldTests.test_p11_loopback_needs_a_half_with_sockets']),
    'M11g': ('P11', [("    if 'runs-from' not in fields:", '    if False:')],
             [T + 'BriefFieldTests.test_p11_runs_from_present']),
    'M11h': ('P11', [("    if kind in PROPERTY_KINDS and 'property' not in fields:", '    if False:')],
             [T + 'BriefFieldTests.test_p11_property_on_build_and_delta_review']),
    'M11i': ('P11', [("        if not match or value.count('mutant:') != 1:", '        if not match:')],
             [T + 'BriefFieldTests.test_p11_one_mutant_per_property']),
    'M11j': ('P11', [('        if key not in KNOWN_KEYS:', '        if False:')],
             [T + 'BriefFieldTests.test_p11_an_unknown_key_and_a_repeated_key']),
    'M11k': ('P11', [('    if not any(_undefined_term_line(line) for _, line in outside):', '    if False:')],
             [T + 'BriefFieldTests.test_p11_the_undefined_term_line']),
    'M12': ('P12', [('    code = EXIT_REFUSED if report.findings else EXIT_CLEAN',
                     "    code = EXIT_REFUSED if [f for f in report.findings if f['rule'] != 'L2'] else EXIT_CLEAN")],
            [T + 'BriefFieldTests.test_p12_l2_findings_alone_set_exit_1']),
    'M13': ('P13', [("            scratch = tempfile.mkdtemp(prefix='stage-lint-')",
                     "            scratch = tempfile.mkdtemp(prefix='stage-lint-', dir=folder)")],
            [T + 'OfflineTests.test_p13_nothing_is_written_in_the_stage_folder']),
    'M14': ('P14', [('                strip_tabs, j = True, i + 3', '                i += 3\n                continue')],
            [T + 'HeredocTests.test_p14_p23_unquoted_heredocs_are_refused_in_sh_files_and_every_shell_fence']),
    'M15': ('P15', [('    reason = containment_problem(path)\n    if reason:',
                     '    reason = containment_problem(path)\n    if False:')],
            [T + 'ContainmentTests.test_p15_the_containment_sweep']),
    'M16a': ('P16', [('FILE_FLAGS = os.O_RDONLY | _NOFOLLOW | _NONBLOCK | _CLOEXEC',
                      'FILE_FLAGS = os.O_RDONLY | _NOFOLLOW | _CLOEXEC')],
             [T + 'FifoTests.test_p03_p16_a_file_swapped_for_a_fifo_before_it_is_opened']),
    'M16b': ('P16', [("    result = git.run(['bundle', 'unbundle', bundle.copy], 'L4', bundle.rel)",
                      "    result = git.run(['bundle', 'unbundle', os.path.join(os.readlink('/proc/self/fd/%d' "
                      "% stage.root_fd), bundle.rel)], 'L4', bundle.rel)")],
             [T + 'CopyTests.test_p16_no_stage_path_reaches_git']),
    'M17a': ('P17', [("    if len(present) > 1:\n        report.find('L1', '.', 'two sums files (SHA256SUMS and "
                      "SHA256SUMS.stage): exactly one is allowed')\n        return\n", '')],
             [T + 'SumsTests.test_p17_both_sums_files_together_are_refused']),
    'M17b': ('P17', [("SUMS_NAMES = ('SHA256SUMS', 'SHA256SUMS.stage')", "SUMS_NAMES = ('SHA256SUMS.stage',)")],
             [T + 'SumsTests.test_p17_either_sums_name_alone_passes']),
    'M17c': ('P17', [('        path = path[2:]', '        path = path')],
             [T + 'SumsTests.test_p17_text_and_binary_lines_and_a_dot_slash_prefix_pass']),
    'M18': ('P18', [("    if not any(git.is_ancestor(sha, head, 'L3', bundle.rel) for head, _ in bundle.heads):",
                     '    if not any(sha == head for head, _ in bundle.heads):')],
            [T + 'BaseTests.test_p18_the_base_need_not_be_advertised']),
    'M19a': ('P19', [('    for bundle in pending:\n        for sha in bundle.prereqs:',
                      '    for bundle in []:\n        for sha in bundle.prereqs:')],
             [T + 'ResolveTests.test_p05_p19_a_missing_prerequisite_is_named_and_git_never_sees_the_bundle']),
    'M19b': ('P19', [("    for bundle in pending:\n        for sha in bundle.prereqs:\n"
                      "            if not git.is_commit(sha, 'L4', bundle.rel):",
                      '    for bundle in [b for b in stage.bundles.values() if b.prereqs]:\n'
                      '        for sha in bundle.prereqs:\n            if True:')],
             [T + 'ResolveTests.test_p19_a_thin_bundle_whose_prerequisite_is_in_the_base_bundle_passes']),
    'M19c': ('P19', [('        if not progress:\n            break', '        break')],
             [T + 'ResolveTests.test_p19_a_two_hop_chain_passes_whatever_the_order_of_its_names']),
    'M20': ('P20', [('        elif int(count) == 0:', '        elif any(sha in bundle.prereqs for sha, _ in bundle.heads):')],
            [T + 'ResolveTests.test_p20_a_prerequisite_only_bundle_is_refused']),
    'M21a': ('P21', [('            if bundle and info.st_size > BUNDLE_MAX_BYTES:', '            if False:')],
             [T + 'HeaderTests.test_p21_a_bundle_over_a_lowered_byte_cap']),
    'M21c': ('P21', [('            if cap is not None and total > cap:', '            if False:')],
             [T + 'HeaderTests.test_p21_a_bundle_that_grows_past_the_cap_while_it_is_copied']),
    'M21b': ('P21', [('            head += block[:max(0, HEADER_MAX_BYTES - len(head))]', '            head += block')],
             [T + 'HeaderTests.test_p21_a_header_over_a_lowered_header_cap']),
    'M22': ('P22', [("    if result.code != 0:\n        stage.report.find('L4', bundle.rel, 'git bundle unbundle failed",
                     "    if result.code != 0:\n        raise ToolError('git bundle unbundle failed')\n"
                     "        stage.report.find('L4', bundle.rel, 'git bundle unbundle failed")],
            [T + 'ResolveTests.test_p22_a_truncated_bundle_is_a_finding_not_a_tool_error']),
    'M23a': ('P23', [('    if stage.brief_text is not None and not is_examples(stage.brief_rel):', '    if False:')],
             [T + 'HeredocTests.test_p14_p23_unquoted_heredocs_are_refused_in_sh_files_and_every_shell_fence']),
    'M23b': ('P23', [("            if block['info'].lower() in SHELL_INFOS:",
                      "            if block['info'].lower() in ('sh', 'bash') and block['char'] == '`':")],
             [T + 'HeredocTests.test_p14_p23_unquoted_heredocs_are_refused_in_sh_files_and_every_shell_fence']),
    'M23c': ('P23', [("            while j < n and line[j] in ' \\t':\n                j += 1\n", '')],
             [T + 'HeredocTests.test_p14_p23_unquoted_heredocs_are_refused_in_sh_files_and_every_shell_fence']),
    'M23d': ('P23', [('            if not quoted and any(', '            if any(')],
             [T + 'HeredocTests.test_p23_quoted_delimiters_pass']),
    'M24a': ('P24', [("        if fields.get('security') == 'yes' and len(set(vendor for vendor, _, _ in halves)) < 2:",
                      '        if False:')],
             [T + 'BriefFieldTests.test_p24_security_needs_two_vendors']),
    'M24b': ('P24', [('        if vendor == builder:', '        if False:')],
             [T + 'BriefFieldTests.test_p24_a_half_of_the_builders_vendor']),
    'M24c': ('P24', [('        if len(tasks) > 1:', '        if False:')],
             [T + 'BriefChoiceTests.test_p24_two_task_files_without_brief_are_refused_and_ask_for_it']),
    'M25': ('P25', [('        if rel not in stage.walk.regular or rel not in listed or stage.walk.is_flagged(rel):',
                     '        if False:')],
            [T + 'BriefFieldTests.test_p25_binding_inputs_absent_unlisted_or_escaping']),
    'M26': ('P26', [('    env.update(HOME=home, XDG_CONFIG_HOME=home)', '    pass')],
            [T + 'OfflineTests.test_p09_p26_every_git_call_is_confined']),
    'M27': ('P27', [("    if ref == 'HEAD':\n        return None", '    if True:\n        return None')],
            [T + 'HeaderTests.test_p27_each_refused_ref_name_shape']),
    'M28': ('P28', [('        out, err = proc.communicate(timeout=timeout)',
                     "        out, err = proc.communicate(timeout=None if 'unbundle' in command else timeout)")],
            [T + 'ExitMappingTests.test_p28_a_git_call_that_hangs_is_a_finding']),
    'M29': ('P29', [("    if not heads:\n        return None, 'the bundle advertises no head'",
                     "    if False:\n        return None, 'the bundle advertises no head'")],
            [T + 'HeaderTests.test_p29_a_bundle_that_advertises_no_head']),
    'M30a': ('P30', [('                if candidate == word:', '                if candidate == written:')],
             [T + 'HeredocTests.test_p30_a_quoted_body_cannot_hide_a_later_unquoted_heredoc']),
    'M30b': ('P30', [("        if ch == '#' and (i == 0 or line[i - 1] in WORD_END):", '        if False:')],
             [T + 'HeredocTests.test_p30_comments_are_not_scanned']),
    'M31': ('P31', [("['fsck', '--connectivity-only', '--no-dangling'] + heads",
                     "['fsck', '--connectivity-only', '--no-dangling'] + [sha for sha in heads "
                     "if sha == fields.get('head-sha')]")],
            [T + 'ChainTests.test_p31_a_missing_blob_in_a_bundle_the_brief_does_not_name']),
    'M32': ('P32', [('WALK_DIR_FLAGS = os.O_RDONLY | _DIRECTORY | _NOFOLLOW | _NONBLOCK | _CLOEXEC',
                     'WALK_DIR_FLAGS = os.O_RDONLY | _DIRECTORY | _NONBLOCK | _CLOEXEC')],
            [T + 'WalkTests.test_p32_a_subfolder_swapped_for_a_symlink_is_never_followed']),
    'R1': ('P26', [("    env.update(GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL=os.devnull, GIT_TERMINAL_PROMPT='0',",
                    "    env.update(GIT_TERMINAL_PROMPT='0',")],
           [T + 'OfflineTests.test_p09_p26_every_git_call_is_confined']),
    'R5': ('P9', [("'-c', 'protocol.allow=never', '-c', 'core.hooksPath=' + os.devnull]", "]")],
           [T + 'OfflineTests.test_p09_p26_every_git_call_is_confined']),
    'W01a': ('W-01', [('    gaps = posix_gaps()\n    if gaps:', '    gaps = posix_gaps()\n    if False:')],
             [T + 'PlatformTests.test_w01_the_tool_loads_without_the_posix_only_names_and_refuses_with_2']),
    'W01b': ('W-01', [('DIR_FLAGS = os.O_RDONLY | _DIRECTORY | _NOFOLLOW | _NONBLOCK | _CLOEXEC\n#: A subfolder',
                       'DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | _NOFOLLOW | _NONBLOCK | _CLOEXEC\n#: A subfolder')],
             [T + 'PlatformTests.test_w01_the_tool_loads_without_the_posix_only_names_and_refuses_with_2']),
}

BLOCK = re.compile(r'^(FAIL|ERROR): (\S+) \(([^)]*)\)(?: \((.*)\))?$', re.M)


def run_tests(checkout, out, tests, timeout):
    env = {k: v for k, v in os.environ.items() if not k.startswith('GIT_')}
    env.update(PYTHONDONTWRITEBYTECODE='1', PYTHONPATH='.:tests', HOME=str(out / 'home'), TMPDIR=str(out / 'tmp'),
               OMP_NUM_THREADS='1', OPENBLAS_NUM_THREADS='1', MKL_NUM_THREADS='1', NUMEXPR_NUM_THREADS='1')
    try:
        done = subprocess.run([sys.executable, '-m', 'unittest', *tests], cwd=str(checkout), env=env,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=timeout)
    except subprocess.TimeoutExpired as expired:
        return None, (expired.output or b'').decode('utf-8', 'replace')
    return done.returncode, done.stdout.decode('utf-8', 'replace')


def failures(text):
    """[(kind, test id, the block's text)] for every FAIL and ERROR block of a unittest run."""
    found = []
    parts = re.split(r'^={50,}$', text, flags=re.M)
    for part in parts[1:]:
        match = BLOCK.search(part)
        if match:
            found.append((match.group(1), '%s.%s' % (match.group(3), match.group(2)), part))
    return found


def judge(prop, code, text):
    """(verdict, the FAIL line, the assertion line)."""
    if code is None:
        return 'SURVIVED (run timed out)', '', ''
    if code == 0:
        return 'SURVIVED', '', ''
    blocks = failures(text)
    if any(kind == 'ERROR' for kind, _, _ in blocks):
        first = [part for kind, _, part in blocks if kind == 'ERROR'][0]
        return 'SURVIVED (an ERROR, not a FAIL)', first.strip().splitlines()[0], ''
    tag = re.compile(r'\b%s\b' % re.escape(prop))
    for kind, _, part in blocks:
        assertion = part[part.rfind('AssertionError'):] if 'AssertionError' in part else ''
        assertion = assertion.split('\n----')[0]
        if tag.search(assertion):
            line = part.strip().splitlines()[0]
            said = ' '.join(assertion.split())
            return 'KILLED', line, said[:400]
    return 'SURVIVED (no FAIL names %s)' % prop, blocks[0][2].strip().splitlines()[0] if blocks else '', ''


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    parser.add_argument('outdir', help='a new folder for the clone, HOME, TMPDIR and the results')
    parser.add_argument('--only', help='comma-separated mutant ids')
    parser.add_argument('--timeout', type=int, default=300, help='seconds per test run (default 300)')
    args = parser.parse_args(argv)
    out = Path(args.outdir).resolve()
    out.mkdir(parents=True)
    (out / 'home').mkdir()
    (out / 'tmp').mkdir()
    checkout = out / 'checkout'
    head = subprocess.run(['git', '-C', str(KIT), 'rev-parse', 'HEAD'], stdout=subprocess.PIPE, check=True,
                          universal_newlines=True).stdout.strip()
    dirty = subprocess.run(['git', '-C', str(KIT), 'status', '--porcelain', '--untracked-files=no'],
                           stdout=subprocess.PIPE, check=True, universal_newlines=True).stdout
    subprocess.run(['git', 'clone', '-q', '--no-hardlinks', str(KIT), str(checkout)], check=True)
    subprocess.run(['git', '-C', str(checkout), 'checkout', '-q', '--detach', head], check=True)
    chosen = sorted(MUTANTS, key=lambda m: (m[0] != 'M', int(re.match(r'[A-Z]+(\d+)', m).group(1)), m))
    if args.only:
        wanted = args.only.split(',')
        unknown = [m for m in wanted if m not in MUTANTS]
        if unknown:
            parser.error('unknown mutants: %s' % ', '.join(unknown))
        chosen = [m for m in chosen if m in wanted]
    print('stage lint mutants at %s%s' % (head, ' (the working tree has uncommitted edits: NOT used)' if dirty else ''))
    controls = sorted(set(test for m in chosen for test in MUTANTS[m][2]))
    code, text = run_tests(checkout, out, controls, args.timeout)
    (out / 'control.log').write_text(text)
    control_ok = code == 0
    print('control: %d tests, %s' % (len(controls), 'OK' if control_ok else 'FAILED (exit %r)' % code))
    results = {'head': head, 'control': {'tests': controls, 'ok': control_ok}, 'mutants': []}
    if not control_ok:
        (out / 'results.json').write_text(json.dumps(results, indent=2) + '\n')
        return 1
    target = checkout / LINT
    original = target.read_bytes()
    for mutant in chosen:
        prop, edits, tests = MUTANTS[mutant]
        text = original.decode('utf-8')
        for old, new in edits:
            if text.count(old) != 1:
                raise SystemExit('%s: the text to replace occurs %d times: %r' % (mutant, text.count(old), old[:80]))
            text = text.replace(old, new)
        target.write_bytes(text.encode('utf-8'))
        try:
            code, log = run_tests(checkout, out, tests, args.timeout)
        finally:
            target.write_bytes(original)
        (out / ('%s.log' % mutant)).write_text(log)
        verdict, fail_line, assertion = judge(prop, code, log)
        results['mutants'].append({'mutant': mutant, 'property': prop, 'tests': tests, 'verdict': verdict,
                                   'fail': fail_line, 'assertion': assertion})
        print('%-5s %-5s %-9s %s | %s' % (mutant, prop, verdict.split(' ')[0], fail_line, assertion[:160]))
    killed = sum(1 for row in results['mutants'] if row['verdict'] == 'KILLED')
    results['killed'] = killed
    (out / 'results.json').write_text(json.dumps(results, indent=2) + '\n')
    print('%d of %d mutants KILLED by FAIL on the assertion naming their property' % (killed, len(chosen)))
    return 0 if killed == len(chosen) else 1


if __name__ == '__main__':
    sys.exit(main())
