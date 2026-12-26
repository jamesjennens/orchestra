"""What a lane's terminal shows, read from its screen only (kittrial-v0ym slice S1).

``classify(terminal, setting) -> Classification(state, line, detail)`` gives one state per session:

  AT_PROMPT     the harness waits at its own prompt. With text in its input box, ``detail`` holds ``typed``.
  WORKING       the harness runs a turn.
  BACKGROUND    at the prompt, but a run of its own still goes (a shell, a monitor or an agent).
  DIALOG        a dialog asks the user (a permission, a question of the model, a trust question).
  INPUT_PAUSED  (not produced by S1: no harness confirmed yet)
  UNAVAILABLE   (not produced by S1: no harness confirmed yet)
  PANE_BLOCKED  keys would not reach the program: ``detail`` is ``dead`` or ``mode``.
  NO_PANE       there is no such pane.
  UNKNOWN       nothing recognised; ``detail`` says why. Never read as AT_PROMPT.

Only the footer (the rows under the lower of the last two full rules), the input box (the rows between those two
rules) and the last row of a dialog decide. Text further up never does, and every state needs a positive sign.
Only Claude Code is confirmed; any other harness reads ``UNKNOWN unconfirmed``.

It reads and nothing else: it calls only the read methods of the terminal, and never prints or returns the text of
the box, only how many characters it shows. Nothing here imports a POSIX-only module.
"""
import collections
import os
import re

STATES = ('AT_PROMPT', 'WORKING', 'BACKGROUND', 'DIALOG', 'INPUT_PAUSED', 'UNAVAILABLE', 'PANE_BLOCKED', 'NO_PANE',
          'UNKNOWN')
#: One exit code per state of the command. 0 is exactly "at the prompt and the box is empty" (ruling R1); every
#: other code means "do not type". 12 is AT_PROMPT with text in the box.
EXIT = {'AT_PROMPT': 0, 'WORKING': 10, 'BACKGROUND': 11, 'DIALOG': 20, 'INPUT_PAUSED': 21, 'UNAVAILABLE': 22,
        'PANE_BLOCKED': 30, 'NO_PANE': 31, 'UNKNOWN': 40}
EXIT_TYPED = 12
EXIT_TMUX = 50
EXIT_USAGE = 2
#: The harness families whose signs were recorded and are built. Codex and agy are not (S2, S3).
CONFIRMED = ('claude',)

Classification = collections.namedtuple('Classification', 'state line detail')

#: The last row of a Claude Code 2.1.332 dialog: a permission, the model's own question (AskUserQuestion), the trust
#: question at start. Only these fixed texts are ever returned as ``line``.
DIALOG_ROWS = ('Esc to cancel · Tab to amend',
               'Enter to select · ↑/↓ to navigate · Esc to cancel',
               'Enter to confirm · Esc to cancel')
#: A full rule: the box is drawn between the last two of them.
RULE = re.compile('─{20,}')
#: The narrowest pane recorded. At 40 columns the footer already drops hints without a "…" (it dropped
#: "↓ to manage" beside a running agent), so a narrower pane is not read.
NARROWEST = 40
#: The first cell of the box: the prompt, or "!" in shell mode, then a no-break space.
MARKERS = ('❯', '!')
NBSP = '\xa0'
QUEUED_HINT = 'Press up to edit queued messages'
#: The footer row that decides starts with the permission mode (or shell mode). A custom status line stands above it
#: and never decides; the last row that starts with a mode is the one.
MODES = ('⏸ manual mode on', '⏵⏵ accept edits on', '⏸ plan mode on', '⏵⏵ auto mode on', '⏵⏵ bypass permissions on',
         '! for shell mode')
CYCLE = ' (shift+tab to cycle)'
#: Every segment the mode row may carry after " · ". Anything else is UNKNOWN.
HINTS = ('? for shortcuts', '← for agents', '/tasks to see subagents')
WORKING_SIGN = 'esc to interrupt'
BACKGROUND_SIGN = '↓ to manage'
#: What the footer says a background run is: only these words go into ``detail`` (ruling R2), without the s of a
#: count above one (R7). Several kinds stand in one segment, joined by ", " ("2 shells, 2 monitors").
BACKGROUND_ITEM = re.compile(r'([0-9]{1,3}) (shell|monitor)(s?)')
#: R8: the names of a shell that may be the pane's command while the harness runs as its child.
SHELLS = ('sh', 'bash', 'dash', 'zsh')
#: R8: a name that looks like a version (three numbers with dots); Claude Code only if its program file is in
#: a folder claude/versions/.
VERSION = re.compile(r'[0-9]+\.[0-9]+\.[0-9]+')
#: The agent panel under the mode row while a background agent runs: "● main", then one row per agent.
PANEL_HEAD = re.compile(r'  ● main')
PANEL_ROW = re.compile(r'  [◯●] \S.*')
SGR = re.compile(r'\x1b\[([0-9;:]*)m')
OTHER_ESCAPE = re.compile(r'\x1b(\[[0-9;:?]*[@-~]|\][^\x07\x1b]*(\x07|\x1b\\)|.)')


def unknown(reason):
    return Classification('UNKNOWN', None, reason)


def exit_code(classification):
    if classification.state == 'AT_PROMPT' and classification.detail and 'typed' in classification.detail.split():
        return EXIT_TYPED
    return EXIT[classification.state]


def cells(styled):
    """The rows of a ``capture-pane -p -e`` screen as lists of ``(character, dim)``.

    tmux writes each attribute change once, so the state carries over from one row to the next. Only the dim
    attribute (SGR 2, ended by 0 or 22) is followed; colours and other escapes are dropped."""
    rows, row, dim = [], [], False
    position = 0
    while position < len(styled):
        char = styled[position]
        if char == '\x1b':
            found = SGR.match(styled, position)
            if found:
                dim = _dim_after(found.group(1), dim)
                position = found.end()
                continue
            other = OTHER_ESCAPE.match(styled, position)
            position = other.end() if other else position + 1
            continue
        if char == '\n':
            rows.append(row)
            row = []
        elif char != '\r':
            row.append((char, dim))
        position += 1
    rows.append(row)
    return rows


def _dim_after(parameters, dim):
    codes = [part for part in re.split('[;:]', parameters)] if parameters else ['0']
    skip = 0
    for index, code in enumerate(codes):
        if skip:
            skip -= 1
            continue
        if code in ('38', '48', '58'):
            # An extended colour: 5;N or 2;R;G;B follow and are no attributes of their own.
            follows = codes[index + 1] if index + 1 < len(codes) else ''
            skip = 2 if follows == '5' else 4 if follows == '2' else 0
        elif code in ('', '0', '00'):
            dim = False
        elif code in ('2', '02'):
            dim = True
        elif code == '22':
            dim = False
    return dim


def _text(row):
    return ''.join(char for char, _ in row)


def classify(terminal, setting):
    """One state for the terminal of one lane. ``setting['harness']`` is the name of the harness's process;
    ``setting.get('family', setting['harness'])`` says whose signs apply. Only read methods are called."""
    if not terminal.exists():
        return Classification('NO_PANE', None, None)
    if terminal.blocked():
        why = getattr(terminal, 'blocked_detail', None)
        detail = why() if callable(why) else None
        return Classification('PANE_BLOCKED', None, detail if detail in ('dead', 'mode') else 'mode')
    family = setting.get('family', setting['harness'])
    if family not in CONFIRMED:
        return unknown('unconfirmed')
    if not harness_in_front(terminal, terminal.foreground(), setting):
        return unknown('not-harness')
    styled = getattr(terminal, 'styled_screen', None)
    screen = styled() if callable(styled) else None
    if not screen:
        # Without the escapes a grey suggestion cannot be told from typed text, nor a dim prompt from a lit one.
        return unknown('no-style')
    return claude_screen(screen)


def claude_screen(styled):
    """The state that a Claude Code screen shows, from its footer, its box and a dialog's last row."""
    rows = cells(styled)
    plain = [_text(row).rstrip(' ') for row in rows]
    filled = [index for index, text in enumerate(plain) if text.strip()]
    if not filled:
        return unknown('blank')
    rules = [index for index, text in enumerate(plain) if RULE.fullmatch(text)]
    # The dialog is judged before the box (ruling R3): its options can stand between two full rules.
    last = plain[filled[-1]].strip()
    if last in DIALOG_ROWS:
        below = plain[rules[-1] + 1:] if rules else []
        if any(_mode_of(text) for text in below):
            return unknown('conflict')  # a dialog's last row under a footer (ruling R5)
        return Classification('DIALOG', last, None)
    if len(rules) < 2:
        return unknown('no-box')
    top, bottom = rules[-2], rules[-1]
    widest = max(len(text) for text in plain)
    if len(plain[top]) != len(plain[bottom]) or len(plain[bottom]) < widest:
        return unknown('no-box')
    if len(plain[bottom]) < NARROWEST:
        return unknown('narrow')
    box = _box(rows[top + 1:bottom])
    if box is None:
        return unknown('box')
    footer = _footer(plain[bottom + 1:])
    if isinstance(footer, str):
        return unknown(footer)
    marker, marker_dim, typed, queued = box
    mode, segments, panel = footer
    working = WORKING_SIGN in segments
    kinds = [kind for segment in segments for kind in (_counts(segment) or [])]
    if panel:
        kinds.append('agent')
    background = BACKGROUND_SIGN in segments or bool(kinds)
    shell_mode = mode == '! for shell mode'
    if shell_mode != (marker == '!'):
        return unknown('conflict')
    words = []
    if typed:
        words += ['typed', 'chars=%d' % typed]
    if working and not marker_dim:
        return unknown('conflict')  # "esc to interrupt" under a prompt that is lit (ruling R5)
    if working or marker_dim:
        # Typing while a turn runs takes "esc to interrupt" out of the footer; the prompt stays dim (S1 recording).
        return Classification('WORKING', None, ' '.join((['queued'] if queued else []) + words) or None)
    if background:
        return Classification('BACKGROUND', None, ' '.join(sorted(set(kinds)) + words) or None)
    return Classification('AT_PROMPT', None, ' '.join(words) or None)


def harness_in_front(terminal, foreground, setting):
    """Whether the harness is in the terminal's foreground (ruling R8). The pane's command is the harness itself, or
    a shell or a version-named process whose foreground process group holds Claude Code. What cannot be read is no."""
    name = os.path.basename(foreground or '')
    if name and name == setting['harness'] and name not in SHELLS:
        return True
    if name not in SHELLS and not VERSION.fullmatch(name):
        return False
    group = getattr(terminal, 'foreground_group', None)
    members = group() if callable(group) else None
    return any(is_claude(member, program) for member, program in members or ())


def is_claude(name, program):
    """A process is Claude Code if its name is ``claude``, or if its name is a version number and its program file
    lies in a folder ``claude/versions/``. A name that only looks like a version is not enough."""
    return name == 'claude' or (VERSION.fullmatch(name or '') is not None and _in_versions(program))


def _in_versions(program):
    return bool(program) and program.replace('\\', '/').split('/')[-3:-1] == ['claude', 'versions']


def _counts(segment):
    """The kinds of background run that a footer segment counts ("1 shell", "2 shells, 2 monitors"), or ``None``."""
    kinds = []
    for item in segment.split(', '):
        found = BACKGROUND_ITEM.fullmatch(item)
        if not found:
            return None
        count = int(found.group(1))
        if count < 1 or (count == 1) != (found.group(3) == ''):
            return None
        kinds.append(found.group(2))
    return kinds


def _box(rows):
    """``(marker, marker_dim, typed_characters, queued)`` of the input box, or ``None`` if it is not one."""
    if not rows or len(rows[0]) < 2 or rows[0][0][0] not in MARKERS or rows[0][1][0] != NBSP:
        return None
    marker, marker_dim = rows[0][0]
    for row in rows[1:]:
        if _text(row[:2]).strip(' '):
            return None  # a wrapped or further line of the box is indented by two spaces
    pieces, dim_text = [], []
    for row in rows:
        lit = ''.join(char for char, dim in row[2:] if not dim).strip(' ')
        if lit:
            pieces.append(lit)
        dim_text.append(''.join(char for char, dim in row[2:] if dim).strip(' '))
    typed = sum(len(piece) for piece in pieces) + max(0, len(pieces) - 1)
    if marker == '!':
        typed += 1  # the "!" is typed text too: a line typed in shell mode would run as a command
    queued = marker_dim and not pieces and ' '.join(part for part in dim_text if part) == QUEUED_HINT
    return marker, marker_dim, typed, queued


def _mode_of(text):
    if not text.startswith('  '):
        return None
    for mode in MODES:
        if text[2:].startswith(mode):
            return mode
    return None


def _footer(rows):
    """``(mode, segments, panel)`` of the footer, or the UNKNOWN reason as a string."""
    found = [index for index, text in enumerate(rows) if _mode_of(text)]
    if not found:
        return 'footer'
    index = found[-1]
    text = rows[index]
    if text.endswith('…'):
        return 'cut'  # the pane is too narrow: what was cut off may be the sign
    mode = _mode_of(text)
    rest = text[2 + len(mode):]
    if rest.startswith(CYCLE):
        rest = rest[len(CYCLE):]
    segments = []
    while rest:
        if not rest.startswith(' · '):
            return 'footer'
        rest = rest[3:]
        segment, _, tail = rest.partition(' · ')
        rest = ' · ' + tail if tail else ''
        if segment not in HINTS + (WORKING_SIGN, BACKGROUND_SIGN) and _counts(segment) is None:
            return 'footer'
        segments.append(segment)
    after = [row for row in rows[index + 1:] if row.strip()]
    panel = False
    if after:
        if not PANEL_HEAD.fullmatch(after[0]) or not all(PANEL_ROW.fullmatch(row) for row in after[1:]):
            return 'footer'
        panel = True
    return mode, segments, panel


SOCKET = re.compile(r'[A-Za-z0-9_-]{1,64}')
#: What tmux says when the server or the target is not there: that is NO_PANE, not a failure of tmux.
ABSENT = ('no server running', "can't find", 'error connecting to')


def _terminal_class():
    import subprocess
    import sys
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'nudge'))
    import supervisor

    class ScreenTerminal(supervisor.TmuxTerminal):
        """The supervisor's tmux adapter on a named server (``tmux -L``). It is used for reading only, and it
        remembers whether tmux itself failed (not started, timed out, or answered an error other than absence)."""

        def __init__(self, target, tmux='tmux', socket=None):
            super().__init__(target, tmux)
            self.socket, self.failed = socket, False

        def _run(self, *args):
            command = [self.tmux] + (['-L', self.socket] if self.socket else []) + list(args)
            try:
                done = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=15)
            except (OSError, subprocess.SubprocessError):
                self.failed = True
                raise
            said = done.stderr.decode('utf-8', 'replace')
            if done.returncode != 0 and not any(phrase in said for phrase in ABSENT):
                self.failed = True
            return done.returncode, done.stdout.decode('utf-8', 'replace')

    return supervisor, ScreenTerminal


def main(argv=None):
    """``lane-screen =SESSION: --harness claude [-L SOCKET] [--json]``: one line, one exit code (see EXIT)."""
    import argparse
    import json
    import subprocess
    import sys
    parser = argparse.ArgumentParser(
        prog='lane-screen', description='Say what a lane\'s terminal shows: one state and one exit code. It only '
        'reads: nothing is typed into the pane, the pane is never started again, no file is written and the text of the input box is never printed.',
        epilog='Exit codes: 0 AT_PROMPT with an empty box, 12 AT_PROMPT with text in the box, 10 WORKING, '
        '11 BACKGROUND, 20 DIALOG, 21 INPUT_PAUSED, 22 UNAVAILABLE, 30 PANE_BLOCKED, 31 NO_PANE, 40 UNKNOWN, '
        '50 tmux failed or timed out, 2 usage. Every code but 0 means: do not type.')
    parser.add_argument('target', help='=SESSION: or a %%N pane id, exactly')
    parser.add_argument('--harness', required=True, choices=('claude', 'codex', 'agy'),
                        help='whose screen it is; only claude is confirmed, the others read UNKNOWN unconfirmed')
    parser.add_argument('--process', help='the name of the harness\'s process in the pane (default: --harness)')
    parser.add_argument('-L', dest='socket', help='the name of your own tmux server (tmux -L)')
    parser.add_argument('--json', action='store_true', help='print one JSON object instead of the line')
    parser.add_argument('--tmux', default='tmux', help=argparse.SUPPRESS)
    parser.add_argument('--proc', default='/proc', help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    supervisor, ScreenTerminal = _terminal_class()
    if not supervisor.exact_target(args.target):
        parser.error(supervisor.TARGET_RULE)
    if args.socket is not None and not SOCKET.fullmatch(args.socket):
        parser.error('the socket name must be 1 to 64 letters, digits, _ or -')
    if args.process is not None and not SOCKET.fullmatch(args.process):
        parser.error('the process name must be 1 to 64 letters, digits, _ or -')
    terminal = ScreenTerminal(args.target, args.tmux, args.socket)
    terminal.proc = args.proc
    setting = {'harness': args.process or args.harness, 'family': args.harness}
    try:
        found = classify(terminal, setting)
    except (OSError, subprocess.SubprocessError):
        found = None
    if found is None or terminal.failed:
        state, detail, line, code = 'TMUX_FAILED', None, None, EXIT_TMUX
    else:
        state, detail, line, code = found.state, found.detail, found.line, exit_code(found)
    if args.json:
        print(json.dumps({'state': state, 'detail': detail, 'line': line, 'exit': code}, ensure_ascii=False))
    else:
        print(state + (' ' + detail if detail else ''))
    return code
