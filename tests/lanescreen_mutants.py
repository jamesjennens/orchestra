"""Run the lane-screen mutants (kittrial-v0ym S1, at least one per property P1-P32) against disposable copies.

Example from the kit checkout (the output folder must be new)::

    nice -n 10 python3 tests/lanescreen_mutants.py ~/work/v0ym-mutants

The committed HEAD of this checkout is cloned (a local path: no network) into OUTDIR/repo, so uncommitted edits are
neither used nor touched. The control run (every named test, no mutant) runs in a worktree of that clone and must be
OK first. Then, one at a time, each mutant gets a worktree of its own (OUTDIR/mutant): it replaces exact text in one
file (the old string must occur exactly once; a mutant with several places has a tuple of old and one of new strings), runs its named tests in one process with PYTHONDONTWRITEBYTECODE=1,
PYTHONPATH unset and HOME and TMPDIR under OUTDIR, is judged, and its worktree is removed before the next one. A
mutant is KILLED only when the run fails, nothing ERRORs, at least one test FAILs, and the text after an
AssertionError names the mutant's property. Each log and the skipped count of each run go to OUTDIR (results.json
and a table on stdout).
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
ADAPTER = 'tools/nudge/supervisor.py'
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
    # Round 3 (RULING-kv0yms1r3 R10-R16). A fifth item names the file when it is not screen_state.py.
    'colon-parts-are-codes': ('P12', "    parameters = parameters.split(';')\n",
                              "    parameters = re.split('[;:]', parameters)\n",
                              [T + 'DimTests.test_p12_parameters_with_parts_never_make_typed_text_dim',
                               T + 'DimTests.test_p12_a_parameter_with_parts_does_not_end_dim_either']),
    'process-state-ignored': ('P13', '                if group == foreground and state not in self.NOT_LIVE:\n',
                              '                if group == foreground:\n',
                              [T + 'StoppedHarnessTests.test_p13_a_stopped_or_dead_harness_under_a_start_script',
                               T + 'StoppedHarnessTests.test_p13_a_stopped_or_dead_harness_that_is_the_pane_s_command',
                               T + 'StoppedHarnessTests.test_p13_through_the_command'], ADAPTER),
    'pane-not-held': ('P14', '        terminal = held()\n', '        terminal = terminal if held() is not None else None\n',
                      [T + 'HeldPaneTests.test_p14_every_read_is_made_on_the_held_pane',
                       T + 'CommandTests.test_p14_the_command_holds_the_pane_it_found_first']),
    'one-reading-is-enough': ('P15', '    if second != first:\n', '    if False:\n',
                              [T + 'SecondReadingTests.test_p15_a_screen_that_changed_between_two_readings_is_unknown',
                               T + 'CommandTests.test_p15_the_command_reads_twice_for_a_0']),
    'blank-rows-are-empty': ('P16', '        if _blanks(row, index):\n', '        if False:\n',
                             [T + 'BlankBoxTests.test_p16_blank_rows_in_the_box',
                              T + 'BlankBoxTests.test_p16_lit_blanks_in_the_box']),
    'widest-check-dropped': ('P17', '    if len(plain[bottom]) < max(len(text) for text in plain):\n', '    if False:\n',
                             [T + 'BoxShapeTests.test_p17_a_screen_wider_than_the_rules_is_no_box']),
    'rule-length-dropped': ('P18', '    if len(plain[top]) != len(plain[bottom]):\n', '    if False:\n',
                            [T + 'BoxShapeTests.test_p18_the_two_rules_of_the_box_have_one_length']),
    'indent-dropped': ('P19', "        if _text(row[:2]).strip(' '):\n", '        if False:\n',
                       [T + 'BoxShapeTests.test_p19_every_further_row_of_the_box_is_indented']),
    'panel-rows-dropped': ('P20', '        if not all(PANEL_ROW.fullmatch(row) for row in after[1:]):\n',
                           '        if False:\n',
                           [T + 'BoxShapeTests.test_p20_under_the_footer_stand_only_rows_of_the_agent_panel']),
    'forty-is-enough': ('P21', 'NARROWEST = 60\n', 'NARROWEST = 40\n',
                        [T + 'NarrowPaneTests.test_p21_below_60_columns_there_is_no_0',
                         T + 'FixtureTests.test_p1_to_p6_each_recorded_screen_gives_its_state']),
    # Round 4 (RULING-kv0yms1r4 R19-R23). P26 to P31 are the guards of round 3 that had no test.
    'gone-entry-is-no-table': ('P22', "                return []   # the entry of the pane's process is gone or cannot be read\n",
                               '                return None\n',
                               [T + 'NoTableTests.test_p22_an_entry_that_is_gone_or_unreadable_is_no_harness_in_front',
                                T + 'NoTableTests.test_p22_p23_p24_through_the_command'], ADAPTER),
    'unseen-table-is-no-table': ('P22', '        except OSError:\n            return []\n        try:\n            found =',
                                 '        except OSError:\n            return None\n        try:\n            found =',
                                 [T + 'NoTableTests.test_p22_a_table_that_cannot_be_looked_at_is_not_a_missing_one'],
                                 ADAPTER),
    'no-group-is-no-table': ('P23', '                return []   # its terminal has no foreground group\n',
                             '                return None\n',
                             [T + 'NoTableTests.test_p23_no_foreground_group_is_no_harness_in_front',
                              T + 'NoTableTests.test_p22_p23_p24_through_the_command'], ADAPTER),
    'tmux-failure-is-no-table': ('P24', 'not words[2].isdigit():\n                return []\n',
                                 'not words[2].isdigit():\n                return None\n',
                                 [T + 'NoTableTests.test_p24_a_tmux_failure_in_the_group_question_is_no_harness_in_front',
                                  T + 'NoTableTests.test_p22_p23_p24_through_the_command'], ADAPTER),
    'no-pane-is-no-table': ('P24', '            if found is None:\n                return []\n',
                            '            if found is None:\n                return None\n',
                            [T + 'NoTableTests.test_p24_no_pane_and_a_tmux_that_cannot_be_run'], ADAPTER),
    'raised-is-no-table': ('P24', '            return members\n        except (OSError, subprocess.SubprocessError):\n'
                           '            return []\n',
                           '            return members\n        except (OSError, subprocess.SubprocessError):\n'
                           '            return None\n',
                           [T + 'NoTableTests.test_p24_no_pane_and_a_tmux_that_cannot_be_run'], ADAPTER),
    'digits-become-int': ('P25', "    return digits.lstrip('0') or '0'\n", "    return str(int(digits or '0'))\n",
                          [T + 'LongNumberTests.test_p25_a_number_of_any_length_is_read',
                           T + 'LongNumberTests.test_p25_above_the_box_and_in_a_count',
                           T + 'LongNumberTests.test_p25_through_the_command']),
    'upper-controls-dropped': ('P26', "        elif char < ' ' or '\\x7f' <= char <= '\\x9f':\n",
                               "        elif char < ' ':\n",
                               [T + 'GuardTests.test_p26_an_upper_control_character_is_a_doubt',
                                T + 'GuardTests.test_p26_r23_dim_is_not_known_after_an_upper_control_character']),
    'upper-controls-keep-dim': ('P26', "            if char >= '\\x7f':\n", '            if False:\n',
                                [T + 'GuardTests.test_p26_r23_dim_is_not_known_after_an_upper_control_character']),
    'upper-rule-doubt-dropped': ('P27', '    if any(index in doubts for index in range(bottom, len(rows))) or top in doubts:\n',
                                 '    if any(index in doubts for index in range(bottom, len(rows))):\n',
                                 [T + 'GuardTests.test_p27_an_unknown_escape_on_the_upper_rule_is_a_doubt']),
    'footer-doubts-dropped': ('P28', '    if any(index in doubts for index in range(bottom, len(rows))) or top in doubts:\n',
                              '    if False:\n',
                              [T + 'GuardTests.test_p28_an_unknown_escape_in_the_footer_is_a_doubt']),
    'second-blocked-dropped': ('P29', "    if terminal.blocked():\n        return unknown('changed')\n",
                               "    if False:\n        return unknown('changed')\n",
                               [T + 'GuardTests.test_p29_a_pane_blocked_during_the_wait_gives_no_0']),
    'failures-not-shared': ('P30', ('            self.socket, self.failures = socket, []\n\n        @property\n'
                                    '        def failed(self):\n            return bool(self.failures)\n',
                                    'SubprocessError):\n                self.failures.append(args[0])\n',
                                    '_absent(said):\n                self.failures.append(args[0])\n'),
                            ('            self.socket, self.failed = socket, False\n',
                             'SubprocessError):\n                self.failed = True\n',
                             '_absent(said):\n                self.failed = True\n'),
                            [T + 'GuardTests.test_p30_a_tmux_failure_on_the_held_copy_ends_in_50']),
    'is-claude-fallback-dropped': ('P31', 'any(member == name or is_claude(member, program) for member, program in members)\n',
                                   'any(member == name for member, program in members)\n',
                                   [T + 'GuardTests.test_p31_a_pane_named_after_the_harness_with_a_version_named_'
                                    'harness_in_it']),
    'mode-width-dropped': ('P32', '    if _hides_a_run(mode, len(plain[bottom])):\n', '    if False:\n',
                           [T + 'ModeWidthTests.test_p32_bypass_mode_needs_63_columns_for_at_prompt']),
    # The five changes that no test saw in the review of round 4 (CM1 to CM5 of its table, in this order).
    'zeros-at-both-ends': ('P25', "    return digits.lstrip('0') or '0'\n", "    return digits.strip('0') or '0'\n",
                           [T + 'LongNumberTests.test_p25_only_leading_zeros_are_dropped']),
    'group-0-is-a-group': ('P23', '            if first[4] <= 0:\n', '            if first[4] < 0:\n',
                           [T + 'NoTableTests.test_p23_a_process_of_group_0_is_not_in_front_of_a_terminal_without_a_'
                            'group'], ADAPTER),
    'any-word-is-a-number': ('P24', ' or len(words) != 3 or not words[2].isdigit():\n', ' or len(words) != 3:\n',
                             [T + 'NoTableTests.test_p24_self_is_no_process_number'], ADAPTER),
    'more-words-are-read': ('P24', ' or len(words) != 3 or ', ' or len(words) < 3 or ',
                            [T + 'NoTableTests.test_p24_an_answer_with_a_fourth_word_is_not_read'], ADAPTER),
    'group-code-ignored': ('P24', '            if code != 0 or words[:2] != list(server) or len(words) != 3 or ',
                           '            if words[:2] != list(server) or len(words) != 3 or ',
                           [T + 'NoTableTests.test_p24_the_right_words_with_a_failure_code_are_not_read'], ADAPTER),
}


def run(checkout, out, tests):
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE='1', HOME=str(out / 'home'), TMPDIR=str(out / 'tmp'))
    env.pop('PYTHONPATH', None)
    done = subprocess.run([sys.executable, '-m', 'unittest'] + tests, cwd=str(checkout), env=env,
                          capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=1800)
    return done.returncode, done.stdout + done.stderr


def skipped(said):
    found = re.search(r'skipped=([0-9]+)', said.strip().splitlines()[-1] if said.strip() else '')
    return int(found.group(1)) if found else 0


def worktree(repo, path):
    subprocess.run(['git', '-C', str(repo), 'worktree', 'add', '-q', '--detach', str(path), 'HEAD'], check=True)


def remove(repo, path):
    subprocess.run(['git', '-C', str(repo), 'worktree', 'remove', '--force', str(path)], check=True)
    if path.exists():
        raise SystemExit('the worktree %s is still there' % path)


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
    repo = out / 'repo'
    subprocess.run(['git', 'clone', '-q', '--no-hardlinks', str(KIT), str(repo)], check=True)
    head = subprocess.run(['git', '-C', str(repo), 'rev-parse', 'HEAD'], capture_output=True, text=True,
                          check=True).stdout.strip()
    chosen = args.only.split(',') if args.only else list(MUTANTS)
    every = sorted({test for name in chosen for test in MUTANTS[name][3]})
    copy = out / 'mutant'
    worktree(repo, copy)
    try:
        code, said = run(copy, out, every)
    finally:
        remove(repo, copy)
    (out / 'control.log').write_text(said, encoding='utf-8')
    if code != 0:
        print('control run failed; see control.log')
        return 1
    results = {'head': head, 'control': 'OK', 'control_skipped': skipped(said), 'mutants': {}}
    for name in chosen:
        prop, old, new, tests = MUTANTS[name][:4]
        target = MUTANTS[name][4] if len(MUTANTS[name]) > 4 else MODULE
        worktree(repo, copy)
        try:
            path = copy / target
            text = path.read_text(encoding='utf-8')
            places = list(zip(old, new)) if isinstance(old, tuple) else [(old, new)]
            if any(text.count(before) != 1 for before, _ in places):
                results['mutants'][name] = {'property': prop, 'file': target, 'verdict': 'NOT-APPLIED'}
                continue
            for before, after in places:
                text = text.replace(before, after)
            path.write_text(text, encoding='utf-8')
            code, said = run(copy, out, tests)
        finally:
            remove(repo, copy)
        (out / ('%s.log' % name)).write_text(said, encoding='utf-8')
        results['mutants'][name] = {'property': prop, 'file': target, 'verdict': verdict(code, said, prop),
                                    'tests': tests, 'failures': len(re.findall(r'^FAIL: ', said, re.M)),
                                    'skipped': skipped(said),
                                    'summary': said.strip().splitlines()[-1] if said.strip() else ''}
    (out / 'results.json').write_text(json.dumps(results, indent=2), encoding='utf-8')
    print('head %s, control OK, skipped %d' % (head, results['control_skipped']))
    for name, result in results['mutants'].items():
        print('%-22s %-3s %-12s skipped=%s %s' % (name, result['property'], result['verdict'],
                                                  result.get('skipped', '-'), result.get('summary', '')))
    return 0 if all(result['verdict'] == 'KILLED' for result in results['mutants'].values()) else 1


if __name__ == '__main__':
    sys.exit(main())
