"""A list flag of bd is read as bd reads it, by every check that looks into one.

bd takes `--labels`, `--add-label`, `--set-labels`, `--remove-label` and `--deps` as one CSV record: a comma separates,
an entry may stand in double quotes, and a doubled quote inside quotes is one quote. ``reserved_comments.list_flag_values``
is the one reader. A value it cannot read for certain is refused and nothing is written.

The last class asks a real bd (``ORCHESTRA_BD_BIN``, or bd on PATH) the same table and is skipped without one.
"""
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

KIT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(KIT), str(KIT / 'tests')]
import decision_attest as da  # noqa: E402
import http_authority as authority  # noqa: E402
import raw_lifecycle as raw  # noqa: E402
import reserved_comments as rc  # noqa: E402
import test_merge_slot_writes as slots  # noqa: E402
from test_coordinator_rules_endpoint import RulesHelpers  # noqa: E402

endpoint = slots.endpoint
SLOT, OTHER, THIRD = slots.SLOT, slots.OTHER, slots.THIRD
BOUND, OPEN, TYPED = 'pp-bound', 'pp-plain', 'pp-typed'
UNREADABLE = 'cannot be read for certain'

#: name, the value with %s for the label, the entries bd reads (None: refused, it cannot be read for certain).
TABLE = (
    ('plain', '%s', ['%s']),
    ('plain, second in a list', 'a,%s', ['a', '%s']),
    ('quoted alone', '"%s"', ['%s']),
    ('quoted first in a list', '"%s",a', ['%s', 'a']),
    ('quoted second in a list', 'a,"%s"', ['a', '%s']),
    ('both quoted', '"a","%s"', ['a', '%s']),
    ('beside a doubled quote', '"a""b","%s"', ['a"b', '%s']),
    ('beside a comma in quotes', '"a,b","%s"', ['a,b', '%s']),
    ('beside an empty entry', '"","%s"', ['', '%s']),
    ('doubled quotes around it', '""%s""', None),
    ('an open quote', '"%s', None),
    ('an open quote, second in a list', 'a,"%s', None),
    ('a closing quote only', '%s"', None),
    ('text after the quote', '"%s"b', None),
    ('a quote inside a word', 'a"%s"', None),
    ('a space before the quote', ' "%s"', None),
    ('a space before the quote, second in a list', 'a, "%s"', None),
    ('a space after the quote', '"%s" ,a', None),
    ('a line break after it', '%s\nb', None),
    ('a line break before it', '\n%s', None),
    ('a line break after the quote', '"%s"\nb', None),
    ('a line break inside the quotes', '"a\nb","%s"', None),
    ('a carriage return', '%s\r', None),
    ('a carriage return and a line break', '"%s"\r\n', None),
)
SPACED = (('spaces', ' %s '), ('spaces inside the quotes', '" %s "'), ('second, spaces inside the quotes', 'a,"%s "'))
#: Types a caller may write, and the type bd stores (seen with bd 1.2.2). It refuses those of the second table.
STORED_TYPES = (('decision', 'decision'), ('dec', 'decision'), ('adr', 'decision'), ('DEC', 'decision'), ('ADR', 'decision'),
                ('Adr', 'decision'), ('dEc', 'decision'), ('feat', 'feature'), ('enhancement', 'feature'), ('feature', 'feature'),
                ('task', 'task'), ('bug', 'bug'), ('FEAT', 'feature'), ('Enhancement', 'feature'))
REFUSED_TYPES = ('Decision', 'DECISION', 'GATE', 'Event', ' decision', ' dec', 'adr ', 'evt', 'mr')
#: Label flags together on one update, and the labels afterwards of a row that had `decision` and `x`, and of one that
#: had `x`: the sets add up, then come the added ones, and the removed ones go last, whatever the order on the line.
COMBINED = (
    (['--set-labels', 'bug', '--add-label', 'decision'], {'bug', 'decision'}, {'bug', 'decision'}),
    (['--add-label', 'decision', '--set-labels', 'bug'], {'bug', 'decision'}, {'bug', 'decision'}),
    (['--set-labels', 'decision,bug', '--remove-label', 'decision'], {'bug'}, {'bug'}),
    (['--remove-label', 'decision', '--set-labels', 'decision,bug'], {'bug'}, {'bug'}),
    (['--add-label', 'decision', '--remove-label', 'decision'], {'x'}, {'x'}),
    (['--remove-label', 'decision', '--add-label', 'decision'], {'x'}, {'x'}),
    (['--set-labels', 'decision', '--set-labels', 'bug'], {'decision', 'bug'}, {'decision', 'bug'}),
    (['--set-labels', 'bug', '--set-labels', 'decision'], {'decision', 'bug'}, {'decision', 'bug'}),
)
#: What may stand after the letter of a short flag with a value, joined to it.
JOINED = ('=', '==', '=v', 'v', '=v=', 'v=w', '==v', '=-v')
#: Where bd finds the subcommand: the arguments after `dep`, and the subcommand. A long flag without `=`, or a dash and
#: one letter, takes the next argument with it, unless it is one of the flags without a value that every command has.
DEP_WORDS = (
    (['list', 'A'], 'list'), (['-q', 'list', 'A'], 'list'), (['--json', 'list', 'A'], 'list'), (['-v', '--quiet', 'tree', 'A'], 'tree'),
    (['-t', 'list', 'add', 'A', 'B'], 'add'), (['--type=list', 'add', 'A', 'B'], 'add'), (['--help=false', 'add', 'A', 'B'], 'add'), (['-t', 'blocks', 'add', 'A', 'B'], 'add'), (['--type', 'list', 'add', 'A', 'B'], 'add'),
    (['-t=list', 'add', 'A', 'B'], 'add'), (['-tlist', 'add', 'A', 'B'], 'add'), (['-qt', 'list', 'add', 'A', 'B'], 'list'),
    (['-b', 'list', 'A'], None), (['-b', 'tree', 'A'], None), (['--blocks', 'list', 'A'], None), (['-b=list', 'A'], None),
    (['-h', 'list', 'add', 'A', '-h=false'], 'add'), (['--help', 'list', 'add', 'A', '--help=false'], 'add'),
    (['-h=false', 'list', 'A'], 'list'), (['--no-cycle-check', 'add', 'A', 'B'], 'add'), (['--', 'list', 'A'], None),
    (['-', 'list', 'A'], 'list'), (['', 'list', 'A'], 'list'), (['-d', '3', 'tree', 'A'], 'tree'), (['A', 'list'], None),
    (['-=x', 'list', 'A'], None), (['-=', 'tree', 'A'], None))
#: A `comments add` whose subcommand stands behind a flag, a lone dash or an empty argument.
HIDDEN_ADDS = (['-h', '%s', 'add', 'text', '-h=false'], ['--help', '%s', 'add', 'text', '--help=false'], ['-', 'add', 'text'],
               ['', 'add', '%s', 'text'])
#: `dep` forms that reach the row %s and name no other: refused where %s is the merge slot or a lifecycle event.
DEP_FORMS = (['add', '-t=', '%s', 'T'], ['add', '-t==', '%s', 'T'], ['add', 'T', '-t=', '%s'], ['add', 'T', '-t==', '%s'],
             ['add', '-t=', 'T', '%s'], ['add', '--type=', '%s', 'T'], ['add', '-tblocks', '%s', 'T'], ['add', '-t=blocks', '%s', 'T'],
             ['add', '%s', 'T', '-t='], ['T', '-b=%s'], ['T', '-b', '%s'], ['T', '-b%s'], ['T', '-b==%s'], ['T', '-b=', '%s'],
             ['-t', 'list', 'add', '%s', 'T'], ['-t', 'blocks', 'add', '%s', 'T'], ['-t=', 'add', '%s', 'T'],
             ['-h', 'list', 'add', '%s', '-h=false'], ['--help', 'list', 'add', '%s', '--help=false'], ['-b', 'list', '%s'])
RESERVED = ('request:abc', 'requirement:accepted', 'requirement', 'delegation', 'gt:slot')
CREATE_FORMS = (
    lambda v: ['--labels', v], lambda v: ['--labels=' + v], lambda v: ['--label', v], lambda v: ['--label=' + v],
    lambda v: ['-l', v], lambda v: ['-l' + v], lambda v: ['-l=' + v], lambda v: ['-ql', v], lambda v: ['-ql' + v],
    lambda v: ['--labels', 'z', '--labels', v], lambda v: ['-l', v, '-l', 'z'])


def update_forms(flag):
    return (lambda v: [flag, v], lambda v: [flag + '=' + v], lambda v: [flag, 'z', flag, v], lambda v: [flag, v, flag, 'z'])


def label_writes(value):
    """Every spelling of a create and of an update that writes the label value."""
    for form in CREATE_FORMS:
        yield ['create', 'New task', *form(value)]
    for flag in ('--add-label', '--set-labels', '--remove-label'):
        for form in update_forms(flag):
            yield ['update', OTHER, *form(value)]


def type_forms(value):
    return (['--type', value], ['--type=' + value], ['-t', value], ['-t' + value], ['-t=' + value],
            ['--type', 'epic', '--type', value])


def fill(text, label):
    return text.replace('%s', label)


def answer_of(test, call, *args):
    """What a call returns; a refusal where none belongs is a failure of the test, not an error in it."""
    try:
        return call(*args)
    except ValueError as error:
        return test.fail('refused: %s' % error)


def bd_reads(token, table):
    """A small model of pflag: (flags, takes the next argument) of one short token, or None when bd refuses it."""
    rest, flags = token[1:], []
    while rest:
        kind = table.get(rest[0])
        if kind is None:
            return None
        if len(rest) > 2 and rest[1] == '=':
            return flags + [('-' + rest[0], rest[2:])], False
        if kind == 'value':
            return flags + [('-' + rest[0], rest[1:] or None)], len(rest) == 1
        flags.append(('-' + rest[0], True))
        rest = rest[1:]
    return flags, False


def short_tokens(letter):
    """Every spelling of a short flag with a value: alone and behind a flag without one, the value joined or not."""
    return [lead + letter + joined for lead in ('-', '-q', '-qv') for joined in ('',) + JOINED]


class ReaderTests(unittest.TestCase):
    """The reader itself."""

    def read(self, value, flag='--labels'):
        reader = getattr(rc, 'list_flag_values', None)
        self.assertIsNotNone(reader, 'there is no reader of list flags')
        return reader(flag, value)

    def refused(self, value, flag='--labels'):
        with self.assertRaises(ValueError) as caught:
            self.read(value, flag)
        return str(caught.exception)

    def test_the_table(self):
        for name, value, entries in TABLE:
            with self.subTest(name):
                if entries is None:
                    self.assertIn(UNREADABLE, self.refused(fill(value, 'bug')))
                else:
                    self.assertEqual([fill(entry, 'bug') for entry in entries], answer_of(self, self.read, fill(value, 'bug')))

    def test_a_value_without_quotes_is_split_at_each_comma_and_kept_as_it_is(self):
        for value in ('a', 'a,b', ' a , b ', 'a,,b', ',', 'a,', 'a b', "'a','b'", 'a\\,b', '#a', 'a;b', 'a\tb', 'a:b',
                      '\u00e9,\u2028', '\u201ca\u201d,b', 'x' * 200000 + ',y'):
            with self.subTest(value=value[:20]):
                self.assertEqual(value.split(','), answer_of(self, self.read, value))

    def test_quotes(self):
        for value, entries in (('""', ['']), ('"",', ['', '']), ('"a",', ['a', '']), ('""""', ['"']), ('"""a"""', ['"a"']),
                               ('"a"",b"', ['a",b']), ('" a "', [' a '])):
            with self.subTest(value=value):
                self.assertEqual(entries, answer_of(self, self.read, value))
        for value in ('"', '"""', '"a""', 'a""b', '"a"b"', '"a""b'):
            with self.subTest(value=value):
                self.assertIn(UNREADABLE, self.refused(value))

    def test_an_empty_value_has_no_entry(self):
        self.assertEqual([], self.read(''))
        self.assertEqual([], self.read(None))
        for value in (None, '', ' '):
            with self.subTest(value=value):
                try:
                    self.assertEqual([], rc._list_flag_ids('--deps', value))
                except (TypeError, AttributeError) as error:
                    self.fail('no answer but %r' % error)

    def test_a_value_that_is_no_text_is_refused(self):
        for value in (True, False, 0, 7, ['a'], [], {'a': 1}, b'a', b''):
            for flag in ('--labels', '--deps'):
                with self.subTest(value=value, flag=flag):
                    try:
                        said = self.refused(value, flag)
                    except (TypeError, AttributeError) as error:
                        self.fail('no refusal but %r' % error)
                    self.assertIn(UNREADABLE, said)
                    self.assertIn('Nothing was written.', said)

    def test_the_refusal_names_the_flag_and_what_to_do_and_repeats_80_characters(self):
        for flag, word in (('--add-label', 'label'), ('-l', 'label'), ('--deps', 'id')):
            said = self.refused('"' + 'x' * 200, flag)
            self.assertIn('the value of %s ' % flag, said)
            self.assertIn('Nothing was written.', said)
            self.assertIn('one %s for each flag' % word, said)
            self.assertIn('x' * 79, said)
            self.assertNotIn('x' * 80, said)
        self.assertNotIn('\n', self.refused('a\nb'))

    def test_the_lifecycle_check_reads_with_it_and_keeps_its_own_words(self):
        self.assertEqual(['a', 'b"c'], answer_of(self, raw.labels, 'a," b""c "'))
        for value in ('a"b', 'a, "b"', '"a', 'a\nb'):
            with self.subTest(value=value):
                with self.assertRaisesRegex(raw.Refusal, 'an ambiguous label value cannot be checked.*no native write'):
                    raw.labels(value)


class CheckTests(unittest.TestCase):
    """The two label checks, without an endpoint."""

    def test_a_reserved_label_is_seen_in_every_readable_spelling(self):
        readable = [(name, value) for name, value, entries in TABLE if entries is not None]
        for label in RESERVED:
            for name, value in readable + list(SPACED):
                for args in label_writes(fill(value, label)):
                    with self.subTest(name, args=args):
                        self.assertEqual(label, answer_of(self, rc.reserved_label_in_args, args))

    def test_the_flags_are_found_where_bd_finds_them(self):
        for args in (['create', 'T', '-la=b,request:abc'], ['create', 'T', '-qla=b,request:abc'], ['create', 'T', '-la=b,"request:abc"'],
                     ['create', '--title', '--', '--labels', 'request:abc'], ['create', '-d', '--', '-l', 'request:abc'],
                     ['create', 'T', '--dolt-auto-commit', '--', '--labels', 'request:abc'],
                     ['create', 'T', '--actor', '--', '-l', 'request:abc'],
                     ['update', OTHER, '--dolt-auto-commit', '--', '--add-label', 'request:abc'],
                     ['create', '--title', '--labels', '--labels', 'request:abc'], ['create', '-d', '-l', '-l', 'request:abc'],
                     ['update', OTHER, '--title', '--', '--add-label', 'request:abc'],
                     ['update', OTHER, '--title', '--add-label', '--add-label', 'request:abc'],
                     ['update', OTHER, '--notes', '--', '--set-labels=request:abc']):
            with self.subTest(args=args):
                self.assertEqual('request:abc', answer_of(self, rc.reserved_label_in_args, args))
        # The text of another flag is not a label, nor is what follows the end of the flags.
        for args in (['create', 'T', '--description', '--labels=request:abc'], ['create', '--', '--labels=request:abc'],
                     ['create', 'T', '--description', '-la "word" in quotes']):
            with self.subTest(args=args):
                self.assertIsNone(answer_of(self, rc.reserved_label_in_args, args))

    def test_an_ordinary_label_is_none(self):
        for name, value, entries in TABLE:
            if entries is not None:
                for args in label_writes(fill(value, 'bug')):
                    with self.subTest(name, args=args):
                        self.assertIsNone(answer_of(self, rc.reserved_label_in_args, args))

    def test_an_empty_value_is_no_label(self):
        for args in (['create', 'T', '--labels', ''], ['create', 'T', '--labels='], ['create', 'T', '-l', ''],
                     ['update', OTHER, '--set-labels', ''], ['update', OTHER, '--add-label=']):
            with self.subTest(args=args):
                self.assertIsNone(answer_of(self, rc.reserved_label_in_args, args))
        self.assertEqual([], da.gated_change(['update', OTHER, '--set-labels', ''])[2]['set'])

    def test_the_decision_gate_reads_the_labels_bd_reads(self):
        for name, value, entries in TABLE:
            for flag, key in (('--add-label', 'add'), ('--remove-label', 'remove'), ('--set-labels', 'set')):
                for form in update_forms(flag):
                    args = ['update', OTHER, *form(fill(value, 'decision'))]
                    with self.subTest(name, args=args):
                        if entries is None:
                            with self.assertRaisesRegex(ValueError, UNREADABLE):
                                da.gated_change(args)
                            continue
                        change = answer_of(self, da.gated_change, args)
                        self.assertIsNotNone(change)
                        self.assertEqual({fill(entry, 'decision') for entry in entries if entry},
                                         set(change[2][key]) - {'z'})


    def test_the_decision_gate_reads_the_type_bd_stores(self):
        row = {'id': OTHER, 'issue_type': 'task', 'labels': []}
        for value, stored in STORED_TYPES + tuple((value, value) for value in REFUSED_TYPES):
            for form in type_forms(value):
                change = da.gated_change(['update', OTHER, *form])[2]
                with self.subTest(form=form):
                    self.assertEqual(stored == 'decision', da.changes_decision(row, change))
                    self.assertEqual(stored != 'decision', da.changes_decision(dict(row, issue_type='decision'), change))
                    self.assertFalse(da.changes_decision(dict(row, labels=['decision']), change))

    def test_the_type_bd_stores(self):
        for value, stored in STORED_TYPES + tuple((value, value) for value in REFUSED_TYPES + ('', '=')):
            with self.subTest(value=value):
                self.assertEqual(stored, rc.stored_type(value))

    def test_a_type_without_a_value_is_no_type(self):
        for flag in ('--type', '-t'):
            with self.subTest(flag=flag):
                try:
                    self.assertIsNone(da.gated_change(['update', OTHER, flag])[2]['type'])
                except AttributeError as error:
                    self.fail('no answer but %r' % error)

    def test_the_last_type_counts(self):
        row = {'id': OTHER, 'issue_type': 'task', 'labels': []}
        for tokens, starts in ((['--type', 'adr', '-t', 'bug'], False), (['-t', 'bug', '--type=DEC'], True)):
            with self.subTest(tokens=tokens):
                self.assertEqual(starts, da.changes_decision(row, da.gated_change(['update', OTHER, *tokens])[2]))

    def test_label_flags_together_are_read_as_bd_carries_them_out(self):
        for flags, *after in COMBINED:
            for before, labels in zip((['decision', 'x'], ['x']), after):
                with self.subTest(flags=flags, before=before):
                    change = da.gated_change(['update', OTHER, *flags])[2]
                    self.assertEqual(('decision' in before) != ('decision' in labels),
                                     da.changes_decision({'id': OTHER, 'issue_type': 'task', 'labels': before}, change))

    def test_a_dash_without_a_letter_is_an_unknown_flag(self):
        for token in ('-=foo', '-=', '-=-C'):
            for command in ('create', 'update', 'close', 'reopen'):
                with self.subTest(token=token, command=command):
                    self.assertEqual([token], rc._bd_scan([command, OTHER, token], command)[2])
                    self.assertIn('is not one this interface can resolve', rc.write_targets([command, OTHER, token])['refusal'] or '')
            with self.subTest(token=token):
                self.assertEqual([token], rc.unresolved_bd_flags(['create', 'T', token]))
                for args in (['create', 'T', token], ['comments', 'add', OTHER, token], ['list', token]):
                    self.assertEqual(token, rc.operator_only_in_args(args))
                    self.assertEqual(token, rc.raw_file_flag_in_args(args))
                for args in (['comments', 'add', OTHER, 'text', token], ['comments', token, 'add', OTHER, 'text']):
                    with self.assertRaisesRegex(ValueError, 'ambiguous flag'):
                        rc._comments_parts(args)
        # The value of a flag, what follows the end of the flags, and a lone dash are no flags.
        for args in (['create', '--title', '-=foo'], ['create', '--', '-=foo'], ['update', '-', '--title', 'T']):
            with self.subTest(args=args):
                self.assertEqual([], rc._bd_scan(args, args[0])[2])


class ShortFlagTests(unittest.TestCase):
    """Every scan of short flags against the model of bd's rule, for each short flag with a value that the kit knows."""

    def letters(self, table):
        return [letter for letter, kind in table.items() if kind == 'value']

    def test_the_model_itself(self):
        table = {'a': 'value', 'q': 'bool'}
        for token, wanted in (('-a', ([('-a', None)], True)), ('-a=', ([('-a', '=')], False)), ('-a==', ([('-a', '=')], False)),
                              ('-a=v', ([('-a', 'v')], False)), ('-av', ([('-a', 'v')], False)), ('-a==v', ([('-a', '=v')], False)),
                              ('-qa=', ([('-q', True), ('-a', '=')], False)), ('-=v', None), ('-=', None), ('-q=', None)):
            with self.subTest(token=token):
                self.assertEqual(wanted, bd_reads(token, table))

    def test_the_scan_of_create_and_update(self):
        for command in ('create', 'update', 'close', 'reopen'):
            table = rc._short_flag_table(command)
            for letter in self.letters(table):
                for token in short_tokens(letter):
                    flags, takes_next = bd_reads(token, table)
                    if takes_next:
                        flags = flags[:-1] + [('-' + letter, 'NEXT')]
                    args, slots = [command, 'ROW', token, 'NEXT', 'LAST'], []
                    with self.subTest(command=command, token=token):
                        found, operands, unknown = rc._bd_scan(args, command, value_slots=slots)
                        self.assertEqual((flags, []), (found, unknown))
                        self.assertEqual(['ROW', 'LAST'] if takes_next else ['ROW', 'NEXT', 'LAST'], operands)
                        self.assertEqual([(name, value) for name, value in flags if value is not True],
                                         [(name, args[place][offset:]) for name, place, offset in slots])

    def test_what_bd_drops_is_no_type(self):
        for token in ('-test.x', '-test.', '-qtest.x', '-test.=v'):
            for command in ('create', 'update'):
                with self.subTest(command=command, token=token):
                    self.assertEqual([token], rc._bd_scan([command, OTHER, '--type', 'decision', token], command)[2])
        self.assertEqual(([('-t', 'est')], []), rc._bd_scan(['update', OTHER, '-test'], 'update')[::2])

    def test_the_scans_that_ask_only_whether_the_next_argument_is_taken(self):
        for args, table in ((['create', 'T'], rc._short_flag_table('create')), (['update', OTHER], rc._short_flag_table('update')),
                            (['dep', 'add'], rc._short_flag_table('dep', 'add')), (['dep', OTHER], rc._short_flag_table('dep'))):
            for letter in self.letters(table):
                for token in short_tokens(letter):
                    takes_next = bd_reads(token, table)[1]
                    with self.subTest(args=args, token=token):
                        self.assertEqual('-' + letter if takes_next else None, rc._value_flag_taking_next(token, set(), table))
                        self.assertEqual([] if takes_next else [True], authority._help_flags([*args, token, '-h']))
        for letter in rc.BD_SHORT_VALUE_FLAGS:
            for token in short_tokens(letter):
                with self.subTest(token=token):
                    self.assertEqual(('value', not bd_reads(token, {letter: 'value', 'q': 'bool', 'v': 'bool'})[1]),
                                     rc._classify_bd_flag(token))

    def test_the_rows_of_dep(self):
        for joined in JOINED:
            for form in (['dep', 'add', '-t' + joined, OTHER, THIRD], ['dep', 'add', OTHER, '-t' + joined, THIRD],
                         ['dep', 'add', OTHER, THIRD, '-t' + joined]):
                with self.subTest(form=form):
                    self.assertEqual(([OTHER, THIRD], None), rc._dep_targets(form, {}))
            value = bd_reads('-b' + joined, {'b': 'value'})[0][0][1]
            with self.subTest(joined=joined):
                self.assertEqual(([value, OTHER], None), rc._dep_targets(['dep', '-b' + joined, OTHER], {}))
                self.assertEqual(([OTHER, value], None), rc._dep_targets(['dep', OTHER, '-b' + joined], {}))
        self.assertEqual(([OTHER, THIRD], None), rc._dep_targets(['dep', 'add', '-t', 'blocks', OTHER, THIRD], {}))
        self.assertEqual(([THIRD, OTHER], None), rc._dep_targets(['dep', '-b', THIRD, OTHER], {}))

    def test_the_subcommand_of_dep(self):
        for tokens, word in DEP_WORDS:
            with self.subTest(tokens=tokens):
                self.assertEqual(word, rc._dep_subcommand(['dep', *tokens]))
                if word not in ('list', 'tree'):
                    self.assertIsNotNone(rc.write_targets(['dep', *tokens]))
                    self.assertTrue(authority.is_mutating_invocation(['dep', *tokens]))

    def test_an_add_behind_a_flag_is_no_read(self):
        for form in HIDDEN_ADDS:
            args = ['comments', *(fill(token, OTHER) for token in form)]
            with self.subTest(args=args):
                with self.assertRaisesRegex(ValueError, 'hides `add`'):
                    rc._comments_parts(args)
                self.assertTrue(authority.is_mutating_invocation(args))
        for args, parts in ((['comments', '-h', OTHER], (OTHER, [])), (['comments', OTHER, 'add'], (OTHER, ['add'])),
                            (['comments', '--json', OTHER], (OTHER, [])), (['comments', '-q', 'add', OTHER, 'x'], ('add', [OTHER, 'x'])),
                            (['comments', '-h', 'add', OTHER, 'x'], ('add', [OTHER, 'x']))):
            with self.subTest(args=args):
                self.assertEqual(parts, answer_of(self, rc._comments_parts, args))

    def test_a_dash_without_a_letter_is_never_dropped(self):
        for token in ('-=foo', '-=', '-==', '-=h', '-=-h'):
            for args in (['create', 'T'], ['update', OTHER], ['close', OTHER], ['dep', 'add', OTHER, THIRD], ['dep', OTHER],
                         ['comments', 'add', OTHER], ['list']):
                with self.subTest(args=args, token=token):
                    self.assertIsNone(authority._help_flags([*args, token, '-h']))
            for args in (['create', 'T', token, '-h'], ['dep', 'add', OTHER, THIRD, token, '-h']):
                with self.subTest(args=args):
                    self.assertTrue(authority.is_mutating_invocation(args))
            for args in (['list', token], ['show', OTHER, token], ['ready', token], ['dep', 'list', OTHER, token], ['dep', 'tree', token],
                         ['dep', token, 'list', OTHER]):
                with self.subTest(args=args):
                    said = (rc.write_targets(args) or {}).get('refusal') or 'no refusal'
                    self.assertIn('the flag %s is not one this interface can resolve' % rc.shown_token(token), said)
            with self.subTest(token=token):
                self.assertIsNone(rc._dep_subcommand(['dep', token, 'list', OTHER]))
                self.assertIsNone(rc._classify_bd_flag(token))
                self.assertIsNone(rc._value_flag_taking_next(token, set(), rc._short_flag_table('create')))
                self.assertIn('the flag', rc._dep_targets(['dep', 'add', token, OTHER, THIRD], {})[1] or '')


@unittest.skipIf(endpoint is None, 'endpoint imports fcntl (POSIX-only)')
class EndpointTests(unittest.TestCase):
    """The same through the endpoint, with bd stubbed: what is refused writes nothing."""

    def setUp(self):
        held = tempfile.TemporaryDirectory(prefix='list-flags-')
        self.addCleanup(held.cleanup)
        self.root = Path(held.name)
        (self.root / 'bin').mkdir()
        (self.root / 'bin' / 'bd').write_text('', encoding='utf-8')
        (self.root / 'deployment.private.json').write_text('{"password": "x", "unit": "none", "port": "1"}',
                                                           encoding='utf-8')
        (self.root / 'projects' / 'pp' / '.beads').mkdir(parents=True)
        (self.root / 'projects' / 'pp' / '.beads' / 'metadata.json').write_text('{}', encoding='utf-8')
        task = {'issue_type': 'task', 'title': 'ordinary task', 'status': 'open', 'labels': [], 'comments': []}
        binds = dict(task, description='Binds: everybody\nThe owner said so')
        self.bd = slots.FakeBd([slots.slot_row(), dict(task, id=OTHER), dict(task, id=THIRD),
                                dict(binds, id=BOUND, labels=['decision']), dict(binds, id=OPEN),
                                dict(binds, id=TYPED, issue_type='decision')])

    def run_bd(self, args):
        with mock.patch.object(endpoint.subprocess, 'run', self.bd):
            return endpoint.execute(self.root, {'project': 'pp', 'actor': 'mallory', 'action': 'bd', 'args': args})

    def refused(self, args):
        """The refusal, raised or answered; a write is a failure."""
        self.bd.writes = []
        try:
            answer = self.run_bd(args)
        except ValueError as error:
            said = str(error)
        else:
            self.assertNotEqual(0, answer['returncode'], 'written: %r' % (self.bd.writes,))
            said = answer['stderr']
        self.assertEqual([], self.bd.writes)
        return said

    def written(self, args):
        self.bd.writes = []
        answer = answer_of(self, self.run_bd, args)
        self.assertEqual(0, answer['returncode'], answer)
        self.assertEqual([args], self.bd.writes)              # bd gets the value as it was given

    def test_a_reserved_label_is_refused(self):
        for name, value, entries in TABLE:
            for args in label_writes(fill(value, 'request:abc')):
                with self.subTest(name, args=args):
                    self.bd.reads = []
                    said = self.refused(args)
                    self.assertIn('Reserved coordination/requirement labels' if entries else UNREADABLE, said)
                    self.assertEqual([], self.bd.reads)

    def test_the_label_of_the_merge_slot_keeps_its_sentence(self):
        self.assertIn('The label gt:slot marks the merge slot', self.refused(['update', OTHER, '--remove-label', '"gt:slot"']))

    def test_an_ordinary_label_is_written_in_every_readable_spelling(self):
        for name, value, entries in TABLE:
            if entries is not None:
                for args in label_writes(fill(value, 'bug')):
                    with self.subTest(name, args=args):
                        self.written(args)
        for args in (['create', 'T', '--labels', ''], ['update', OTHER, '--set-labels', '']):
            self.written(args)

    def test_an_unreadable_value_is_refused_whatever_label_it_holds(self):
        for name, value, entries in TABLE:
            if entries is None:
                for args in label_writes(fill(value, 'bug')):
                    with self.subTest(name, args=args):
                        said = self.refused(args)
                        self.assertIn(UNREADABLE, said)
                        self.assertIn('Nothing was written.', said)

    def test_a_label_change_on_a_decision_that_binds_is_refused(self):
        for name, value, entries in TABLE:
            text = fill(value, 'decision')
            for row, flag in ((BOUND, '--remove-label'), (OPEN, '--add-label'), (OPEN, '--set-labels')):
                for form in update_forms(flag):
                    args = ['update', row, *form(text)]
                    with self.subTest(name, args=args):
                        self.assertIn('it is a decision that binds' if entries else UNREADABLE, self.refused(args))
        self.refused(['update', BOUND, '--set-labels', '"bug"'])

    def test_what_leaves_a_decision_a_decision_is_written(self):
        for args in (['update', BOUND, '--set-labels', '"decision","bug"'], ['update', BOUND, '--add-label', '"bug"'],
                     ['update', BOUND, '--remove-label', '"decisions"'], ['update', OPEN, '--add-label', '"a,decision"']):
            with self.subTest(args=args):
                self.written(args)

    def test_spaces_make_another_label_for_the_decision_gate(self):
        # bd keeps the spaces of an update (tests/test_raw_lifecycle_native.py), so ` decision ` is not `decision`.
        for value in (' decision ', '" decision "'):
            with self.subTest(value=value):
                self.assertIn('it is a decision that binds', self.refused(['update', BOUND, '--set-labels', value]))
                self.written(['update', BOUND, '--remove-label', value])

    def test_a_type_that_makes_or_ends_a_decision_that_binds_is_refused(self):
        for value, stored in STORED_TYPES:
            for form in type_forms(value):
                for row, was in ((OPEN, False), (TYPED, True)):
                    args = ['update', row, *form]
                    with self.subTest(args=args):
                        if was == (stored == 'decision'):
                            self.written(args)
                        else:
                            self.assertIn('it is a decision that binds', self.refused(args))
                with self.subTest(form=form):
                    self.written(['update', OTHER, *form])      # nothing binds there

    def test_a_dash_without_a_letter_writes_nothing(self):
        for args in (['create', 'T', '-=foo'], ['update', OTHER, '--title', 'T', '-=foo'], ['close', OTHER, '-=foo'],
                     ['dep', 'add', OTHER, THIRD, '-=foo'], ['comments', 'add', OTHER, 'text', '-=foo']):
            with self.subTest(args=args):
                self.refused(args)

    def test_no_form_of_dep_reaches_the_merge_slot(self):
        for form in DEP_FORMS:
            args = ['dep', *(OTHER if token == 'T' else fill(token, SLOT) for token in form)]
            with self.subTest(args=args):
                self.refused(args)
        for form in DEP_FORMS[:4]:
            with self.subTest(form=form):
                self.assertIn(slots.SENTENCE, self.refused(['dep', *(OTHER if token == 'T' else fill(token, SLOT) for token in form)]))
        for args in (['dep', 'add', '-t=', OTHER, THIRD], ['dep', 'add', OTHER, THIRD, '-t=='], ['dep', OTHER, '-b=' + THIRD]):
            with self.subTest(args=args):
                self.written(args)
        self.refused(['dep', '-t', 'blocks', 'add', OTHER, THIRD])          # options come after the subcommand

    def test_a_type_that_bd_drops_hides_no_other(self):
        for token in ('-test.x', '-qtest.x'):
            for args in (['update', OPEN, '--type', 'decision', token], ['create', 'T', '--type', 'event', '-dSet tested to passed', token]):
                with self.subTest(args=args):
                    self.assertIn('unrecognized flag', self.refused(args))

    def test_a_comment_behind_a_flag_is_refused(self):
        for form in HIDDEN_ADDS:
            for row in (SLOT, OTHER):
                args = ['comments', *(fill(token, row) for token in form)]
                with self.subTest(args=args):
                    self.assertIn('no native write', self.refused(args))

    def test_an_assignee_that_is_an_equals_sign_is_a_name(self):
        for token in ('-a=', '-a==', '-qa=', '-a==x'):
            for args in (['update', OTHER, token], ['create', 'T', token]):
                with self.subTest(args=args):
                    self.assertNotIn('operator-only', self.refused(args))
        self.written(['update', OTHER, '-a', ''])               # this clears it

    def test_the_bound_of_a_description_holds_in_every_spelling(self):
        long, most = 'x' * (endpoint.DESCRIPTION_MAX + 1), 'x' * endpoint.DESCRIPTION_MAX
        for lead in (['--description'], ['-d'], ['-qd'], ['--title=--', '-d']):
            for command in (['create'] if '--title=--' in lead else ['create', 'T'], ['update', OTHER]):
                with self.subTest(lead=lead, command=command):
                    self.assertIn('description', self.refused([*command, *lead, long]).lower())
                    self.written([*command, *lead, most])
        for lead in ('--description=', '-d=', '-d', '-qd', '-qd='):
            with self.subTest(lead=lead):
                self.assertIn('description', self.refused(['update', OTHER, lead + long]).lower())
                self.written(['update', OTHER, lead + most])
        held = {'0': {'flag': '--body-file', 'text': long}}
        with mock.patch.object(endpoint.subprocess, 'run', self.bd), self.assertRaisesRegex(ValueError, '(?i)description'):
            endpoint.execute(self.root, {'project': 'pp', 'actor': 'mallory', 'action': 'bd', 'args': ['update', OTHER, '@attachment:0'],
                                         'attachments': held})
        self.assertFalse(endpoint._description_over_limit(['update', OTHER, '-d'], {}))         # no value: no text, and no crash

    def test_the_process_answers_an_unreadable_value_like_any_other_refusal(self):
        for args in (['create', 'T', '--labels', '"a'], ['update', OTHER, '--remove-label', 'a"b'], ['create', 'T', '-l', 'a\nb']):
            with self.subTest(args=args):
                run = subprocess.run([sys.executable, str(KIT / 'endpoint.py'), '--root', str(self.root)], text=True, timeout=120,
                                     input=json.dumps({'project': 'pp', 'actor': 'mallory', 'action': 'bd', 'args': args}),
                                     capture_output=True)
                answer = json.loads(run.stdout)
                self.assertEqual(2, answer['returncode'])
                self.assertRegex(answer['stderr'], r'\AValueError: Refusing this command: the value of .* Nothing was written\.\n\Z')


class IdTests(EndpointTests):
    """The ids in ``--deps``, the id flag that is a list."""

    def targets(self, *tokens):
        return rc.write_targets(['create', 'T', *tokens])

    def test_the_ids_are_read_as_bd_reads_them(self):
        for value, ids in (('"%s"' % OTHER, [OTHER]), ('"blocks:%s"' % OTHER, [OTHER]),
                           ('"blocks:%s","%s"' % (OTHER, THIRD), [OTHER, THIRD]), ('%s,"blocks:%s"' % (OTHER, THIRD), [OTHER, THIRD]),
                           ('" %s "' % OTHER, [OTHER]), ('"external:proj:cap"', []), ('"external:proj:cap",%s' % OTHER, [OTHER]),
                           ('blocks:%s, %s' % (OTHER, THIRD), [OTHER, THIRD]), ('', [])):
            for tokens in (['--deps', value], ['--deps=' + value]):
                with self.subTest(tokens=tokens):
                    found = self.targets(*tokens)
                    self.assertEqual((ids, None), (found['targets'], found['refusal']))

    def test_the_merge_slot_is_seen(self):
        for name, value, entries in TABLE:
            for kind in ('', 'blocks:'):
                text = fill(value, kind + SLOT).replace('a,', OTHER + ',').replace(',a', ',' + OTHER).replace('"a"', '"%s"' % OTHER)
                for tokens in (['--deps', text], ['--deps=' + text], ['--deps', OTHER, '--deps', text]):
                    if entries is not None and any(entry not in ('a', '%s') for entry in entries):
                        continue                                # an entry that is no id is refused for itself
                    with self.subTest(name, tokens=tokens):
                        self.assertIn(slots.SENTENCE if entries else UNREADABLE, self.refused(['create', 'T', *tokens]))

    def test_the_merge_slot_is_seen_after_a_space(self):
        for value in ('"blocks: %s"', 'blocks: %s', '" blocks: %s "', '%s,"blocks: %%s"' % OTHER):
            with self.subTest(value=value):
                self.assertIn(slots.SENTENCE, self.refused(['create', 'T', '--deps', fill(value, SLOT)]))

    def test_the_id_is_all_that_follows_the_first_colon(self):
        for value, ids in (('blocks:%s:extra' % OTHER, [OTHER + ':extra']), ('"blocks:%s:extra"' % OTHER, [OTHER + ':extra']),
                           ('blocks:extra:%s' % OTHER, ['extra:' + OTHER]), ('blocks:external:p:c', ['external:p:c']),
                           ('external:p:c', []), ('external', ['external']), ('external:', []), ('blocks:%s' % OTHER, [OTHER]), (OTHER, [OTHER])):
            with self.subTest(value=value):
                self.assertEqual(ids, self.targets('--deps', value)['targets'])
        for args in (['create', 'T', '--deps', 'blocks:%s:extra' % OTHER], ['create', 'T', '--deps', 'blocks:extra:' + OTHER],
                     ['create', 'T', '--parent', 'a:b:' + OTHER], ['dep', 'add', THIRD, 'blocks:extra:' + OTHER],
                     ['dep', THIRD, '--blocks', 'blocks:extra:' + OTHER]):
            with self.subTest(args=args):
                self.assertIn('does not name exactly one task', self.refused(args))

    def test_an_entry_that_can_be_no_id_is_refused(self):
        for value in ('"%s,%s"' % (OTHER, THIRD), '"external:p:c,%s"' % SLOT, '"a""b"'):
            with self.subTest(value=value):
                said = self.refused(['create', 'T', '--deps', value])
                self.assertIn(UNREADABLE, said)
                self.assertIn('one id for each flag', said)
                self.assertEqual(1, said.count('othing was written'), said)

    def test_an_ordinary_quoted_id_is_written_after_one_read(self):
        self.bd.reads = []
        self.written(['create', 'T', '--deps', '"blocks:%s","%s"' % (OTHER, THIRD)])
        self.assertEqual([[OTHER, THIRD]], self.bd.reads)

    def test_a_quoted_id_in_a_flag_that_is_no_list_is_refused_as_before(self):
        for args in (['create', 'T', '--parent', '"%s"'], ['create', 'T', '--waits-for', '"%s"'], ['update', OTHER, '--parent', '"%s"'],
                     ['dep', OTHER, '--blocks', '"%s"'], ['dep', OTHER, '-b', '"%s"'], ['dep', 'add', OTHER, '--blocked-by', '"%s"'],
                     ['dep', 'add', OTHER, '--depends-on', '"%s"'], ['dep', 'add', OTHER, '"%s"']):
            with self.subTest(args=args):
                self.assertIn('does not name exactly one task', self.refused([fill(token, SLOT) for token in args]))


for _name in dir(EndpointTests):                                # the setup is shared, the tests run once
    if _name.startswith('test_'):
        setattr(IdTests, _name, None)


class RealBdTests(RulesHelpers, unittest.TestCase):
    """The table against a real bd: the reader says what bd reads, and the endpoint lets none of it by."""

    def row(self, task):
        return next(row for row in self.rows() if row['id'] == task)

    def labels(self, task):
        return set(self.row(task).get('labels') or [])

    def through(self, args, attachments=None):
        """(written, what was said) of a contributor's command."""
        try:
            answer = self.endpoint('bd', 'worker-b', args, attachments)
        except ValueError as error:
            return False, str(error)
        return answer['returncode'] == 0, answer.get('stderr') or ''

    def test_the_reader_agrees_with_bd(self):
        for number, (name, value, entries) in enumerate(TABLE):
            if entries is None:
                continue
            label = 'kept%d' % number
            wanted = {fill(entry, label) for entry in entries if entry}
            with self.subTest(name, command='create'):
                made = self.r.bd('create', 'Table', '--labels', fill(value, label), '--json')
                self.assertEqual(0, made.returncode, made.stderr)
                self.assertEqual(wanted, self.labels(json.loads(made.stdout)['id']) - {''})
            with self.subTest(name, command='update'):
                task = self.task()
                done = self.r.bd('update', task, '--add-label', fill(value, label), '--json')
                self.assertEqual(0, done.returncode, done.stderr)
                self.assertEqual(wanted, self.labels(task) - {''})

    def test_a_reserved_label_never_arrives(self):
        task = self.task()
        before = self.rows()
        for name, value, _entries in TABLE:
            for args in label_writes(fill(value, 'request:abc')):
                args = [task if token == OTHER else token for token in args]
                with self.subTest(name, args=args):
                    self.assertFalse(self.through(args)[0])
        self.assertEqual(before, self.rows())

    def test_an_ordinary_quoted_label_arrives(self):
        task = self.task()
        self.assertEqual((True, ''), self.through(['update', task, '--add-label', '"bug","two words"', '--json']))
        self.assertEqual({'bug', 'two words'}, self.labels(task))
        self.assertTrue(self.through(['update', task, '--remove-label', '"bug"', '--json'])[0])
        self.assertEqual({'two words'}, self.labels(task))

    def test_a_decision_that_binds_keeps_its_label_and_stays_open(self):
        made = self.r.bd('create', 'Binding decision', '--labels', 'decision', '--description',
                         'Binds: everybody\nThe owner said so', '--json')
        task = json.loads(made.stdout)['id']
        before = self.row(task)
        for name, value, _entries in TABLE:
            with self.subTest(name):
                self.assertFalse(self.through(['update', task, '--remove-label', fill(value, 'decision')])[0])
                self.assertFalse(self.through(['close', task])[0])
        self.assertEqual(before, self.row(task))

    def binding(self, *flags):
        made = self.r.bd('create', 'It binds', *flags, '--description', 'Binds: everybody\nThe owner said so', '--json')
        self.assertEqual(0, made.returncode, made.stderr)
        return json.loads(made.stdout)['id']

    def test_a_type_makes_or_ends_no_decision_that_binds(self):
        for value, stored in STORED_TYPES:
            for form in (['--type', value], ['--type=' + value], ['-t', value]):
                for was in ('task', 'decision'):
                    task = self.binding('--type', was)
                    before = self.row(task)
                    self.assertEqual(was, before['issue_type'])
                    with self.subTest(form=form, was=was):
                        written, said = self.through(['update', task, *form])
                        if (was == 'decision') == (stored == 'decision'):
                            self.assertTrue(written, said)
                            self.assertEqual(stored, self.row(task)['issue_type'])
                        else:
                            self.assertFalse(written)
                            self.assertIn('it is a decision that binds', said)
                            self.assertEqual(before, self.row(task))

    def test_the_type_bd_stores(self):
        for value, stored in STORED_TYPES:
            with self.subTest(value=value):
                task = self.task()
                written, said = self.through(['update', task, '--type', value])
                self.assertTrue(written, said)
                self.assertEqual(stored, self.row(task)['issue_type'])

    def test_a_type_bd_refuses_changes_nothing(self):
        for value in REFUSED_TYPES:
            for task in (self.binding(), self.binding('--type', 'decision')):
                before = self.row(task)
                with self.subTest(value=value, was=before['issue_type']):
                    self.assertFalse(self.through(['update', task, '--type', value])[0])
                    self.assertEqual(before, self.row(task))
                    self.assertNotEqual(0, self.r.bd('update', task, '--type', value).returncode)
                    self.assertEqual(before, self.row(task))

    def test_label_flags_together(self):
        for flags, *after in COMBINED:
            for start, labels in zip(('decision,x', 'x'), after):
                with self.subTest(flags=flags, before=start):
                    made = self.r.bd('create', 'Together', '--labels', start, '--json')
                    self.assertEqual(0, made.returncode, made.stderr)
                    task = json.loads(made.stdout)['id']
                    before = self.row(task)
                    done = self.r.bd('update', task, *flags)
                    self.assertEqual(0, done.returncode, done.stderr)
                    self.assertEqual(labels, self.labels(task))
                    self.assertEqual(da.is_decision(before) != da.is_decision(self.row(task)),
                                     da.changes_decision(before, da.gated_change(['update', task, *flags])[2]))

    def test_spaces_around_a_label(self):
        made = self.r.bd('create', 'Spaces', '--labels', 'decision', '--json')
        task = json.loads(made.stdout)['id']
        self.assertEqual((True, ''), self.through(['update', task, '--remove-label', ' decision ']))
        self.assertEqual({'decision'}, self.labels(task))
        self.assertEqual((True, ''), self.through(['update', task, '--set-labels', ' decision ']))
        self.assertEqual({' decision '}, self.labels(task))

    def links(self):
        return {(link['issue_id'], link['depends_on_id'], link['type']) for row in self.rows() for link in row.get('dependencies') or []}

    def links_with_bd_alone(self, lead, *forms):
        for number, (form, wanted) in enumerate(forms):
            names = {'A': 'pp-%sfirst%dx' % (lead, number), 'B': 'pp-%ssecond%dx' % (lead, number)}
            for name in names.values():
                self.assertEqual(0, self.r.bd('create', name, '--id', name).returncode)
            args = [token[:-1] + names['A'] if token.startswith('-b') and token.endswith('A') else names.get(token, token) for token in form]
            before = self.links()
            with self.subTest(args=args):
                done = self.r.bd('dep', *args)
                self.assertEqual(wanted is not None, done.returncode == 0, done.stderr)
                self.assertEqual({tuple(names.get(part, part) for part in wanted)} if wanted else set(), self.links() - before)
                target = rc.write_targets(['dep', *args])
                if wanted:
                    self.assertEqual((set(names.values()), None), (set(target['targets']), target['refusal']))

    def test_a_joined_type_with_bd_alone(self):
        self.links_with_bd_alone(
            'type', (['add', '-t=', 'A', 'B'], ('A', 'B', '=')), (['add', '-t==', 'A', 'B'], ('A', 'B', '=')),
            (['add', 'A', '-t=', 'B'], ('A', 'B', '=')), (['add', 'A', '-t==', 'B'], ('A', 'B', '=')),
            (['add', '-tblocks', 'A', 'B'], ('A', 'B', 'blocks')), (['add', '-t=blocks', 'A', 'B'], ('A', 'B', 'blocks')),
            (['add', '--type=', 'A', 'B'], None))

    def test_a_joined_id_with_bd_alone(self):
        self.links_with_bd_alone(
            'id', (['-t', 'list', 'add', 'A', 'B'], ('A', 'B', 'list')), (['B', '-b=A'], ('A', 'B', 'blocks')),
            (['B', '-b', 'A'], ('A', 'B', 'blocks')), (['B', '-bA'], ('A', 'B', 'blocks')),
            (['B', '-b==A'], None), (['B', '-b=', 'A'], None), (['add', '-=foo', 'A', 'B'], None))

    def nothing_reaches(self, row):
        task = self.task()
        self.assertEqual(0, self.r.bd('create', 'pp-list', '--id', 'pp-list', '--force').returncode)
        before = self.rows()
        for form in DEP_FORMS:
            args = ['dep', *(task if token == 'T' else fill(token, row) for token in form)]
            with self.subTest(args=args):
                self.assertFalse(self.through(args)[0])
        self.assertEqual(before, self.rows())

    def test_no_form_of_dep_reaches_the_merge_slot(self):
        self.nothing_reaches(SLOT)

    def test_no_form_of_dep_reaches_a_lifecycle_event(self):
        made = self.r.bd('create', 'A fact', '-tevent', '-dSet tested to passed', '--json')
        self.assertEqual(0, made.returncode, made.stderr)
        self.nothing_reaches(json.loads(made.stdout)['id'])

    def test_a_comment_behind_a_flag_with_bd_alone_and_through_the_endpoint(self):
        text = 'Kind: requirement-owner-text'
        for form in HIDDEN_ADDS[:2]:
            task = self.task()
            args = ['comments', *(fill(token, task) if token != 'text' else text for token in form)]
            with self.subTest(args=args):
                self.assertFalse(self.through(args)[0])
                self.assertEqual([], self.row(task).get('comments') or [])
                self.assertEqual(0, self.r.bd(*args).returncode)
                self.assertEqual([text], [comment['text'] for comment in self.row(task)['comments']])
        before = self.rows()
        for form in HIDDEN_ADDS:
            with self.subTest(form=form):
                self.assertFalse(self.through(['comments', *(fill(token, SLOT) for token in form)])[0])
        self.assertEqual(before, self.rows())

    def test_a_type_that_bd_drops(self):
        for token in ('-test.x', '-qtest.x'):
            task = self.binding()
            before = self.rows()
            with self.subTest(token=token):
                self.assertFalse(self.through(['update', task, '--type', 'decision', token])[0])
                self.assertFalse(self.through(['create', 'T', '--type', 'event', '-dSet tested to passed', token])[0])
                self.assertEqual(before, self.rows())
                self.assertEqual(0, self.r.bd('update', task, '--type', 'decision', token).returncode)
                self.assertEqual('decision', self.row(task)['issue_type'])

    def test_an_equals_sign_as_the_value_of_a_field(self):
        task = self.task()
        before = self.row(task)
        names = (('-a=', '='), ('-a==', '='), ('-a==x', '=x'), ('-qa=', '='))
        for token, _name in names:                              # no actor has that name, until bd alone has stored it
            with self.subTest(token=token):
                self.assertFalse(self.through(['update', task, token])[0])
        self.assertEqual(before, self.row(task))
        for token, name in names:
            with self.subTest(token=token, bd='alone'):
                self.assertEqual(0, self.r.bd('update', task, '-a', '').returncode)
                self.assertEqual(0, self.r.bd('update', task, token).returncode)
                self.assertEqual(name, self.row(task)['assignee'])
        for token in ('-d=', '-d=='):
            with self.subTest(token=token):
                self.assertEqual((True, ''), self.through(['update', task, '-dbefore']))
                self.assertEqual((True, ''), self.through(['update', task, token]))
                self.assertEqual('=', self.row(task)['description'])
        written, said = self.through(['create', 'Labelled', '-l=', '--json'])
        self.assertTrue(written, said)
        self.assertEqual({'='}, set(next(row for row in self.rows() if row['title'] == 'Labelled')['labels']))
        before = self.rows()
        for args in (['create', 'T', '-=foo', '-h'], ['create', 'T', '-=', '-h'], ['list', '-=foo']):
            with self.subTest(args=args):
                self.assertFalse(self.through(args)[0])
                self.assertNotEqual(0, self.r.bd(*args).returncode)
        self.assertEqual(before, self.rows())

    def test_what_is_no_flag_and_no_id_writes_nothing(self):
        task = self.task()
        before = self.rows()
        for args in (['create', 'T', '--dolt-auto-commit', '--', '--labels', 'request:abc'], ['create', 'T', '-=foo'],
                     ['update', task, '--title', 'T', '-=foo'], ['create', 'T', '--deps', '"blocks: %s"' % SLOT],
                     ['create', 'T', '--deps', 'blocks: %s' % SLOT], ['create', 'T', '--deps', 'blocks:%s:extra' % task]):
            with self.subTest(args=args):
                self.assertFalse(self.through(args)[0])
        self.assertEqual(before, self.rows())

    def test_quoted_ids(self):
        task = self.task()
        before = self.rows()
        for args in (['create', 'T', '--deps', '"%s"'], ['create', 'T', '--deps', '"blocks:%s"'], ['create', 'T', '--parent', '"%s"'],
                     ['create', 'T', '--waits-for', '"%s"'], ['update', task, '--parent', '"%s"'], ['dep', task, '--blocks', '"%s"'],
                     ['dep', 'add', task, '--blocked-by', '"%s"'], ['dep', 'add', task, '--depends-on', '"%s"'],
                     ['dep', 'add', task, '"%s"']):
            with self.subTest(args=args):
                self.assertFalse(self.through([fill(token, SLOT) for token in args])[0])
        self.assertEqual(before, self.rows())
        written, said = self.through(['create', 'Linked', '--deps', '"blocks:%s"' % task, '--json'])
        self.assertTrue(written, said)
        # `blocks:ID` says that the new task blocks ID, so the link stands on that row.
        linked = next(row for row in self.rows() if row['title'] == 'Linked')
        self.assertIn((task, linked['id'], 'blocks'), [(link['issue_id'], link['depends_on_id'], link['type'])
                                                       for link in self.row(task).get('dependencies') or []])


if __name__ == '__main__':
    unittest.main()
