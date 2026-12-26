"""What a lane's terminal shows, read from its screen (kittrial-v0ym S1): tools/lanescreen/.

The fixtures in tests/fixtures/lanescreen/ are screens of Claude Code 2.1.332, recorded by the builder on a private
tmux server with neutral prompts (``capture-pane -p -e``), and scrubbed. Each test names the property it guards:

  P1  only the footer, the box and the dialog's last row decide, never text above them
  P2  exit code 0 only at the prompt with an empty box
  P3  a grey suggestion is not typed text
  P4  what is not recognised is UNKNOWN, never AT_PROMPT
  P5  a background run of any kind is BACKGROUND, not WORKING and not AT_PROMPT
  P6  a dialog is never read as a box, also when its options stand between two rules
  P7  nothing is typed, restarted or written, and the text of the box is never printed
  P8  a screen in bypass mode reads like the same screen in the other modes (round 2, R6)
  P9  a count above one is a background run, and detail names it without the s (R7)
  P10 a shell in the foreground counts as the harness only while the harness runs in the same foreground process
      group (R8)
  P11 a process that is only named like a version is not the harness (R8)
"""
import getpass
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

KIT = Path(__file__).resolve().parents[1]
TOOL = KIT / 'tools' / 'lanescreen'
FIXTURES = KIT / 'tests' / 'fixtures' / 'lanescreen'
sys.path.insert(0, str(TOOL))
sys.path.insert(0, str(KIT / 'tools' / 'nudge'))
try:
    import screen_state
except ImportError:
    screen_state = None
import supervisor  # noqa: E402

PERMISSION = 'Esc to cancel · Tab to amend'
QUESTION = 'Enter to select · ↑/↓ to navigate · Esc to cancel'
CONFIRM = 'Enter to confirm · Esc to cancel'
#: fixture: (state, detail, line, properties it guards)
EXPECTED = {
    'dialog-trust-start': ('DIALOG', None, CONFIRM, 'P6'),
    'dialog-trust': ('DIALOG', None, CONFIRM, 'P6'),
    'dialog-permission': ('DIALOG', None, PERMISSION, 'P6'),
    'dialog-permission-3': ('DIALOG', None, PERMISSION, 'P6'),
    'dialog-permission-write': ('DIALOG', None, PERMISSION, 'P6'),
    'dialog-permission-40col': ('DIALOG', None, PERMISSION, 'P6'),
    'dialog-question': ('DIALOG', None, QUESTION, 'P6'),
    'prompt-auto-start': ('AT_PROMPT', None, None, 'P2 P3'),
    'prompt-manual': ('AT_PROMPT', None, None, 'P2 P3'),
    'prompt-accept-edits': ('AT_PROMPT', None, None, 'P2 P3'),
    'prompt-plan': ('AT_PROMPT', None, None, 'P2 P3'),
    'prompt-auto': ('AT_PROMPT', None, None, 'P2 P3'),
    'prompt-60col': ('AT_PROMPT', None, None, 'P2 P3'),
    'prompt-40col': ('AT_PROMPT', None, None, 'P2 P3'),
    'prompt-40col-accept-edits': ('AT_PROMPT', None, None, 'P2 P3'),
    'prompt-after-turn': ('AT_PROMPT', None, None, 'P2'),
    'prompt-after-esc': ('AT_PROMPT', None, None, 'P2'),
    'prompt-40col-agent-done': ('AT_PROMPT', None, None, 'P2 P5'),
    'prompt-status-line': ('AT_PROMPT', None, None, 'P1 P2 P3'),
    'prompt-suggestion': ('AT_PROMPT', None, None, 'P3'),
    'prompt-suggestion-after-reply': ('AT_PROMPT', None, None, 'P3'),
    'prompt-typed': ('AT_PROMPT', 'typed chars=11', None, 'P2'),
    'prompt-typed-lines': ('AT_PROMPT', 'typed chars=51', None, 'P2'),
    'prompt-typed-wrapped': ('AT_PROMPT', 'typed chars=275', None, 'P2'),
    'prompt-shell-mode-typed': ('AT_PROMPT', 'typed chars=9', None, 'P2'),
    'prompt-typed-agent-done': ('AT_PROMPT', 'typed chars=16', None, 'P2'),
    'prompt-status-line-typed': ('AT_PROMPT', 'typed chars=22', None, 'P1 P2'),
    'working-40col': ('WORKING', None, None, 'P2'),
    'working-60col': ('WORKING', None, None, 'P2'),
    'working-foreground-shell': ('WORKING', None, None, 'P2'),
    'working-with-shell': ('WORKING', None, None, 'P2 P5'),
    'working-status-line': ('WORKING', None, None, 'P2'),
    'working-typed': ('WORKING', 'typed chars=18', None, 'P2'),
    'working-queued': ('WORKING', 'queued', None, 'P2 P3'),
    'background-shell': ('BACKGROUND', 'shell', None, 'P5'),
    'background-shell-line-above': ('BACKGROUND', 'shell', None, 'P1 P5'),
    'background-shell-typed': ('BACKGROUND', 'shell typed chars=13', None, 'P5'),
    'background-agent': ('BACKGROUND', 'agent', None, 'P5'),
    'background-agent-40col': ('BACKGROUND', 'agent', None, 'P5'),
    'background-agent-typed': ('BACKGROUND', 'agent typed chars=16', None, 'P5'),
    'background-monitor': ('BACKGROUND', 'monitor', None, 'P5'),
    'background-monitor-typed': ('BACKGROUND', 'monitor typed chars=18', None, 'P5'),
    'unknown-cut-60col': ('UNKNOWN', 'cut', None, 'P4'),
    'unknown-cut-40col': ('UNKNOWN', 'cut', None, 'P4'),
    'unknown-cut-40col-plan': ('UNKNOWN', 'cut', None, 'P4'),
    'unknown-ctrl-c': ('UNKNOWN', 'footer', None, 'P4'),
    # Round 2: bypass mode (R6) and counts above one (R7), recorded on a session started by a shell script.
    'bypass-start': ('AT_PROMPT', None, None, 'P8'),
    'bypass-suggestion': ('AT_PROMPT', None, None, 'P8 P3'),
    'bypass-empty': ('AT_PROMPT', None, None, 'P8'),
    'bypass-typed': ('AT_PROMPT', 'typed chars=12', None, 'P8 P2'),
    'bypass-working': ('WORKING', None, None, 'P8'),
    'bypass-working-typed': ('WORKING', 'typed chars=16', None, 'P8'),
    'bypass-background-shell': ('BACKGROUND', 'shell', None, 'P8 P5'),
    'bypass-background-2-shells': ('BACKGROUND', 'shell', None, 'P8 P9'),
    'bypass-background-2-shells-typed': ('BACKGROUND', 'shell typed chars=13', None, 'P8 P9'),
    'background-2-shells-auto': ('BACKGROUND', 'shell', None, 'P9'),
    'background-2-shells-manual': ('BACKGROUND', 'shell', None, 'P9'),
    'background-2-shells-accept-edits': ('BACKGROUND', 'shell', None, 'P9'),
    'background-2-shells-plan': ('BACKGROUND', 'shell', None, 'P9'),
    'background-2-shells-2-monitors': ('BACKGROUND', 'monitor shell', None, 'P9'),
    'background-2-monitors': ('BACKGROUND', 'monitor', None, 'P9'),
    'background-2-monitors-typed': ('BACKGROUND', 'monitor typed chars=18', None, 'P9'),
}
#: Read by the PANE_BLOCKED tests: the screen behind them must not matter.
BLOCKED = ('blocked-copymode', 'blocked-dead')
#: Text that stands in a box of the fixtures, typed or grey: none of it may ever be printed (P7).
BOX_TEXTS = ('hello draft', 'first draft line', 'long draft word', 'sleep 50', 'note while', 'a draft while busy',
             'typed with status line', 'run the probe again', 'run it in the background', 'write a test for')
STATE_LINE = re.compile(r'(AT_PROMPT|WORKING|BACKGROUND|DIALOG|INPUT_PAUSED|UNAVAILABLE|PANE_BLOCKED|NO_PANE|UNKNOWN|'
                        r'TMUX_FAILED)( [a-z0-9=+ -]+)?\n')


def fixture(name):
    return (FIXTURES / (name + '.ansi')).read_text(encoding='utf-8')


def rows_of(text):
    return text.split('\n')


class FakeTerminal(supervisor.Terminal):
    """A terminal that only shows: typing or restarting is a failure of P7."""

    def __init__(self, styled, foreground='claude', present=True, blocked=False, why=None, plain_only=False,
                 group=None):
        self.styled, self.running, self.present, self.stuck, self.why = styled, foreground, present, blocked, why
        self.plain_only, self.group = plain_only, group

    def foreground_group(self):
        return self.group

    def exists(self):
        return self.present

    def blocked(self):
        return self.stuck

    def blocked_detail(self):
        return self.why

    def foreground(self):
        return self.running

    def screen(self):
        return re.sub(r'\x1b\[[0-9;:]*m', '', self.styled)

    def styled_screen(self):
        return None if self.plain_only else self.styled

    def type_line(self, text):
        raise AssertionError('P7 classify typed into the terminal')

    def restart(self, command):
        raise AssertionError('P7 classify restarted the terminal')


CLAUDE = {'harness': 'claude', 'target': '=lane:', 'prompt': '.*'}

FAKE_TMUX = r'''#!PYTHON
import json, os, re, sys
args = sys.argv[1:]
with open(os.environ['FAKE_TMUX_LOG'], 'a', encoding='utf-8') as log:
    log.write(json.dumps(args) + '\n')
if args[:1] == ['-L']:
    args = args[2:]
with open(os.environ['FAKE_TMUX_STATE'], encoding='utf-8') as handle:
    state = json.load(handle)
if state.get('absent'):
    sys.stderr.write("can't find session: lane\n")
    sys.exit(1)
if state.get('broken'):
    sys.stderr.write('server exited unexpectedly\n')
    sys.exit(1)
values = {'session_name': 'lane', 'pane_id': '%7', 'pid': '100', 'start_time': '200',
          'pane_current_command': state.get('foreground', 'claude'), 'pane_pid': state.get('pane_pid', '100'), 'pane_in_mode': state.get('mode', '0'),
          'pane_dead': state.get('dead', '0'), 'pane_input_off': '0', 'pane_synchronized': '0'}
commands, current = [], []
for arg in args:
    if arg == ';':
        commands.append(current)
        current = []
    else:
        current.append(arg)
commands.append(current)
out = []
for command in commands:
    if command[0] == 'display-message':
        out.append(re.sub(r'#\{(\w+)\}', lambda m: values[m.group(1)], command[-1]) + '\n')
    elif command[0] == 'capture-pane':
        with open(state['screen'], encoding='utf-8') as handle:
            shown = handle.read()
        out.append(shown if '-e' in command else re.sub(r'\x1b\[[0-9;:]*m', '', shown))
    else:
        sys.stderr.write('the fake tmux does not know ' + command[0] + '\n')
        sys.exit(3)
sys.stdout.write(''.join(out))
'''


class Needed(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(screen_state, 'P1 P2 P3 P4 P5 P6 P7: tools/lanescreen/screen_state.py is missing')


class FixtureTests(Needed):

    def test_every_fixture_is_listed_and_read(self):
        on_disk = sorted(path.stem for path in FIXTURES.glob('*'))
        self.assertEqual(on_disk, sorted(list(EXPECTED) + list(BLOCKED)),
                         'P1 P4 a fixture that no test reads must not be committed')

    def test_p1_to_p6_each_recorded_screen_gives_its_state(self):
        for name, (state, detail, line, guards) in EXPECTED.items():
            with self.subTest(fixture=name):
                got = screen_state.classify(FakeTerminal(fixture(name)), CLAUDE)
                self.assertEqual(tuple(got), (state, line, detail), '%s %s' % (guards, name))

    def test_p2_exit_code_0_only_at_the_prompt_with_an_empty_box(self):
        for name, (state, detail, line, guards) in EXPECTED.items():
            with self.subTest(fixture=name):
                code = screen_state.exit_code(screen_state.classify(FakeTerminal(fixture(name)), CLAUDE))
                if state == 'AT_PROMPT' and detail is None:
                    self.assertEqual(code, 0, 'P2 %s' % name)
                elif state == 'AT_PROMPT':
                    self.assertEqual(code, 12, 'P2 typed text at the prompt has its own code: %s' % name)
                else:
                    self.assertNotEqual(code, 0, 'P2 %s' % name)

    def test_p2_every_exit_code(self):
        self.assertEqual(screen_state.EXIT, {
            'AT_PROMPT': 0, 'WORKING': 10, 'BACKGROUND': 11, 'DIALOG': 20, 'INPUT_PAUSED': 21, 'UNAVAILABLE': 22,
            'PANE_BLOCKED': 30, 'NO_PANE': 31, 'UNKNOWN': 40}, 'P2')
        self.assertEqual((screen_state.EXIT_TYPED, screen_state.EXIT_TMUX, screen_state.EXIT_USAGE), (12, 50, 2), 'P2')
        Classification = screen_state.Classification
        self.assertEqual(screen_state.exit_code(Classification('AT_PROMPT', None, 'typed chars=1')), 12, 'P2')
        self.assertEqual(screen_state.exit_code(Classification('BACKGROUND', None, 'shell typed chars=1')), 11, 'P2')

    def test_the_interface_is_the_one_wxae_9_4_needs_plus_background(self):
        self.assertEqual(screen_state.Classification._fields, ('state', 'line', 'detail'))
        self.assertEqual(set(screen_state.STATES), {'AT_PROMPT', 'WORKING', 'DIALOG', 'INPUT_PAUSED', 'UNAVAILABLE',
                                                    'PANE_BLOCKED', 'NO_PANE', 'UNKNOWN', 'BACKGROUND'})


class AboveTheBoxTests(Needed):
    """P1: the signs are judged where they stand. Lines further up are the model's text or old output."""

    IMPOSTORS = ('  ⏸ manual mode on · 1 shell · esc to interrupt · ↓ to manage',
                 '✻ Crunched for 1s · done 7:28 AM · 1 shell still running',
                 '  ⏵⏵ auto mode on · 1 monitor · ↓ to manage', '  ● main', '  ◯ helper-agent  Run sleep 60',
                 'Esc to cancel · Tab to amend', '❯\xa0hello draft', ' Do you want to proceed?')

    def above(self, name, lines):
        rows = rows_of(fixture(name))
        top = max(index for index, row in enumerate(rows) if '─' * 20 in row)
        top = max(index for index, row in enumerate(rows[:top]) if '─' * 20 in row)
        return '\n'.join(rows[:top] + list(lines) + rows[top:])

    def test_p1_signs_above_the_box_do_not_count(self):
        for name in ('prompt-manual', 'prompt-auto', 'prompt-typed', 'background-shell', 'working-typed'):
            state, detail, line, _ = EXPECTED[name]
            for impostor in self.IMPOSTORS:
                with self.subTest(fixture=name, impostor=impostor):
                    got = screen_state.claude_screen(self.above(name, [impostor]))
                    self.assertEqual(tuple(got), (state, line, detail), 'P1 %s' % impostor)

    def test_p1_a_status_line_that_looks_like_a_footer_does_not_count(self):
        styled = fixture('prompt-status-line').replace('probe-status-line',
                                                       '⏵⏵ auto mode on · 1 shell · esc to interrupt · ↓ to manage')
        self.assertEqual(tuple(screen_state.claude_screen(styled)), ('AT_PROMPT', None, None), 'P1')

    def test_p1_the_old_footer_of_a_dead_pane_is_not_read(self):
        terminal = FakeTerminal(fixture('blocked-dead'), foreground='env', blocked=True, why='dead')
        self.assertEqual(tuple(screen_state.classify(terminal, CLAUDE)), ('PANE_BLOCKED', None, 'dead'), 'P1')


class GreyTextTests(Needed):

    def test_p3_grey_text_in_the_box_is_not_typed(self):
        for name in ('prompt-suggestion', 'prompt-suggestion-after-reply', 'prompt-manual', 'working-queued'):
            with self.subTest(fixture=name):
                got = screen_state.claude_screen(fixture(name))
                self.assertNotIn('typed', (got.detail or '').split(), 'P3 %s' % name)

    def test_p3_the_same_text_lit_is_typed(self):
        lit = fixture('prompt-suggestion').replace('\x1b[2mrun the probe again', '\x1b[22mrun the probe again')
        self.assertIn('\x1b[22mrun the probe again', lit)
        self.assertEqual(tuple(screen_state.claude_screen(lit)), ('AT_PROMPT', None, 'typed chars=19'), 'P3')

    def test_p3_without_the_escapes_nothing_is_guessed(self):
        terminal = FakeTerminal(fixture('prompt-suggestion'), plain_only=True)
        self.assertEqual(tuple(screen_state.classify(terminal, CLAUDE)), ('UNKNOWN', None, 'no-style'), 'P3 P4')

    def test_p3_the_dim_attribute_is_followed_across_rows_and_codes(self):
        cells = screen_state.cells('\x1b[2ma\nb\x1b[0mc\x1b[0;2md\x1b[22me\x1b[38;5;2mf\x1b[2;37mg\x1b[mh')
        self.assertEqual([[dim for _, dim in row] for row in cells],
                         [[True], [True, False, True, False, False, True, False]], 'P3')


class UnknownTests(Needed):
    """P4: every state needs a positive sign; what is not recognised is UNKNOWN."""

    def changed(self, name, old, new):
        styled = fixture(name)
        self.assertEqual(styled.count(old), 1, (name, old))
        return styled.replace(old, new)

    def test_p4_what_is_not_recognised_is_unknown(self):
        cases = {
            'a hint of another version': self.changed('prompt-manual', '? for shortcuts', '? for help'),
            'a mode of another version': self.changed('prompt-auto', 'auto mode on', 'turbo mode on'),
            'a count that was not recorded': self.changed('background-shell', '\x1b[49m1 shell\x1b', '\x1b[49m0 shells\x1b'),
            'a run of a kind not recorded': self.changed('background-shell', '\x1b[49m1 shell\x1b', '\x1b[49m1 tunnel\x1b'),
            'a row under the footer': fixture('prompt-manual').rstrip('\n') + '\n  something new\n',
            'a box without its prompt': self.changed('prompt-typed', '❯\xa0hello', '>\xa0hello'),
            'a dialog of another version': self.changed('dialog-permission', PERMISSION, 'Esc to go back'),
            'a blank screen': '\n' * 40,
            'plain text': 'hello\nworld\n',
            'one rule only': '─' * 120 + '\n❯\xa0\n',
        }
        for case, styled in cases.items():
            with self.subTest(case=case):
                got = screen_state.claude_screen(styled)
                self.assertEqual(got.state, 'UNKNOWN', 'P4 %s' % case)
                self.assertNotEqual(screen_state.exit_code(got), 0, 'P4 %s' % case)

    def test_p4_a_pane_narrower_than_any_recorded_is_unknown(self):
        rows = [row.replace('─' * 40, '─' * 39) for row in rows_of(fixture('prompt-40col'))]
        self.assertEqual(tuple(screen_state.claude_screen('\n'.join(rows))), ('UNKNOWN', None, 'narrow'), 'P4')

    def test_p4_a_cut_footer_is_unknown_also_when_it_shows_a_run(self):
        for name in ('unknown-cut-40col', 'unknown-cut-60col', 'unknown-cut-40col-plan'):
            with self.subTest(fixture=name):
                self.assertEqual(screen_state.claude_screen(fixture(name)).detail, 'cut', 'P4 %s' % name)

    def test_p4_codex_agy_and_any_other_harness_are_unconfirmed(self):
        for harness in ('codex', 'agy', 'copilot'):
            with self.subTest(harness=harness):
                got = screen_state.classify(FakeTerminal(fixture('prompt-manual'), foreground=harness),
                                            {'harness': harness})
                self.assertEqual(tuple(got), ('UNKNOWN', None, 'unconfirmed'), 'P4')

    def test_p4_another_program_in_the_pane_is_not_the_harness(self):
        for foreground in ('bash', None, ''):
            with self.subTest(foreground=foreground):
                got = screen_state.classify(FakeTerminal(fixture('prompt-manual'), foreground=foreground), CLAUDE)
                self.assertEqual(tuple(got), ('UNKNOWN', None, 'not-harness'), 'P4')

    def test_p4_r5_two_signs_that_disagree_give_unknown(self):
        working = fixture('working-60col').rstrip('\n') + '\n' + PERMISSION + '\n'
        self.assertEqual(tuple(screen_state.claude_screen(working)), ('UNKNOWN', None, 'conflict'), 'P4 P6 R5')
        lit = self.changed('working-60col', '\x1b[2m❯\xa0', '\x1b[39m❯\xa0')
        self.assertEqual(tuple(screen_state.claude_screen(lit)), ('UNKNOWN', None, 'conflict'), 'P4 R5')
        shell = self.changed('prompt-manual', '⏸ manual mode on', '! for shell mode')
        self.assertEqual(tuple(screen_state.claude_screen(shell)), ('UNKNOWN', None, 'conflict'), 'P4 R5')


class BackgroundTests(Needed):

    def test_p5_every_kind_of_background_run_is_background(self):
        for name in ('background-shell', 'background-shell-typed', 'background-agent', 'background-agent-typed',
                     'background-agent-40col', 'background-monitor', 'background-monitor-typed'):
            with self.subTest(fixture=name):
                got = screen_state.claude_screen(fixture(name))
                self.assertEqual(got.state, 'BACKGROUND', 'P5 %s' % name)
                self.assertEqual(screen_state.exit_code(got), 11, 'P5 %s' % name)

    def test_p5_the_manage_sign_alone_is_background(self):
        styled = fixture('background-agent').split('\n')
        cut = '\n'.join(row for row in styled if '● main' not in row and '◯ helper-agent' not in row)
        self.assertEqual(tuple(screen_state.claude_screen(cut)), ('BACKGROUND', None, None), 'P5 R2')

    def test_p5_a_turn_that_runs_beside_a_background_shell_is_working(self):
        self.assertEqual(screen_state.claude_screen(fixture('working-with-shell')).state, 'WORKING', 'P5')


class DialogTests(Needed):

    def test_p6_dialogs_are_dialogs(self):
        for name, (state, detail, line, _) in EXPECTED.items():
            if state == 'DIALOG':
                with self.subTest(fixture=name):
                    got = screen_state.claude_screen(fixture(name))
                    self.assertEqual((got.state, got.line), ('DIALOG', line), 'P6 %s' % name)
                    self.assertNotEqual(screen_state.exit_code(got), 0, 'P6 %s' % name)

    def test_p6_options_between_two_full_rules_are_no_box(self):
        """Screen 09 cut so that the first row between the two rules is the option with ❯ (ruling R3)."""
        rows = rows_of(fixture('dialog-question'))
        rules = [index for index, row in enumerate(rows) if '─' * 120 in row]
        first = next(index for index in range(rules[-2], rules[-1]) if '❯' in rows[index])
        cut = rows[:rules[-2] + 1] + rows[first:]
        options = cut[rules[-2] + 1]
        self.assertIn('❯', options)
        for variant in (cut, cut[:rules[-2] + 1] + [options.replace('❯\x1b[39m ', '❯\xa0')] + cut[rules[-2] + 2:]):
            with self.subTest(variant=len(variant)):
                got = screen_state.claude_screen('\n'.join(variant))
                self.assertEqual((got.state, got.line), ('DIALOG', QUESTION), 'P6')

    def test_p6_line_is_only_ever_a_fixed_dialog_row(self):
        self.assertEqual(screen_state.DIALOG_ROWS, (PERMISSION, QUESTION, CONFIRM))


class TerminalTests(Needed):

    def test_no_pane_and_a_blocked_pane(self):
        self.assertEqual(tuple(screen_state.classify(FakeTerminal('', present=False), CLAUDE)),
                         ('NO_PANE', None, None))
        for why, detail in (('dead', 'dead'), ('mode', 'mode'), (None, 'mode')):
            with self.subTest(why=why):
                got = screen_state.classify(FakeTerminal(fixture('blocked-copymode'), blocked=True, why=why), CLAUDE)
                self.assertEqual(tuple(got), ('PANE_BLOCKED', None, detail), 'P4')

    def test_p7_classify_only_reads(self):
        """Every fixture, every terminal state: the fake fails the test if anything is typed or restarted."""
        for name in list(EXPECTED) + list(BLOCKED):
            for blocked in (False, True):
                with self.subTest(fixture=name, blocked=blocked):
                    screen_state.classify(FakeTerminal(fixture(name), blocked=blocked), CLAUDE)

    def test_p7_the_source_holds_no_call_that_types_or_restarts(self):
        for path in (TOOL / 'screen_state.py', TOOL / 'lane-screen'):
            source = path.read_text(encoding='utf-8')
            for word in ('type_line', 'restart', 'send-keys', 'respawn-pane', 'paste-buffer', 'load-buffer',
                         'set-buffer', 'kill-', "open(", 'write_text', 'write_bytes', 'os.remove', 'unlink'):
                with self.subTest(file=path.name, word=word):
                    self.assertNotIn(word, source, 'P7 %s in %s' % (word, path.name))


class CommandTests(Needed):
    """lane-screen run as a program against a fake tmux that replays a fixture and logs every call."""

    def setUp(self):
        super().setUp()
        self.root = Path(tempfile.mkdtemp(prefix='lanescreen-'))
        self.addCleanup(shutil.rmtree, self.root)
        self.tmux = self.root / 'bin' / 'tmux'
        self.tmux.parent.mkdir()
        self.tmux.write_text(FAKE_TMUX.replace('PYTHON', sys.executable), encoding='utf-8')
        self.tmux.chmod(stat.S_IRWXU)
        self.state, self.log = self.root / 'state.json', self.root / 'tmux.log'
        self.cwd = self.root / 'cwd'
        self.cwd.mkdir()

    def run_command(self, name=None, *extra, **state):
        if name:
            state['screen'] = str(FIXTURES / (name + '.ansi'))
        self.state.write_text(json.dumps(state), encoding='utf-8')
        env = dict(os.environ, FAKE_TMUX_STATE=str(self.state), FAKE_TMUX_LOG=str(self.log),
                   HOME=str(self.cwd), TMPDIR=str(self.cwd), PYTHONDONTWRITEBYTECODE='1')
        env.pop('PYTHONPATH', None)
        return subprocess.run([sys.executable, str(TOOL / 'lane-screen'), '=lane:', '--harness', 'claude',
                               '--tmux', str(self.tmux)] + list(extra),
                              capture_output=True, text=True, encoding='utf-8', cwd=str(self.cwd), env=env, timeout=60)

    def test_p2_the_exit_codes_of_the_command(self):
        for name, code, line in (('prompt-manual', 0, 'AT_PROMPT\n'), ('prompt-typed', 12, 'AT_PROMPT typed chars=11\n'),
                                 ('working-typed', 10, 'WORKING typed chars=18\n'),
                                 ('background-monitor', 11, 'BACKGROUND monitor\n'),
                                 ('dialog-question', 20, 'DIALOG\n'), ('unknown-cut-40col', 40, 'UNKNOWN cut\n')):
            with self.subTest(fixture=name):
                done = self.run_command(name)
                self.assertEqual((done.returncode, done.stdout, done.stderr), (code, line, ''), 'P2 %s' % name)

    def test_pane_states_of_the_command(self):
        cases = ((dict(absent=True), 31, 'NO_PANE\n'), (dict(dead='1'), 30, 'PANE_BLOCKED dead\n'),
                 (dict(mode='1'), 30, 'PANE_BLOCKED mode\n'), (dict(foreground='bash'), 40, 'UNKNOWN not-harness\n'),
                 (dict(broken=True), 50, 'TMUX_FAILED\n'))
        for state, code, line in cases:
            with self.subTest(state=state):
                done = self.run_command('prompt-manual', **state)
                self.assertEqual((done.returncode, done.stdout), (code, line), 'P4')
        self.tmux.unlink()
        done = self.run_command('prompt-manual')
        self.assertEqual((done.returncode, done.stdout), (50, 'TMUX_FAILED\n'), 'P4')

    def test_p4_codex_and_agy_are_unconfirmed(self):
        for harness in ('codex', 'agy'):
            with self.subTest(harness=harness):
                self.state.write_text(json.dumps({'screen': str(FIXTURES / 'prompt-manual.ansi'),
                                                  'foreground': harness}), encoding='utf-8')
                env = dict(os.environ, FAKE_TMUX_STATE=str(self.state), FAKE_TMUX_LOG=str(self.log))
                done = subprocess.run([sys.executable, str(TOOL / 'lane-screen'), '=lane:', '--harness', harness,
                                       '--tmux', str(self.tmux)], capture_output=True, text=True, encoding='utf-8',
                                      env=env, timeout=60)
                self.assertEqual((done.returncode, done.stdout), (40, 'UNKNOWN unconfirmed\n'), 'P4')

    def test_usage(self):
        for args in ((), ('=lane:',), ('lane', '--harness', 'claude'), ('=lane:', '--harness', 'vim'),
                     ('=lane:', '--harness', 'claude', '-L', 'a b')):
            with self.subTest(args=args):
                done = subprocess.run([sys.executable, str(TOOL / 'lane-screen')] + list(args), capture_output=True,
                                      text=True, encoding='utf-8', timeout=60)
                self.assertEqual((done.returncode, done.stdout), (2, ''))

    def test_p7_the_command_prints_no_text_of_the_box_and_only_reads(self):
        for name in list(EXPECTED) + list(BLOCKED):
            for extra in ((), ('--json',)):
                with self.subTest(fixture=name, extra=extra):
                    done = self.run_command(name, *extra)
                    said = done.stdout + done.stderr
                    for text in BOX_TEXTS:
                        self.assertNotIn(text, said, 'P7 %s' % name)
                    if extra:
                        shown = json.loads(done.stdout)
                        self.assertEqual(set(shown), {'state', 'detail', 'line', 'exit'}, 'P7')
                        self.assertIn(shown['line'], (None,) + screen_state.DIALOG_ROWS, 'P7')
                        self.assertEqual(shown['exit'], done.returncode, 'P2')
                    else:
                        self.assertRegex(done.stdout, '^' + STATE_LINE.pattern + '$', 'P7 %s' % name)
        calls = [json.loads(line) for line in self.log.read_text(encoding='utf-8').splitlines()]
        self.assertTrue(calls)
        for call in calls:
            words = [word for index, word in enumerate(call) if index == 0 or call[index - 1] == ';']
            self.assertTrue(set(words) <= {'display-message', 'capture-pane'}, 'P7 %s' % call)
        self.assertEqual(sorted(os.listdir(self.cwd)), [], 'P7 the command wrote a file')

    def test_p7_the_supervisor_tmux_adapter_reads_the_escapes(self):
        os.environ['FAKE_TMUX_STATE'], os.environ['FAKE_TMUX_LOG'] = str(self.state), str(self.log)
        self.addCleanup(os.environ.pop, 'FAKE_TMUX_STATE')
        self.addCleanup(os.environ.pop, 'FAKE_TMUX_LOG')
        self.state.write_text(json.dumps({'screen': str(FIXTURES / 'prompt-suggestion.ansi'), 'dead': '1'}),
                              encoding='utf-8')
        terminal = supervisor.TmuxTerminal('=lane:', str(self.tmux))
        self.assertEqual(terminal.styled_screen(), fixture('prompt-suggestion'), 'P3')
        self.assertNotIn('\x1b', terminal.screen(), 'P3')
        self.assertEqual(terminal.blocked_detail(), 'dead', 'P4')
        self.assertIsNone(supervisor.Terminal().styled_screen())


class PlatformTests(Needed):

    def test_it_imports_and_classifies_without_posix_only_modules(self):
        case = ('import sys\nfor name in ("fcntl", "pwd", "grp", "termios"):\n    sys.modules[name] = None\n'
                'sys.path[:0] = [%r, %r]\nimport screen_state, supervisor\n'
                'print(tuple(screen_state.claude_screen(open(%r, encoding="utf-8").read())))\n'
                % (str(TOOL), str(KIT / 'tools' / 'nudge'), str(FIXTURES / 'prompt-typed.ansi')))
        done = subprocess.run([sys.executable, '-c', case], capture_output=True, text=True, encoding='utf-8',
                              timeout=60)
        self.assertEqual((done.returncode, done.stdout.strip(), done.stderr),
                         (0, "('AT_PROMPT', None, 'typed chars=11')", ''))


CLAUDE_PROGRAM = '/opt/USER/.local/share/claude/versions/2.1.357'


class BypassTests(Needed):
    """P8: bypass mode is a mode like the other four (R6)."""

    def test_p8_a_bypass_screen_reads_like_the_same_screen_in_auto_mode(self):
        for name, (state, detail, line, _) in EXPECTED.items():
            if name.startswith('bypass-'):
                styled = fixture(name)
                with self.subTest(fixture=name):
                    self.assertEqual(styled.count('⏵⏵ bypass permissions on'), 1, 'P8 %s' % name)
                    got = screen_state.claude_screen(styled)
                    same = screen_state.claude_screen(styled.replace('bypass permissions on', 'auto mode on'))
                    self.assertEqual(tuple(got), tuple(same), 'P8 %s' % name)
                    self.assertEqual(tuple(got), (state, line, detail), 'P8 %s' % name)

    def test_p8_each_of_the_five_modes_reads_the_same(self):
        styled = fixture('bypass-background-2-shells')
        for mode in ('⏸ manual mode on', '⏵⏵ accept edits on', '⏸ plan mode on', '⏵⏵ auto mode on',
                     '⏵⏵ bypass permissions on'):
            with self.subTest(mode=mode):
                got = screen_state.claude_screen(styled.replace('⏵⏵ bypass permissions on', mode))
                self.assertEqual(tuple(got), ('BACKGROUND', None, 'shell'), 'P8 %s' % mode)


class CountTests(Needed):
    """P9: a count above one is a background run; detail keeps the word without the s (R7)."""

    def variant(self, count):
        styled = fixture('background-2-shells-auto')
        self.assertEqual(styled.count('\x1b[49m2 shells\x1b'), 1)
        return styled.replace('\x1b[49m2 shells\x1b', '\x1b[49m%s\x1b' % count)

    def test_p9_counts_above_one(self):
        for count, detail in (('2 shells', 'shell'), ('3 shells', 'shell'), ('12 shells', 'shell'),
                              ('2 monitors', 'monitor'), ('3 shells, 2 monitors', 'monitor shell'),
                              ('1 shell, 1 monitor', 'monitor shell')):
            with self.subTest(count=count):
                got = screen_state.claude_screen(self.variant(count))
                self.assertEqual(tuple(got), ('BACKGROUND', None, detail), 'P9 %s' % count)
                self.assertEqual(screen_state.exit_code(got), 11, 'P9 %s' % count)

    def test_p9_a_count_that_does_not_fit_its_word_is_unknown(self):
        for count in ('2 shell', '1 shells', '0 shells', '2 tunnels', '2 shells,2 monitors', '2 shells, '):
            with self.subTest(count=count):
                self.assertEqual(screen_state.claude_screen(self.variant(count)).state, 'UNKNOWN', 'P9 P4 %s' % count)


class StartScriptTests(Needed):
    """P10, P11: a lane whose start script is the pane's command, with the harness as its child (R8)."""

    def classify(self, foreground, group, setting=CLAUDE):
        return tuple(screen_state.classify(FakeTerminal(fixture('prompt-manual'), foreground=foreground,
                                                        group=group), setting))

    def test_p10_a_shell_counts_only_while_the_harness_is_in_its_foreground_group(self):
        running = [('bash', '/usr/bin/bash'), ('claude', '/opt/USER/.local/share/claude/versions/2.1.332')]
        for shell in ('sh', 'bash', 'dash', 'zsh'):
            with self.subTest(shell=shell):
                self.assertEqual(self.classify(shell, running), ('AT_PROMPT', None, None), 'P10 %s' % shell)
                self.assertEqual(self.classify(shell, [('bash', '/usr/bin/bash')]),
                                 ('UNKNOWN', None, 'not-harness'), 'P10 the harness has ended under %s' % shell)
                self.assertEqual(self.classify(shell, []), ('UNKNOWN', None, 'not-harness'), 'P10')
                self.assertEqual(self.classify(shell, None), ('UNKNOWN', None, 'not-harness'),
                                 'P10 nothing could be read (no /proc)')

    def test_p10_process_bash_does_not_make_a_shell_enough(self):
        setting = dict(CLAUDE, harness='bash', family='claude')   # what --process bash gives
        self.assertEqual(self.classify('bash', [('bash', '/usr/bin/bash')], setting),
                         ('UNKNOWN', None, 'not-harness'), 'P10')

    def test_p10_only_a_shell_or_a_version_name_opens_the_group(self):
        running = [('claude', CLAUDE_PROGRAM)]
        for foreground in ('python3', 'node', 'tmux', 'sudo'):
            with self.subTest(foreground=foreground):
                self.assertEqual(self.classify(foreground, running), ('UNKNOWN', None, 'not-harness'), 'P10')

    def test_p10_the_name_claude_needs_no_group(self):
        self.assertEqual(self.classify('claude', None), ('AT_PROMPT', None, None), 'P10')

    def test_p11_a_version_name_counts_only_with_its_program_in_claude_versions(self):
        self.assertEqual(self.classify('bash', [('bash', '/usr/bin/bash'), ('2.1.357', CLAUDE_PROGRAM)]),
                         ('AT_PROMPT', None, None), 'P11')
        self.assertEqual(self.classify('2.1.357', [('2.1.357', CLAUDE_PROGRAM)]), ('AT_PROMPT', None, None), 'P11')
        for program in ('/usr/bin/2.1.357', '/opt/tool/versions/2.1.357', '/opt/claude/2.1.357', None, '',
                        '/opt/claude/versions/x/2.1.357'):
            for foreground in ('bash', '2.1.357'):
                with self.subTest(program=program, foreground=foreground):
                    self.assertEqual(self.classify(foreground, [('2.1.357', program)]),
                                     ('UNKNOWN', None, 'not-harness'), 'P11 %s' % program)
        for name in ('2.1', '2.1.357a', 'v2.1.357', '2.1.357.1'):
            with self.subTest(name=name):
                self.assertEqual(self.classify('bash', [(name, CLAUDE_PROGRAM)]), ('UNKNOWN', None, 'not-harness'),
                                 'P11 %s' % name)


class ProcessTableTests(Needed):
    """The tmux adapter reads the pane's own process tree from a fake /proc: names, groups, program files only."""

    def setUp(self):
        super().setUp()
        self.assertTrue(hasattr(supervisor.TmuxTerminal, 'foreground_group'),
                        'P10 P11 the tmux adapter has no foreground_group()')
        self.root = Path(tempfile.mkdtemp(prefix='lanescreen-proc-'))
        self.addCleanup(shutil.rmtree, self.root)
        self.proc = self.root / 'proc'

    def process(self, pid, name, group, foreground, program, children=()):
        folder = self.proc / str(pid)
        (folder / 'task' / str(pid)).mkdir(parents=True)
        (folder / 'stat').write_text('%d (%s) S 1 %d %d 34816 %d 4194560 0 0 0\n' % (pid, name, group, group, foreground),
                                     encoding='utf-8')
        (folder / 'task' / str(pid) / 'children').write_text(''.join('%d ' % child for child in children),
                                                              encoding='ascii')
        if program:
            os.symlink(program, str(folder / 'exe'))

    def terminal(self, tmux):
        terminal = supervisor.TmuxTerminal('=lane:', str(tmux))
        terminal.proc = str(self.proc)
        return terminal

    def table(self, harness=True):
        self.process(100, 'bash', 100, 100, '/usr/bin/bash', [101, 300] if harness else [300])
        if harness:
            self.process(101, 'claude', 100, 100, '/opt/USER/.local/share/claude/versions/2.1.332', [102])
            self.process(102, 'bash', 102, -1, '/usr/bin/bash', [103])   # a background shell of the harness
            self.process(103, 'claude', 102, -1, CLAUDE_PROGRAM)        # in another group: never counts
        self.process(300, 'sl (x) y', 300, 100, '/usr/bin/sl')         # a name with ")" in it, another group
        self.process(500, 'claude', 100, 100, CLAUDE_PROGRAM)           # not in the pane's tree: never counts

    def fake_tmux(self, **state):
        tmux = self.root / 'tmux'
        tmux.write_text(FAKE_TMUX.replace('PYTHON', sys.executable), encoding='utf-8')
        tmux.chmod(stat.S_IRWXU)
        state.setdefault('screen', str(FIXTURES / 'prompt-manual.ansi'))
        (self.root / 'state.json').write_text(json.dumps(state), encoding='utf-8')
        for key, value in (('FAKE_TMUX_STATE', self.root / 'state.json'), ('FAKE_TMUX_LOG', self.root / 'log')):
            os.environ[key] = str(value)
            self.addCleanup(os.environ.pop, key)
        return tmux

    def test_p10_p11_the_foreground_group_of_the_pane_only(self):
        self.table()
        members = self.terminal(self.fake_tmux(foreground='bash')).foreground_group()
        self.assertEqual(sorted(members), [('bash', '/usr/bin/bash'),
                                           ('claude', '/opt/USER/.local/share/claude/versions/2.1.332')], 'P10')

    def test_p10_after_the_harness_ended(self):
        self.table(harness=False)
        terminal = self.terminal(self.fake_tmux(foreground='bash'))
        self.assertEqual(terminal.foreground_group(), [('bash', '/usr/bin/bash')], 'P10')
        self.assertEqual(tuple(screen_state.classify(terminal, CLAUDE)), ('UNKNOWN', None, 'not-harness'), 'P10')

    def test_p10_unreadable_is_none(self):
        terminal = self.terminal(self.fake_tmux(foreground='bash'))
        self.assertIsNone(terminal.foreground_group(), 'P10 no process table')
        self.assertEqual(tuple(screen_state.classify(terminal, CLAUDE)), ('UNKNOWN', None, 'not-harness'), 'P10')
        self.assertIsNone(supervisor.Terminal().foreground_group())

    def test_p10_through_the_command(self):
        self.table()
        tmux = self.fake_tmux(foreground='bash')
        command = [sys.executable, str(TOOL / 'lane-screen'), '=lane:', '--harness', 'claude', '--tmux', str(tmux),
                   '--proc', str(self.proc)]
        done = subprocess.run(command, capture_output=True, text=True, encoding='utf-8', timeout=60)
        self.assertEqual((done.returncode, done.stdout), (0, 'AT_PROMPT\n'), 'P10 %s' % done.stderr)
        shutil.rmtree(str(self.proc / '101'))
        (self.proc / '100' / 'task' / '100' / 'children').write_text('300 ', encoding='ascii')
        done = subprocess.run(command, capture_output=True, text=True, encoding='utf-8', timeout=60)
        self.assertEqual((done.returncode, done.stdout), (40, 'UNKNOWN not-harness\n'), 'P10')

    def test_p7_r8_no_command_line_and_no_environment_is_read(self):
        import ast
        tree = ast.parse((KIT / 'tools' / 'nudge' / 'supervisor.py').read_text(encoding='utf-8'))
        adapter = next(node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == 'TmuxTerminal')
        readers = [node for node in adapter.body if isinstance(node, ast.FunctionDef)
                   and node.name in ('foreground_group', '_stat', '_program', '_children')]
        self.assertEqual(len(readers), 4, 'P7')
        for node in readers:
            source = ast.unparse(node)
            for word in ('cmdline', 'environ', 'maps', 'fd', 'mem', 'cwd', 'status'):
                with self.subTest(function=node.name, word=word):
                    self.assertNotIn("'%s'" % word, source, 'P7 %s reads %s' % (node.name, word))


class OldInterpreterTests(Needed):
    """lane-screen carries the kit's interpreter check (kittrial-5bb.191). tests/test_old_interpreter.py scans only the
    root and tools/*.py, so the same checks are made here for this program in tools/lanescreen/."""

    AS_VERSION = ('import collections, runpy, sys\n'
                  'version = tuple(int(part) for part in sys.argv[1].split("."))\n'
                  'sys.version_info = collections.namedtuple("version_info", "major minor micro releaselevel serial")'
                  '(*version, "final", 0)\n'
                  'program = sys.argv[2]\nsys.argv = sys.argv[2:]\nrunpy.run_path(program, run_name="__main__")\n')

    def test_an_interpreter_older_than_3_10_is_told_so_in_one_sentence(self):
        program = TOOL / 'lane-screen'
        self.assertTrue(program.is_file(), 'tools/lanescreen/lane-screen is missing')
        import ast
        ast.parse(program.read_text(encoding='utf-8'), feature_version=(3, 6))
        for version in ('3.6.8', '3.9.18'):
            with self.subTest(version=version):
                done = subprocess.run([sys.executable, '-c', self.AS_VERSION, version, str(program), '--help'],
                                      capture_output=True, text=True, encoding='utf-8', timeout=60)
                self.assertEqual((done.returncode, done.stdout), (2, ''), done.stderr)
                self.assertEqual(done.stderr, 'lane-screen needs Python 3.10 or newer and was started with Python %s '
                                 '(%s). Nothing was carried out. Run it with Python 3.10 or newer.\n'
                                 % (version, sys.executable))
        done = subprocess.run([sys.executable, '-c', self.AS_VERSION, '3.10.0', str(program), '--help'],
                              capture_output=True, text=True, encoding='utf-8', timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn('usage: lane-screen', done.stdout)


class PrivacyTests(unittest.TestCase):
    """The fixtures go into a public repository: no home path, account, plan name or address in any of them."""

    PATTERNS = {
        'a home path': re.compile(r'/home/(?!USER\b)[A-Za-z0-9_.-]+|/Users/[A-Za-z0-9_.-]+|[A-Z]:\\Users\\', re.I),
        'a scratch or task path': re.compile(r'/data/|/scratch/|/srv/|/tmp/[A-Za-z0-9]'),
        'an account': re.compile(r'[A-Za-z0-9_.+-]+@[A-Za-z0-9-]+\.[A-Za-z0-9.-]+|organi[sz]ation|account', re.I),
        'a plan name': re.compile(r'Claude (Pro|Max|Team|Enterprise|Ultra)|\b(Pro|Max|Team|Ultra) plan|'
                                  r'\$[0-9]+/month|API credits', re.I),
        'an address': re.compile(r'https?://|\bwww\.|\b[0-9]{1,3}(\.[0-9]{1,3}){3}\b|\b[0-9a-f]{0,4}(:[0-9a-f]{0,4}){5,7}\b',
                                 re.I),
    }

    def test_no_fixture_holds_a_home_path_an_account_a_plan_name_or_an_address(self):
        user = getpass.getuser()
        files = sorted(FIXTURES.glob('*'))
        self.assertGreaterEqual(len(files), 40)
        for path in files:
            text = re.sub(r'\x1b\[[0-9;:]*m', '', path.read_text(encoding='utf-8'))
            for what, pattern in self.PATTERNS.items():
                with self.subTest(file=path.name, what=what):
                    found = pattern.search(text)
                    self.assertIsNone(found, '%s in %s: %r' % (what, path.name, found and found.group()))
            if len(user) >= 4:
                self.assertNotIn(user, text, 'the user name in %s' % path.name)


if __name__ == '__main__':
    unittest.main()
