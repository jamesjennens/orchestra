"""What a Claude Code pane shows: an empty input box, a suggestion, typed text, a busy turn, a dialog, or something
not known (kittrial-5bb.747).

The input is a STYLED capture (``tmux capture-pane -p -e -J``): without the colours a grey suggestion looks like typed
text. The module is pure: no tmux, no clock, no file. It fails closed: only ``input-empty`` and ``input-suggestion``
mean that nothing of the user's is in the box, and any doubt gives another state.
"""
import re
import unicodedata
from collections import namedtuple

#: ``state``: input-empty, input-suggestion, input-typed, busy, dialog or unknown.
#: ``box_rows``: (index of the top rule, index of the bottom rule) in ``styled_screen.split('\n')``, or ``None``.
#: ``line``: the plain row that decided the state. INTERNAL ONLY: it is text from the pane, so it never goes into a
#: report, a status file or a log.
Classification = namedtuple('Classification', 'state box_rows line')

PROMPT_GLYPH = '\u276f'
#: The side borders of a box. Claude Code 2.1.357 draws none: its box is two rules.
BORDERS = '\u2502\u2503\u2551|'
#: Where a dialog or a busy line is looked for, so that old text in the transcript is not taken for one: from this many
#: non-empty rows above the box to the bottom of the screen, or, without a box, in the last rows that are not empty.
ROWS_ABOVE_BOX = 3
ROWS_WITHOUT_BOX = 15

#: A whole row of horizontal line, with or without corners. An indented one counts too: a rule typed into the box then
#: breaks the box (unknown) and is not skipped.
RULE = re.compile('[\u256d\u256e\u2570\u256f\u250c\u2510\u2514\u2518\u250f\u2513\u2517\u251b\u2554\u2557\u255a\u255d'
                  '\u251c\u2524]?[\u2500\u2501\u2550]{3,}'
                  '[\u256d\u256e\u2570\u256f\u250c\u2510\u2514\u2518\u250f\u2513\u2517\u251b\u2554\u2557\u255a\u255d'
                  '\u251c\u2524]?')
#: In this order: a CSI sequence (SGR is one), a finished OSC string, a character set choice, any other escape.
#: None goes past the end of its row, so a broken one hides no later row.
ESCAPE = re.compile('\x1b(?:\\[[0-?]*[ -/]*[@-~]|\\][^\x07\x1b\n]*(?:\x07|\x1b\\\\)|[ -/]+[0-~]|[^\n]?)')
SGR = re.compile('\x1b\\[([0-9;:]*)m')

#: The corners of a box: left and right of its top, left and right of its bottom.
CORNERS = ('\u256d\u250c\u250f\u2554', '\u256e\u2510\u2513\u2557', '\u2570\u2514\u2517\u255a', '\u256f\u2518\u251b\u255d')
#: A box is as wide as its pane, so two rules shorter than this are not one.
MIN_RULE = 20

#: A row that starts with the prompt glyph, with any white space on either side of a side border.
PROMPT_ROW = re.compile('[\\s' + BORDERS + ']*' + PROMPT_GLYPH)

#: A menu with the cursor on a numbered choice, or the key help of a menu (a folder trust menu has no numbers).
DIALOG_MENU = re.compile('[\\s' + BORDERS + ']*' + PROMPT_GLYPH + r'\s*[0-9]+[.)](?:\s|$)')
#: Every "esc to ..." but the one of a running turn: a panel with a box of its own names its way out like that.
DIALOG_KEYS = re.compile(r'\besc to (?!interrupt\b)\w+|\benter to (?:confirm|select)\b', re.IGNORECASE)
BUSY_KEYS = re.compile(r'\b(?:esc|ctrl\+c) to interrupt\b|\bpress up to edit queued messages\b', re.IGNORECASE)
#: The line of a running turn: one of the spinner's glyphs, then a real ellipsis, whatever stands between and after. A
#: finished turn has no ellipsis. Looked for only outside the box, where it cannot be the user's own list.
SPINNER = '\\s*[\u00b7\u2722\u2733\u2736\u273b\u273d*]'
BUSY_SPINNER = re.compile(SPINNER + '.*\u2026')
#: The line of a finished turn as 2.1.357 draws it. What stands above it belongs to that turn.
FINISHED = re.compile(SPINNER + ' \\S+ for [0-9][^\u2026]* \u00b7 done\\b[^\u2026]*')
#: A spinner's glyph before a word. Unless it is a finished turn, nobody knows what the harness is doing.
SPINNER_LIKE = re.compile(SPINNER + '\\s*\\w')
#: Text the user pasted, shown as a placeholder: typed input in any style.
PLACEHOLDER = re.compile(r'\[(?:Pasted text|Image|\.*Truncated text) #', re.IGNORECASE)


def strip_sgr(text):
    """The text without its escape sequences. The rows stay as they are, spaces included."""
    return ESCAPE.sub('', text)


def is_rule(plain_row):
    """True for the horizontal rule row of a box, the top one or the bottom one."""
    return RULE.fullmatch(plain_row.strip()) is not None


def _sgr(parameters, grey):
    """(grey after this SGR sequence, True when every parameter is known). Grey is SGR 2, 90, 38;5;236 to 252 or
    38;2 with three equal parts of 48 to 208 (what 236 to 252 are: white and black text is typed text); 0, 22, 39 and every other foreground end it."""
    codes = []
    for part in parameters.split(';'):
        if ':' in part:
            if re.fullmatch('4:[0-5]', part) is None:
                return False, False
            part = '4'
        codes.append(int(part or '0'))
    at = 0
    while at < len(codes):
        code = codes[at]
        at += 1
        if code in (38, 48, 58):
            size = {5: 1, 2: 3}.get(codes[at] if at < len(codes) else None)
            values = codes[at + 1:at + 1 + size] if size else []
            if not size or len(values) != size or max(values) > 255:
                return False, False
            at += 1 + size
            if code == 38:
                grey = (236 <= values[0] <= 252 if size == 1
                        else values[0] == values[1] == values[2] and 48 <= values[0] <= 208)
        elif code in (2, 90):
            grey = True
        elif code in (0, 22, 39) or 30 <= code <= 37 or 91 <= code <= 97:
            grey = False
        elif not (code <= 9 or 21 <= code <= 29 or 40 <= code <= 49 or code in (53, 55, 59) or 100 <= code <= 107):
            return False, False
    return grey, True


def _cells(styled_screen):
    """For each row: its (character, grey) pairs, and True when the row holds nothing but text and known SGR. The
    style carries over from row to row, so it is read from the top of the screen."""
    rows, grey = [], False
    for styled_row in styled_screen.split('\n'):
        cells, known, at = [], True, 0
        while at < len(styled_row):
            escape = ESCAPE.match(styled_row, at)
            if escape is None:
                char = styled_row[at]
                known = known and (char == '\t' or unicodedata.category(char) != 'Cc')
                cells.append((char, grey))
                at += 1
                continue
            at = escape.end()
            sgr = SGR.fullmatch(escape.group())
            grey, understood = _sgr(sgr.group(1), grey) if sgr else (grey, False)
            known = known and understood
        rows.append((cells, known))
    return rows


def _inside(cells):
    """The cells of a box row without its side borders. A border counts only as a pair, the left one in the first
    column: a ``|`` at the end of typed text is text."""
    end = len(cells)
    while end and cells[end - 1][0].isspace():
        end -= 1
    if end < 2 or cells[0][0] not in BORDERS or cells[end - 1][0] not in BORDERS:
        return cells
    start = 2 if cells[1][0].isspace() else 1
    return cells[start:end - 1]


def _find_box(plain, rows):
    """The rows of the last two rules when they make an input box, else ``None``. Never an earlier pair: that one is
    in the transcript, or the last box is broken."""
    rules = [index for index, row in enumerate(plain) if is_rule(row)]
    if len(rules) < 2 or rules[-1] - rules[-2] < 2:
        return None
    first = _inside(rows[rules[-2] + 1][0])
    # The glyph is in the first column: the later rows of typed text are indented, so a typed glyph is not a prompt.
    return (rules[-2], rules[-1]) if first and first[0][0] == PROMPT_GLYPH else None


def _bottom_region(plain, box):
    """The indexes of the non-empty rows where a dialog or a busy line counts."""
    filled = [index for index, row in enumerate(plain) if row.strip()]
    if box is None:
        return filled[-ROWS_WITHOUT_BOX:]
    above = [index for index in filled if index < box[0]]
    return above[-ROWS_ABOVE_BOX:] + [index for index in filled if index >= box[0]]


def _is_dialog(row):
    return DIALOG_MENU.match(row) is not None or DIALOG_KEYS.search(' '.join(row.split())) is not None


def _is_busy(row, in_box):
    return (BUSY_KEYS.search(' '.join(row.split())) is not None
            or not in_box and BUSY_SPINNER.match(row) is not None)


def _is_spinner_like(row):
    """A row that may be a running turn drawn in a way this module does not know: a spinner's glyph before a word, or any
    symbol that is not ASCII before a text with an ellipsis."""
    first = row.strip()[:1]
    return (SPINNER_LIKE.match(row) is not None
            or '\u2026' in row and first > '\x7f' and unicodedata.category(first)[0] == 'S')


def _is_intact(plain, box):
    """Whether the box is whole: two rules of one width, the widest on the screen, at one place; corners and side borders
    all there and in line, or none at all, which is how 2.1.357 draws it. And no earlier rule may have a prompt right
    under it: the last rule but one could then be text that was typed into that box."""
    top, bottom = (plain[row].rstrip() for row in box)
    rules = [index for index, row in enumerate(plain) if is_rule(row)]
    indent = len(top) - len(top.lstrip())
    if len(top) != len(bottom) or indent != len(bottom) - len(bottom.lstrip()) \
            or len(top.strip()) < MIN_RULE or any(len(plain[index].strip()) > len(top.strip()) for index in rules):
        return False
    if any(PROMPT_ROW.match(plain[index + 1]) for index in rules[:-2]):
        return False
    ends = (top.lstrip()[0], top[-1], bottom.lstrip()[0], bottom[-1])
    corners = [end in allowed for end, allowed in zip(ends, CORNERS)]
    inside = [row.rstrip() for row in plain[box[0] + 1:box[1]]]
    if all(corners):
        return all(len(row) == len(top) and len(row) - len(row.lstrip()) == indent
                   and row[indent] in BORDERS and row[-1] in BORDERS for row in inside)
    # The prompt glyph is in the first column (_find_box), so without sides the rules start there too.
    return indent == 0 and all(end in '\u2500\u2501\u2550' for end in ends) \
        and not any(row[:1] and row[0] in BORDERS for row in inside)


def _box_state(rows, box):
    """The state of an intact box, from every row between its rules."""
    top, bottom = box
    inside = [_inside(cells) for cells, _known in rows[top + 1:bottom]]
    inside[0] = inside[0][1:]  # the prompt glyph
    text = ' '.join(''.join(char for char, _grey in cells) for cells in inside)
    if PLACEHOLDER.search(' '.join(text.split())):
        return 'input-typed'
    greys = [grey for cells in inside for char, grey in cells if not char.isspace()]
    if not all(greys):
        return 'input-typed'
    if not all(known for _row, known in rows[top:bottom + 1]):
        return 'unknown'
    return 'input-suggestion' if greys else 'input-empty'


def classify(styled_screen, harness):
    """The ``Classification`` of a styled capture. A dialog wins over a busy turn (a busy line, or a prompt sign drawn
    grey), and both win over the box; without an intact box, or with a row that may be a running turn, the state is
    ``unknown``. ``harness`` is accepted for a later harness with other rules; today one table of structural rules serves
    all, so it changes nothing."""
    rows = _cells(styled_screen)
    plain = [''.join(char for char, _grey in cells) for cells, _known in rows]
    box = _find_box(plain, rows)
    region = _bottom_region(plain, box)
    for index in region:
        if _is_dialog(plain[index]):
            return Classification('dialog', box, plain[index])
    for index in region:
        if _is_busy(plain[index], box is not None and box[0] < index < box[1]):
            return Classification('busy', box, plain[index])
    if box is not None and _inside(rows[box[0] + 1][0])[0][1]:
        # 2.1.357 draws the prompt sign grey while a turn runs, also when its spinner is out of the region.
        return Classification('busy', box, plain[box[0] + 1])
    if box is None:
        return Classification('unknown', None, plain[region[-1]] if region else '')
    finished = [index for index in region if index < box[0] and FINISHED.fullmatch(plain[index].rstrip())]
    for index in region:
        if index > max(finished, default=-1) and not box[0] < index < box[1] and _is_spinner_like(plain[index]):
            return Classification('unknown', box, plain[index])
    if not _is_intact(plain, box):
        return Classification('unknown', box, plain[box[0]])
    return Classification(_box_state(rows, box), box, plain[box[0] + 1])
