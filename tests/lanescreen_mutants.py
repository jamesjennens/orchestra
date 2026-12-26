"""Run the lane-screen mutants (kittrial-v0ym S1, one per property P1-P11) against a disposable clone.

Example from the kit checkout (the output folder must be new)::

    nice -n 10 python3 tests/lanescreen_mutants.py ~/work/v0ym-mutants

The committed HEAD of this checkout is cloned (a local path: no network) into OUTDIR/checkout, so uncommitted edits
are neither used nor touched. Each mutant replaces exact text in tools/lanescreen/screen_state.py (the old string must
occur exactly once), runs its named tests in one process with PYTHONDONTWRITEBYTECODE=1, PYTHONPATH unset and HOME
and TMPDIR under OUTDIR, then restores the file. A mutant is KILLED only when the run fails, nothing ERRORs, at least
one test FAILs, and the text after an AssertionError names the mutant's property. The control run (every named test,
no mutant) must be OK first. Results go to OUTDIR/results.json and a table on stdout.
"""
import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path

KIT = Path(__file__).resolve().parents[1]
MODULE = 'tools/lanescreen/screen_state.py'
T = 'tests.test_lanescreen.'

#: name: (property, old, new, [test ids]); the names are the ones of the brief.
MUTANTS = {
    'sign-above-box': ('P1', '    working = WORKING_SIGN in segments\n',
                       "    working = WORKING_SIGN in segments or any(WORKING_SIGN in text or 'still running' in text "
                       "for text in plain)\n",
                       [T + 'AboveTheBoxTests.test_p1_signs_above_the_box_do_not_count',
                        T + 'FixtureTests.test_p1_to_p6_each_recorded_screen_gives_its_state']),
    'typed-is-zero': ('P2', '        return EXIT_TYPED\n', '        return 0\n',
                      [T + 'FixtureTests.test_p2_exit_code_0_only_at_the_prompt_with_an_empty_box',
                       T + 'CommandTests.test_p2_the_exit_codes_of_the_command']),
    'no-dim-test': ('P3', "        lit = ''.join(char for char, dim in row[2:] if not dim).strip(' ')\n",
                    "        lit = ''.join(char for char, dim in row[2:]).strip(' ')\n",
                    [T + 'GreyTextTests.test_p3_grey_text_in_the_box_is_not_typed',
                     T + 'FixtureTests.test_p1_to_p6_each_recorded_screen_gives_its_state']),
    'default-at-prompt': ('P4', "    return Classification('UNKNOWN', None, reason)\n",
                          "    return Classification('AT_PROMPT', None, None)\n",
                          [T + 'UnknownTests.test_p4_what_is_not_recognised_is_unknown',
                           T + 'FixtureTests.test_p1_to_p6_each_recorded_screen_gives_its_state']),
    'shell-only': ('P5', '    background = BACKGROUND_SIGN in segments or bool(kinds)\n',
                   "    background = 'shell' in kinds\n",
                   [T + 'BackgroundTests.test_p5_every_kind_of_background_run_is_background',
                    T + 'FixtureTests.test_p1_to_p6_each_recorded_screen_gives_its_state']),
    'box-before-dialog': ('P6', '    if last in DIALOG_ROWS:\n', '    if last in DIALOG_ROWS and len(rules) < 2:\n',
                          [T + 'DialogTests.test_p6_options_between_two_full_rules_are_no_box',
                           T + 'DialogTests.test_p6_dialogs_are_dialogs']),
    'prints-the-text': ('P7', "        print(state + (' ' + detail if detail else ''))\n",
                        "        print(state + (' ' + detail if detail else ''), terminal.styled_screen()[-600:])\n",
                        [T + 'CommandTests.test_p7_the_command_prints_no_text_of_the_box_and_only_reads']),
    # Round 2 (RULING-kv0yms1r2 R6-R8).
    'no-bypass-mode': ('P8', "'⏵⏵ auto mode on', '⏵⏵ bypass permissions on',\n", "'⏵⏵ auto mode on',\n",
                       [T + 'BypassTests.test_p8_a_bypass_screen_reads_like_the_same_screen_in_auto_mode',
                        T + 'BypassTests.test_p8_each_of_the_five_modes_reads_the_same']),
    'only-one-shell': ('P9', "        if count < 1 or (count == 1) != (found.group(3) == ''):\n",
                       "        if count != 1 or found.group(3):\n",
                       [T + 'CountTests.test_p9_counts_above_one',
                        T + 'FixtureTests.test_p1_to_p6_each_recorded_screen_gives_its_state']),
    'shell-is-enough': ('P10', "    if name not in SHELLS and not VERSION.fullmatch(name):\n        return False\n",
                        "    if name in SHELLS:\n        return True\n    if not VERSION.fullmatch(name):\n"
                        "        return False\n",
                        [T + 'StartScriptTests.test_p10_a_shell_counts_only_while_the_harness_is_in_its_foreground_group',
                         T + 'ProcessTableTests.test_p10_after_the_harness_ended',
                         T + 'ProcessTableTests.test_p10_through_the_command']),
    'version-name-is-enough': ('P11', "    return name == 'claude' or (VERSION.fullmatch(name or '') is not None and "
                               "_in_versions(program))\n",
                               "    return name == 'claude' or VERSION.fullmatch(name or '') is not None\n",
                               [T + 'StartScriptTests.test_p11_a_version_name_counts_only_with_its_program_in_'
                                'claude_versions']),
}


def run(checkout, out, tests):
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE='1', HOME=str(out / 'home'), TMPDIR=str(out / 'tmp'))
    env.pop('PYTHONPATH', None)
    done = subprocess.run([sys.executable, '-m', 'unittest'] + tests, cwd=str(checkout), env=env,
                          capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=1800)
    return done.returncode, done.stdout + done.stderr


def verdict(code, said, prop):
    after = said.split('AssertionError', 1)[1] if 'AssertionError' in said else ''
    if code == 0:
        return 'SURVIVED'
    if re.search(r'^ERROR: ', said, re.M):
        return 'ERROR'
    if not re.search(r'^FAIL: ', said, re.M) or not re.search(r'\b%s\b' % prop, after):
        return 'UNNAMED'
    return 'KILLED'


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('outdir')
    parser.add_argument('--only', help='comma-separated mutant names')
    args = parser.parse_args(argv)
    out = Path(args.outdir).resolve()
    out.mkdir(parents=True)
    for name in ('home', 'tmp'):
        (out / name).mkdir()
    checkout = out / 'checkout'
    subprocess.run(['git', 'clone', '-q', '--no-hardlinks', str(KIT), str(checkout)], check=True)
    head = subprocess.run(['git', '-C', str(checkout), 'rev-parse', 'HEAD'], capture_output=True, text=True,
                          check=True).stdout.strip()
    chosen = args.only.split(',') if args.only else list(MUTANTS)
    every = sorted({test for name in chosen for test in MUTANTS[name][3]})
    code, said = run(checkout, out, every)
    (out / 'control.log').write_text(said, encoding='utf-8')
    if code != 0:
        print('control run failed; see control.log')
        return 1
    path = checkout / MODULE
    original = path.read_bytes()
    results = {'head': head, 'control': 'OK', 'mutants': {}}
    for name in chosen:
        prop, old, new, tests = MUTANTS[name]
        text = original.decode('utf-8')
        if text.count(old) != 1:
            results['mutants'][name] = {'property': prop, 'verdict': 'NOT-APPLIED'}
            continue
        path.write_bytes(text.replace(old, new).encode('utf-8'))
        try:
            code, said = run(checkout, out, tests)
        finally:
            path.write_bytes(original)
        (out / ('%s.log' % name)).write_text(said, encoding='utf-8')
        results['mutants'][name] = {'property': prop, 'verdict': verdict(code, said, prop), 'tests': tests,
                                    'summary': said.strip().splitlines()[-1] if said.strip() else ''}
    (out / 'results.json').write_text(json.dumps(results, indent=2), encoding='utf-8')
    print('head %s, control OK' % head)
    for name, result in results['mutants'].items():
        print('%-18s %-3s %-12s %s' % (name, result['property'], result['verdict'], result.get('summary', '')))
    return 0 if all(result['verdict'] == 'KILLED' for result in results['mutants'].values()) else 1


if __name__ == '__main__':
    sys.exit(main())
