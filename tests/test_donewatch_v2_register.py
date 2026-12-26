"""Register mode of donewatch (kittrial-wxae, slice S2): its config, the register, the migration list, add and list.

Every test runs on temporary files, as the calling user. There is no sudo here, no other user and no lane folder: the
lane users' names stand only in the text of the files. Another owner is played by a changed fstat result.
"""
import ast
import contextlib
import hashlib
import io
import itertools
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

KIT = Path(__file__).resolve().parents[1]
PROGRAM = KIT / 'tools' / 'donewatch' / 'donewatch.py'
EXAMPLE = KIT / 'tools' / 'donewatch' / 'donewatch-register.json.example'
sys.path.insert(0, str(KIT / 'tools' / 'donewatch'))
try:
    import donewatch
except ImportError:
    donewatch = None

NEEDS_LINUX = unittest.skipUnless(sys.platform.startswith('linux'), 'register mode needs Linux')
POSIX_ONLY = {'fcntl', 'pwd', 'grp', 'termios', 'tty', 'pty', 'resource', 'curses', 'readline', 'posix', 'syslog'}
ROOT = '/home/codext/rev'
USERS = {'codext': [ROOT], 'agy': ['/home/agy/work', '/home/agy/rev'], 'opusk4': ['/home/opusk4/work']}
SAMPLE = 'codext /home/codext/rev/k755r5codex/out k755r5codex'
LIMIT = 60  # seconds for a second process; it takes a fraction of one


def needs_register_mode(test):
    test.assertTrue(hasattr(donewatch, 'load_register_config'), 'donewatch.py has no register mode')


def called(function, *arguments, **more):
    """What it returns, or the text of its refusal. Any other exception is the failure under test: FAIL, not ERROR."""
    try:
        return function(*arguments, **more)
    except donewatch.Refused as error:
        return 'REFUSED ' + str(error)
    except Exception as error:
        raise AssertionError('%s crashed: %r' % (function.__name__, error))


def register(*lines, users=None, end='\n'):
    return called(donewatch.parse_register, ('\n'.join(lines) + end).encode('latin-1'), users or USERS)


def markers(*lines, seen=(), rows=('codext main', 'agy a', 'opusk4 b'), users=None, end='\n'):
    def text(some, end='\n'):
        return ''.join(line + '\n' for line in some[:-1]).encode() + (some[-1] + end).encode() if some else b''
    return called(donewatch.parse_markers, text(lines, end), text(seen), text(rows), users or USERS)


def triples(lines):
    return [(line.user, line.folder, line.tag) for line in lines]


def reasons(refused):
    return [(one.number, one.reason) for one in refused]


def config(users=None, **limits):
    return {'users': users or USERS, 'limits': dict(donewatch.REGISTER_DEFAULTS, **limits)}


def line(user, folder, tag, number=1):
    return donewatch.Line(user, folder, tag, 'register', number)


class Rig:
    """A temporary config folder with a register, and the command line over it."""

    def __init__(self, test, text='', **fields):
        self.home = Path(os.path.realpath(tempfile.mkdtemp(prefix='dw')))
        test.addCleanup(shutil.rmtree, self.home, True)
        self.config_path, self.register = self.home / 'donewatch.json', self.home / 'register.txt'
        self.write(self.register, text)
        self.document = dict({'register': str(self.register), 'users': USERS}, **fields)
        self.save()

    def save(self):
        self.write(self.config_path, json.dumps(self.document))

    def write(self, path, text, mode=0o600):
        path.write_bytes(text.encode('latin-1'))
        os.chmod(path, mode)
        return str(path)

    def migration(self, listed='', seen='', rows='codext main\nagy a\nopusk4 b\n'):
        for field, text in (('marker_list', listed), ('marker_seen', seen), ('lane_register', rows)):
            self.document[field] = self.write(self.home / (field + '.txt'), text)
        self.save()

    def load(self):
        return called(donewatch.load_config, str(self.config_path))

    def files(self):
        return {path.name: path.read_bytes() for path in self.home.iterdir()}

    def main(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                code = donewatch.main(['--config', str(self.config_path)] + list(args))
            except Exception as error:
                raise AssertionError('main %r crashed: %r' % (args[:1], error))
        return code, out.getvalue(), err.getvalue()

    def add(self, user='codext', folder=ROOT + '/t1/out', done='DONE-t1', *more):
        return self.main('add', '--user', user, '--dir', folder, '--done', done, *more)


@NEEDS_LINUX
class Case(unittest.TestCase):
    def setUp(self):
        needs_register_mode(self)

    def check_refused(self, code, word, answer):
        """One line on stderr that holds ``word``, nothing on stdout."""
        self.assertEqual((code, ''), answer[:2], answer)
        self.assertEqual(1, len(answer[2].splitlines()), answer[2])
        self.assertIn(word, answer[2])


class ConfigTests(Case):
    def test_twenty_users_load_in_register_mode_and_seventeen_are_refused_without(self):
        def users(count):
            return {'lane%d' % n: ['/home/lane%d/work' % n] for n in range(count)}
        rig = Rig(self, users=users(20))
        loaded = rig.load()
        self.assertIsInstance(loaded, dict, loaded)
        self.assertEqual(20, len(loaded['users']))
        rig.document['users'] = users(21)
        rig.save()
        self.assertIn('names 21 lane users; the cap is 20', rig.load())
        for limits in ({}, {'limits': {'users': 16}}):
            rig.write(rig.config_path, json.dumps(dict(limits, users=users(17))))
            self.assertIn('names 17 lane users', rig.load())
        rig.write(rig.config_path, json.dumps({'users': users(16), 'limits': {'users': 17}}))
        self.assertIn('from 1 to 16', rig.load())

    def test_without_a_register_every_field_of_this_mode_is_unknown(self):
        for field, value in (('ttl_hours', 24), ('marker_list', '/x/a'), ('marker_seen', '/x/b'),
                             ('lane_register', '/x/c'), ('public', '/x/d'), ('loops', {}), ('lanesup', [])):
            with self.subTest(field=field):
                rig = Rig(self)
                rig.write(rig.config_path, json.dumps({'users': USERS, field: value}))
                self.assertEqual('REFUSED the config has an unknown field: ' + field, rig.load())
        rig.write(rig.config_path, json.dumps({'users': USERS, 'limits': {'lines': 1}}))
        self.assertEqual('REFUSED the config limits have an unknown field: lines', rig.load())
        rig.write(rig.config_path, json.dumps({'users': USERS}))
        self.assertEqual({'users': USERS, 'limits': donewatch.DEFAULTS}, rig.load())

    def test_the_fields_of_later_slices_and_programs_are_unknown(self):
        for field in ('public', 'loops', 'lanesup', 'helper', 'sudo', 'stat', 'interval'):
            with self.subTest(field=field):
                self.assertEqual('REFUSED the config has an unknown field: ' + field, Rig(self, **{field: {}}).load())

    def test_the_limits_can_only_be_lowered_and_are_this_modes_own(self):
        self.assertEqual({'lines': 500, 'users': 20, 'arg_bytes': 32768}, Rig(self).load()['limits'])
        self.assertEqual({'lines': 7, 'users': 5, 'arg_bytes': 32768},
                         Rig(self, limits={'lines': 7, 'users': 5}).load()['limits'])
        for limits, word in (({'lines': 501}, 'lines'), ({'users': 21}, 'users'), ({'arg_bytes': 32769}, 'arg_bytes'),
                             ({'lines': 0}, 'lines'), ({'lines': True}, 'lines'), ({'lines': 5.0}, 'lines'),
                             ({'watches': 5}, 'unknown field: watches'), ({'markers': 5}, 'unknown field: markers'),
                             ([], 'must be an object')):
            with self.subTest(limits=limits):
                answer = Rig(self, limits=limits).load()
                self.assertTrue(str(answer).startswith('REFUSED') and word in answer, answer)

    def test_the_ttl(self):
        self.assertEqual(24, Rig(self).load()['ttl_hours'])
        for good in (1, 168):
            self.assertEqual(good, Rig(self, ttl_hours=good).load()['ttl_hours'])
        for bad in (0, 169, True, 24.0, '24', None):
            with self.subTest(ttl=bad):
                self.assertEqual('REFUSED ttl_hours must be a whole number from 1 to 168',
                                 Rig(self, ttl_hours=bad).load())

    def test_the_register_is_an_absolute_path_and_nothing_else(self):
        for bad in (None, '', 'register.txt', '~/register.txt', '/', '/a/../b', '/a\nb', '/\xe9', 5, True, [], {},
                    '/' + 'a' * 512):
            with self.subTest(register=bad):
                self.assertIn('REFUSED register must be an absolute path', str(Rig(self, register=bad).load()))

    def test_the_three_migration_files_are_given_together_and_differ(self):
        names = {'marker_list': '/x/a', 'marker_seen': '/x/b', 'lane_register': '/x/c'}
        loaded = Rig(self, **names).load()
        self.assertEqual(names, {name: loaded[name] for name in names})
        self.assertEqual([None] * 3, [Rig(self).load()[name] for name in names])
        for name in names:
            with self.subTest(name=name):
                rest = {key: value for key, value in names.items() if key != name}
                self.assertIn('must give all of', Rig(self, **rest).load())
                self.assertIn('must give all of', Rig(self, **{name: names[name]}).load())
                self.assertIn(name + ' must be an absolute path', Rig(self, **dict(names, **{name: 'a'})).load())
        self.assertIn('one file for two', Rig(self, **dict(names, marker_seen='/x/a')).load())
        self.assertIn('one file for two', Rig(self, **dict(names, register='/x/a')).load())

    def test_the_file_is_checked_as_without_a_register(self):
        rig = Rig(self)
        os.chmod(rig.config_path, 0o640)
        self.assertIn('is readable by its group or others', rig.load())
        rig.write(rig.config_path, '{"register": "/a", "register": "/b"}')
        self.assertIn('gives one member twice', rig.load())
        self.assertIn('needs users', Rig(self, users={}).load())
        self.assertIn('is not an absolute plain path', Rig(self, users={'a': ['/home/a b']}).load())

    def test_the_example_loads(self):
        self.assertTrue(EXAMPLE.is_file(), 'no example of the register config')
        document = json.loads(EXAMPLE.read_text(encoding='utf-8'))
        self.assertLessEqual(set(document), donewatch.REGISTER_FIELDS)
        rig = Rig(self)
        rig.document = document
        rig.save()
        self.assertEqual(document['register'], rig.load()['register'])
        self.assertIn('replace_', document['register'])
        self.assertTrue(all('replace_' in user for user in document['users']))


class ParsingTests(Case):
    def test_the_sample_line(self):
        found = register(SAMPLE)
        self.assertEqual([donewatch.Line('codext', ROOT + '/k755r5codex/out', 'k755r5codex', 'register', 1)],
                         found.lines)
        self.assertEqual(([], False), (found.refused, found.unfinished))

    def test_every_reason_for_a_line(self):
        cases = (('bad-line', ''), ('bad-line', 'codext ' + ROOT + '/a'), ('bad-line', SAMPLE + ' more'),
                 ('bad-line', SAMPLE.replace(' ', '  ', 1)), ('bad-line', ' ' + SAMPLE), ('bad-line', SAMPLE + ' '),
                 ('bad-line', SAMPLE.replace(' ', '\t')), ('bad-line', SAMPLE + '\r'), ('bad-line', SAMPLE + '\x00'),
                 ('bad-line', SAMPLE + '\xe9'), ('unknown-user', SAMPLE.replace('codext', 'other', 1)),
                 ('unknown-user', SAMPLE.replace('codext', 'Codext', 1)),
                 ('bad-path', 'codext rev/a a'), ('bad-path', 'codext %s/a/../b a' % ROOT),
                 ('bad-path', 'codext %s/a/ a' % ROOT), ('bad-path', 'codext %s/a*b a' % ROOT),
                 ('outside-roots', 'codext %s a' % ROOT), ('outside-roots', 'codext /home/codext/other/a a'),
                 ('outside-roots', 'codext %sx/a a' % ROOT), ('outside-roots', 'codext %s/a/b/c/d a' % ROOT),
                 ('outside-roots', 'codext /home/agy/work/a a'),
                 ('bad-tag', 'codext %s/a -a' % ROOT), ('bad-tag', 'codext %s/a a/b' % ROOT),
                 ('bad-tag', 'codext %s/a %s' % (ROOT, 'a' * 65)))
        for reason, text in cases:
            with self.subTest(text=text):
                found = register(text)
                self.assertEqual(([], [(1, reason)]), (found.lines, reasons(found.refused)))
        found = register(*[text for _, text in cases])
        self.assertEqual([(number, reason) for number, (reason, _) in enumerate(cases, 1)], reasons(found.refused))
        self.assertLessEqual({reason for reason, _ in cases}, set(donewatch.LINE_REASONS))
        self.assertEqual({'bad-line', 'unknown-user', 'bad-path', 'outside-roots', 'bad-tag', 'no-lane-row', 'over-cap',
                          'over-user-call'}, set(donewatch.LINE_REASONS))

    def test_the_edges_that_are_still_good(self):
        good = ['codext %s/a a' % ROOT, 'codext %s/a/b/c %s' % (ROOT, 'a' * 64), 'agy /home/agy/rev/x/out x.y-z_1']
        found = register(*good)
        self.assertEqual((good, []), ([donewatch.line_text(one) for one in found.lines], found.refused))

    def test_a_refused_text_is_shown_in_40_plain_characters_and_once(self):
        texts = ['\x1b[31mred\xe9 ' + 'x' * 60, 'y' * 40 + '1', 'y' * 40 + '2', 'y' * 40 + '1']
        found = register(*texts)
        self.assertEqual([1, 2, 3], [one.number for one in found.refused])
        self.assertEqual('?[31mred? ' + 'x' * 30 + '...', found.refused[0].shown)
        self.assertEqual(found.refused[1].shown, found.refused[2].shown)
        self.assertEqual(3, len({one.key for one in found.refused}))  # two that look alike are still two

    def test_an_unfinished_last_line_is_left_for_the_next_reading(self):
        whole, half = SAMPLE, 'codext %s/t2/out t' % ROOT
        found = register(whole, half, end='')
        self.assertEqual((1, [], True), (len(found.lines), found.refused, found.unfinished))
        found = register(whole, half + '2')
        self.assertEqual((['k755r5codex', 't2'], False), ([one.tag for one in found.lines], found.unfinished))
        for text in (b'', b'x'):
            found = called(donewatch.parse_register, text, USERS)
            self.assertEqual(([], [], bool(text)), (found.lines, found.refused, found.unfinished))

    def test_the_id_is_the_hash_of_the_three_fields_wherever_the_line_stands(self):
        wanted = 'r-' + hashlib.sha256(SAMPLE.encode()).hexdigest()[:12]
        lines = register('x', SAMPLE).lines + markers(ROOT + '/k755r5codex/out/DONE-k755r5codex').lines
        self.assertEqual([wanted] * 2, [donewatch.line_id(one) for one in lines])
        self.assertNotEqual(wanted, donewatch.line_id(line('codext', ROOT + '/k755r5codex/out', 'k755r5code')))

    def test_the_same_line_twice_is_one_line_with_two_copies(self):
        other = 'codext %s/t2/out t2' % ROOT
        found = register(SAMPLE, other, SAMPLE)
        self.assertEqual([1, 2], [one.number for one in found.lines])
        ids = [donewatch.line_id(one) for one in found.lines]
        self.assertEqual({ids[0]: 2, ids[1]: 1}, found.copies)
        self.assertEqual({ids[0]: 3, ids[1]: 1}, register(SAMPLE, other, SAMPLE, SAMPLE).copies)  # it was opened again
        self.assertEqual({ids[0]: 1}, register(SAMPLE).copies)  # the file was trimmed
        admitted, refused = donewatch.admit(found.lines, config(lines=2))
        self.assertEqual((2, []), (len(admitted), refused))


class FolderTests(Case):
    def folders(self, folder, user='codext', users=None):
        return called(donewatch.watched_folders, users or USERS, line(user, folder, 't'))

    def test_a_line_also_watches_the_out_and_work_out_of_its_task(self):
        task = ROOT + '/t1'
        self.assertEqual(([task + '/out', task + '/work/out'], []), self.folders(task + '/out'))
        self.assertEqual(([task + '/work/out', task + '/out'], []), self.folders(task + '/work/out'))
        self.assertEqual(([task, task + '/out', task + '/work/out'], []), self.folders(task))
        self.assertEqual(([task + '/layout', task + '/layout/out'], [task + '/layout/work/out']),
                         self.folders(task + '/layout'))

    def test_a_fallback_that_lies_too_deep_is_left_out_and_named(self):
        deep = ROOT + '/a/b'
        self.assertEqual(([deep + '/out'], [deep + '/work/out']), self.folders(deep + '/out'))
        self.assertEqual(([deep + '/c'], [deep + '/c/out', deep + '/c/work/out']), self.folders(deep + '/c'))

    def test_a_fallback_outside_the_roots_is_never_watched(self):
        # The folder is the out folder of the root itself, so the task folder is the root's parent.
        self.assertEqual((['/home/opusk4/work/out'], []), self.folders('/home/opusk4/work/out', 'opusk4'))
        for user, roots in USERS.items():
            for root in roots:
                for tail in ('/out', '/work/out', '/a', '/a/out', '/a/work/out', '/a/b/c', '/a/b/out', '/work'):
                    folders, too_deep = self.folders(root + tail, user)
                    self.assertEqual(root + tail, folders[0])
                    self.assertEqual(len(set(folders + too_deep)), len(folders + too_deep))
                    for folder in folders:
                        self.assertTrue(donewatch.root_below(roots, folder), folder)

    def test_a_fallback_may_lie_below_another_root_of_the_user(self):
        users = {'a': ['/home/a/work', '/home/a']}
        self.assertEqual((['/home/a/work/out', '/home/a/out'], []), self.folders('/home/a/work/out', 'a', users))


class AttributionTests(Case):
    def chosen(self, name, *tags):
        lines = [line('codext', ROOT + '/t/out', tag, number) for number, tag in enumerate(tags, 1)]
        found, match = called(donewatch.line_of, lines, name)
        return found.tag, match

    def test_the_longest_tag_that_fits_is_chosen(self):
        for name, wanted in (('DONE-k1', 'k1'), ('DONE-k1-r2', 'k1-r2'), ('BLOCKED-k1-r2.md', 'k1-r2'),
                             ('QUESTION-k1-r2-3.md', 'k1-r2'), ('QUESTIONS-k1.md', 'k1'), ('DONE-k1-r', 'k1'),
                             ('DONE-k1-r22', 'k1'), ('DONE-k1.r2', 'k1')):
            for tags in (('k1', 'k1-r2'), ('k1-r2', 'k1')):
                with self.subTest(name=name, tags=tags):
                    self.assertEqual((wanted, True), self.chosen(name, *tags))

    def test_a_tag_that_only_begins_like_the_name_does_not_fit(self):
        self.assertEqual(('k12', True), self.chosen('DONE-k12', 'k12', 'k1'))
        self.assertEqual(('k1', False), self.chosen('DONE-k12', 'k1'))
        self.assertEqual(('k1', False), self.chosen('DONE-k1_2', 'k1'))
        self.assertEqual(('k12', False), self.chosen('DONE-k1', 'k12'))

    def test_a_name_that_fits_no_tag_goes_to_the_newest_line_as_no_match(self):
        self.assertEqual(('b', False), self.chosen('DONE-other', 'a', 'b'))
        self.assertEqual(('a', False), self.chosen('DONE-other', 'b', 'a'))


class CapTests(Case):
    def test_the_501st_line_is_refused_and_the_first_500_stay(self):
        users = {'lane%d' % n: ['/home/lane%d/work' % n] for n in range(20)}
        texts = ['lane%d /home/lane%d/work/t%d/out t%d' % (n % 20, n % 20, n, n) for n in range(502)]
        found = register(*texts, users=users)
        admitted, refused = called(donewatch.admit, found.lines, config(users))
        self.assertEqual(['t%d' % n for n in range(500)], [one.tag for one in admitted])
        self.assertEqual([(501, 'over-cap'), (502, 'over-cap')], reasons(refused))
        self.assertEqual(['register'] * 2, [one.source for one in refused])
        self.assertEqual(texts[500][:40], refused[0].shown[:40])
        # There is room again: it enters by itself.
        admitted, refused = called(donewatch.admit, found.lines[1:], config(users))
        self.assertEqual((500, 't500', [(502, 'over-cap')]), (len(admitted), admitted[-1].tag, reasons(refused)))

    def test_a_line_that_is_watched_already_is_never_driven_out(self):
        lines = [line('codext', '%s/t%d/out' % (ROOT, n), 't%d' % n, n) for n in range(4)]
        active = {donewatch.line_id(one) for one in lines[2:]}
        admitted, refused = called(donewatch.admit, lines, config(lines=3), active)
        self.assertEqual({'t0', 't2', 't3'}, {one.tag for one in admitted})
        self.assertEqual([(1, 'over-cap')], reasons(refused))

    def test_a_call_takes_512_folders_and_the_line_that_passes_it_is_refused(self):
        lines = [line('codext', '%s/t%d/out' % (ROOT, n), 't', n) for n in range(257)]  # two folders each
        other = line('agy', '/home/agy/work/t/out', 't', 300)
        admitted, refused = called(donewatch.admit, lines + [other], config())
        self.assertEqual([(256, 'over-user-call')], reasons(refused))
        self.assertEqual(lines[:256] + [other], admitted)
        # A second tag in a folder that the call holds already costs nothing.
        again = line('codext', ROOT + '/t0/out', 'second', 301)
        self.assertEqual(257, len(donewatch.admit(lines[:256] + [again], config())[0]))

    def test_the_bytes_of_a_call_are_counted_whole(self):
        folder = ROOT + '/t1/out'
        size = donewatch.call_bytes('codext', [folder, ROOT + '/t1/work/out'])
        words = ['/usr/bin/sudo', '-n', '-u', 'codext', '--', '/usr/local/libexec/orchestra-donewatch-list', folder,
                 ROOT + '/t1/work/out']
        self.assertEqual(len('\0'.join(words)) + 1, size)
        one = line('codext', folder, 't1')
        self.assertEqual(([one], []), called(donewatch.admit, [one], config(arg_bytes=size)))
        self.assertEqual([(1, 'over-user-call')], reasons(donewatch.admit([one], config(arg_bytes=size - 1))[1]))


class MigrationTests(Case):
    def test_the_sample_marker_becomes_the_sample_line(self):
        found = markers(ROOT + '/k755r5codex/out/DONE-k755r5codex')
        self.assertEqual([SAMPLE], [donewatch.line_text(one) for one in found.lines])
        self.assertEqual(('migration-list', []), (found.lines[0].source, found.refused))

    def test_the_other_names_of_a_task_add_nothing_beside_its_done(self):
        out = ROOT + '/t1/out/'
        found = markers(out + 'BLOCKED-t1.md', out + 'QUESTION-1-t1b.md', out + 'DONE-t1', out + 'DONE-t1b')
        self.assertEqual(['t1', 't1b'], [one.tag for one in found.lines])
        self.assertEqual([3, 4], [one.number for one in found.lines])

    def test_a_name_without_a_done_gives_its_tag(self):
        out = ROOT + '/t1/out/'
        for names, tag in ((['BLOCKED-b.md'], 'b'), (['BLOCKED-b'], 'b'),
                           (['QUESTION-q.md'], 'q'), (['QUESTIONS-q.md'], 'q'),
                           (['QUESTION-2-q.md'], 'q'), (['QUESTION-q-2.md'], 'q'), (['QUESTION-q-2'], 'q'),
                           (['QUESTION-k755r5.md'], 'k755r5'), (['QUESTION-7.md'], '7'),
                           (['BLOCKED-b-2.md'], 'b-2'), (['BLOCKED-b.md.md'], 'b.md')):
            with self.subTest(names=names):
                found = markers(*[out + name for name in names])
                self.assertEqual(([tag], []), ([one.tag for one in found.lines], found.refused))

    def test_every_task_of_a_shared_folder_gets_its_line(self):
        out, long_name = ROOT + '/shared/out/', 'BLOCKED-' + 'a' * 65
        for names, wanted in (
                (['DONE-k1', 'BLOCKED-k2.md'], ['k1', 'k2']), (['BLOCKED-k1.md', 'BLOCKED-k2.md'], ['k1', 'k2']),
                (['QUESTION-k1.md', 'QUESTION-k2.md'], ['k1', 'k2']), (['DONE-k1', 'QUESTION-2-k2.md'], ['k1', 'k2']),
                (['DONE-k1', 'BLOCKED-k10.md'], ['k1', 'k10']), (['BLOCKED-k1.md', 'BLOCKED-k10.md'], ['k1', 'k10']),
                (['QUESTION-q.md', 'BLOCKED-b.md', 'BLOCKED-c.md'], ['b', 'c', 'q']),
                # only a name that gives exactly the tag of a line adds nothing
                (['BLOCKED-k1.md', 'BLOCKED-k1-2.md', 'QUESTION-1-k1.md'], ['k1', 'k1-2']),
                (['QUESTION-k1.md', 'BLOCKED-k1-2.md'], ['k1', 'k1-2']), (['QUESTION-k1.md', 'BLOCKED-k1'], ['k1']),
                (['DONE-k1', 'BLOCKED-k2.md', 'BLOCKED-k2-2.md'], ['k1', 'k2', 'k2-2'])):
            for order in itertools.permutations(names):
                with self.subTest(order=order):
                    found = markers(*[out + name for name in order])
                    self.assertEqual((wanted, []), (sorted(one.tag for one in found.lines), found.refused))
        found = markers(out + long_name, out + 'BLOCKED-k2.md', out + long_name + 'b', out + 'BLOCKED-k2-' + 'a' * 65)
        self.assertEqual((['k2'], [(1, 'bad-tag'), (3, 'bad-tag'), (4, 'bad-tag')]),
                         ([one.tag for one in found.lines], reasons(found.refused)))

    def test_the_next_round_of_a_task_is_a_task_of_its_own(self):
        out = ROOT + '/shared/out/'
        for done, name, tag in (
                ('DONE-k1', 'BLOCKED-k1-r2.md', 'k1-r2'), ('DONE-k1', 'QUESTION-k1-r2.md', 'k1-r2'),
                ('DONE-k1', 'BLOCKED-k1.r2.md', 'k1.r2'), ('DONE-k1', 'BLOCKED-k1-fix.md', 'k1-fix'),
                ('DONE-k1', 'BLOCKED-k1-b.md', 'k1-b'), ('DONE-k1', 'BLOCKED-k1-2.md', 'k1-2'),
                ('DONE-k1', 'QUESTION-1-k1-r2.md', 'k1-r2'), ('DONE-2', 'QUESTION-2-k2.md', 'k2')):
            for listed in ([done, name], [name, done]):
                for seen in ([], [done]):
                    with self.subTest(listed=listed, seen=seen):
                        found = markers(*[out + one for one in listed], seen=[out + one for one in seen])
                        wanted = sorted([tag] + ([] if seen else [done[len('DONE-'):]]))
                        self.assertEqual((wanted, []), (sorted(one.tag for one in found.lines), found.refused))

    def test_a_numbered_name_that_adds_nothing_is_given_with_the_tag_it_was_counted_to(self):
        def counted(names, seen=()):
            found = markers(*[out + name for name in names], seen=[out + name for name in seen])
            self.assertEqual(['k1'] if not seen else [], [one.tag for one in found.lines])
            return [tuple(one) for one in getattr(found, 'counted', [])]
        out = ROOT + '/shared/out/'
        numbered = ('QUESTION-k1-2.md', 'QUESTION-k1-2', 'QUESTION-3-k1.md', 'QUESTIONS-k1.md')
        for name in numbered:
            wanted = ('migration-list', 2, name, 'k1')
            with self.subTest(name=name):
                self.assertEqual([wanted], counted(['DONE-k1', name]))
                self.assertEqual([wanted], counted(['DONE-k1', name], ['DONE-k1']))
                self.assertEqual([wanted], counted(['QUESTION-k1.md', name]))
                self.assertEqual([wanted[:1] + (1,) + wanted[2:]], counted([name, 'QUESTION-k1.md']))
                self.assertEqual([wanted], counted(['BLOCKED-k1.md', name, name]))
        self.assertEqual(list(numbered), [one[2] for one in counted(numbered + ('DONE-k1',))])
        self.assertEqual([], counted(['DONE-k1', 'BLOCKED-k1', 'BLOCKED-k1.md', 'QUESTION-k1', 'QUESTION-k1.md']))
        long_name = 'QUESTION-1-' + 'a' * 64 + '-2.md'
        found = markers(out + 'DONE-' + 'a' * 64, out + long_name)
        self.assertEqual([long_name], [one.shown for one in getattr(found, 'counted', [])])  # whole, to be looked up

    def test_a_bad_name_is_refused_and_hides_nothing(self):
        out, long_tag = ROOT + '/shared/out/', 'a' * 65
        for bad, good, tag in (('DONE-' + long_tag, 'BLOCKED-k2.md', 'k2'),
                               ('BLOCKED-%s.md' % long_tag, 'BLOCKED-k2.md', 'k2'),
                               ('BLOCKED-%s.md' % long_tag, 'QUESTION-k2.md', 'k2'),
                               ('QUESTION-1--bad.md', 'QUESTION-k2.md', 'k2'),
                               ('QUESTION-1--2.md', 'QUESTION-k2.md', 'k2'),
                               ('BLOCKED-%s.md' % long_tag, 'DONE-k1', 'k1')):
            for number, names in ((1, (bad, good)), (2, (good, bad))):
                with self.subTest(names=names):
                    found = markers(*[out + name for name in names])
                    self.assertEqual(([tag], [(number, 'bad-tag')]),
                                     ([one.tag for one in found.lines], reasons(found.refused)))

    def test_blocked_stands_for_a_tag_that_a_question_gives_too(self):
        out = ROOT + '/shared/out/'
        for names, number in ((['QUESTION-k1.md', 'BLOCKED-k1.md'], 2), (['BLOCKED-k1.md', 'QUESTION-k1.md'], 1)):
            found = markers(*[out + name for name in names + ['QUESTION-k2.md']])
            self.assertEqual([('k1', number), ('k2', 3)], [(one.tag, one.number) for one in found.lines])

    def test_a_done_keeps_its_whole_name_as_the_tag(self):
        found = markers(ROOT + '/t1/out/DONE-t1.md', ROOT + '/t2/out/DONE-t-2')
        self.assertEqual(['t1.md', 't-2'], [one.tag for one in found.lines])

    def test_seen_lines_are_skipped_and_a_seen_done_ends_its_folder(self):
        out, other = ROOT + '/t1/out/', ROOT + '/t2/out/'
        listed = [out + 'DONE-t1', out + 'BLOCKED-t1.md', other + 'DONE-t2', other + 'BLOCKED-t2.md']
        self.assertEqual(['t2'], [one.tag for one in markers(*listed, seen=[out + 'DONE-t1']).lines])
        found = markers(*listed, seen=[other + 'BLOCKED-t2.md', out + 'DONE-t'])
        self.assertEqual(['t1', 't2'], [one.tag for one in found.lines])
        self.assertEqual([], markers('rubbish', seen=['rubbish']).refused)
        found = markers(out + 'DONE-t1', out + 'DONE-n', seen=[out + 'DONE-t1'])
        self.assertEqual(['n'], [one.tag for one in found.lines])

    def test_a_seen_done_does_not_end_another_task_of_its_folder(self):
        out = ROOT + '/shared/out/'
        for names, tag, number in (
                (['BLOCKED-k2.md'], 'k2', 2), (['QUESTION-k2.md'], 'k2', 2), (['QUESTION-1-k2.md'], 'k2', 2),
                (['BLOCKED-k10.md'], 'k10', 2), (['QUESTION-k10.md'], 'k10', 2),
                # the ended task's names are out before the first BLOCKED, or else the first name, is taken
                (['BLOCKED-k1.md', 'QUESTION-k2.md'], 'k2', 3), (['QUESTION-1-k1.md', 'QUESTION-k2.md'], 'k2', 3)):
            with self.subTest(names=names):
                found = markers(*[out + name for name in ['DONE-k1'] + names], seen=[out + 'DONE-k1'])
                self.assertEqual([(tag, number)], [(one.tag, one.number) for one in found.lines])
                self.assertEqual([], found.refused)

    def test_what_is_left_of_an_ended_task_adds_nothing(self):
        out, seen = ROOT + '/shared/out/', [ROOT + '/shared/out/DONE-k1', ROOT + '/shared/out/DONE-k3']
        for names in (['BLOCKED-k1.md'], ['BLOCKED-k1'], ['QUESTION-k1.md'], ['QUESTION-1-k1.md'],
                      ['QUESTIONS-k1-2.md'], ['BLOCKED-k1.md', 'QUESTION-2-k3.md', 'BLOCKED-k3.md']):
            for listed in (seen + [out + name for name in names], [out + name for name in names] + seen):
                with self.subTest(listed=listed):
                    found = markers(*listed, seen=seen)
                    self.assertEqual(([], []), (found.lines, found.refused))

    def test_a_user_without_a_row_in_the_lane_register_is_refused(self):
        marker = ROOT + '/t1/out/DONE-t1'
        for rows in ((), ('agy a',), ('codext',), ('xcodext main',), ('main codext',), ('#codext main',)):
            with self.subTest(rows=rows):
                found = markers(marker, rows=rows)
                self.assertEqual(([], [(1, 'no-lane-row')]), (found.lines, reasons(found.refused)))
        for rows in (('codext main',), ('codext\tmain host=x  a note',), ('# rows', '', '  codext main')):
            with self.subTest(rows=rows):
                self.assertEqual(1, len(markers(marker, rows=rows).lines))

    def test_every_other_reason(self):
        cases = (('bad-line', ''), ('bad-line', 'DONE-t1'), ('bad-line', ROOT + '/t1/out/DONE-t1 x'),
                 ('bad-line', ROOT + '/t1/out/DONE-t1\r'),
                 ('bad-path', ROOT + '/../t1/DONE-t1'), ('bad-path', '/DONE-t1'), ('bad-path', ROOT + '//DONE-t1'),
                 ('outside-roots', '/home/other/work/t1/DONE-t1'), ('outside-roots', ROOT + '/DONE-t1'),
                 ('outside-roots', ROOT + '/a/b/c/d/DONE-t1'),
                 ('bad-tag', ROOT + '/t1/out/READY-t1'), ('bad-tag', ROOT + '/t1/out/DONE-'),
                 ('bad-tag', ROOT + '/t1/out/DONE-' + 'a' * 65), ('bad-tag', ROOT + '/t3/out/BLOCKED-' + 'a' * 65))
        for reason, text in cases:
            with self.subTest(text=text):
                found = markers(text)
                self.assertEqual(([], [(1, reason)]), (found.lines, reasons(found.refused)))

    def test_a_folder_that_two_users_could_own_is_refused(self):
        users = {'a': ['/srv/x'], 'b': ['/srv/x/y']}
        found = markers('/srv/x/y/z/DONE-t', '/srv/x/q/DONE-t', rows=('a 1', 'b 1'), users=users)
        self.assertEqual([('a', '/srv/x/q', 't')], triples(found.lines))
        self.assertEqual([(1, 'unknown-user')], reasons(found.refused))

    def test_an_unfinished_last_line_is_left(self):
        found = markers(ROOT + '/t1/out/DONE-t1', ROOT + '/t1/out/DONE-t', end='')
        self.assertEqual((['t1'], True), ([one.tag for one in found.lines], found.unfinished))

    def test_the_copies_are_those_of_the_line_that_gives_the_tag(self):
        out = ROOT + '/t1/out/'
        found = markers(out + 'DONE-t1', out + 'BLOCKED-t1.md', out + 'DONE-t1')
        self.assertEqual({donewatch.line_id(found.lines[0]): 2}, found.copies)
        found = markers(out + 'BLOCKED-t1.md', out + 'QUESTION-t1.md', out + 'BLOCKED-t1.md', out + 'BLOCKED-t1')
        self.assertEqual({donewatch.line_id(found.lines[0]): 2}, found.copies)

    def test_the_same_line_in_both_files_is_one(self):
        both = donewatch.merged([register(SAMPLE, 'codext %s/r/out r' % ROOT),
                                 markers(ROOT + '/k755r5codex/out/DONE-k755r5codex', ROOT + '/m/out/DONE-m')])
        self.assertEqual([('k755r5codex', 'register+migration-list'), ('r', 'register'), ('m', 'migration-list')],
                         [(one.tag, one.source) for one in both])

    def test_the_files_are_read_and_never_written(self):
        rig = Rig(self, SAMPLE + '\n')
        rig.migration(ROOT + '/m/out/DONE-m\n' + ROOT + '/n/out/DONE-n\n', ROOT + '/n/out/DONE-n\n')
        before = rig.files()
        found = called(donewatch.read_lines, rig.load())
        self.assertEqual([['k755r5codex'], ['m']], [[one.tag for one in part.lines] for part in found])
        self.assertEqual(before, rig.files())


class FileTests(Case):
    """The register, and the files of the migration, as files."""

    def answers(self, rig):
        return called(donewatch.read_listed, str(rig.register), 'the register'), \
            called(donewatch.add_line, rig.load(), 'codext', ROOT + '/t1/out', 'DONE-t1')

    def check_both_refuse(self, rig, word):
        before = rig.files()
        for answer in self.answers(rig):
            self.assertTrue(str(answer).startswith('REFUSED the register') and word in str(answer), answer)
        self.assertEqual(before, rig.files())

    def test_add_refuses_a_register_that_is_a_link_or_that_others_can_write(self):
        rig = Rig(self, SAMPLE + '\n')
        real = rig.home / 'real.txt'
        os.rename(rig.register, real)
        os.symlink(real, rig.register)
        self.check_both_refuse(rig, 'is a symbolic link')
        self.assertEqual(SAMPLE + '\n', real.read_text(encoding='utf-8'))
        for mode in (0o620, 0o602, 0o666):
            with self.subTest(mode=oct(mode)):
                rig = Rig(self, SAMPLE + '\n')
                os.chmod(rig.register, mode)
                self.check_both_refuse(rig, 'is writable by its group or others')

    def test_a_register_that_others_can_read_is_good(self):
        rig = Rig(self, SAMPLE + '\n')
        os.chmod(rig.register, 0o644)
        read, added = self.answers(rig)
        self.assertEqual((SAMPLE + '\n').encode(), read)
        self.assertTrue(added.startswith('r-'), added)

    def test_a_register_that_is_absent_or_no_file_is_refused_and_never_made(self):
        rig = Rig(self)
        rig.register.unlink()
        self.check_both_refuse(rig, 'does not exist')
        os.mkfifo(rig.register)  # neither may wait for its other end
        for answer in self.answers(rig):
            self.assertIn('is not a regular file', str(answer))
        rig.register.unlink()
        rig.register.mkdir()
        for answer in self.answers(rig):
            self.assertTrue(str(answer).startswith('REFUSED the register'), answer)

    def test_a_register_of_another_user_is_refused(self):
        rig = Rig(self, SAMPLE + '\n')
        real, inode = os.fstat, os.stat(rig.register).st_ino

        def fstat(fd):
            info = real(fd)
            if info.st_ino != inode:
                return info
            fields = list(info)
            fields[4] = info.st_uid + 1
            return os.stat_result(fields)
        with mock.patch.object(donewatch.os, 'fstat', fstat):
            self.check_both_refuse(rig, 'belongs to another user')

    def test_a_register_over_one_mebibyte_is_refused(self):
        rig = Rig(self, 'x' * (1024 * 1024 - 1) + '\n')
        self.assertEqual(1024 * 1024, len(called(donewatch.read_listed, str(rig.register), 'the register')))
        before = rig.files()
        self.assertIn('would be larger', called(donewatch.add_line, rig.load(), 'codext', ROOT + '/t1/out', 'DONE-t1'))
        self.assertEqual(before, rig.files())
        rig.write(rig.register, 'x' * (1024 * 1024) + '\n')
        self.assertIn('is larger than', called(donewatch.read_listed, str(rig.register), 'the register'))

    def test_a_migration_file_is_checked_in_the_same_way(self):
        for field in ('marker_list', 'marker_seen', 'lane_register'):
            with self.subTest(field=field):
                rig = Rig(self, SAMPLE + '\n')
                rig.migration()
                os.chmod(rig.document[field], 0o622)
                self.assertIn('REFUSED the file of %s is writable by its group or others' % field,
                              str(called(donewatch.read_lines, rig.load())))


class AddTests(Case):
    def test_add_writes_one_whole_line_and_prints_its_id(self):
        rig = Rig(self, SAMPLE + '\n')
        wanted = 'codext %s/t1/out t1' % ROOT
        code, out, err = rig.add()
        self.assertEqual((0, ''), (code, err))
        self.assertEqual('added r-%s\n' % hashlib.sha256(wanted.encode()).hexdigest()[:12], out)
        self.assertEqual(SAMPLE + '\n' + wanted + '\n', rig.register.read_text(encoding='utf-8'))
        self.assertEqual({'donewatch.json', 'register.txt'}, set(rig.files()))

    def test_add_on_an_empty_register(self):
        rig = Rig(self)
        self.assertEqual(0, rig.add()[0])
        self.assertEqual('codext %s/t1/out t1\n' % ROOT, rig.register.read_text(encoding='utf-8'))

    def test_add_never_joins_an_unfinished_line(self):
        for text in ('codext /home/cod', SAMPLE + '\n' + SAMPLE, 'x', SAMPLE + '\r'):
            with self.subTest(text=text):
                rig = Rig(self, text)
                self.check_refused(3, 'the last line of the register has no newline', rig.add())
                self.assertEqual(text.encode(), rig.register.read_bytes())

    def test_add_checks_the_line(self):
        rig = Rig(self, SAMPLE + '\n')
        before = rig.files()
        for arguments, word in ((('other',), 'not a configured lane user'),
                                (('codext', 'rev/a'), 'absolute plain path'),
                                (('codext', '/home/agy/work/a'), '1 to 3 plain folders'),
                                (('codext', ROOT + '/a', 'BLOCKED-a'), 'DONE-<tag>'),
                                (('codext', ROOT + '/a', 'DONE-' + 'a' * 65), 'DONE-<tag>'),
                                (('codext', ROOT + '/a', 'DONE-a\nx'), 'DONE-<tag>'),
                                (('codext', ROOT + '/a b'), 'absolute plain path')):
            with self.subTest(arguments=arguments):
                self.check_refused(3, word, rig.add(*arguments))
        self.assertEqual(before, rig.files())

    def test_add_refuses_what_the_globs_and_the_config_cover(self):
        rig = Rig(self)
        for more in (('--blocked', 'BLOCKED-t1.md'), ('--ttl-hours', '24'), ('--ttl-hours', '3')):
            with self.subTest(more=more):
                self.check_refused(3, more[0], rig.add('codext', ROOT + '/t1/out', 'DONE-t1', *more))
        self.assertEqual(b'', rig.register.read_bytes())

    def test_a_short_write_is_an_error_that_names_the_file(self):
        rig, real = Rig(self, SAMPLE + '\n'), os.write
        with mock.patch.object(donewatch.os, 'write', lambda fd, data: real(fd, data[:9])):
            answer = rig.add()
        self.check_refused(3, 'written only in part', answer)
        self.assertIn(str(rig.register), answer[2])
        self.check_refused(3, 'has no newline', rig.add())  # and the torn line is not made one with the next

        def full(fd, data):
            raise OSError(28, 'No space left on device')
        rig = Rig(self, SAMPLE + '\n')
        with mock.patch.object(donewatch.os, 'write', full):
            answer = rig.add()
        self.check_refused(3, 'ENOSPC', answer)
        self.assertIn(str(rig.register), answer[2])

    def test_a_register_that_is_replaced_meanwhile_is_no_success(self):
        """Once between the opening and the write, and once between the write and the end."""
        def put(rig):
            os.rename(rig.register, rig.home / 'old.txt')
            rig.write(rig.register, 'codext %s/n/out n\n' % ROOT)

        def link(rig):
            os.rename(rig.register, rig.home / 'old.txt')
            os.symlink(rig.home / 'old.txt', rig.register)

        def gone(rig):
            os.link(rig.register, rig.home / 'old.txt')
            rig.register.unlink()

        def over(rig):  # as an editor or sed -i does it: the old file has no name any more
            os.replace(rig.write(rig.home / 'new.txt', 'codext %s/n/out n\n' % ROOT), rig.register)
        added = 'codext %s/t1/out t1\n' % ROOT
        for change in (put, link, gone, over):
            for call, late in (('pread', False), ('write', True)):
                with self.subTest(change=change.__name__, late=late):
                    rig, real = Rig(self, SAMPLE + '\n'), getattr(os, call)

                    def then(*args):
                        with mock.patch.object(donewatch.os, call, real):
                            answer = real(*args)
                            change(rig)
                        return answer
                    with mock.patch.object(donewatch.os, call, then):
                        answer = rig.add()
                    self.check_refused(3, 'the register was replaced', answer)
                    self.assertIn('list shows whether the line is there', answer[2])
                    if change is not over:
                        self.assertEqual(SAMPLE + '\n' + (added if late else ''),
                                         (rig.home / 'old.txt').read_text(encoding='utf-8'))
                    if change in (put, over):
                        self.assertEqual('codext %s/n/out n\n' % ROOT, rig.register.read_text(encoding='utf-8'))
        rig, real = Rig(self, SAMPLE + '\n'), os.write

        def part(fd, data):  # the end of the new file needs no repair
            with mock.patch.object(donewatch.os, 'write', real):
                put(rig)
                return real(fd, data[:9])
        with mock.patch.object(donewatch.os, 'write', part):
            self.check_refused(3, 'the register was replaced', rig.add())

    def test_add_beside_a_second_writer_loses_no_line_and_joins_none(self):
        # The other process appends whole lines, as a stage helper does with >>, from before the first add until after
        # the last one: it starts with a line, goes on until its input ends, and then writes one more. A line that
        # crosses a page of the file can be seen in the making. add then refuses, as it must, and its user tries again.
        def add(n):
            for _ in range(1000):
                answer = called(donewatch.add_line, config, 'codext', '%s/a%d' % (ROOT, n), 'DONE-a%d' % n)
                if 'has no newline' not in answer:
                    break
            return answer
        code = ('import os, select, sys\n'
                'fd, n = os.open(sys.argv[1], os.O_WRONLY | os.O_APPEND), 0\n'
                'def line():\n'
                '    global n\n'
                '    os.write(fd, b"codext /home/codext/rev/w%d w%d\\n" % (n, n))\n'
                '    n += 1\n'
                'line()\n'
                'print("begun", flush=True)\n'
                'while n < 9000 and not select.select([0], [], [], 0)[0]:\n'
                '    line()\n'
                'sys.stdin.read()\n'
                'line()\n'
                'print(n)\n')
        rig = Rig(self)
        config = rig.load()
        other = subprocess.Popen([sys.executable, '-c', code, str(rig.register)], stdin=subprocess.PIPE,
                                 stdout=subprocess.PIPE, universal_newlines=True)
        try:
            begun = other.stdout.readline()
            answers = [add(n) for n in range(300)]
            told = other.communicate(timeout=LIMIT)[0]
        finally:
            other.kill()
            other.wait()
        self.assertEqual(('begun\n', 0), (begun, other.returncode))
        self.assertEqual([], [answer for answer in answers if not answer.startswith('r-')])
        lines = rig.register.read_text(encoding='utf-8').splitlines()
        self.assertEqual(sorted(['codext %s/w%d w%d' % (ROOT, n, n) for n in range(int(told))] +
                                ['codext %s/a%d a%d' % (ROOT, n, n) for n in range(300)]), sorted(lines))
        self.assertEqual(('w0', 'w%d' % (int(told) - 1)), (lines[0].split()[2], lines[-1].split()[2]))


class CommandTests(Case):
    def test_register_mode_off_linux_is_refused_before_the_register_is_read(self):
        rig, opened, real = Rig(self, SAMPLE + '\n'), [], os.open

        def spy(path, *args, **more):
            opened.append(str(path))
            return real(path, *args, **more)
        rig.write(rig.home / 'donewatch.state.json', json.dumps({'schema': 1, 'watches': [{}]}))
        for command in (['list'], ['run', '--once'], ['remove', 'r-000000000000'],
                        ['add', '--user', 'codext', '--dir', ROOT + '/a', '--done', 'DONE-a']):
            for platform in ('darwin', 'freebsd14'):
                with self.subTest(command=command[0], platform=platform):
                    with mock.patch.object(donewatch.sys, 'platform', platform), \
                            mock.patch.object(donewatch.os, 'open', spy):
                        answer = rig.main(*command)
                    self.check_refused(2, 'register mode needs Linux', answer)
        self.assertEqual({str(rig.config_path)}, set(opened))

    def test_off_linux_an_unknown_field_does_not_hide_the_platform(self):
        rig = Rig(self, SAMPLE + '\n', another=1)
        with mock.patch.object(donewatch.sys, 'platform', 'darwin'):
            self.check_refused(2, 'register mode needs Linux', rig.main('list'))
        self.check_refused(2, 'unknown field', rig.main('list'))

    def test_list_says_which_numbered_names_were_counted_to_another_tag(self):
        rig, out = Rig(self, SAMPLE + '\n'), ROOT + '/shared/out/'
        rig.migration(out + 'DONE-k1\n' + out + 'QUESTION-k1-2.md\n' + out + 'BLOCKED-k1.md\n')
        code, printed, err = rig.main('list')
        self.assertEqual((0, 1), (code, len(err.splitlines())), err)
        self.assertIn('migration-list line 2: QUESTION-k1-2.md was counted to k1', err)
        self.assertNotIn('QUESTION', printed)

    def test_left_over_watches_are_refused_with_their_number(self):
        rig = Rig(self, SAMPLE + '\n')
        state = rig.home / 'donewatch.state.json'
        for watches, word in (([{}, {}], '2 watches'), (None, 'is not a donewatch state')):
            rig.write(state, json.dumps({'schema': 1, 'watches': watches}))
            before = rig.files()
            for command in (['list'], ['run', '--once'], ['remove', 'r-000000000000'],
                            ['add', '--user', 'codext', '--dir', ROOT + '/a', '--done', 'DONE-a']):
                with self.subTest(command=command[0], watches=watches):
                    self.check_refused(2, word, rig.main(*command))
            self.assertEqual(before, rig.files())
        rig.write(state, json.dumps({'schema': 1, 'watches': []}))
        self.assertEqual(0, rig.main('list')[0])

    def test_run_with_an_interval_out_of_range_changes_nothing(self):
        rig = Rig(self, SAMPLE + '\n')
        before = rig.files()
        with mock.patch.object(donewatch.Watcher, 'run_pass', side_effect=AssertionError('a pass ran')), \
                mock.patch.object(donewatch, 'launch', side_effect=AssertionError('a program was started')):
            for command in (['run', '--once', '--interval', '59'], ['run', '--once', '--interval', '301'],
                            ['run', '--once', '--interval', '99999999']):
                with self.subTest(command=command):
                    self.check_refused(2, 'from 60 to 300 seconds', rig.main(*command))
        self.assertEqual(before, rig.files())

    def test_list_says_what_is_known_and_what_is_not(self):
        rig = Rig(self, SAMPLE + '\n')
        rig.migration(ROOT + '/k755r5codex/out/DONE-k755r5codex\n' + ROOT + '/m/out/DONE-m\n')
        before = rig.files()
        code, out, err = rig.main('list')
        self.assertEqual((0, ''), (code, err))
        lines = out.splitlines()
        ids = ['r-' + hashlib.sha256(text.encode()).hexdigest()[:12] for text in (SAMPLE, 'codext %s/m/out m' % ROOT)]
        self.assertEqual(['%s %s register+migration-list' % (ids[0], SAMPLE),
                          '%s codext %s/m/out m migration-list' % (ids[1], ROOT)], lines[:-1])
        self.assertEqual('not shown by this version: the age of a line, its newest event, and why it is kept',
                         lines[-1])
        self.assertEqual(before, rig.files())

    def test_list_names_the_lines_that_are_not_watched(self):
        rig = Rig(self, '\x1bbad\n%s\n%s\ncodext /home/codext' % (SAMPLE, 'codext %s/t2/out t2' % ROOT),
                  limits={'lines': 1})
        code, out, err = rig.main('list')
        self.assertEqual((0, 2), (code, len(out.splitlines())))
        self.assertEqual(['donewatch: not watched: register line 1 bad-line: ?bad',
                          'donewatch: not watched: register line 3 over-cap: codext %s/t2/out t2' % ROOT,
                          'donewatch: the last line of the register has no newline yet and was not read'],
                         err.splitlines())

    def test_list_of_a_register_that_cannot_be_read_is_refused(self):
        rig = Rig(self)
        rig.register.unlink()
        self.check_refused(3, 'the register does not exist', rig.main('list'))

    def test_without_a_register_the_commands_are_as_before(self):
        rig = Rig(self)
        root = rig.home / 'lane'
        root.mkdir()
        rig.write(rig.config_path, json.dumps({'users': {'nobody-here': [str(root)]}}))
        code, out, err = rig.main('add', '--user', 'nobody-here', '--dir', str(root / 'a'), '--done', 'DONE-a')
        self.assertEqual((0, ''), (code, err))
        name = out.split()[1]
        self.assertRegex(name, r'\Aw-[0-9a-f]{12}\Z')
        self.assertIn(' ttl=24h ', rig.main('list')[1])
        self.assertEqual((0, 'removed %s\n' % name, ''), rig.main('remove', name))


class SourceTests(unittest.TestCase):
    """What holds on every system."""

    def test_the_readers_open_nothing(self):
        needs_register_mode(self)
        with mock.patch.object(donewatch.os, 'open', side_effect=AssertionError('opened')), \
                mock.patch('builtins.open', side_effect=AssertionError('opened')):
            lines = register(SAMPLE).lines + markers(ROOT + '/m/out/DONE-m').lines
            donewatch.admit(donewatch.merged([register(SAMPLE)]), config())
            donewatch.watched_folders(USERS, lines[0])
            donewatch.line_of(lines, 'DONE-m')
        self.assertEqual(2, len(lines))

    def test_no_new_file_imports_a_posix_only_module_at_module_level(self):
        found = sorted((KIT / 'tests').glob('test_donewatch_v2_*.py'))
        self.assertIn(Path(__file__).resolve(), found)
        for path in found + [PROGRAM]:
            for node in ast.parse(path.read_text(encoding='utf-8')).body:
                names = [alias.name for alias in node.names] if isinstance(node, ast.Import) else \
                    [node.module] if isinstance(node, ast.ImportFrom) else []
                self.assertEqual(set(), POSIX_ONLY & set(names), path.name)


if __name__ == '__main__':
    unittest.main()
