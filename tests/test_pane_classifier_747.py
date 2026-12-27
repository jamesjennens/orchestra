"""The pane classifier of the coordinator watch (kittrial-5bb.747): tools/nudge/pane_classifier.py.

The real captures are in tests/fixtures/k747 (its README.md says how they were taken). The screens built here are named
``constructed``: they show what no capture shows, or what another version of Claude Code may draw.
"""
import random
import re
import sys
import unittest
from pathlib import Path

KIT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(KIT / 'tools' / 'nudge'))

try:
    import pane_classifier
except ImportError:
    pane_classifier = None

FIXTURES = KIT / 'tests' / 'fixtures' / 'k747'
EMPTY, SUGGESTION, TYPED = 'input-empty', 'input-suggestion', 'input-typed'
BUSY, DIALOG, UNKNOWN = 'busy', 'dialog', 'unknown'

#: Every real capture: its state and the rows of its box.
CAPTURES = {
    'S01-empty-box': (SUGGESTION, (36, 38)),
    'S02-idle-after-reply': (EMPTY, (36, 38)),
    'S03-idle-with-suggestion': (SUGGESTION, (36, 38)),
    'S04-input-typed': (TYPED, (36, 38)),
    'S04b-input-typed-after-turns': (TYPED, (36, 38)),
    'S04c-typed-prefix-of-suggestion': (TYPED, (36, 38)),
    'S06-input-wrapped-3-rows': (TYPED, (33, 38)),
    'S07-pasted-placeholder': (TYPED, (34, 38)),
    'S08-busy-above-empty-box': (BUSY, (36, 38)),
    'S08b-busy-streaming': (BUSY, (36, 38)),
    'S08h-old-busy-text-above-idle-box': (EMPTY, (36, 38)),
    'S09-busy-queued-message': (BUSY, (36, 38)),
    'S09b-busy-queued-message': (BUSY, (36, 38)),
    'S10-permission-dialog': (DIALOG, None),
    'S10b-after-dialog-refused': (EMPTY, (36, 38)),
    'S11-folder-trust': (DIALOG, None),
    'S12-slash-popup': (TYPED, (36, 38)),
    'S13-bash-mode': (UNKNOWN, None),
    'S14-raw-shell': (UNKNOWN, None),
    'S15-just-after-submission': (BUSY, (36, 38)),
}

E = '\x1b['
RULE = '\u2500' * 80
GLYPH = '\u276f'
PROMPT = GLYPH + '\u00a0'
FOOTER = '  ? for shortcuts'
BUSY_LINE = '\u273b Cogitating\u2026 (12s \u00b7 esc to interrupt)'
PASTED = '[Pasted text #1 +12 lines]'


def screen(*content, above=('\u25cf Done.', ''), below=(FOOTER,)):
    """A constructed screen: rows above, the two rules around ``content``, rows below."""
    return '\n'.join(list(above) + [RULE] + list(content) + [RULE] + list(below))


def bordered(*content, side='\u2502', top='\u256d\u256e', bottom='\u2570\u256f'):
    """A constructed box with corners and side borders."""
    rows = [side + ' ' + row + ' ' * (78 - len(re.sub('\x1b\\[[0-9;]*m', '', row))) + ' ' + side for row in content]
    return '\n'.join(['\u25cf Done.', top[:1] + RULE + top[1:]] + rows + [bottom[:1] + RULE + bottom[1:], FOOTER])


#: agy's S01 to S14 (review of the plan, Q3), built from their descriptions. Its numbers are not those of the captures.
CONSTRUCTED = {
    'S01 empty box': (EMPTY, bordered(GLYPH + ' ')),
    'S02 dim suggestion': (SUGGESTION, bordered(GLYPH + ' ' + E + '2mTry "fix the tests"' + E + '0m')),
    'S03 RGB grey suggestion': (SUGGESTION, bordered(GLYPH + ' ' + E + '38;2;140;140;140mTry "fix"' + E + '0m')),
    'S04 typed prefix, grey suffix': (TYPED, bordered(GLYPH + ' check ' + E + '2mthe bundle sha256' + E + '0m')),
    'S05 typed text': (TYPED, bordered(GLYPH + ' check the bundle')),
    'S06 wrapped text': (TYPED, bordered(GLYPH + ' one two three', '  four five six', '  seven')),
    'S07 dim placeholder': (TYPED, bordered(GLYPH + ' ' + E + '2m' + PASTED + E + '0m')),
    'S08 busy above an empty box': (BUSY, BUSY_LINE + '\n' + bordered(GLYPH + ' ')),
    'S09 busy below an empty box': (
        BUSY, bordered(GLYPH + ' ') + '\n  Press up to edit queued messages \u00b7 esc to interrupt'),
    'S10 permission dialog': (DIALOG, 'Bash command\n\nDo you want to proceed?\n' + GLYPH + ' 1. Yes\n  2. No'),
    'S11 folder trust': (
        DIALOG, 'Do you trust the files in this folder?\n\n' + GLYPH + ' 1. Yes, proceed\n  2. No, exit'),
    'S12 slash popup': (TYPED, bordered(GLYPH + ' /') + '\n  /clear   Start again\n  /compact   Shorten'),
    'S13 shell mode': (UNKNOWN, bordered('! git log -1')),
    # The reviewer's screens (round 4, F5 and F2).
    'F5 typed text, a short rule and a glyph in the first column': (
        UNKNOWN, screen(PROMPT + 'user typed text here', '\u2500\u2500\u2500', PROMPT)),
    'F2 a spinner with a middot after it': (BUSY, screen(PROMPT, above=('\u273b Thinking\u2026 \u00b7 4s',))),
    'F2 a spinner with a bare time after it': (BUSY, screen(PROMPT, above=('\u273b Thinking\u2026 4s',))),
    'F2 a spinner with a hint at the right': (
        BUSY, screen(PROMPT, above=('\u273b Reading file.py\u2026   ctrl+b to run in background',))),
    'S14 old prompt, no box': (UNKNOWN, 'user@host:~$ ls\n' + GLYPH + ' \n' + GLYPH + ' old text\nuser@host:~$ '),
}


def capture(name):
    return (FIXTURES / (name + '.txt')).read_bytes().decode('utf-8')


class ClassifierCase(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(pane_classifier, 'tools/nudge/pane_classifier.py is missing')

    def state(self, styled):
        return pane_classifier.classify(styled, 'claude').state

    def check(self, expected, styled, box_rows=False):
        found = pane_classifier.classify(styled, 'claude')
        self.assertEqual(found.state, expected)
        if box_rows is not False:
            self.assertEqual(found.box_rows, box_rows)


class ScreenTests(ClassifierCase):
    def test_every_real_capture_gives_its_state_and_box(self):
        self.assertEqual({path.stem for path in FIXTURES.glob('S*.txt')}, set(CAPTURES))
        for name, (state, box_rows) in CAPTURES.items():
            with self.subTest(capture=name):
                self.check(state, capture(name), box_rows)

    def test_every_constructed_screen_gives_its_state(self):
        for name, (state, styled) in CONSTRUCTED.items():
            with self.subTest(constructed=name):
                self.check(state, styled)

    def test_constructed_typed_prefix_with_a_grey_suffix_is_typed(self):
        self.check(TYPED, screen(PROMPT + 'check ' + E + '2mthe bundle sha256' + E + '0m'))

    def test_a_plain_capture_cannot_show_a_suggestion(self):
        for name in ('S01-empty-box', 'S03-idle-with-suggestion'):
            with self.subTest(capture=name):
                self.check(TYPED, pane_classifier.strip_sgr(capture(name)))

    def test_the_harness_name_changes_nothing(self):
        styled = capture('S03-idle-with-suggestion')
        self.assertEqual(pane_classifier.classify(styled, 'claude'), pane_classifier.classify(styled, 'other'))

    def test_the_result_has_the_three_fields(self):
        found = pane_classifier.classify(screen(PROMPT + 'abc'), 'claude')
        self.assertEqual(found._fields, ('state', 'box_rows', 'line'))
        self.assertEqual(found, (TYPED, (2, 4), PROMPT + 'abc'))


class GreyTests(ClassifierCase):
    def test_each_grey_form_is_a_suggestion(self):
        for code in ('2', '90', '0;2', '0;90', ';2', '1;2', '38;5;236', '38;5;244', '38;5;252', '38;2;140;140;140', '38;2;48;48;48', '38;2;208;208;208',
                     '0;38;5;240', '48;5;1;2', '48;2;1;2;3;90', '38;5;1;2', '58;5;1;2', '2;40', '39;2', '2;38;5;240'):
            with self.subTest(code=code):
                self.check(SUGGESTION, screen(PROMPT + E + code + 'mTry this' + E + '0m'))

    def test_other_styles_are_typed(self):
        for code in ('', '0', '1', '3', '7', '30', '37', '39', '97', '38;5;235', '38;5;253', '38;5;2', '38;2;2;2;3', '38;2;255;255;255', '38;2;0;0;0',
                     '38;2;1;1;1', '38;2;47;47;47', '38;2;209;209;209', '38;2;254;254;254',
                     '38;2;140;140;141', '48;5;240', '48;2;2;2;2', '58;5;240', '58;2;2;2;2', '2;0', '2;', '2;37'):
            with self.subTest(code=code):
                self.check(TYPED, screen(PROMPT + E + code + 'mTry this' + E + '0m'))

    def test_each_reset_ends_the_grey(self):
        for grey in ('2', '90', '38;5;240', '38;2;99;99;99'):
            for reset in ('0', '', '22', '39', '31', '97', '38;5;1', '38;2;1;2;3', '1;39'):
                with self.subTest(grey=grey, reset=reset):
                    self.check(TYPED, screen(PROMPT + E + grey + 'mTry ' + E + reset + 'mthis'))

    def test_a_background_or_bold_does_not_end_the_grey(self):
        for code in ('1', '4', '27', '40', '49', '48;5;240', '48;2;1;2;3', '100'):
            with self.subTest(code=code):
                self.check(SUGGESTION, screen(PROMPT + E + '2mTry ' + E + code + 'mthis' + E + '0m'))

    def test_partly_grey_is_typed(self):
        for content in ('a' + E + '2mbc', E + '2mab' + E + '0mc', E + '2ma' + E + '0mb' + E + '2mc'):
            with self.subTest(content=content):
                self.check(TYPED, screen(PROMPT + content + E + '0m'))
        self.check(TYPED, screen(PROMPT + E + '2mgrey row' + E + '0m', '  typed row'))
        self.check(TYPED, screen(PROMPT, '  typed row'))

    def test_the_style_carries_over_rows(self):
        self.check(SUGGESTION, screen(PROMPT + E + '2mgrey row', '  and the next' + E + '0m'))
        self.check(BUSY, screen(PROMPT + 'grey', above=('text' + E + '2m',)))  # the prompt sign is grey too
        self.check(TYPED, screen(PROMPT + 'typed', above=(E + '2mtext' + E + '0m',)))

    def test_pasted_and_image_placeholders_are_typed_in_any_style(self):
        for text in (PASTED, '[Pasted text #2]', '[Image #1]', '[...Truncated text #1 +9 lines...]'):
            for code in ('0', '2', '90', '38;5;240', '38;2;140;140;140'):
                with self.subTest(text=text, code=code):
                    self.check(TYPED, screen(PROMPT + E + code + 'm' + text + E + '0m'))
        self.check(TYPED, screen(PROMPT + E + '2mlook at [Pasted', '  text #1 +12 lines]' + E + '0m'))


class BoxTests(ClassifierCase):
    def test_only_white_space_is_empty(self):
        for content in ('', ' ', '\u00a0', '   ', '\u2003', '\u3000', '\t', E + '7m ' + E + '0m', E + '2m ' + E + '0m'):
            with self.subTest(content=content):
                self.check(EMPTY, screen(GLYPH + content), (2, 4))
        self.check(EMPTY, screen(PROMPT, '  ', ''), (2, 6))
        self.check(TYPED, screen(GLYPH + '\u200b'))

    def test_an_unknown_escape_or_control_character_in_the_box_is_never_empty(self):
        for odd in ('\x1b', E, E + '2', E + 'K', E + '5C', E + '?25l', '\x1b(B', '\x1bM', '\x1b]8;;http://x\x1b\\',
                    '\x1b]0;x', E + '38m', E + '38;5m', E + '38;5;300m', E + '38;2;1;1m', E + '38;9;1m', E + '73m',
                    E + '38:5:240m', E + '>4m', '\x07', '\x0e', '\r', '\x7f', '\x9b', '\x1c', '\x85'):
            with self.subTest(odd=odd):
                self.assertNotIn(self.state(screen(PROMPT + odd)), (EMPTY, SUGGESTION))
                self.assertNotIn(self.state(screen(PROMPT + E + '2mTry this' + odd)), (EMPTY, SUGGESTION))
                self.assertNotIn(self.state(screen(PROMPT, '  ' + odd)), (EMPTY, SUGGESTION))
        self.check(UNKNOWN, screen(PROMPT + E + 'K'), (2, 4))
        self.check(EMPTY, screen(PROMPT, above=(E + 'Ktext', '')))
        # On a rule of the box too.
        for rules in ((RULE + E + 'K', RULE), (RULE, E + 'K' + RULE)):
            self.check(UNKNOWN, '\n'.join([rules[0], PROMPT, rules[1], FOOTER]))

    def test_side_borders_are_not_content(self):
        for border in pane_classifier.BORDERS:
            with self.subTest(border=border):
                self.check(EMPTY, bordered(GLYPH, '', side=border))
                self.check(TYPED, bordered(GLYPH + ' a', side=border))
                self.check(TYPED, bordered(GLYPH + ' |', side=border))
                self.check(TYPED, screen(PROMPT + border))
                self.check(UNKNOWN, screen(border + ' ' + GLYPH + '    '), None)
                # Only a pair is a border: the text at the end of this row is no border and must not get lost.
                self.check(UNKNOWN, screen(border + ' ' + GLYPH + ' x'), None)

    def test_only_an_intact_box_can_be_empty(self):
        for name, broken in {
                'a shorter top rule': '\n'.join([RULE[:-1], PROMPT, RULE]),
                'a shorter bottom rule': '\n'.join([RULE, PROMPT, RULE[:-1]]),
                'an indented top rule': '\n'.join([' ' + RULE[1:], PROMPT, RULE]),
                'an indented bottom rule': '\n'.join([RULE, PROMPT, ' ' + RULE[1:]]),
                'short rules in a shell box': '\n'.join([RULE, '! ls', RULE[:40], PROMPT, RULE[:40]]),
                'corners at the top, no sides': '\n'.join(['\u256d' + RULE + '\u256e', PROMPT, '\u2500' * 82]),
                'corners at the bottom, no sides': '\n'.join(['\u2500' * 82, PROMPT, '\u2570' + RULE + '\u256f']),
                'two short rules': '\n'.join(['\u2500' * 3, PROMPT, '\u2500' * 3]),
                'two short rules under a wide one': '\n'.join([RULE, PROMPT + 'text', RULE[:40], PROMPT, RULE[:40]]),
                'corners at the top only': bordered(GLYPH, bottom=''),
                'corners at the bottom only': bordered(GLYPH, top=''),
                'three corners': bordered(GLYPH, bottom='\u2570\u2500'),
                'corners upside down': bordered(GLYPH, top='\u2570\u256f', bottom='\u256d\u256e'),
                'corners without sides': '\n'.join(['\u256d' + RULE + '\u256e', PROMPT, '\u2570' + RULE + '\u256f']),
                'sides without corners': bordered(GLYPH, top='\u2500\u2500', bottom='\u2500\u2500'),
                'one row without sides': bordered(GLYPH, '').replace('\u2502' + ' ' * 80 + '\u2502', ''),
                'a side that is out of line': bordered(GLYPH).replace('  \u2502\n', ' \u2502\n'),
                'a full rule typed in the first column': screen(PROMPT + 'text', RULE, PROMPT),
                'two of them': screen(PROMPT + 'text', RULE, 'more', RULE, PROMPT)}.items():
            for style in ('', E + '2mTry this' + E + '0m'):
                with self.subTest(broken=name, style=style):
                    styled = broken[::-1].replace(PROMPT[::-1], (PROMPT + style)[::-1], 1)[::-1]
                    self.check(UNKNOWN, styled)
        # A row as wide as the box, with no side in it.
        self.check(UNKNOWN, '\n'.join(['\u256d' + RULE + '\u256e', PROMPT + E + '2m' + 'x' * 80 + E + '0m', '\u2570' + RULE + '\u256f']))
        for top, bottom in (('\u250c\u2510', '\u2514\u2518'), ('\u250f\u2513', '\u2517\u251b'), ('\u2554\u2557', '\u255a\u255d')):
            self.check(EMPTY, bordered(GLYPH, top=top, bottom=bottom))

    def test_the_first_row_must_start_with_the_prompt_glyph(self):
        for first in ('', '!\u00a0ls', '> ', '  ' + PROMPT, 'a ' + PROMPT, '$ '):
            with self.subTest(first=first):
                self.check(UNKNOWN, screen(first), None)
                self.check(UNKNOWN, screen(first, PROMPT), None)

    def test_a_box_needs_both_rules(self):
        self.check(UNKNOWN, PROMPT, None)
        self.check(UNKNOWN, '\n'.join([RULE, PROMPT, FOOTER]), None)
        self.check(UNKNOWN, '\n'.join([PROMPT, RULE, FOOTER]), None)
        self.check(UNKNOWN, '\n'.join([PROMPT, RULE, RULE, FOOTER]), None)
        self.check(UNKNOWN, '', None)

    def test_an_earlier_box_is_never_used(self):
        old = screen(PROMPT)
        # What stands above may be this box with a rule typed into it, so nothing is known about the last one.
        self.check(UNKNOWN, old + '\n' + screen(PROMPT + 'new'), (8, 10))
        self.check(UNKNOWN, old + '\n' + screen(PROMPT), (8, 10))
        self.check(UNKNOWN, old + '\n' + screen('! ls'), None)
        self.check(UNKNOWN, old + '\n' + RULE, None)

    def test_an_earlier_box_with_side_borders_counts_whatever_the_white_space(self):
        # Constructed. The first row of the earlier box: a side border, white space on either side of it, the glyph.
        last = ['\u256d' + RULE + '\u256e', '\u2502 ' + GLYPH + ' ' * 78 + '\u2502', '\u2570' + RULE + '\u256f']
        self.check(EMPTY, '\n'.join(last), (0, 2))
        for start in ('\u2502 ', '\u2502\u00a0', '\u2502\t', '\u2502', '\u00a0\u2502 ', ' \u2502\u00a0', '\u2502 \u2502 ', '\u00a0'):
            with self.subTest(start=start):
                row = start + GLYPH + ' user typed'
                self.check(UNKNOWN, '\n'.join([last[0], row + ' ' * (81 - len(row)) + '\u2502'] + last), (2, 4))

    def test_the_sides_stand_right_under_the_corners(self):
        for indent, side in (('  ', ''), ('', '  '), ('  ', ' '), ('  ', '  ')):
            with self.subTest(indent=indent, side=side):
                rows = [indent + '\u256d' + '\u2500' * 20 + '\u256e', side + '\u2502 ' + GLYPH, indent + '\u2570' + '\u2500' * 20 + '\u256f']
                rows[1] += ' ' * (len(rows[0]) - 1 - len(rows[1])) + '\u2502'
                self.check(UNKNOWN, '\n'.join(rows))

    def test_a_later_row_that_lost_its_right_side_breaks_the_box(self):
        whole = bordered(GLYPH, E + '2m' + 'x' * 78 + E + '0m')
        self.check(SUGGESTION, whole)
        # As wide as before and all grey: only the missing side tells.
        lost = whole.replace('x' * 78 + E + '0m \u2502', 'x' * 80 + E + '0m').replace('\u2502 ' + E + '2mx', E + '2m\u2502 x')
        self.check(UNKNOWN, lost)

    def test_a_side_that_is_text_breaks_the_box(self):
        # The second row ends in a side border and starts with grey text in its place. As wide as the box.
        last = E + '2m' + 'x' * 81 + E + '0m\u2502'
        whole = bordered(GLYPH, '').split('\n')
        self.check(EMPTY, '\n'.join(whole))
        whole[3] = last
        self.check(UNKNOWN, '\n'.join(whole), (1, 4))

    def test_a_row_wider_than_its_box_breaks_it(self):
        rule = '\u2500' * 20
        for spaces, state in ((18, EMPTY), (25, UNKNOWN)):
            with self.subTest(spaces=spaces):
                self.check(state, '\n'.join(['\u256d' + rule + '\u256e', '\u2502 ' + GLYPH + ' ' * spaces + '\u2502',
                                             '\u2570' + rule + '\u256f']), (0, 2))

    def test_a_box_without_sides_starts_in_the_first_column(self):
        for indent, state in (('', EMPTY), (' ', UNKNOWN), ('  ', UNKNOWN), ('\u00a0', UNKNOWN)):
            with self.subTest(indent=indent):
                rule = indent + '\u2500' * 20
                self.check(state, '\n'.join([rule, GLYPH, rule]), (0, 2))

    def test_a_rule_typed_into_the_box_is_never_empty(self):
        for typed in (RULE, '  ' + RULE, '  \u2500\u2500\u2500'):
            for after in ((), ('  ',), ('  ' + PROMPT,), ('  text',)):
                with self.subTest(typed=typed, after=after):
                    self.check(UNKNOWN, screen(PROMPT + 'text', typed, *after), None)
        self.check(TYPED, screen(PROMPT + RULE))

    def test_is_rule(self):
        for row in (RULE, RULE + '   ', '\u256d' + RULE + '\u256e', '\u2501' * 9, '\u2550' * 9):
            self.assertTrue(pane_classifier.is_rule(row), row)
        for row in ('', '   ', '\u2500', '-----', RULE + ' a', '\u2502' + RULE + '\u2502', '\u254c' * 80, PROMPT,
                    '\u2500\u2500\u252c\u2500\u2500'):
            self.assertFalse(pane_classifier.is_rule(row), row)

    def test_strip_sgr(self):
        self.assertEqual(pane_classifier.strip_sgr(E + '0;2ma  b' + E + 'm \n' + E + '38;2;1;2;3mc'), 'a  b \nc')
        self.assertEqual(pane_classifier.strip_sgr('\x1b]8;;http://x\x1b\\link\x1b]8;;\x07'), 'link')
        self.assertEqual(pane_classifier.strip_sgr('a\x1b\nb'), 'a\nb')


class PrecedenceTests(ClassifierCase):
    def test_a_menu_inside_the_box_rules_is_a_dialog(self):
        self.check(DIALOG, screen(GLYPH + ' 1. Yes', '  2. No'), (2, 5))
        self.check(DIALOG, bordered(GLYPH + ' 1. Yes', '  2. No'), (1, 4))
        self.check(DIALOG, screen(GLYPH + ' 1) Yes', '  2) No'), (2, 5))

    def test_a_dialog_wins_over_busy_and_an_empty_box(self):
        self.check(DIALOG, screen(PROMPT, above=(BUSY_LINE,), below=('  enter to confirm \u00b7 esc to cancel',)))

    def test_a_panel_with_a_box_of_its_own_is_a_dialog(self):
        # Constructed: a full-screen panel that asks for input between two rules, as the main screen does.
        for way in ('esc to go back', 'enter to dispatch \u00b7 esc to close', 'Esc to exit'):
            with self.subTest(way=way):
                screen = 'Agents\n' + RULE + '\n' + GLYPH + '\u00a0\n' + RULE + '\n  ' + way
                self.assertEqual('dialog', pane_classifier.classify(screen, 'claude').state)

    def test_busy_wins_over_the_box(self):
        for content in (PROMPT, PROMPT + 'typed', PROMPT + E + '2mTry this' + E + '0m'):
            with self.subTest(content=content):
                self.check(BUSY, screen(content, above=(BUSY_LINE, '')), (2, 4))
                self.check(BUSY, screen(content, below=(FOOTER + ' \u00b7 esc to interrupt',)), (2, 4))

    def test_each_busy_line(self):
        for line in ('esc to interrupt', 'Esc\u00a0to interrupt', 'ctrl+c to interrupt',
                     'Press up to edit queued messages', '\u273b Gesticulating\u2026', '\u00b7 Shimmying\u2026 (4s)',
                     '\u273b Thinking\u2026 \u00b7 4s', '\u273b Thinking\u2026 4s', '\u2722 Reading a.py\u2026   ctrl+b to run in background',
                     '\u2733Thinking\u2026', '\u2736  Thinking\u2026 then\u2026', '\u273d a \u00b7 b\u2026 c', '* \u2026'):
            with self.subTest(line=line):
                self.check(BUSY, screen(PROMPT, above=(line,)))
        for line in ('\u273b Cooked for 2s \u00b7 done', '\u273b Cooked for 1m 2s \u00b7 done 11:40 PM', 'the reply ends\u2026', '\u273b'):
            with self.subTest(line=line):
                self.check(EMPTY, screen(PROMPT, above=(line,)))

    def test_what_looks_like_a_spinner_and_is_not_known_is_never_empty(self):
        for line in ('\u273b Thinking... (4s)', '\u273b Thinking', '* Thinking (4s)', '\u273b Cooked for 2s', '\u273b Thinking for 4s',
                     '\u280b Thinking\u2026', '\u25cf Reading 1 file\u2026 (ctrl+o to expand)', '  \u23bf  Running\u2026',
                     '\u273a Thinking\u2026 4s'):
            for content in (PROMPT, PROMPT + E + '2mTry this' + E + '0m'):
                with self.subTest(line=line, content=content):
                    self.check(UNKNOWN, screen(content, above=(line,)))
                    self.check(UNKNOWN, screen(content, below=(line,)))
                    # Above the line of a finished turn it is part of the turn that ended; below it, it is a new one.
                    self.check(EMPTY if content == PROMPT else SUGGESTION, screen(content, above=(line, '\u273b Cooked for 2s \u00b7 done')))
                    self.check(UNKNOWN, screen(content, above=('\u273b Cooked for 2s \u00b7 done', line)))

    def test_a_spinner_with_no_space_after_it_is_never_empty(self):
        for line in ('\u273bThinking', '*Thinking'):
            with self.subTest(line=line):
                self.check(UNKNOWN, screen(PROMPT, above=(line,)))
                self.check(UNKNOWN, screen(PROMPT, below=(line,)))

    def test_the_line_of_a_finished_turn_below_the_box_hides_nothing(self):
        done = '\u273b Cooked for 2s \u00b7 done'
        self.check(EMPTY, screen(PROMPT, above=('\u273b Thinking', done)))
        self.check(UNKNOWN, screen(PROMPT, above=('\u273b Thinking',), below=(done,)))

    def test_a_list_typed_into_the_box_is_not_a_spinner(self):
        self.check(TYPED, screen(PROMPT + 'notes', '  * later\u2026'))

    def test_a_grey_prompt_sign_is_a_running_turn(self):
        # Constructed from the capture of a running turn: a list of four rows under the spinner, no hint in the footer.
        rows = capture('S08b-busy-streaming').split('\n')
        rows[30:35] = [rows[34]] + ['  \u25fb step %d' % number for number in range(1, 5)]
        self.check(BUSY, '\n'.join(rows), (36, 38))
        rows[39] = rows[39].replace(' \u00b7 esc to interrupt'[1:], '')
        self.assertNotIn('interrupt', rows[39])
        self.check(BUSY, '\n'.join(rows), (36, 38))
        # The same screen with the sign of an idle prompt: the colour alone tells them apart.
        rows[37] = capture('S02-idle-after-reply').split('\n')[37]
        self.check(EMPTY, '\n'.join(rows), (36, 38))

    def test_a_grey_prompt_sign_is_busy_whatever_the_box_and_its_surroundings_are(self):
        grey = E + '2m' + GLYPH + E + '0m\u00a0'
        for content in ('', 'typed', E + '2mTry this' + E + '0m', PASTED):
            for above in ((), ('\u273b Cooked for 2s \u00b7 done',), ('\u273b Thinking',), (RULE, PROMPT)):
                with self.subTest(content=content, above=above):
                    self.check(BUSY, screen(grey + content, above=above))
                    self.check(BUSY, screen(grey + content, above=above, below=('* note',)))
        for code in ('90', '38;5;244', '38;2;140;140;140'):
            self.check(BUSY, screen(E + code + 'm' + GLYPH + E + '0m\u00a0'))
        self.check(BUSY, bordered(E + '2m' + GLYPH + E + '0m'))
        self.check(BUSY, '\n'.join([RULE[:40], grey, RULE[:39]]))
        for code in ('39', '37', '97', '1'):
            self.check(EMPTY, screen(E + code + 'm' + GLYPH + E + '0m\u00a0'))
        # A dialog still wins: it needs a person.
        self.check(DIALOG, screen(grey, below=('  enter to confirm \u00b7 esc to cancel',)))

    def test_the_region_starts_three_filled_rows_above_the_box(self):
        for line, state in ((BUSY_LINE, BUSY), ('  esc to cancel', DIALOG)):
            with self.subTest(line=line):
                self.check(state, screen(PROMPT, above=(line,)))
                self.check(state, screen(PROMPT, above=(line, 'a', 'b')))
                self.check(state, screen(PROMPT, above=(line, '', 'a', ' ', E + '2m \u00a0' + E + '0m', 'b', '')))
                self.check(EMPTY, screen(PROMPT, above=(line, 'a', 'b', 'c')))

    def test_without_a_box_the_last_fifteen_filled_rows_count(self):
        for line, state in ((GLYPH + ' 1. Yes', DIALOG), ('  enter to confirm', DIALOG), (BUSY_LINE, BUSY)):
            with self.subTest(line=line):
                self.check(state, line, None)
                self.check(state, '\n\n'.join(['old', line] + ['row'] * 14) + '\n' * 30, None)
                self.check(UNKNOWN, '\n\n'.join([line] + ['row'] * 15), None)

    def test_the_slash_popup_is_not_a_dialog(self):
        popup = ('  ' + GLYPH + ' /clear    Start a new session', '    /code-review    Review')
        self.check(TYPED, screen(PROMPT + '/cl', above=popup))
        self.check(TYPED, screen(PROMPT + '/cl', below=popup))


class SweepTests(ClassifierCase):
    def assert_not_free(self, styled):
        found = pane_classifier.classify(styled, 'claude')
        self.assertNotIn(found.state, (EMPTY, SUGGESTION), repr(styled))

    def test_garbage_without_a_box_is_never_empty_or_a_suggestion(self):
        parts = [GLYPH, PROMPT, ' ', '\u00a0', '\u2502', '|', '!', 'a', '1.', '\u2500', '\u2500\u2500', '\u256d',
                 '\u256e', '\u2026', '\u273b', '\x1b', E, E + '2m', E + '0m', E + '90m', E + '38;5;240m', E + '7m',
                 E + 'K', '\x1b]8;;', '\t', '\r', '[Pasted text #1]', 'esc to']
        rng = random.Random(747)
        for _round in range(1500):
            rows = [''.join(rng.choice(parts) for _part in range(rng.randrange(6)))
                    for _row in range(rng.randrange(90))]
            # A run of rule characters can come up by chance: a letter keeps such a row from being a rule.
            rows = [row + 'a' if '\u2500\u2500\u2500' in pane_classifier.strip_sgr(row) else row for row in rows]
            if rows and rng.random() < 0.7:
                rows[rng.randrange(len(rows))] = RULE  # one rule makes no box
            self.assert_not_free('\n'.join(rows))

    def test_two_rules_without_a_prompt_are_never_empty_or_a_suggestion(self):
        rng = random.Random(5747)
        for _round in range(1500):
            first = rng.choice(['', ' ', '!', '>', 'a', '  ' + PROMPT, '\u2502', '\u2502 a ' + GLYPH + ' \u2502'])
            rest = [rng.choice([PROMPT, '', '  ', E + '2mTry this', '  a']) for _row in range(rng.randrange(60))]
            self.assert_not_free(screen(first, *rest, above=(RULE, PROMPT, RULE), below=(PROMPT,) * rng.randrange(9)))

    def test_a_capture_that_lost_a_rule_is_never_empty_or_a_suggestion(self):
        for name, (_state, box_rows) in CAPTURES.items():
            for lost in box_rows or ():
                with self.subTest(capture=name, lost=lost):
                    rows = capture(name).split('\n')
                    del rows[lost]
                    self.assert_not_free('\n'.join(rows))


if __name__ == '__main__':
    unittest.main()
