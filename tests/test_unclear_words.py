"""The words of a raw bd command mean the same to bd and to every check of the kit, or the command is refused.

``reserved_comments.unclear_words`` is asked once, before the other checks (kittrial-rtuv). Up to a ``--``, a word that
begins with a dash is an option, and nothing else is one; the subcommand of `comments` and `dep` is the first word.

The last class asks a real bd (``ORCHESTRA_BD_BIN``, or bd on PATH) and is skipped without one.
"""
import json
import random
import re
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

KIT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(KIT), str(KIT / 'tests')]
import http_authority as authority  # noqa: E402
import reserved_comments as rc  # noqa: E402
import review_standards  # noqa: E402
import test_merge_slot_writes as slots  # noqa: E402
import test_quoted_labels_rtuv as lists  # noqa: E402
from test_coordinator_rules_endpoint import RulesHelpers  # noqa: E402
try:
    import endpoint  # noqa: E402
except ImportError:  # endpoint needs fcntl (POSIX)
    endpoint = None

SLOT, OTHER, THIRD = slots.SLOT, slots.OTHER, slots.THIRD
#: Ordinary commands. T is a task, U another.
PLAIN = (
    ['create', 'A title', '--json'], ['create', 'A title', '-d', 'text', '-p', '1', '-t', 'bug', '-l', 'a,b', '--silent'],
    ['create', 'A title', '--description=- a list\n- of two', '-d=-5 degrees', '-p1'], ['create', '--title', 'A title', '--dry-run'],
    ['update', 'T', '--title=--', '--json'], ['update', 'T', '-a', ''], ['update', 'T', '--claim', '--json'], ['update', 'T', '-qa', 'someone'],
    ['update', 'T', '--append-notes', 'a - b'], ['close', 'T', 'U', '-r', 'done'], ['close', 'T', '-f'], ['reopen', 'T', '--reason', 'again'],
    ['comments', 'T'], ['comments', '--json', 'T'], ['comments', 'T', '--json'], ['comments', 'add', 'T', 'text', '--json'],
    ['comments', '--json', 'add', 'T', 'text'], ['comments', 'add', 'T', '--', '- an item'], ['comments', 'add', 'T', '--json', '--', '--claim is a word'],
    ['dep', 'add', 'T', 'U', '-t', 'related'], ['dep', '--json', 'list', 'T'], ['dep', 'T', '--blocks', 'U'], ['dep', 'T', '-b=U'], ['dep', 'cycles'],
    ['dep', 'tree', 'T', '--max-depth', '3'], ['list'], ['list', '-n', '3', '-s', 'open', '-a', 'someone', '--json'], ['ready', '--assignee', ''],
    ['search', 'a word', '--limit', '2'], ['search', '--', '-5'], ['show', 'T', '--json'], ['count', '--status', 'open'], ['lint'],
    ['create', 'A title', '-d=test.x'], ['create', 'A title', '-dtest.x and more'], ['comments', '--json', '--json', 'add', 'T', 'text'])
#: A word that begins with a dash where a value belongs, for every command: the command up to the option, the option.
BEFORE_A_VALUE = (
    (['create'], '--title'), (['create', 'A'], '-d'), (['create', 'A'], '-qd'), (['create', 'A'], '--labels'), (['update', 'T'], '--type'),
    (['update', 'T'], '-a'), (['update', 'T'], '--add-label'), (['close', 'T'], '-r'), (['close', 'T'], '--reason'), (['reopen', 'T'], '-r'),
    (['comments', 'add', 'T'], '-a'), (['dep', 'add', 'T', 'U'], '-t'), (['dep', 'T'], '-b'), (['list'], '-t'), (['list'], '--assignee'),
    (['ready'], '-l'), (['ready'], '--sort'), (['search', 'x'], '-n'), (['count'], '--status'), (['show', 'T'], '--dolt-auto-commit'))
WORDS = ('--', '-', '--json', '-q', '--claim', '--dry-run', '- an item', '-5', '--title=x')
#: What follows such a word, and would then be an option to bd and a text to a check, or the other way round.
TAILS = (['--body-file', 'F'], ['--actor', 'someone'], ['-C', 'F'], ['--claim'], ['-w'], [])
#: What else is refused, and a part of the sentence.
UNCLEAR = (
    (['comments', '-h', 'T', 'add', 'x', '-h=false'], 'before the subcommand'), (['comments', '', 'add', 'T', 'x'], 'before the subcommand'),
    (['comments', '-', 'add', 'x'], 'before the subcommand'), (['comments', '--', 'add', 'T'], 'before the subcommand'),
    (['comments', '--local-time', 'T'], 'before the subcommand'), (['dep', '--local-time', 'list', 'add', 'T', 'U'], 'before the subcommand'),
    (['dep', '-t', 'list', 'add', 'T', 'U'], 'before the subcommand'), (['dep', '-V', 'add', 'T', 'U'], 'before the subcommand'),
    (['dep', '--type=list', 'add', 'T', 'U'], 'before the subcommand'), (['dep', '--json=true', 'add', 'T', 'U'], 'before the subcommand'),
    (['update', '-', '--title', 'x'], 'unrecognized flag -'), (['update', 'T', '-=x'], 'unrecognized flag'), (['update', 'T', '-test.x'], 'unrecognized flag'),
    (['update', 'T', '-qtest.x=1'], 'unrecognized flag'), (['update', 'T', '--titel', 'x'], 'unrecognized flag --titel'),
    (['list', '-Z'], 'unrecognized flag -Z'), (['list', '-qZ'], 'unrecognized flag -qZ'), (['reopen', 'T', '--claim'], 'unrecognized flag --claim'),
    (['dep', 'list', 'T', '--blocks', 'U'], 'unrecognized flag --blocks'), (['comments', 'T', '--author', 'x'], 'unrecognized flag --author'),
    (['create', 'A', '-d'], 'the option -d has no value'), (['update', 'T', '--title'], 'the option --title has no value'),
    (['list', '-qa'], 'the option -a has no value'), (['update', 'T', '--labels=a,b'], 'unrecognized flag "--labels=a,b"'),
    (['dep', 'rm', 'T', 'U', '--blocks', 'T'], 'unrecognized flag --blocks'), (['close', 'T', '-ftest.x'], 'unrecognized flag'))
KEPT = 'Kind: contribution-review-v1\n{"made_up": true}'
AT = '@attachment:0'
#: Commands with a text that was attached for an option (FLAG), as the client sends them.
ATTACHED = (
    (['comments', 'add', 'T', AT, '--json'], '--file'), (['comments', 'add', AT, 'T'], '-f'), (['comments', '--json', 'add', 'T', AT], '--file'),
    (['create', 'A title', AT], '--body-file'), (['create', AT, '--title', 'A title', AT[:-1] + '1'], '--design-file'),
    (['update', 'T', AT, '--json'], '--body-file'), (['update', 'T', AT], '--design-file'), (['update', 'T', '--notes', AT], '--file'),
    (['update', 'T', '--append-notes', AT], '-f'), (['create', 'A title', '--notes', AT], '--file'))
#: The same where bd would take the option, or the name of the file, for something else. With a part of the sentence.
MISPLACED = (
    (['comments', 'add', 'T', '--', KEPT, AT], '--file', 'after a `--`'), (['comments', 'add', 'T', KEPT, '--', AT], '--file', 'after a `--`'),
    (['comments', 'add', '--', 'T', KEPT, AT], '--file', 'after a `--`'), (['comments', 'add', 'T', '--', AT], '-f', 'after a `--`'),
    (['create', '--', 'A title', AT], '--body-file', 'after a `--`'), (['update', '--json', '--', 'T', AT], '--body-file', 'after a `--`'),
    (['search', '--', AT], '--file', 'after a `--`'), (['dep', 'add', '--', 'T', 'U', AT], '--file', 'after a `--`'),
    (['comments', AT, 'add', 'T'], '--file', 'before the subcommand'), (['comments', '--json', AT, 'T'], '--file', 'before the subcommand'),
    (['dep', AT, 'add', 'T', 'U'], '--file', 'before the subcommand'), (['dep', '--json', AT, 'list', 'T'], '--file', 'before the subcommand'),
    (['comments', 'add', 'T', AT], '--body-file', 'no attached text as its --body-file'), (['comments', 'T', AT], '--file', 'no attached text'),
    (['dep', 'add', 'T', 'U', AT], '-f', 'no attached text'), (['dep', 'remove', 'T', 'U', AT], '--file', 'no attached text'),
    (['update', 'T', AT], '--file', 'no attached text'), (['close', 'T', AT], '-f', 'no attached text'), (['close', 'T', AT], '--file', 'no attached text'),
    (['reopen', 'T', AT], '--body-file', 'no attached text'), (['list', AT], '--file', 'no attached text'), (['show', 'T', AT], '-f', 'no attached text'))

#: The same as the value of an option that takes no attached text.
NO_VALUE = (
    (['create', 'A title', '--title', AT], '--file'), (['create', 'A title', '-d', AT], '-f'), (['update', 'T', '--notes', AT], '--body-file'),
    (['update', 'T', '--append-notes', AT], '--design-file'), (['close', 'T', '-r', AT], '--file'), (['list', '-a', AT], '--file'),
    (['comments', 'add', 'T', '-a', AT], '--file'), (['dep', 'T', '-b', AT], '--file'))


def texts(flag, text='an attached text'):
    return {key: {'flag': flag, 'text': text} for key in ('0', '1')}


def named(args, tasks=None):
    tasks = tasks or {'T': OTHER, 'U': THIRD}
    return [tasks.get(word, word.replace('=U', '=' + tasks['U'])) for word in args]


def unclear():
    """Every command that is refused, and a part of its sentence."""
    for lead, option in BEFORE_A_VALUE:
        for word in WORDS:
            for tail in TAILS:
                yield [*lead, option, word, *tail], 'begins with a dash'
    yield from UNCLEAR


def read_plainly(args):
    """A flag parser of its own, that knows only which options take a value: the options of a command and its other words."""
    verb, rest = args[0], args[1:]
    label = ' '.join(args[:2]) if args[:2] in (['comments', 'add'], ['dep', 'add'], ['dep', 'list'], ['dep', 'tree']) else verb
    _, takes, _ = rc._command_value_inventory(args)
    letters = rc._short_flag_table(verb, label.partition(' ')[2] or None)
    options, words = [], []
    while rest:
        word = rest.pop(0)
        if word == '--':
            return options, words + rest
        if len(word) < 2 or word[0] != '-':
            words.append(word)
        elif word[1] == '-':
            name, joined, _ = word.partition('=')
            options.append(name)
            if name in takes and not joined:
                rest and rest.pop(0)
        else:
            for place in range(1, len(word)):
                if word[place] == '=':
                    break
                options.append('-' + word[place])
                if letters.get(word[place]) == 'value':
                    if place == len(word) - 1:
                        rest and rest.pop(0)
                    break
    return options, words


class RuleTests(unittest.TestCase):
    def test_ordinary_commands_are_clear(self):
        for args in PLAIN:
            with self.subTest(args=args):
                self.assertIsNone(rc.unclear_words(args))

    def test_what_is_not_clear_is_refused(self):
        for args, part in unclear():
            with self.subTest(args=args):
                self.assertIn(part, rc.unclear_words(args) or '')

    def test_a_joined_value_may_begin_with_a_dash(self):
        for lead, option in BEFORE_A_VALUE:
            for word in WORDS:
                with self.subTest(option=option, word=word):
                    self.assertIsNone(rc.unclear_words([*lead, option + '=' + word]))

    def test_a_clear_command_reads_word_by_word(self):
        # Whatever is let through: its options are exactly the words with a dash before a `--`, as one looks at them alone.
        chance = random.Random(1)
        heads = [lead for lead, _option in BEFORE_A_VALUE] + [['create'], ['update', 'T'], ['dep', 'add'], ['comments', 'add', 'T']]
        options = sorted({option for _lead, option in BEFORE_A_VALUE}) + ['--json', '-q', '--claim', '-f', '--body-file', '-C', '-w', '--title=--', '-d=--']
        clear = 0
        for _ in range(60000):
            args = [*chance.choice(heads), *(chance.choice((chance.choice(options), chance.choice(WORDS), 'word', '')) for _ in range(chance.randint(1, 5)))]
            if rc.unclear_words(args) is not None:
                continue
            clear += 1
            before = args[1:args.index('--')] if '--' in args else args[1:]
            lead = args[:2] if args[0] in ('comments', 'dep') else args[:1]
            alone = [name for word in before if word.startswith('-')
                     for name in ([word.partition('=')[0]] if word.startswith('--') else read_plainly([*lead, word])[0])]
            self.assertEqual(alone, read_plainly(args)[0], args)
        self.assertGreater(clear, 3000)

    def test_an_attached_text_stands_where_its_option_can_stand(self):
        for args, flag in ATTACHED:
            with self.subTest(args=args, flag=flag):
                self.assertIsNone(rc.unclear_words(args, texts(flag)))
        for args, flag, part in MISPLACED:
            with self.subTest(args=args, flag=flag):
                self.assertIn(part, rc.unclear_words(args, texts(flag)) or '')

    def test_what_bd_gets_reads_like_what_was_judged(self):
        # Whatever is let through with attached texts: once they are put in, a parser of its own finds the same options and words.
        chance = random.Random(2)
        heads = [['create'], ['create', 'A'], ['update', 'T'], ['close', 'T'], ['reopen', 'T'], ['comments', 'add'], ['comments', '--json', 'add', 'T'],
                 ['comments'], ['dep'], ['dep', 'add', 'T'], ['dep', 'T'], ['list'], ['search'], ['show', 'T']]
        rest = [AT, AT, AT, AT[:-1] + '1', '--notes', '--append-notes', '--title', '-d', '-qd', '-qa', '-r', '-t', '--json', '--', '--claim', 'word', '']
        clear = 0
        for _ in range(60000):
            args = [*chance.choice(heads), *(chance.choice(rest) for _ in range(chance.randint(1, 5)))]
            given = {key: {'flag': chance.choice(('--file', '-f', '--body-file', '--design-file')), 'text': '--dry-run'} for key in ('0', '1')}
            if not any(AT[:-1] in word for word in args) or rc.unclear_words(args, given) or rc.attachment_value_refusal(args, given):
                continue
            clear += 1
            options, words, before = [], [], None
            for word in args[1:]:
                if word.startswith(AT[:-1]):
                    options += [] if before in ('--notes', '--append-notes') else [given[word[-1]]['flag']]
                elif before in ('--title', '-d', '-qd', '-qa', '-r', '-t', '--notes', '--append-notes') and args[0] not in ('comments', 'dep'):
                    pass
                elif word.startswith('-') and word != '--' and before != '--':
                    options += ['-q', '-' + word[2]] if word in ('-qd', '-qa') else [word]
                elif word != '--':
                    words.append(word)
                before = word if before != '--' else '--'
            final = rc.expand_bd_attachments(args, given, paths={'0': '/a-file', '1': '/b-file'})
            self.assertNotIn(None, final, args)
            found = read_plainly([final[0], *final[2:]] if args[0] in ('comments', 'dep') and final[1] == '--json' else final)
            if before != '--' and args[0] in ('create', 'update'):
                self.assertEqual((options, words), found, (args, final))
            self.assertEqual([], [word for word in found[1] if word in ('/a-file', '/b-file', '--file', '--body-file', '--design-file')], (args, final))
        self.assertGreater(clear, 1500)

    def test_a_text_beside_an_attached_one_is_judged_too(self):
        for args in (['comments', 'add', 'T', KEPT, AT], ['comments', 'add', AT, 'T', KEPT], ['comments', 'add', 'T', KEPT, '--', AT]):
            with self.subTest(args=args), self.assertRaisesRegex(ValueError, 'Refusing raw positional'):
                rc.check_raw_request(args, texts('--file'), actor='someone', task='T')

    def test_every_comment_text_of_a_command_is_judged(self):
        # bd stores one of them and says nothing of the others.
        for args in (['comments', 'add', 'T', 'one', KEPT], ['comments', 'add', 'T', 'one', 'two', KEPT], ['comments', 'add', 'T', '', AT, KEPT],
                     ['comments', 'add', AT, 'T', 'one', '--json', KEPT], ['comments', 'add', 'T', 'one', '--', 'two', KEPT]):
            with self.subTest(args=args), self.assertRaisesRegex(ValueError, 'Refusing raw positional'):
                rc.check_raw_request(args, texts('--file'), actor='someone', task='T')

    def test_an_attached_text_without_its_record_is_judged_as_a_file(self):
        self.assertIsNone(rc.unclear_words(['comments', 'add', 'T', AT]))
        self.assertIn('no attached text as its --file', rc.unclear_words(['close', 'T', AT]))

    def test_a_file_where_the_command_takes_none_is_told_what_to_do(self):
        for args in (['close', 'T', '--body-file', 'F'], ['close', 'T', '--file=F'], ['close', 'T', '--design-file', 'F'], ['reopen', 'T', '--reason-file', 'F'], ['close', 'T', AT],
                     ['update', 'T', '--file', 'F'], ['dep', 'rm', 'T', 'U', '--file', 'F'], ['show', 'T', '-f', 'F'], ['reopen', 'T', '-fF'],
                     ['update', 'T', '-qf', 'F'], ['comments', 'T', '-f', 'F'], ['reopen', 'T', AT]):
            with self.subTest(args=args):
                said = rc.unclear_words(args, texts('-f' if args[0] == 'reopen' else '--file'))
                self.assertRegex(said, r'; where this command takes a text, give it in the command itself\Z')
                self.assertNotIn('check its spelling', said)
        self.assertRegex(rc.unclear_words(['close', 'T', AT], texts('-f')), r'as its -f; where this command takes a text')
        self.assertIsNone(rc.unclear_words(['close', 'T', '-f']))          # there it means --force
        self.assertIn('check its spelling', rc.unclear_words(['show', 'T', '-x', 'F']))

    def test_a_dry_run_that_lacks_a_value_or_cannot_be_read_is_a_write(self):
        for args in (['create', 'A', '--dry-run', '--title'], ['create', 'A', '--dry-run', '-d'], ['create', 'A', '--dry-run', '-qd']):
            with self.subTest(args=args):
                self.assertTrue(authority.is_mutating_invocation(args))
        for args in (['create', 'A', '--dry-run', '--description', ''], ['create', 'A', '--dry-run', '--title=']):      # an empty value is one
            with self.subTest(args=args):
                self.assertFalse(authority.is_mutating_invocation(args))
        with mock.patch.object(rc, '_bd_scan', side_effect=RuntimeError):
            self.assertTrue(authority.is_mutating_invocation(['create', 'A', '--dry-run']))

    def test_a_request_for_help_that_lacks_a_value_is_a_write(self):
        for args in (['create', 'A', '--help', '--title'], ['create', 'A', '-h', '-d'], ['create', 'A', '--help', '-qd'], ['update', 'T', '--help', '--notes'],
                     ['create', 'A', '--dry-run', '--help', '--title'], ['comments', 'add', 'T', '--help', '--file'], ['dep', 'add', 'T', 'U', '-h', '-t']):
            with self.subTest(args=args):
                self.assertTrue(authority.is_mutating_invocation(args))
                self.assertFalse(authority.is_mutating_invocation([*args, 'word']))
                self.assertFalse(authority.is_mutating_invocation([*args, 'word', '--', 'word']))
        self.assertFalse(authority.is_mutating_invocation(['create', '--help', '--']))

    def test_many_leading_options_are_read_in_one_pass(self):
        class Words(list):
            copied = 0

            def __getitem__(self, at):
                found = list.__getitem__(self, at)
                Words.copied += len(found) if isinstance(at, slice) else 0
                return found
        words = Words(['comments'] + ['--json'] * 3000 + ['T'])
        self.assertIsNone(rc.unclear_words(words))
        self.assertLess(Words.copied, 10 * len(words))

    def test_a_file_on_the_server_is_never_a_source(self):
        for option in ('--reason-file', '--body-file', '--design-file', '--file'):
            for args in (['close', 'T', option, 'F'], ['close', 'T', option + '=F'], ['create', 'A', option, 'F']):
                with self.subTest(args=args):
                    self.assertEqual(option, rc.operator_only_in_args(args))
                    self.assertEqual(option, rc.raw_file_flag_in_args(args))

    def test_the_words_dry_run_in_a_text_make_no_read(self):
        for args in (['create', '--title', '--dry-run'], ['update', 'T', '-d', '--dry-run']):
            with self.subTest(args=args):
                self.assertIsNotNone(rc.unclear_words(args))
        self.assertTrue(authority.is_mutating_invocation(['create', '--title=--dry-run']))

    def test_a_write_whose_text_is_dry_run_is_a_write(self):
        # What the runner is given: attached notes are put in, and the kit's own writers send a title as a word of its own.
        for args in (['update', 'T', '--notes', '--dry-run'], ['create', '--title', '--dry-run'], ['create', 'A', '-d', '--dry-run'],
                     ['create', '--title', 'A', '--description', '--dry-run', '--json'], ['create', 'A', '--', '--dry-run'],
                     ['create', 'A', '--dry-run=true'], ['create', 'A', '--dry-run', '--dry-run=false'], ['create', 'A', '--dry-run', '--no-such'],
                     rc.expand_bd_attachments(['update', 'T', '--append-notes', AT], texts('--file', '--dry-run'))):
            with self.subTest(args=args):
                self.assertTrue(authority.is_mutating_invocation(args))
        for args in (['create', '--title', '--', '--dry-run'], ['create', 'A', '--dry-run', '--json'], ['create', '--dry-run', '--title', '--dry-run']):
            with self.subTest(args=args):
                self.assertFalse(authority.is_mutating_invocation(args))

    def test_a_review_of_no_task_is_not_looked_up(self):
        asked = []
        store = mock.Mock(**{'inspect_register_raw.return_value': ('active', None)})
        payload = json.dumps({'operation': 'request-changes', 'contribution': 'c1', 'checks': [{'citations': []}]})
        with mock.patch.object(review_standards, 'HostStandardsStore', return_value=store), \
                mock.patch.object(review_standards, 'collect_citation_paths_from_checks', return_value=['a.py']):
            for task in ('--all', '-', '', 'pp-1'):
                review_standards.inspect_review_git_prelock(KIT, KIT, 'pp', [task, AT], {'0': {'text': payload}}, asked.append)
        self.assertEqual(['pp-1'], asked)


@unittest.skipIf(endpoint is None, 'endpoint imports fcntl (POSIX-only)')
class EndpointTests(unittest.TestCase):
    """Through the endpoint, with bd stubbed: a refused command starts no bd, read or write."""

    setUp, run_bd = lists.EndpointTests.setUp, lists.EndpointTests.run_bd

    def test_no_unclear_command_reaches_bd(self):
        for args, part in unclear():
            args = named(args)
            with self.subTest(args=args):
                with self.assertRaises(ValueError) as caught:
                    self.run_bd(args)
                self.assertIn(part, str(caught.exception))
                self.assertRegex(str(caught.exception), r'\ARefusing %s: .* Nothing was written\.\Z' % args[0])
        self.assertEqual(([], []), (self.bd.reads, self.bd.writes))

    def attached(self, args, flag, text='an attached text'):
        with mock.patch.object(endpoint.subprocess, 'run', self.bd):
            return endpoint.execute(self.root, {'project': 'pp', 'actor': 'mallory', 'action': 'bd', 'args': args, 'attachments': texts(flag, text)})

    def test_no_misplaced_text_reaches_bd(self):
        for args, flag, part in MISPLACED + tuple((*one, 'as its value') for one in NO_VALUE):
            args = named(args)
            with self.subTest(args=args, flag=flag):
                with self.assertRaises(ValueError) as caught:
                    self.attached(args, flag)
                self.assertIn(part, str(caught.exception))
        self.assertEqual(([], []), (self.bd.reads, self.bd.writes))

    def test_the_words_are_judged_before_the_caller_is_looked_up(self):
        # To settle who a caller is, the kit may read the whole project.
        reached = mock.Mock(side_effect=InterruptedError)
        bad = [(named(args), None) for args, _part in UNCLEAR] + [(named(args), texts(flag)) for args, flag, _part in MISPLACED]
        bad += [(named(args), texts(flag)) for args, flag in NO_VALUE] + [(['update', OTHER, '--notes', AT], texts('--file', 'a\0b'))]
        bad += [(['comments', 'add', OTHER, AT], {'0': {'flag': flag, 'text': 'x'}}) for flag in (['--file'], {'a': 1}, None, '--title')]
        bad += [(['close', OTHER, '--reason-file', 'F'], None), (['close', 5], None), ([], None), (['no-such'], None)]
        with mock.patch.object(endpoint, 'descriptor_actor_denial', reached):
            for args, attachments in bad:
                for action in ({'action': 'bd'}, {}):
                    with self.subTest(args=args, action=action), self.assertRaises(ValueError):
                        endpoint.execute(self.root, {'project': 'pp', 'actor': 'mallory', 'args': args, 'attachments': attachments or {}, **action})
            self.assertEqual(0, reached.call_count)
            with self.assertRaises(InterruptedError):
                endpoint.execute(self.root, {'project': 'pp', 'actor': 'mallory', 'args': ['show', OTHER]})

    def test_a_note_that_no_command_can_carry_is_refused_before_bd(self):
        for args, flag in ((['update', OTHER, '--notes', AT], '--file'), (['create', 'A', '--append-notes', AT], '-f')):
            with self.subTest(args=args), self.assertRaisesRegex(ValueError, r'NUL character.*Nothing was written\.\Z'):
                self.attached(args, flag, 'a\0b')
        self.assertEqual(([], []), (self.bd.reads, self.bd.writes))

    def test_an_attachment_without_a_right_option_is_named(self):
        for flag in (['--file'], {'a': 1}, None, '--title'):
            with self.subTest(flag=flag), self.assertRaisesRegex(ValueError, 'Invalid attachment: .*--body-file, --design-file, --file, -f'):
                self.attached(['comments', 'add', OTHER, AT], flag)

    def test_a_write_of_the_text_dry_run_is_marked_as_a_write(self):
        answer = self.attached(['update', OTHER, '--append-notes', AT], '--file', '--dry-run')
        self.assertEqual(0, answer['returncode'], answer)
        self.assertEqual([['update', OTHER, '--append-notes', '--dry-run']], self.bd.writes)
        self.assertIn('server_time', answer)

    def test_comments_list_names_the_right_command(self):
        for args in (['comments', 'list'], ['comments', '--json', 'list', OTHER], ['comments', 'list', '--json']):
            with self.subTest(args=args), self.assertRaisesRegex(ValueError, 'There is no `comments list`'):
                self.run_bd(args)

    def test_a_reason_is_not_read_from_a_file_of_the_server(self):
        for args in (['close', OTHER, '--reason-file', 'F'], ['close', OTHER, '--reason-file=F'], ['create', 'A', '--body-file', 'F'],
                     ['update', OTHER, '--design-file=F'], ['comments', 'add', OTHER, '--file', 'F'], ['comments', 'add', OTHER, '-f', 'F']):
            with self.subTest(args=args), self.assertRaisesRegex(ValueError, 'operator-only.*A path is not read on the server.*--reason=TEXT'):
                self.run_bd(args)
        self.assertEqual(([], []), (self.bd.reads, self.bd.writes))

    def test_the_process_answers_like_any_other_refusal(self):
        for args in (['create', 'A', '--deps', '"' + OTHER], ['create', 'A', 5], ['create', 'A', None], []):
            with self.subTest(args=args):
                run = subprocess.run([sys.executable, str(KIT / 'endpoint.py'), '--root', str(self.root)], text=True, timeout=120,
                                     input=json.dumps({'project': 'pp', 'actor': 'mallory', 'action': 'bd', 'args': args}), capture_output=True)
                answer = json.loads(run.stdout)
                self.assertEqual(2, answer['returncode'])
                self.assertRegex(answer['stderr'], r'\AValueError: Refusing this command: .* Nothing was written\.\n\Z')


class RealBdTests(RulesHelpers, unittest.TestCase):
    """The same with a real bd."""

    through = lists.RealBdTests.through

    def test_ordinary_commands_are_carried_out(self):
        tasks = {'T': self.task(), 'U': self.task()}
        for args in PLAIN:
            if args[0] in ('close', 'lint') or args[:2] == ['dep', 'T'] or args[-1] == 'someone':
                continue        # they end the task, answer 1 with findings, make a circle, or name nobody known
            with self.subTest(args=args):
                self.assertTrue(*self.through(named(args, tasks)))

    def test_attached_texts_are_stored_and_misplaced_ones_are_not(self):
        tasks = {'T': self.task(), 'U': self.task()}
        for number, (args, flag) in enumerate(ATTACHED):
            text = 'attached text number %d.' % number
            field = 'comments' if args[0] == 'comments' else 'notes' if AT in args and args[args.index(AT) - 1] in ('--notes', '--append-notes') else {
                '--body-file': 'description', '--design-file': 'design'}[flag]
            with self.subTest(args=args, flag=flag):
                old = {row['id'] for row in self.rows()}
                self.assertTrue(*self.through(named(args, tasks), texts(flag, text)))
                rows = self.rows()
                made = [row['id'] for row in rows if row['id'] not in old]
                self.assertEqual(args[0] == 'create', len(made) == 1)
                self.assertEqual(made or [tasks['T']], [row['id'] for row in rows if text in json.dumps(row.get(field))], field)
        before = self.rows()
        for number, (args, flag) in enumerate([one[:2] for one in MISPLACED] + list(NO_VALUE)):
            with self.subTest(args=args, flag=flag):
                self.assertFalse(self.through(named(args, tasks), texts(flag, 'misplaced text number %d.' % number))[0])
        self.assertEqual(before, self.rows())

    def test_no_unclear_command_changes_a_row_or_shows_a_file(self):
        tasks = {'T': self.task(), 'U': self.task()}
        hidden = Path(self.r.root) / 'a-file-of-the-server.txt'
        hidden.write_text('MADE-UP-SECRET', encoding='utf-8')
        before = self.rows()
        every = [args for args, _part in unclear()] + [['close', 'T', '--reason-file', 'F'], ['close', 'T', '--reason-file=F']]
        for args in every:
            args = [word.replace('F', str(hidden)) if word in ('F', '--reason-file=F') else word for word in named(args, tasks)]
            with self.subTest(args=args):
                written, said = self.through(args)
                self.assertFalse(written)
                self.assertNotIn('MADE-UP-SECRET', said)
        self.assertEqual(before, self.rows())

    def test_the_kit_knows_every_option_of_bd_and_which_take_a_value(self):
        compared = 0
        for label in sorted(set(rc.WRITE_FLAGS) | set(rc.READ_FLAGS)):
            if label == 'comments list':
                continue                                            # bd has no such command
            verb, _, word = label.partition(' ')
            text = self.r.bd(*label.split(), '--help').stdout
            _, takes, _ = rc._command_value_inventory([*label.split(), 'x'])
            letters = rc._short_flag_table(verb, word or None)
            for letter, name, kind in re.findall(r'^\s+(?:-(\w), )?(--[\w-]+)( \w+)?(?=\s{2,}|$)', text, re.M):
                compared += 1
                with self.subTest(command=label, option=name):
                    self.assertEqual(bool(kind), name in takes)
                    if letter:
                        self.assertEqual('value' if kind else 'bool', letters.get(letter))
        self.assertGreater(compared, 400)


if __name__ == '__main__':
    unittest.main()
