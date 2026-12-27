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
  P12 only a plain SGR 2 makes text dim, and a cut or unknown escape in the box is no 0 (round 3, R10)
  P13 a stopped or dead harness is not in front, also when the pane's command bears its name (R11)
  P14 all reads of one answer come from one held pane (R12)
  P15 an answer 0 needs two equal readings (R13)
  P16 blanks and blank rows in the box are no 0 (R14)
  P17 a screen wider than the rules is no box (R15)
  P18 the two rules of the box have one length (R15)
  P19 every further row of the box is indented (R15)
  P20 under the footer stand only rows of the agent panel (R15)
  P21 below 60 columns there is no 0 (R16)
  P22 only a missing process table lets the name decide (round 4, R19)
  P23 no foreground group is no harness in front (R19)
  P24 a tmux failure in the group question is no harness in front (R19)
  P25 a number of any length is read without a crash (R20)
  P26 a control character of the upper range is a doubt and leaves dim unknown (R21, R23)
  P27 an unknown escape on the upper rule is a doubt (R21)
  P28 an unknown escape in the footer is a doubt (R21)
  P29 a pane blocked during the wait gives no 0 (R21)
  P30 a tmux failure on the held copy ends in 50 (R21)
  P31 a pane named after the harness counts with a version-named live harness in it (R21)
  P32 a pane too narrow for the background sign of its mode gives no AT_PROMPT (R22)
"""
import getpass
import inspect
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
import unittest.mock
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

#: For exactly the tests that start the fake tmux or need links in a fake /proc. The tests of the reading itself
#: (screens in, state out) carry neither and run everywhere.
NEEDS_TMUX = unittest.skipIf(os.name != 'posix', 'the fake tmux is a script with a #! line, which only POSIX starts; '
                             'there is no tmux on Windows')
NEEDS_TMUX_AND_LINKS = unittest.skipIf(os.name != 'posix', 'needs the fake tmux (a script with a #! line, which only '
                                       'POSIX starts) and links in a fake /proc, which Windows does not let every '
                                       'account make; there is no tmux on Windows')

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
    'prompt-40col': ('UNKNOWN', 'narrow', None, 'P21 P4'),  # R16; was AT_PROMPT, None, None
    'prompt-40col-accept-edits': ('UNKNOWN', 'narrow', None, 'P21 P4'),  # R16; was AT_PROMPT, None, None
    'prompt-after-turn': ('AT_PROMPT', None, None, 'P2'),
    'prompt-after-esc': ('AT_PROMPT', None, None, 'P2'),
    'prompt-40col-agent-done': ('UNKNOWN', 'narrow', None, 'P21 P4'),  # R16; was AT_PROMPT, None, None
    'prompt-status-line': ('AT_PROMPT', None, None, 'P1 P2 P3'),
    'prompt-suggestion': ('AT_PROMPT', None, None, 'P3'),
    'prompt-suggestion-after-reply': ('AT_PROMPT', None, None, 'P3'),
    'prompt-typed': ('AT_PROMPT', 'typed chars=11', None, 'P2'),
    'prompt-typed-lines': ('AT_PROMPT', 'typed chars=51', None, 'P2'),
    'prompt-typed-wrapped': ('AT_PROMPT', 'typed chars=275', None, 'P2'),
    'prompt-shell-mode-typed': ('AT_PROMPT', 'typed chars=9', None, 'P2'),
    'prompt-typed-agent-done': ('AT_PROMPT', 'typed chars=16', None, 'P2'),
    'prompt-status-line-typed': ('AT_PROMPT', 'typed chars=22', None, 'P1 P2'),
    'working-40col': ('UNKNOWN', 'narrow', None, 'P21 P4'),  # R16; was WORKING, None, None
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
    'background-agent-40col': ('UNKNOWN', 'narrow', None, 'P21 P4'),  # R16; was BACKGROUND, agent, None
    'background-agent-typed': ('BACKGROUND', 'agent typed chars=16', None, 'P5'),
    'background-monitor': ('BACKGROUND', 'monitor', None, 'P5'),
    'background-monitor-typed': ('BACKGROUND', 'monitor typed chars=18', None, 'P5'),
    'unknown-cut-60col': ('UNKNOWN', 'cut', None, 'P4'),
    'unknown-cut-40col': ('UNKNOWN', 'narrow', None, 'P21 P4'),  # R16; was UNKNOWN, cut, None
    'unknown-cut-40col-plan': ('UNKNOWN', 'narrow', None, 'P21 P4'),  # R16; was UNKNOWN, cut, None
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
    """A terminal that only shows: typing or restarting is a failure of P7. ``styled``, ``group`` and ``blocked`` may
    be lists (``Readings``): one item per read, the last one again after that."""

    def __init__(self, styled, foreground='claude', present=True, blocked=False, why=None, plain_only=False,
                 group=None):
        self.styled, self.running, self.present, self.stuck, self.why = styled, foreground, present, blocked, why
        self.plain_only, self.group = plain_only, group
        self.reads = {'styled_screen': 0, 'foreground_group': 0, 'blocked': 0}

    def _next(self, value, method):
        taken = self.reads[method]
        self.reads[method] += 1
        return value[min(taken, len(value) - 1)] if isinstance(value, Readings) else value

    def foreground_group(self):
        return self._next(self.group, 'foreground_group')

    def exists(self):
        return self.present

    def blocked(self):
        return self._next(self.stuck, 'blocked')

    def blocked_detail(self):
        return self.why

    def foreground(self):
        return self.running

    def screen(self):
        return re.sub(r'\x1b\[[0-9;:]*m', '', self.styled[0] if isinstance(self.styled, Readings) else self.styled)

    def styled_screen(self):
        return None if self.plain_only else self._next(self.styled, 'styled_screen')

    def type_line(self, text):
        raise AssertionError('P7 classify typed into the terminal')

    def restart(self, command):
        raise AssertionError('P7 classify restarted the terminal')


class Readings(list):
    """What a fake terminal gives on its first, second, ... read."""


CLAUDE = {'harness': 'claude', 'target': '=lane:', 'prompt': '.*'}


def classify(terminal, setting, wait=0):
    """screen_state.classify without the pause before its second reading (R13: the wait is a parameter)."""
    if 'wait' not in inspect.signature(screen_state.classify).parameters:
        raise AssertionError('P15 classify() has no wait for a second reading')
    return screen_state.classify(terminal, setting, wait=wait)

FAKE_TMUX = r'''#!PYTHON
import json, os, re, sys
args = sys.argv[1:]
with open(os.environ['FAKE_TMUX_LOG'], 'a', encoding='utf-8') as log:
    log.write(json.dumps(args) + '\n')
if args[:1] == ['-L']:
    args = args[2:]
path = os.environ['FAKE_TMUX_STATE']
with open(path, encoding='utf-8') as handle:
    state = json.load(handle)
for key, said in (('absent', "can't find session: lane"), ('broken', 'server exited unexpectedly'),
                  ('no_socket', 'error connecting to /tmp/tmux-0/lane (No such file or directory)'),
                  ('denied', 'error connecting to /tmp/tmux-0/lane (Permission denied)')):
    if state.get(key):
        sys.stderr.write(said + '\n')
        sys.exit(1)
# fail_after: every call after that many fails. fail_on: only a call that holds this word fails (its text is
# fail_said, its code 1), or is answered with fail_answer (its code is fail_code, 0 when not given).
counts = state.setdefault('counts', {})
counts['calls'] = counts.get('calls', 0) + 1
if counts['calls'] > state.get('fail_after', 10 ** 9):
    sys.stderr.write('server exited unexpectedly\n')
    sys.exit(1)
if state.get('fail_on') and any(state['fail_on'] in arg for arg in args):
    if 'fail_answer' in state:
        sys.stdout.write(state['fail_answer'])
        sys.exit(state.get('fail_code', 0))
    sys.stderr.write(state.get('fail_said', ''))
    sys.exit(1)
# The session's active pane is %7, or %8 ("other") once the name was looked up switch_after times. A screen may be
# a list: one item per capture of that pane, the last one again after that.
panes = {'%7': state, '%8': state.get('other', {})}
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
    target = command[command.index('-t') + 1] if '-t' in command else '=lane:'
    if target == '=lane:':
        looked = counts.get('lookups', 0)
        counts['lookups'] = looked + 1
        target = '%7' if looked < state.get('switch_after', 10 ** 9) else '%8'
    if target not in panes:
        sys.stderr.write("can't find pane: " + target + '\n')
        sys.exit(1)
    own = panes[target]
    values = {'session_name': 'lane', 'pane_id': target, 'pid': '100', 'start_time': '200',
              'pane_current_command': own.get('foreground', 'claude'), 'pane_pid': own.get('pane_pid', '100'),
              'pane_in_mode': own.get('mode', '0'), 'pane_dead': own.get('dead', '0'), 'pane_input_off': '0',
              'pane_synchronized': '0'}
    if command[0] == 'display-message':
        out.append(re.sub(r'#\{(\w+)\}', lambda m: values[m.group(1)], command[-1]) + '\n')
    elif command[0] == 'capture-pane':
        screens = own['screen'] if isinstance(own['screen'], list) else [own['screen']]
        taken = counts.get(target, 0)
        counts[target] = taken + 1
        with open(screens[min(taken, len(screens) - 1)], encoding='utf-8') as handle:
            shown = handle.read()
        out.append(shown if '-e' in command else re.sub(r'\x1b\[[0-9;:]*m', '', shown))
    else:
        sys.stderr.write('the fake tmux does not know ' + command[0] + '\n')
        sys.exit(3)
with open(path, 'w', encoding='utf-8') as handle:
    json.dump(state, handle)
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
                got = classify(FakeTerminal(fixture(name)), CLAUDE)
                self.assertEqual(tuple(got), (state, line, detail), '%s %s' % (guards, name))

    def test_p2_exit_code_0_only_at_the_prompt_with_an_empty_box(self):
        for name, (state, detail, line, guards) in EXPECTED.items():
            with self.subTest(fixture=name):
                code = screen_state.exit_code(classify(FakeTerminal(fixture(name)), CLAUDE))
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
        self.assertEqual(tuple(classify(terminal, CLAUDE)), ('PANE_BLOCKED', None, 'dead'), 'P1')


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
        self.assertEqual(tuple(classify(terminal, CLAUDE)), ('UNKNOWN', None, 'no-style'), 'P3 P4')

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
        self.assertEqual(tuple(screen_state.claude_screen('\n'.join(rows))), ('UNKNOWN', None, 'narrow'), 'P4 P21')

    def test_p4_a_cut_footer_is_unknown_also_when_it_shows_a_run(self):
        self.assertEqual(screen_state.claude_screen(fixture('unknown-cut-60col')).detail, 'cut', 'P4')
        for name in ('unknown-cut-40col', 'unknown-cut-40col-plan'):   # narrower than 60 columns: R16
            with self.subTest(fixture=name):
                self.assertEqual(screen_state.claude_screen(fixture(name)).state, 'UNKNOWN', 'P4 %s' % name)

    def test_p4_codex_agy_and_any_other_harness_are_unconfirmed(self):
        for harness in ('codex', 'agy', 'copilot'):
            with self.subTest(harness=harness):
                got = classify(FakeTerminal(fixture('prompt-manual'), foreground=harness),
                                            {'harness': harness})
                self.assertEqual(tuple(got), ('UNKNOWN', None, 'unconfirmed'), 'P4')

    def test_p4_another_program_in_the_pane_is_not_the_harness(self):
        for foreground in ('bash', None, ''):
            with self.subTest(foreground=foreground):
                got = classify(FakeTerminal(fixture('prompt-manual'), foreground=foreground), CLAUDE)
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
                     'background-monitor', 'background-monitor-typed'):   # background-agent-40col: R16, P21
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
        self.assertEqual(tuple(classify(FakeTerminal('', present=False), CLAUDE)),
                         ('NO_PANE', None, None))
        for why, detail in (('dead', 'dead'), ('mode', 'mode'), (None, 'mode')):
            with self.subTest(why=why):
                got = classify(FakeTerminal(fixture('blocked-copymode'), blocked=True, why=why), CLAUDE)
                self.assertEqual(tuple(got), ('PANE_BLOCKED', None, detail), 'P4')

    def test_p7_classify_only_reads(self):
        """Every fixture, every terminal state: the fake fails the test if anything is typed or restarted."""
        for name in list(EXPECTED) + list(BLOCKED):
            for blocked in (False, True):
                with self.subTest(fixture=name, blocked=blocked):
                    classify(FakeTerminal(fixture(name), blocked=blocked), CLAUDE)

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
        # --proc: a process table that is not there, so that the name decides (R11) and no real process is read.
        return subprocess.run([sys.executable, str(TOOL / 'lane-screen'), '=lane:', '--harness', 'claude',
                               '--tmux', str(self.tmux), '--proc', str(self.root / 'no-proc')] + list(extra),
                              capture_output=True, text=True, encoding='utf-8', cwd=str(self.cwd), env=env, timeout=60)

    @NEEDS_TMUX
    def test_p2_the_exit_codes_of_the_command(self):
        for name, code, line in (('prompt-manual', 0, 'AT_PROMPT\n'), ('prompt-typed', 12, 'AT_PROMPT typed chars=11\n'),
                                 ('working-typed', 10, 'WORKING typed chars=18\n'),
                                 ('background-monitor', 11, 'BACKGROUND monitor\n'),
                                 ('dialog-question', 20, 'DIALOG\n'), ('unknown-cut-60col', 40, 'UNKNOWN cut\n'),
                                 ('prompt-40col', 40, 'UNKNOWN narrow\n')):
            with self.subTest(fixture=name):
                done = self.run_command(name)
                self.assertEqual((done.returncode, done.stdout, done.stderr), (code, line, ''), 'P2 %s' % name)

    @NEEDS_TMUX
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

    @NEEDS_TMUX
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

    @NEEDS_TMUX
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

    @NEEDS_TMUX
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


    @NEEDS_TMUX
    def test_p14_the_command_holds_the_pane_it_found_first(self):
        """The session's active pane changes after the first look-up: every later read is made on that pane."""
        other = {'screen': str(FIXTURES / 'working-60col.ansi'), 'foreground': 'bash'}
        done = self.run_command('prompt-manual', switch_after=1, other=other)
        self.assertEqual((done.returncode, done.stdout), (0, 'AT_PROMPT\n'), 'P14 %s' % done.stderr)
        calls = [json.loads(line) for line in self.log.read_text(encoding='utf-8').splitlines()]
        targets = [call[index + 1] for call in calls for index, word in enumerate(call) if word == '-t']
        self.assertEqual(targets[0], '=lane:', 'P14')
        self.assertEqual(set(targets[1:]), {'%7'}, 'P14 %s' % targets)

    @NEEDS_TMUX
    def test_p15_the_command_reads_twice_for_a_0(self):
        screens = [str(FIXTURES / 'prompt-manual.ansi'), str(FIXTURES / 'working-60col.ansi')]
        done = self.run_command(None, screen=screens)
        self.assertEqual((done.returncode, done.stdout), (40, 'UNKNOWN changed\n'), 'P15 %s' % done.stderr)
        done = self.run_command(None, screen=screens[:1])
        self.assertEqual((done.returncode, done.stdout), (0, 'AT_PROMPT\n'), 'P15 %s' % done.stderr)
        captures = [call for call in map(json.loads, self.log.read_text(encoding='utf-8').splitlines())
                    if 'capture-pane' in call]
        self.assertEqual(len(captures), 4, 'P15 two readings each')

    @NEEDS_TMUX
    def test_r17_a11_a_refused_socket_is_a_failure_of_tmux_not_no_pane(self):
        done = self.run_command('prompt-manual', denied=True)
        self.assertEqual((done.returncode, done.stdout), (50, 'TMUX_FAILED\n'), 'R17 A-11')
        done = self.run_command('prompt-manual', no_socket=True)
        self.assertEqual((done.returncode, done.stdout), (31, 'NO_PANE\n'), 'R17 A-11')

    @NEEDS_TMUX
    def test_r17_a12_no_pyc_is_written_in_a_writable_checkout(self):
        copy = self.root / 'kit'
        files = ('nudge_messages.py', 'tools/nudge/supervisor.py', 'tools/lanescreen/screen_state.py',
                 'tools/lanescreen/lane-screen')
        for name in files:
            (copy / name).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(str(KIT / name), str(copy / name))
        self.state.write_text(json.dumps({'screen': str(FIXTURES / 'prompt-typed.ansi')}), encoding='utf-8')
        env = dict(os.environ, FAKE_TMUX_STATE=str(self.state), FAKE_TMUX_LOG=str(self.log), HOME=str(self.cwd),
                   TMPDIR=str(self.cwd))
        for name in ('PYTHONDONTWRITEBYTECODE', 'PYTHONPATH', 'PYTHONPYCACHEPREFIX'):
            env.pop(name, None)
        done = subprocess.run([sys.executable, str(copy / 'tools/lanescreen/lane-screen'), '=lane:', '--harness',
                               'claude', '--tmux', str(self.tmux), '--proc', str(self.root / 'no-proc')],
                              capture_output=True, text=True, encoding='utf-8', cwd=str(self.cwd), env=env, timeout=60)
        self.assertEqual((done.returncode, done.stdout), (12, 'AT_PROMPT typed chars=11\n'), done.stderr)
        written = sorted(str(path.relative_to(copy)) for path in copy.rglob('*') if path.is_file())
        self.assertEqual(written, sorted(files), 'R17 A-12 P7 the command wrote a file')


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
        return tuple(classify(FakeTerminal(fixture('prompt-manual'), foreground=foreground,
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

    def process(self, pid, name, group, foreground, program, children=(), state='S', parent=1):
        folder = self.proc / str(pid)
        (folder / 'task' / str(pid)).mkdir(parents=True)
        (folder / 'stat').write_text('%d (%s) %s %d %d %d 34816 %d 4194560 0 0 0\n'
                                     % (pid, name, state, parent, group, group, foreground), encoding='utf-8')
        (folder / 'task' / str(pid) / 'children').write_text(''.join('%d ' % child for child in children),
                                                              encoding='ascii')
        if program:
            os.symlink(program, str(folder / 'exe'))

    def terminal(self, tmux):
        terminal = supervisor.TmuxTerminal('=lane:', str(tmux))
        terminal.proc = str(self.proc)
        return terminal

    def table(self, harness=True, state='S'):
        self.process(100, 'bash', 100, 100, '/usr/bin/bash', [101, 300] if harness else [300])
        if harness:
            self.process(101, 'claude', 100, 100, '/opt/USER/.local/share/claude/versions/2.1.332', [102],
                         state=state, parent=100)
            self.process(102, 'bash', 102, -1, '/usr/bin/bash', [103], parent=101)   # a background shell of the harness
            self.process(103, 'claude', 102, -1, CLAUDE_PROGRAM, parent=102)        # in another group: never counts
        self.process(300, 'sl (x) y', 300, 100, '/usr/bin/sl', parent=100)        # a name with ")" in it, another group
        self.process(500, 'claude', 100, 100, CLAUDE_PROGRAM)                      # not in the pane's tree: never counts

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

    @NEEDS_TMUX_AND_LINKS
    def test_p10_p11_the_foreground_group_of_the_pane_only(self):
        self.table()
        members = self.terminal(self.fake_tmux(foreground='bash')).foreground_group()
        self.assertEqual(sorted(members), [('bash', '/usr/bin/bash'),
                                           ('claude', '/opt/USER/.local/share/claude/versions/2.1.332')], 'P10')

    @NEEDS_TMUX_AND_LINKS
    def test_p10_after_the_harness_ended(self):
        self.table(harness=False)
        terminal = self.terminal(self.fake_tmux(foreground='bash'))
        self.assertEqual(terminal.foreground_group(), [('bash', '/usr/bin/bash')], 'P10')
        self.assertEqual(tuple(classify(terminal, CLAUDE)), ('UNKNOWN', None, 'not-harness'), 'P10')

    @NEEDS_TMUX
    def test_p10_unreadable_is_none(self):
        terminal = self.terminal(self.fake_tmux(foreground='bash'))
        self.assertIsNone(terminal.foreground_group(), 'P10 no process table')
        self.assertEqual(tuple(classify(terminal, CLAUDE)), ('UNKNOWN', None, 'not-harness'), 'P10')
        self.assertIsNone(supervisor.Terminal().foreground_group())

    @NEEDS_TMUX_AND_LINKS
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


def edited(name, old, new):
    """A fixture with ``old`` (which must stand in it once) replaced by ``new``."""
    styled = fixture(name)
    if styled.count(old) != 1:
        raise AssertionError('the test needs %r once in %s' % (old, name))
    return styled.replace(old, new)


def box_rule_rows(rows):
    rules = [index for index, row in enumerate(rows) if '─' * 20 in row]
    return rules[-2], rules[-1]


EMPTY_BOX = '\x1b[39m❯\xa0\n'   # the box of prompt-after-turn: at the prompt, nothing in it


class DimTests(Needed):
    """P12 (R10): parameters split at ";" first; a parameter with ":" never changes dim; numbers are numbers; an
    escape that is cut off or not known in the box is UNKNOWN box."""

    def test_p12_parameters_with_parts_never_make_typed_text_dim(self):
        for escape in ('4:2', '38:2::100:100:2', '48:2::100:100:2', '58:2::100:100:2', '38:2:0:100:100:2', '4:2;4:2'):
            with self.subTest(escape=escape):
                styled = edited('prompt-typed', '❯\xa0hello draft', '❯\xa0\x1b[%smhello draft' % escape)
                got = screen_state.claude_screen(styled)
                self.assertEqual(tuple(got), ('AT_PROMPT', None, 'typed chars=11'), 'P12 %s' % escape)
                self.assertNotEqual(screen_state.exit_code(got), 0, 'P12 %s' % escape)

    def test_p12_numbers_are_compared_as_numbers(self):
        for escape in ('038;5;2', '38;05;2', '38;02;100;100;2', '048;5;2', '38;5;002', '1;038;5;2'):
            with self.subTest(escape=escape):
                styled = edited('prompt-typed', '❯\xa0hello draft', '❯\xa0\x1b[%smhello draft' % escape)
                self.assertEqual(tuple(screen_state.claude_screen(styled)), ('AT_PROMPT', None, 'typed chars=11'),
                                 'P12 %s' % escape)
        for escape in ('022', '000', '0', '', '00;1', '1;022'):
            with self.subTest(escape=escape):
                styled = edited('prompt-suggestion', '\x1b[2mrun the probe again',
                                '\x1b[2m\x1b[%smrun the probe again' % escape)
                self.assertEqual(tuple(screen_state.claude_screen(styled)), ('AT_PROMPT', None, 'typed chars=19'),
                                 'P12 %s ends dim' % escape)
        for escape in ('002', '2', '1;2', '4:0;2', '02'):
            with self.subTest(escape=escape):
                styled = edited('prompt-suggestion', '\x1b[2mrun the probe again', '\x1b[%smrun the probe again' % escape)
                self.assertEqual(tuple(screen_state.claude_screen(styled)), ('AT_PROMPT', None, None),
                                 'P12 %s is dim' % escape)

    def test_p12_a_parameter_with_parts_does_not_end_dim_either(self):
        styled = edited('prompt-suggestion', '\x1b[2mrun the probe again', '\x1b[2m\x1b[4:0mrun the probe again')
        self.assertEqual(tuple(screen_state.claude_screen(styled)), ('AT_PROMPT', None, None), 'P12')
        cells = screen_state.cells('a\x1b[4:2mb\x1b[2mc\x1b[4:0;38:2::1:2:0md\x1b[;mf\x1b[38;2;0;0;0mg')
        self.assertEqual([[dim for _, dim in row] for row in cells], [[False, False, True, True, False, False]],
                         'P12')

    def test_p12_a_cut_or_unknown_escape_in_the_box_is_unknown(self):
        cases = {'a cut-off reset': '\x1b[2m \x1b[0hello draft', 'a cut-off 22': '\x1b[2mx\x1b[22hello draft',
                 'a private parameter': '\x1b[>4;2m', 'an intermediate byte': '\x1b[2 q', 'a title': '\x1b]0;t\x07',
                 'a cut title': '\x1b]0;cut', 'an extended colour without its arguments': '\x1b[38;5m',
                 'an extended colour of no known kind': '\x1b[38;7;1m', 'parts in an argument': '\x1b[38;5;1:2m',
                 'a character set': '\x1b(B', 'a lone escape': '\x1b', 'another CSI': '\x1b[1K'}
        for case, text in cases.items():
            with self.subTest(case=case):
                styled = edited('prompt-after-turn', EMPTY_BOX, EMPTY_BOX[:-1] + text + '\n')
                got = screen_state.claude_screen(styled)
                self.assertEqual(tuple(got), ('UNKNOWN', None, 'box'), 'P12 %s' % case)

    def test_p12_a_cut_escape_above_the_box_leaves_its_dim_unknown(self):
        rows = rows_of(fixture('prompt-after-turn'))
        top, _ = box_rule_rows(rows)
        for row in ('\x1b[2mold text\x1b[0', '\x1b[2mold \x1b[2;38;5m'):
            with self.subTest(row=row):
                styled = '\n'.join(rows[:top] + [row] + rows[top:])
                self.assertEqual(tuple(screen_state.claude_screen(styled)), ('UNKNOWN', None, 'box'), 'P12')
        styled = '\n'.join(rows[:top] + ['\x1b[2mold text\x1b[0', '\x1b[0mnew text'] + rows[top:])
        self.assertEqual(tuple(screen_state.claude_screen(styled)), ('AT_PROMPT', None, None),
                         'P12 a known reset after it ends the doubt')

    def test_p12_no_recorded_screen_holds_an_escape_that_is_not_known(self):
        for name in list(EXPECTED) + list(BLOCKED):
            with self.subTest(fixture=name):
                rest = re.sub(r'\x1b\[[0-9;]*m', '', fixture(name))
                self.assertNotIn('\x1b', rest, 'P12 %s' % name)


class StoppedHarnessTests(Needed):
    """P13 (R11): a process in state T, t, Z, X or x is no member of the foreground group, and the group is checked
    also when the pane's command is the harness's own name; only an unreadable table lets the name decide."""

    def test_p13_the_name_decides_only_without_a_process_table(self):
        program = '/opt/USER/.local/share/claude/versions/2.1.332'
        for group, expected in ((None, ('AT_PROMPT', None, None)), ([('claude', program)], ('AT_PROMPT', None, None)),
                                ([], ('UNKNOWN', None, 'not-harness')),
                                ([('bash', '/usr/bin/bash')], ('UNKNOWN', None, 'not-harness'))):
            with self.subTest(group=group):
                got = classify(FakeTerminal(fixture('prompt-manual'), foreground='claude', group=group), CLAUDE)
                self.assertEqual(tuple(got), expected, 'P13 %s' % (group,))

    @NEEDS_TMUX_AND_LINKS
    def test_p13_a_stopped_or_dead_harness_under_a_start_script(self):
        for state in ('T', 't', 'Z', 'X', 'x'):
            with self.subTest(state=state):
                table = ProcessTable(self)
                table.table(state=state)
                terminal = table.terminal(table.fake_tmux(foreground='bash'))
                self.assertEqual(terminal.foreground_group(), [('bash', '/usr/bin/bash')], 'P13 %s' % state)
                self.assertEqual(tuple(classify(terminal, CLAUDE)), ('UNKNOWN', None, 'not-harness'), 'P13 %s' % state)
        for state in ('S', 'R', 'D'):
            with self.subTest(state=state):
                table = ProcessTable(self)
                table.table(state=state)
                terminal = table.terminal(table.fake_tmux(foreground='bash'))
                self.assertEqual(tuple(classify(terminal, CLAUDE)), ('AT_PROMPT', None, None), 'P13 %s' % state)

    @NEEDS_TMUX_AND_LINKS
    def test_p13_a_stopped_or_dead_harness_that_is_the_pane_s_command(self):
        for state, expected in (('T', ('UNKNOWN', None, 'not-harness')), ('Z', ('UNKNOWN', None, 'not-harness')),
                                ('t', ('UNKNOWN', None, 'not-harness')), ('S', ('AT_PROMPT', None, None))):
            with self.subTest(state=state):
                table = ProcessTable(self)
                table.process(101, 'claude', 101, 101, CLAUDE_PROGRAM, state=state)
                terminal = table.terminal(table.fake_tmux(foreground='claude', pane_pid='101'))
                self.assertEqual(tuple(classify(terminal, CLAUDE)), expected, 'P13 %s' % state)

    @NEEDS_TMUX_AND_LINKS
    def test_p13_through_the_command(self):
        table = ProcessTable(self)
        table.process(101, 'claude', 101, 101, CLAUDE_PROGRAM, state='T')
        tmux = table.fake_tmux(foreground='claude', pane_pid='101')
        command = [sys.executable, str(TOOL / 'lane-screen'), '=lane:', '--harness', 'claude', '--tmux', str(tmux),
                   '--proc', str(table.proc)]
        done = subprocess.run(command, capture_output=True, text=True, encoding='utf-8', timeout=60)
        self.assertEqual((done.returncode, done.stdout), (40, 'UNKNOWN not-harness\n'), 'P13 %s' % done.stderr)
        stat_file = table.proc / '101' / 'stat'
        stat_file.write_text(stat_file.read_text(encoding='utf-8').replace(') T ', ') S '), encoding='utf-8')
        done = subprocess.run(command, capture_output=True, text=True, encoding='utf-8', timeout=60)
        self.assertEqual((done.returncode, done.stdout), (0, 'AT_PROMPT\n'), 'P13 %s' % done.stderr)


class ProcessTable:
    """A fake /proc and a fake tmux in a folder of their own, for a test that needs several (P13, R17)."""

    def __init__(self, test):
        self.root = Path(tempfile.mkdtemp(prefix='lanescreen-proc-'))
        test.addCleanup(shutil.rmtree, self.root)
        self.test, self.proc = test, self.root / 'proc'

    process, terminal, table = ProcessTableTests.process, ProcessTableTests.terminal, ProcessTableTests.table

    def fake_tmux(self, **state):
        tmux = self.root / 'tmux'
        tmux.write_text(FAKE_TMUX.replace('PYTHON', sys.executable), encoding='utf-8')
        tmux.chmod(stat.S_IRWXU)
        state.setdefault('screen', str(FIXTURES / 'prompt-manual.ansi'))
        (self.root / 'state.json').write_text(json.dumps(state), encoding='utf-8')
        for key, value in (('FAKE_TMUX_STATE', self.root / 'state.json'), ('FAKE_TMUX_LOG', self.root / 'log')):
            previous = os.environ.get(key)
            os.environ[key] = str(value)
            self.test.addCleanup(os.environ.__setitem__ if previous else os.environ.pop, key,
                                 *([previous] if previous else []))
        return tmux


class Unheld(supervisor.Terminal):
    """A terminal whose name has come to mean another pane: only what held() returned may be read (P14)."""

    def __init__(self, held):
        self.holds = held

    def held(self):
        return self.holds

    def _unheld(self, *args):
        raise AssertionError('P14 classify read the terminal it did not hold')

    exists = blocked = blocked_detail = foreground = foreground_group = screen = styled_screen = _unheld
    type_line = restart = _unheld


class PlainTerminal:
    """A terminal with the read methods only, without held() (R12: it is used as it is)."""

    def __init__(self, styled):
        self.styled = styled

    def exists(self):
        return True

    def blocked(self):
        return False

    def foreground(self):
        return 'claude'

    def styled_screen(self):
        return self.styled


class HeldPaneTests(Needed):
    """P14 (R12): classify() holds the pane once, and every later read is made on what held() returned."""

    def test_p14_every_read_is_made_on_the_held_pane(self):
        for name in ('prompt-manual', 'prompt-typed', 'working-60col', 'dialog-question', 'background-shell'):
            with self.subTest(fixture=name):
                state, detail, line, _ = EXPECTED[name]
                got = classify(Unheld(FakeTerminal(fixture(name))), CLAUDE)
                self.assertEqual(tuple(got), (state, line, detail), 'P14 %s' % name)
        got = classify(Unheld(FakeTerminal(fixture('prompt-manual'), blocked=True, why='dead')), CLAUDE)
        self.assertEqual(tuple(got), ('PANE_BLOCKED', None, 'dead'), 'P14')

    def test_p14_no_held_pane_is_no_pane(self):
        self.assertEqual(tuple(classify(Unheld(None), CLAUDE)), ('NO_PANE', None, None), 'P14')

    def test_p14_a_terminal_without_held_is_used_as_it_is(self):
        self.assertEqual(tuple(classify(PlainTerminal(fixture('prompt-manual')), CLAUDE)), ('AT_PROMPT', None, None),
                         'P14')
        self.assertEqual(tuple(classify(PlainTerminal(fixture('prompt-typed')), CLAUDE)),
                         ('AT_PROMPT', None, 'typed chars=11'), 'P14')


class SecondReadingTests(Needed):
    """P15 (R13): AT_PROMPT with an empty box needs a second reading of the held pane that gives the same, with the
    harness checked again after that screen was read. Every other answer is given on one reading."""

    def test_p15_a_screen_that_changed_between_two_readings_is_unknown(self):
        for later in ('working-60col', 'prompt-typed', 'background-shell', 'dialog-permission', 'prompt-40col'):
            with self.subTest(later=later):
                terminal = FakeTerminal(Readings([fixture('prompt-manual'), fixture(later)]))
                got = classify(terminal, CLAUDE)
                self.assertEqual(tuple(got), ('UNKNOWN', None, 'changed'), 'P15 %s' % later)
                self.assertEqual(terminal.reads['styled_screen'], 2, 'P15')

    def test_p15_two_equal_readings_give_0(self):
        for name in ('prompt-manual', 'prompt-suggestion', 'bypass-empty'):
            with self.subTest(fixture=name):
                terminal = FakeTerminal(Readings([fixture(name), fixture('prompt-after-turn')]))
                got = classify(terminal, CLAUDE)
                self.assertEqual((tuple(got), screen_state.exit_code(got)), (('AT_PROMPT', None, None), 0), 'P15')
                self.assertEqual(terminal.reads['styled_screen'], 2, 'P15 %s' % name)

    def test_p15_every_other_answer_needs_one_reading(self):
        for name in ('prompt-typed', 'working-60col', 'background-shell', 'dialog-question', 'unknown-ctrl-c'):
            with self.subTest(fixture=name):
                terminal = FakeTerminal(Readings([fixture(name), fixture('prompt-manual')]))
                state, detail, line, _ = EXPECTED[name]
                self.assertEqual(tuple(classify(terminal, CLAUDE)), (state, line, detail), 'P15 %s' % name)
                self.assertEqual(terminal.reads['styled_screen'], 1, 'P15 %s' % name)

    def test_p15_the_harness_is_checked_again_after_the_second_screen(self):
        running = [('bash', '/usr/bin/bash'), ('claude', CLAUDE_PROGRAM)]
        terminal = FakeTerminal(fixture('prompt-manual'), foreground='bash',
                                group=Readings([running, [('bash', '/usr/bin/bash')]]))
        self.assertEqual(tuple(classify(terminal, CLAUDE)), ('UNKNOWN', None, 'not-harness'), 'P15')
        self.assertEqual((terminal.reads['foreground_group'], terminal.reads['styled_screen']), (2, 2), 'P15')

    def test_p15_the_wait_is_a_parameter_of_0_2_seconds(self):
        wait = inspect.signature(screen_state.classify).parameters.get('wait')
        self.assertIsNotNone(wait, 'P15 classify() has no wait')
        self.assertEqual(wait.default, 0.2, 'P15')
        self.assertTrue(hasattr(screen_state, 'time'), 'P15 screen_state does not wait')
        with unittest.mock.patch.object(screen_state.time, 'sleep') as sleep:
            screen_state.classify(FakeTerminal(fixture('prompt-manual')), CLAUDE)
            self.assertEqual(sleep.call_args_list, [unittest.mock.call(0.2)], 'P15')
            sleep.reset_mock()
            screen_state.classify(FakeTerminal(fixture('working-60col')), CLAUDE)
            self.assertEqual(sleep.call_args_list, [], 'P15 one reading only')


class BlankBoxTests(Needed):
    """P16 (R14): lit characters that are only blanks, a blank row beside the first, or a bare carriage return in
    the box: UNKNOWN box. No recorded empty prompt or suggestion has such a row."""

    def test_p16_blank_rows_in_the_box(self):
        for rows in ('  \n', '\n', '  \n  \n', '\n\n\n', '  \x1b[2m \x1b[0m\n'):
            with self.subTest(rows=rows):
                styled = edited('prompt-after-turn', EMPTY_BOX, EMPTY_BOX + rows)
                self.assertEqual(tuple(screen_state.claude_screen(styled)), ('UNKNOWN', None, 'box'), 'P16 %r' % rows)
        styled = edited('prompt-typed', '❯\xa0hello draft\n', '❯\xa0hello draft\n  \n')
        self.assertEqual(tuple(screen_state.claude_screen(styled)), ('UNKNOWN', None, 'box'), 'P16 after typed text')
        old = '\x1b[2mrun the probe again\x1b[0m\x1b[39m\x1b[49m\n'
        styled = edited('prompt-suggestion', old, old + '\n')
        self.assertEqual(tuple(screen_state.claude_screen(styled)), ('UNKNOWN', None, 'box'), 'P16 after a suggestion')

    def test_p16_lit_blanks_in_the_box(self):
        for text in ('\x1b[7m   \x1b[27m', ' ', '   ', '\xa0', '\x1b[7m \x1b[27m', ' \x1b[2mTry this\x1b[0m', '​',
                     '　', '\x1b[4m \x1b[24m\x1b[2mTry\x1b[0m'):
            with self.subTest(text=text):
                styled = edited('prompt-after-turn', EMPTY_BOX, EMPTY_BOX[:-1] + text + '\n')
                got = screen_state.claude_screen(styled)
                self.assertEqual(tuple(got), ('UNKNOWN', None, 'box'), 'P16 %r' % text)

    def test_p16_a_bare_carriage_return_in_the_box(self):
        for text in ('\r', '\rhello', '\x1b[2m\r\x1b[0m'):
            with self.subTest(text=text):
                styled = edited('prompt-after-turn', EMPTY_BOX, EMPTY_BOX[:-1] + text + '\n')
                self.assertEqual(tuple(screen_state.claude_screen(styled)), ('UNKNOWN', None, 'box'), 'P16 %r' % text)

    def test_p16_typed_text_with_blanks_in_it_is_still_typed(self):
        styled = edited('prompt-typed', '❯\xa0hello draft', '❯\xa0hello  draft')
        self.assertEqual(tuple(screen_state.claude_screen(styled)), ('AT_PROMPT', None, 'typed chars=12'), 'P16')


class BoxShapeTests(Needed):
    """P17 to P20 (R15): the four guards of the box and the footer, each with its test."""

    def test_p17_a_screen_wider_than_the_rules_is_no_box(self):
        rows = rows_of(fixture('prompt-manual'))
        top, _ = box_rule_rows(rows)
        for wide in ('x' * 121, '─' * 130, ' ' * 100 + 'y' * 30):
            with self.subTest(width=len(wide)):
                styled = '\n'.join(rows[:top] + [wide] + rows[top:])
                got = screen_state.claude_screen(styled)
                self.assertEqual(tuple(got), ('UNKNOWN', None, 'no-box'), 'P17 %d' % len(wide))
        styled = '\n'.join(rows[:top] + ['x' * 120] + rows[top:])
        self.assertEqual(tuple(screen_state.claude_screen(styled)), ('AT_PROMPT', None, None), 'P17 as wide is fine')

    def test_p18_the_two_rules_of_the_box_have_one_length(self):
        rows = rows_of(fixture('prompt-manual'))
        top, bottom = box_rule_rows(rows)
        for which in (top, bottom):
            for length in (100, 119):
                with self.subTest(rule=which, length=length):
                    changed = list(rows)
                    changed[which] = changed[which].replace('─' * 120, '─' * length)
                    got = screen_state.claude_screen('\n'.join(changed))
                    self.assertEqual(tuple(got), ('UNKNOWN', None, 'no-box'), 'P18 %d' % length)

    def test_p19_every_further_row_of_the_box_is_indented(self):
        for row in ('X second draft line', ' Xsecond draft line', 'Xx', '❯\xa0second'):
            with self.subTest(row=row):
                styled = edited('prompt-typed-lines', '  second draft line', row)
                self.assertEqual(tuple(screen_state.claude_screen(styled)), ('UNKNOWN', None, 'box'), 'P19 %r' % row)
        styled = edited('prompt-after-turn', EMPTY_BOX, EMPTY_BOX + 'abcdef\n')
        self.assertEqual(tuple(screen_state.claude_screen(styled)), ('UNKNOWN', None, 'box'), 'P19 under an empty box')

    def test_p20_under_the_footer_stand_only_rows_of_the_agent_panel(self):
        base = fixture('background-agent').rstrip('\n')
        for row in ('  garbage row', 'garbage', '    ◯ helper', '  ◯', '  esc to interrupt', '  ●main'):
            with self.subTest(row=row):
                got = screen_state.claude_screen(base + '\n' + row + '\n')
                self.assertEqual(tuple(got), ('UNKNOWN', None, 'footer'), 'P20 %r' % row)
        got = screen_state.claude_screen(base + '\n  ◯ second-agent  Run sleep 9\n')
        self.assertEqual(tuple(got), ('BACKGROUND', None, 'agent'), 'P20 one more agent row is fine')


class NarrowPaneTests(Needed):
    """P21 (R16): the narrowest pane read is 60 columns; at 40 the footer drops "↓ to manage" without a sign."""

    def test_p21_below_60_columns_there_is_no_0(self):
        for name in ('prompt-40col', 'prompt-40col-accept-edits', 'prompt-40col-agent-done', 'working-40col',
                     'background-agent-40col', 'unknown-cut-40col', 'unknown-cut-40col-plan'):
            with self.subTest(fixture=name):
                got = classify(FakeTerminal(fixture(name)), CLAUDE)
                self.assertEqual(tuple(got), ('UNKNOWN', None, 'narrow'), 'P21 %s' % name)
        rows = [row.replace('─' * 40, '─' * 59) for row in rows_of(fixture('prompt-40col'))]
        self.assertEqual(tuple(screen_state.claude_screen('\n'.join(rows))), ('UNKNOWN', None, 'narrow'), 'P21 59')

    def test_p21_a_clipped_40_column_panel_is_no_0(self):
        rows = [row for row in rows_of(fixture('background-agent-40col')) if '● main' not in row and '◯' not in row]
        got = screen_state.claude_screen('\n'.join(rows))
        self.assertNotEqual(screen_state.exit_code(got), 0, 'P21 A-08: the panel cut off at 40 columns')

    def test_p21_60_columns_and_a_dialog_at_40_are_read(self):
        for name in ('prompt-60col', 'working-60col', 'unknown-cut-60col', 'dialog-permission-40col'):
            with self.subTest(fixture=name):
                state, detail, line, _ = EXPECTED[name]
                self.assertEqual(tuple(classify(FakeTerminal(fixture(name)), CLAUDE)), (state, line, detail),
                                 'P21 %s' % name)


class SmallRulingTests(Needed):
    """R17: A-06 (nearest processes first, the parent compared), A-09, A-10 points 1 and 2."""

    @NEEDS_TMUX_AND_LINKS
    def test_r17_a06_the_nearest_processes_are_read_first(self):
        table = ProcessTable(self)
        table.process(100, 'bash', 100, 100, '/usr/bin/bash', [101, 200])
        table.process(101, 'claude', 100, 100, CLAUDE_PROGRAM, parent=100)
        table.process(200, 'make', 200, 100, '/usr/bin/make', list(range(201, 801)), parent=100)
        for pid in range(201, 801):
            table.process(pid, 'cc', 200, 100, '/usr/bin/cc', parent=200)
        terminal = table.terminal(table.fake_tmux(foreground='bash'))
        self.assertEqual(sorted(terminal.foreground_group()), [('bash', '/usr/bin/bash'), ('claude', CLAUDE_PROGRAM)],
                         'R17 A-06 P10')

    @NEEDS_TMUX_AND_LINKS
    def test_r17_a06_a_number_used_again_is_not_followed(self):
        table = ProcessTable(self)
        table.process(100, 'bash', 100, 100, '/usr/bin/bash', [101])
        table.process(101, 'claude', 100, 100, CLAUDE_PROGRAM, [102], parent=999)   # its parent is another one now
        table.process(102, 'claude', 100, 100, CLAUDE_PROGRAM, parent=101)
        terminal = table.terminal(table.fake_tmux(foreground='bash'))
        self.assertEqual(terminal.foreground_group(), [('bash', '/usr/bin/bash')], 'R17 A-06 P10')
        self.assertEqual(tuple(classify(terminal, CLAUDE)), ('UNKNOWN', None, 'not-harness'), 'R17 A-06 P10')

    def test_r17_a09_a_harness_name_like_a_version_is_refused(self):
        setting = {'harness': '2.1.357', 'family': 'claude'}
        for group in (None, [('2.1.357', '/usr/bin/2.1.357')]):
            with self.subTest(group=group):
                got = classify(FakeTerminal(fixture('prompt-manual'), foreground='2.1.357', group=group), setting)
                self.assertEqual(tuple(got), ('UNKNOWN', None, 'not-harness'), 'R17 A-09 P11')
        got = classify(FakeTerminal(fixture('prompt-manual'), foreground='2.1.357', group=[('2.1.357', CLAUDE_PROGRAM)]),
                       setting)
        self.assertEqual(tuple(got), ('AT_PROMPT', None, None), 'R17 A-09 P11 with its program in claude/versions/')

    def test_r17_a10_a_footer_that_ends_in_its_separator_is_unknown(self):
        self.assertEqual(screen_state._footer(['  ⏸ manual mode on · ? for shortcuts · ']), 'footer', 'R17 A-10')
        self.assertEqual(screen_state._footer(['  ⏸ manual mode on · ']), 'footer', 'R17 A-10')
        self.assertEqual(screen_state._footer(['  ⏸ manual mode on · ? for shortcuts']),
                         ('⏸ manual mode on', ['? for shortcuts'], False), 'R17 A-10')


class NoTableTests(Needed):
    """P22 to P24 (R19): foreground_group() answers None only when there is no process table. Every other failure is
    the empty list, and the pane's name never stands in for a harness that was not seen."""

    NOT_HARNESS = ('UNKNOWN', None, 'not-harness')

    def named(self, state='S', foreground=101, **tmux):
        """A pane whose command is the harness's own name, over a process table that is there."""
        table = ProcessTable(self)
        table.process(101, 'claude', 101, foreground, CLAUDE_PROGRAM, state=state)
        self.tmux = table.fake_tmux(foreground='claude', pane_pid='101', **tmux)
        return table

    def refused(self, prop, terminal):
        """The empty list, and no harness in front, also when a terminal raises instead (then the test fails)."""
        try:
            members, got = terminal.foreground_group(), tuple(classify(terminal, CLAUDE))
        except (OSError, subprocess.SubprocessError) as error:
            members, got = None, repr(error)
        self.assertEqual((members, got), ([], self.NOT_HARNESS), '%s R19' % prop)

    def command(self, proc):
        done = subprocess.run([sys.executable, str(TOOL / 'lane-screen'), '=lane:', '--harness', 'claude', '--tmux',
                               str(self.tmux), '--proc', str(proc)], capture_output=True, text=True, encoding='utf-8',
                              timeout=60)
        return done.returncode, done.stdout, done.stderr

    @NEEDS_TMUX_AND_LINKS
    def test_p22_an_entry_that_is_gone_or_unreadable_is_no_harness_in_front(self):
        for case in ('gone', 'no stat', 'stat cut off', 'stat of no numbers', 'an empty table'):
            with self.subTest(case=case):
                table = self.named()
                entry = table.proc / '101'
                if case == 'gone':
                    shutil.rmtree(str(entry))
                elif case == 'no stat':
                    (entry / 'stat').unlink()
                elif case == 'an empty table':
                    shutil.rmtree(str(table.proc))
                    table.proc.mkdir()
                else:
                    (entry / 'stat').write_text('101 (claude) S 1' if case == 'stat cut off' else
                                                '101 (claude) S a b c d e f', encoding='utf-8')
                self.refused('P22 %s' % case, table.terminal(self.tmux))

    @NEEDS_TMUX_AND_LINKS
    def test_p22_a_table_that_cannot_be_looked_at_is_not_a_missing_one(self):
        table = self.named()
        loop = table.root / 'loop'
        os.symlink('loop', str(loop))   # stat() fails, and not because there is nothing
        terminal = table.terminal(self.tmux)
        terminal.proc = str(loop)
        self.refused('P22 a link to itself', terminal)

    @NEEDS_TMUX
    def test_p22_no_folder_is_no_table_and_the_name_decides(self):
        table = ProcessTable(self)
        self.tmux = table.fake_tmux(foreground='claude', pane_pid='101')
        a_file = table.root / 'a-file'
        a_file.write_text('', encoding='ascii')
        for proc in (table.proc, a_file, a_file / 'proc'):
            with self.subTest(proc=proc.name):
                terminal = table.terminal(self.tmux)
                terminal.proc = str(proc)
                self.assertIsNone(terminal.foreground_group(), 'P22 R19')
                self.assertEqual(tuple(classify(terminal, CLAUDE)), ('AT_PROMPT', None, None), 'P22 R19')
        self.assertEqual(self.command(table.proc), (0, 'AT_PROMPT\n', ''), 'P22 R19 through the command')

    @NEEDS_TMUX
    def test_p22_the_table_is_asked_for_first(self):
        """Without a table the answer is None also when tmux fails: that question comes first."""
        table = ProcessTable(self)
        terminal = table.terminal(table.fake_tmux(broken=True))
        self.assertIsNone(terminal.foreground_group(), 'P22 R19')

    @NEEDS_TMUX_AND_LINKS
    def test_p23_no_foreground_group_is_no_harness_in_front(self):
        for state, foreground in (('Z', -1), ('T', -1), ('S', -1), ('S', 0), ('Z', 0), ('T', 0)):
            with self.subTest(state=state, foreground=foreground):
                table = self.named(state, foreground)
                self.refused('P23 %s %d' % (state, foreground), table.terminal(self.tmux))

    @NEEDS_TMUX_AND_LINKS
    def test_p23_a_process_of_group_0_is_not_in_front_of_a_terminal_without_a_group(self):
        """0 is no foreground group, also when the process group of the pane's process is 0 and so equals it."""
        table = ProcessTable(self)
        table.process(101, 'claude', 0, 0, CLAUDE_PROGRAM)
        self.tmux = table.fake_tmux(foreground='claude', pane_pid='101')
        self.refused('P23 group 0 and foreground group 0', table.terminal(self.tmux))

    @NEEDS_TMUX_AND_LINKS
    def test_p24_a_tmux_failure_in_the_group_question_is_no_harness_in_front(self):
        cases = {'answers 1': {}, 'the pane is gone': {'fail_said': "can't find pane: %7\n"},
                 'nothing': {'fail_answer': ''}, 'no number': {'fail_answer': '100 200 x\n'},
                 'a number missing': {'fail_answer': '100 200\n'}, 'another server': {'fail_answer': '100 201 101\n'}}
        for case, state in cases.items():
            with self.subTest(case=case):
                table = self.named(fail_on='pane_pid', **state)
                self.refused('P24 %s' % case, table.terminal(self.tmux))

    def answered(self, answer, code=0):
        """A live harness in front, and a tmux that gives this answer and code to the question for the process number.
        The same table with the right answer and code 0 shows the harness, so only the answer can refuse it."""
        right = self.named(fail_on='pane_pid', fail_answer='100 200 101\n')
        self.assertEqual(right.terminal(self.tmux).foreground_group(), [('claude', CLAUDE_PROGRAM)],
                         'P24 the right answer shows the harness')
        return self.named(fail_on='pane_pid', fail_answer=answer, fail_code=code)

    @NEEDS_TMUX_AND_LINKS
    def test_p24_self_is_no_process_number(self):
        """A real /proc has an entry "self", so the word would be found there."""
        table = self.answered('100 200 self\n')
        os.symlink('101', str(table.proc / 'self'))
        self.refused('P24 self for the process number', table.terminal(self.tmux))

    @NEEDS_TMUX_AND_LINKS
    def test_p24_an_answer_with_a_fourth_word_is_not_read(self):
        table = self.answered('100 200 101 102\n')
        self.refused('P24 a fourth word', table.terminal(self.tmux))

    @NEEDS_TMUX_AND_LINKS
    def test_p24_the_right_words_with_a_failure_code_are_not_read(self):
        table = self.answered('100 200 101\n', code=1)
        self.refused('P24 code 1 with the right words', table.terminal(self.tmux))

    @NEEDS_TMUX_AND_LINKS
    def test_p24_no_pane_and_a_tmux_that_cannot_be_run(self):
        table = self.named()
        for case, answer in (('no pane', unittest.mock.Mock(return_value=None)),
                             ('not started', unittest.mock.Mock(side_effect=FileNotFoundError('tmux'))),
                             ('timed out', unittest.mock.Mock(side_effect=subprocess.TimeoutExpired('tmux', 15)))):
            with self.subTest(case=case):
                terminal = table.terminal(self.tmux)
                with unittest.mock.patch.object(terminal, '_pane', answer):
                    try:
                        members = terminal.foreground_group()
                    except (OSError, subprocess.SubprocessError) as error:
                        members = repr(error)
                self.assertEqual(members, [], 'P24 R19 %s' % case)

    @NEEDS_TMUX_AND_LINKS
    def test_p22_p23_p24_through_the_command(self):
        """The table is there (--proc names a folder), and the pane's command bears the harness's name."""
        cases = (('P22 entry gone', {}, {}, True), ('P23 Z -1', dict(state='Z', foreground=-1), {}, False),
                 ('P23 T -1', dict(state='T', foreground=-1), {}, False), ('P23 S 0', dict(foreground=0), {}, False),
                 ('P24 pane gone', {}, dict(fail_on='pane_pid', fail_said="can't find pane: %7\n"), False))
        for case, process, tmux, gone in cases:
            with self.subTest(case=case):
                table = self.named(**process, **tmux)
                if gone:
                    shutil.rmtree(str(table.proc / '101'))
                self.assertEqual(self.command(table.proc), (40, 'UNKNOWN not-harness\n', ''), '%s R19' % case)
        table = self.named(fail_on='pane_pid', fail_said='server exited unexpectedly\n')
        self.assertEqual(self.command(table.proc), (50, 'TMUX_FAILED\n', ''), 'P24 R19 tmux itself failed')
        table = self.named()
        self.assertEqual(self.command(table.proc), (0, 'AT_PROMPT\n', ''), 'P22 P23 P24 a live harness is still a 0')


class LongNumberTests(Needed):
    """P25 (R20): a number on a screen is compared as text without its leading zeros, however long it is."""

    def read(self, styled):
        try:
            return tuple(screen_state.claude_screen(styled))
        except ValueError as error:
            self.fail('P25 a long number ended the reading: %s' % error)

    def test_p25_a_number_of_any_length_is_read(self):
        zeros, typed, grey = '0' * 5000, ('AT_PROMPT', None, 'typed chars=11'), '\x1b[2mrun the probe again'
        for escape in (zeros, zeros + '22', '9' * 5000, zeros + '38;5;2', '38;' + zeros + '5;2', '38;5;' + '9' * 5000,
                       '48;' + zeros + '2;1;2;' + zeros + '2', zeros + '4:2'):
            with self.subTest(escape='%s...%s' % (escape[:8], escape[-8:])):
                styled = edited('prompt-typed', '❯\xa0hello draft', '❯\xa0\x1b[%smhello draft' % escape)
                self.assertEqual(self.read(styled), typed, 'P25')
        self.assertEqual(self.read(edited('prompt-suggestion', grey, grey.replace('[2m', '[%s2m' % zeros))),
                         ('AT_PROMPT', None, None), 'P25 a long 2 is dim')
        self.assertEqual(self.read(edited('prompt-suggestion', grey, grey.replace('[2m', '[2m\x1b[%s22m' % zeros))),
                         ('AT_PROMPT', None, 'typed chars=19'), 'P25 a long 22 ends dim')
        self.assertEqual(self.read(edited('prompt-typed', '❯\xa0hello', '❯\xa0\x1b[38;%smhello' % ('9' * 5000))),
                         ('UNKNOWN', None, 'box'), 'P25 a long colour of no known kind')

    def test_p25_only_leading_zeros_are_dropped(self):
        """20 and 200 are not 2 (dim), and 220 is not 22 (the end of dim)."""
        for escape in ('20', '200', '220', '020', '1;20'):
            with self.subTest(escape=escape):
                got = self.read(edited('prompt-typed', '❯\xa0hello draft', '❯\xa0\x1b[%smhello draft' % escape))
                self.assertEqual(got, ('AT_PROMPT', None, 'typed chars=11'), 'P25 %s is not dim' % escape)
        grey = '\x1b[2mrun the probe again'
        self.assertEqual(self.read(edited('prompt-suggestion', grey, grey.replace('[2m', '[2m\x1b[220m'))),
                         ('AT_PROMPT', None, None), 'P25 220 does not end dim')

    def test_p25_above_the_box_and_in_a_count(self):
        self.assertEqual(self.read('\x1b[%smhello\n' % ('0' * 5000) + fixture('prompt-manual')),
                         ('AT_PROMPT', None, None), 'P25 above the box')
        styled = edited('background-shell', '\x1b[49m1 shell\x1b', '\x1b[49m%s shells\x1b' % ('9' * 5000))
        self.assertEqual(self.read(styled)[0], 'UNKNOWN', 'P25 a long count')

    @NEEDS_TMUX
    def test_p25_through_the_command(self):
        table = ProcessTable(self)
        screen = table.root / 'long.ansi'
        screen.write_text('\x1b[%smhello\n' % ('0' * 5000) + fixture('prompt-manual'), encoding='utf-8')
        tmux = table.fake_tmux(screen=str(screen))
        done = subprocess.run([sys.executable, str(TOOL / 'lane-screen'), '=lane:', '--harness', 'claude', '--tmux',
                               str(tmux), '--proc', str(table.proc), '--json'], capture_output=True, text=True,
                              encoding='utf-8', timeout=60)
        self.assertEqual((done.returncode, done.stderr[-200:]), (0, ''), 'P25')
        self.assertEqual(json.loads(done.stdout), {'state': 'AT_PROMPT', 'detail': None, 'line': None, 'exit': 0}, 'P25')


class GuardTests(Needed):
    """P26 to P31 (R21): guards of round 3 that had no test. All but the last test of P26 (R23) held before."""

    UPPER = ('\x7f', '\x80', '\x85', '\x9b', '\x9f')

    def with_row(self, name, which, change):
        rows = rows_of(fixture(name))
        top, bottom = box_rule_rows(rows)
        index = {'above': top - 1, 'top': top, 'box': top + 1, 'bottom': bottom, 'under': bottom + 1}[which]
        rows[index] = change(rows[index])
        # The dim state is known again in the box, so that only the doubt about the row itself is left.
        if which in ('above', 'top'):
            rows[top + 1] = '\x1b[0m' + rows[top + 1]
        return tuple(screen_state.claude_screen('\n'.join(rows)))

    def test_p26_an_upper_control_character_is_a_doubt(self):
        for char in self.UPPER:
            with self.subTest(char=ascii(char)):
                styled = edited('prompt-typed', '❯\xa0hello draft', '❯\xa0hello%s draft' % char)
                self.assertEqual(tuple(screen_state.claude_screen(styled)), ('UNKNOWN', None, 'box'), 'P26 box')
                # A status line may hold any text, so only the doubt refuses it.
                got = self.with_row('prompt-status-line', 'under', lambda row: row + char)
                self.assertEqual(got, ('UNKNOWN', None, 'footer'), 'P26 under the box')

    def test_p26_r23_dim_is_not_known_after_an_upper_control_character(self):
        rows = rows_of(fixture('prompt-after-turn'))
        top, _ = box_rule_rows(rows)
        for char in self.UPPER:
            with self.subTest(char=ascii(char)):
                styled = '\n'.join(rows[:top] + ['\x1b[2mold text%s0m' % char] + rows[top:])
                self.assertEqual(tuple(screen_state.claude_screen(styled)), ('UNKNOWN', None, 'box'), 'P26 R23')
                styled = '\n'.join(rows[:top] + ['old text%s0m' % char, '\x1b[0mnew text'] + rows[top:])
                self.assertEqual(tuple(screen_state.claude_screen(styled)), ('AT_PROMPT', None, None),
                                 'P26 R23 a known reset after it ends the doubt')
        self.assertEqual([dim for _, dim in screen_state.cells('\x1b[2ma\x9bb\x1b[22mc')[0]], [True, None, False],
                         'P26 R23')

    def test_p27_an_unknown_escape_on_the_upper_rule_is_a_doubt(self):
        for escape in ('\x1b[1K', '\x1b(B', '\x1b]0;t\x07', '\x1b[38;5m'):
            with self.subTest(escape=escape):
                for change in (lambda row: row + escape, lambda row: escape + row):
                    got = self.with_row('prompt-after-turn', 'top', change)
                    self.assertEqual(got, ('UNKNOWN', None, 'footer'), 'P27')
                got = self.with_row('prompt-after-turn', 'above', lambda row: row + escape)
                self.assertEqual(got, ('AT_PROMPT', None, None), 'P27 one row higher it is the text above the box')

    def test_p28_an_unknown_escape_in_the_footer_is_a_doubt(self):
        for escape in ('\x1b[1K', '\x1b(B', '\x1b]0;t\x07', '\x1b[38;5m'):
            for name, which in (('prompt-manual', 'bottom'), ('prompt-manual', 'under'), ('prompt-status-line', 'under')):
                with self.subTest(escape=escape, fixture=name, row=which):
                    got = self.with_row(name, which, lambda row: row + escape)
                    self.assertEqual(got, ('UNKNOWN', None, 'footer'), 'P28')
            with self.subTest(escape=escape, row='last'):
                got = tuple(screen_state.claude_screen(fixture('prompt-manual') + escape))
                self.assertEqual(got, ('UNKNOWN', None, 'footer'), 'P28 a row under the footer')

    def test_p29_a_pane_blocked_during_the_wait_gives_no_0(self):
        terminal = FakeTerminal(fixture('prompt-manual'), blocked=Readings([False, True]), why='mode')
        got = classify(terminal, CLAUDE)
        self.assertEqual((tuple(got), screen_state.exit_code(got)), (('UNKNOWN', None, 'changed'), 40), 'P29')
        self.assertEqual((terminal.reads['blocked'], terminal.reads['styled_screen']), (2, 2), 'P29')

    @NEEDS_TMUX_AND_LINKS
    def test_p30_a_tmux_failure_on_the_held_copy_ends_in_50(self):
        """held() is the first call. tmux fails from the second call on, then from the third, up to the last."""
        table = ProcessTable(self)
        table.process(101, 'claude', 101, 101, CLAUDE_PROGRAM)

        def run(**state):
            tmux = table.fake_tmux(foreground='claude', pane_pid='101', **state)
            done = subprocess.run([sys.executable, str(TOOL / 'lane-screen'), '=lane:', '--harness', 'claude',
                                   '--tmux', str(tmux), '--proc', str(table.proc)], capture_output=True, text=True,
                                  encoding='utf-8', timeout=60)
            return done.returncode, done.stdout
        self.assertEqual(run(), (0, 'AT_PROMPT\n'), 'P30 without a failure')
        calls = json.loads((table.root / 'state.json').read_text(encoding='utf-8'))['counts']['calls']
        self.assertGreater(calls, 10, 'P30')
        for after in range(1, calls):
            with self.subTest(fails_after=after):
                self.assertEqual(run(fail_after=after), (50, 'TMUX_FAILED\n'), 'P30 after %d calls' % after)

    def test_p31_a_pane_named_after_the_harness_with_a_version_named_harness_in_it(self):
        for group, expected in (([('2.1.357', CLAUDE_PROGRAM)], ('AT_PROMPT', None, None)),
                                ([('bash', '/usr/bin/bash'), ('2.1.357', CLAUDE_PROGRAM)], ('AT_PROMPT', None, None)),
                                ([('2.1.357', '/usr/bin/2.1.357')], ('UNKNOWN', None, 'not-harness')),
                                ([('2.1.357', None)], ('UNKNOWN', None, 'not-harness'))):
            with self.subTest(group=group):
                got = classify(FakeTerminal(fixture('prompt-manual'), foreground='claude', group=group), CLAUDE)
                self.assertEqual(tuple(got), expected, 'P31')


class ModeWidthTests(Needed):
    """P32 (R22): where the mode, its hint and "↓ to manage" need more than the pane's width less 2, the footer may
    have dropped the sign of a background run, and AT_PROMPT becomes UNKNOWN narrow."""

    MODES = ('⏸ manual mode on', '⏵⏵ accept edits on', '⏸ plan mode on', '⏵⏵ auto mode on', '⏵⏵ bypass permissions on')

    @staticmethod
    def screen(mode, width, box='❯\xa0', behind=' (shift+tab to cycle)', dim=''):
        rule = '─' * width
        return '\n'.join([rule, dim + box + '\x1b[0m', rule, '  ' + mode + behind, ''])

    def test_p32_bypass_mode_needs_63_columns_for_at_prompt(self):
        bypass = self.MODES[-1]
        for width in (60, 61, 62):
            for box in ('❯\xa0', '❯\xa0hello', '❯\xa0\x1b[2mTry this'):
                for behind in (' (shift+tab to cycle)', ''):
                    with self.subTest(width=width, box=box, behind=behind):
                        got = screen_state.claude_screen(self.screen(bypass, width, box, behind))
                        self.assertEqual(tuple(got), ('UNKNOWN', None, 'narrow'), 'P32 %d' % width)
        for width in (63, 64, 120):
            with self.subTest(width=width):
                self.assertEqual(tuple(screen_state.claude_screen(self.screen(bypass, width))),
                                 ('AT_PROMPT', None, None), 'P32 %d' % width)
                self.assertEqual(tuple(screen_state.claude_screen(self.screen(bypass, width, '❯\xa0hello'))),
                                 ('AT_PROMPT', None, 'typed chars=5'), 'P32 %d' % width)

    def test_p32_every_other_mode_is_read_from_60_columns(self):
        for mode in self.MODES[:-1]:
            with self.subTest(mode=mode):
                self.assertEqual(tuple(screen_state.claude_screen(self.screen(mode, 60))), ('AT_PROMPT', None, None),
                                 'P32 %s' % mode)
                self.assertEqual(tuple(screen_state.claude_screen(self.screen(mode, 59))), ('UNKNOWN', None, 'narrow'),
                                 'P32 P21 %s' % mode)

    def test_p32_every_other_answer_stays_as_it_is(self):
        bypass = self.MODES[-1]
        for behind, dim, expected in ((' · esc to interrupt', '\x1b[2m', ('WORKING', None, None)),
                                      ('', '\x1b[2m', ('WORKING', None, None)),
                                      (' · 1 shell', '', ('BACKGROUND', None, 'shell')),
                                      (' · ↓ to manage', '', ('BACKGROUND', None, None)),
                                      (' (shift+tab to…', '', ('UNKNOWN', None, 'cut'))):
            with self.subTest(behind=behind):
                got = screen_state.claude_screen(self.screen(bypass, 60, behind=behind, dim=dim))
                self.assertEqual(tuple(got), expected, 'P32 %s' % behind)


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

    @staticmethod
    def user_name(text):
        """Where ``text`` shows the name of the account that runs the test, or ``None``. The name counts only where it
        shows an account: as a whole word in a path (/home/NAME, /Users/NAME, ~NAME) or before an @. Elsewhere it may
        be a plain word: CI's account is called runner, and a recorded answer holds that word."""
        user = getpass.getuser()
        if len(user) < 4:
            return None
        name = re.escape(user)
        return re.search(r'(?:/home/|/Users/|~)%s(?![A-Za-z0-9_-])|(?<![A-Za-z0-9_-])%s@' % (name, name), text)

    def test_the_user_name_is_found_where_it_shows_an_account(self):
        with unittest.mock.patch.object(getpass, 'getuser', return_value='madeupname'):
            for text in ('in /home/madeupname/kit', '/home/madeupname', '/home/madeupname.', 'in /Users/madeupname/kit',
                         '/Users/madeupname', 'cd ~madeupname/kit', '~madeupname', 'madeupname@box',
                         'mail <madeupname@box.example>', '\nmadeupname@box:~$ '):
                with self.subTest(found=text):
                    self.assertIsNotNone(self.user_name(text), 'the user name is not found in %r' % text)

    def test_the_user_name_as_a_plain_word_passes(self):
        with unittest.mock.patch.object(getpass, 'getuser', return_value='madeupname'):
            for text in ('the Latin for "madeupname", and had', 'madeupname', 'a madeupname ran', 'kit/madeupname/x',
                         '/home/madeupnames/kit', '~madeupname2', 'notmadeupname@box', 'madeupname @box'):
                with self.subTest(passes=text):
                    self.assertIsNone(self.user_name(text), 'a plain word is taken for the user name in %r' % text)
        with unittest.mock.patch.object(getpass, 'getuser', return_value='runner'):   # CI's account
            text = fixture('unknown-ctrl-c')
            self.assertIn('runner', text)
            self.assertIsNone(self.user_name(text), 'a plain word of a recorded answer is taken for the user name')

    def test_no_fixture_holds_a_home_path_an_account_a_plan_name_or_an_address(self):
        files = sorted(FIXTURES.glob('*'))
        self.assertGreaterEqual(len(files), 40)
        for path in files:
            text = re.sub(r'\x1b\[[0-9;:]*m', '', path.read_text(encoding='utf-8'))
            for what, pattern in self.PATTERNS.items():
                with self.subTest(file=path.name, what=what):
                    found = pattern.search(text)
                    self.assertIsNone(found, '%s in %s: %r' % (what, path.name, found and found.group()))
            with self.subTest(file=path.name, what='the user name'):
                self.assertIsNone(self.user_name(text), 'the user name in %s' % path.name)


if __name__ == '__main__':
    unittest.main()
