"""The listing helper of donewatch v2 (kittrial-wxae, slice S1): tools/donewatch/donewatch_list.py.

Every test runs on temporary trees, as the calling user. There is no sudo here, no other user and no lane folder. Most
tests call ``listing()`` in this process, with the real system calls behind a recorder; what only a process can show
(arguments, exit codes, the alarm) runs the program from the tree.
"""
import ast
import contextlib
import errno
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

KIT = Path(__file__).resolve().parents[1]
PROGRAM = KIT / 'tools' / 'donewatch' / 'donewatch_list.py'
sys.path.insert(0, str(KIT / 'tools' / 'donewatch'))
try:
    import donewatch_list
except ImportError:  # the unchanged base has no helper: every test then FAILS on the assertion below
    donewatch_list = None

POSIX_ONLY = {'fcntl', 'pwd', 'grp', 'termios', 'tty', 'pty', 'resource', 'curses', 'readline', 'posix', 'syslog'}
#: What the helper needs is more than POSIX: O_PATH is a flag of Linux.
NEEDS_LINUX = unittest.skipUnless(os.name == 'posix' and hasattr(os, 'O_PATH'), 'needs O_PATH, dir_fd, links, FIFOs')
LIMIT = 120  # seconds for one run of the program; it takes a fraction of one
CAP = 200 * 1024
TAG64 = 'k' + 'x' * 63

F_LINE = re.compile(rb'F ([0-9]+) ([0-9a-f]+) ([0-9]+) ([0-9]+) (-?[0-9]+) ([0-9]+) ([0-9]+) (whole|entries|markers)')
M_LINE = re.compile(rb'M ([0-9]+) ([0-9a-f]+) ([0-9]+) (-?[0-9]+) ([0-9]+) '
                    rb'((?:DONE|BLOCKED|QUESTION|QUESTIONS)-[A-Za-z0-9][A-Za-z0-9._-]{0,95})')
E_LINE = re.compile(rb'E ([0-9]+) (E[A-Z0-9]+|LINK|NOTDIR|deadline|output-full)')


def needs_program(test):
    test.assertIsNotNone(donewatch_list, 'tools/donewatch/donewatch_list.py is absent')


class Folder:
    """What a whole answer says of one folder: its error word, or its record, counts and markers."""

    def __init__(self, error=None, record=None, read=None, odd=None, ended=None):
        self.error, self.record, self.read, self.odd, self.ended = error, record, read, odd, ended
        self.markers = {}


def parsed(answer, count):
    """The folders of ``answer``, read as strictly as §4.3 of the plan asks; anything else is an AssertionError."""
    def check(right, why):
        if not right:
            raise AssertionError('%s in %r' % (why, answer[-300:]))
    check(answer.endswith(b'\n'), 'no final newline')
    lines, found = answer[:-1].split(b'\n'), []
    check(lines.pop() == b'END %d' % count, 'no right END')
    for line in lines:
        first, marker, error = F_LINE.fullmatch(line), M_LINE.fullmatch(line), E_LINE.fullmatch(line)
        check(first or marker or error, 'a line of no known form, %r,' % line)
        index = int((first or marker or error).group(1))
        if marker:
            check(found and index == len(found) - 1 and not found[-1].error, 'an M line without its F')
            name = marker.group(6).decode('ascii')
            check(name not in found[-1].markers, 'a name twice')
            found[-1].markers[name] = (int(marker.group(2), 16),) + tuple(int(marker.group(n)) for n in (3, 4, 5))
            continue
        check(index == len(found), 'an index out of order')
        if error:
            found.append(Folder(error=error.group(2).decode('ascii')))
        else:
            found.append(Folder(None, (int(first.group(2), 16),) + tuple(int(first.group(n)) for n in (3, 4, 5)),
                                int(first.group(6)), int(first.group(7)), first.group(8).decode('ascii')))
    check(len(found) == count, 'not one F or E for each folder')
    return found


class Calls:
    """The real four calls, each recorded, with a clock that every one of them moves on by ``cost`` seconds.

    ``before(number, name, what)`` runs before each call and may raise. ``held`` is what is open now.
    """

    def __init__(self, cost=0.0, before=None):
        self.now, self.cost, self.before = 1000.0, cost, before
        self.made, self.held, self.faults = [], set(), []

    def clock(self):
        return self.now

    def step(self, name, what):
        self.now += self.cost
        self.made.append((name, what))
        if self.before:
            self.before(len(self.made), name, what)

    def open(self, path, flags, mode=0o777, *, dir_fd=None):
        self.step('open', (path, flags, dir_fd is not None))
        fd = os.open(path, flags, mode, dir_fd=dir_fd)
        self.held.add(fd)
        return fd

    def stat(self, path, *, dir_fd=None, follow_symlinks=True):
        self.step('stat', (path if isinstance(path, str) else 'descriptor', follow_symlinks))
        return os.stat(path, dir_fd=dir_fd, follow_symlinks=follow_symlinks)

    def scandir(self, path):
        self.step('scandir', isinstance(path, int))
        return os.scandir(path)

    def close(self, fd):
        if fd not in self.held:
            self.faults.append('descriptor %r closed twice, or never opened' % fd)
            return
        self.held.discard(fd)
        os.close(fd)  # as on Linux, the number is gone even if the close then reports an error
        self.step('close', None)

    def names(self, call):
        return [what for name, what in self.made if name == call]


class Entries:
    """Stands for os.scandir's result: these names, with ``between`` run before each one."""

    def __init__(self, names, between=lambda name: None):
        self.names, self.between, self.closed = names, between, False

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.closed = True

    def __iter__(self):
        for name in self.names:
            self.between(name)
            yield types.SimpleNamespace(name=name)


class Tree(unittest.TestCase):
    def setUp(self):
        needs_program(self)
        self.base = Path(os.path.realpath(tempfile.mkdtemp(prefix='dw')))
        self.addCleanup(shutil.rmtree, self.base, True)

    def folder(self, *parts, names=()):
        path = self.base.joinpath(*parts)
        path.mkdir(parents=True, exist_ok=True)
        for name in names:
            (path / name).write_text('', encoding='utf-8')
        return str(path)

    def answer(self, folders, calls=None):
        """The raw answer. A crash of listing() is the failure under test, so it FAILS rather than ERRORs."""
        calls, out = calls or Calls(), []
        try:
            donewatch_list.listing([str(f) for f in folders], out.append, calls.clock, calls)
        except Exception as error:
            raise AssertionError('listing crashed: %r' % error)
        self.assertEqual([], calls.faults)
        self.assertEqual(set(), calls.held, 'descriptors were left open')
        for part in out:
            self.assertTrue(part.endswith(b'\n'), part)
        return b''.join(out)

    def look(self, *folders, calls=None):
        return parsed(self.answer(folders, calls), len(folders))

    def program(self, *arguments, **more):
        return subprocess.run([sys.executable, '-I', '-B', str(PROGRAM)] + [str(a) for a in arguments],
                              stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=LIMIT,
                              **more)


@NEEDS_LINUX
class NameTests(Tree):
    def test_a_second_question_file_fires_without_a_register_change(self):
        folder = self.folder('task', 'out', names=['QUESTION-t1.md'])
        self.assertEqual({'QUESTION-t1.md'}, set(self.look(folder)[0].markers))
        self.folder('task', 'out', names=['QUESTION-t1-2.md', 'QUESTIONS-t1', 'BLOCKED-t1.md', 'DONE-t1'])
        self.assertEqual({'QUESTION-t1.md', 'QUESTION-t1-2.md', 'QUESTIONS-t1', 'BLOCKED-t1.md', 'DONE-t1'},
                         set(self.look(folder)[0].markers))

    def test_the_second_question_of_a_64_character_tag_is_listed(self):
        name = 'QUESTION-%s-2.md' % TAG64
        found = self.look(self.folder('out', names=[name]))[0]
        self.assertEqual(({name}, 0), (set(found.markers), found.odd))

    def test_a_suffix_has_at_most_96_characters(self):
        good = ['%s-%s' % (family, 'a' * 96) for family in ('DONE', 'BLOCKED', 'QUESTION', 'QUESTIONS')]
        found = self.look(self.folder('out', names=good + [name + 'a' for name in good]))[0]
        self.assertEqual((set(good), 4, 8), (set(found.markers), found.odd, found.read))

    def test_the_records_are_those_of_lstat(self):
        folder = self.folder('out')
        for name, size, when in (('DONE-a', 0, 1_700_000_000_123_456_789), ('BLOCKED-a.md', 7, 5), ('DONE-old', 1, -5)):
            path = Path(folder, name)
            path.write_text('x' * size, encoding='utf-8')
            os.utime(path, ns=(when, when))
        found = self.look(folder)[0]
        info = os.stat(folder)
        self.assertEqual((info.st_mode, info.st_uid, info.st_ino, info.st_mtime_ns), found.record)
        self.assertEqual((3, 0, 'whole'), (found.read, found.odd, found.ended))
        for name in ('DONE-a', 'BLOCKED-a.md', 'DONE-old'):
            info = os.lstat(os.path.join(folder, name))
            self.assertEqual((info.st_mode, info.st_ino, info.st_mtime_ns, info.st_size), found.markers.get(name))

    def test_a_name_that_is_no_good_marker_is_counted_and_never_shown(self):
        folder = os.fsencode(self.folder('out', names=['DONE-good']))
        odd = [b'DONE-', b'DONE--x', b'DONE-a b', b'DONE-a\nM 0 81a4 1 1 1 DONE-forged', b'BLOCKED-\x1b[2J',
               b'QUESTION-\xff\xfe', b'QUESTIONS-caf\xc3\xa9', b'DONE-a\n', b'DONE-' + b'a' * 97]
        other = [b'DONE_x', b'done-x', b'xDONE-x', b'QUESTIO-x', b'\xff\xfe', b'new\nline', b'notes.md', b'DONE',
                 b'\xe2\x80\xae']
        for name in odd + other:
            with open(os.path.join(folder, name), 'wb'):
                pass
        answer = self.answer([os.fsdecode(folder)])
        found = parsed(answer, 1)[0]
        self.assertEqual({'DONE-good'}, set(found.markers))
        self.assertEqual((1 + len(odd) + len(other), len(odd), 'whole'), (found.read, found.odd, found.ended))
        self.assertEqual(3, len(answer.splitlines()))
        self.assertTrue(answer.isascii())

    def test_only_one_level_is_listed(self):
        folder = self.folder('out', names=['DONE-a'])
        self.folder('out', 'sub', 'deeper', names=['DONE-b'])
        calls = Calls()
        found = self.look(folder, calls=calls)[0]
        self.assertEqual(({'DONE-a'}, 2), (set(found.markers), found.read))
        self.assertEqual(['/'] + folder[1:].split('/'), [path for path, _, _ in calls.names('open')])
        self.assertEqual([True], calls.names('scandir'))

    def test_a_link_fifo_or_folder_with_a_markers_name_is_listed_as_what_it_is(self):
        folder = self.folder('out')
        os.symlink('/etc/passwd', folder + '/DONE-link')
        os.symlink('nowhere', folder + '/DONE-dangling')
        os.mkfifo(folder + '/QUESTION-fifo')
        os.mkdir(folder + '/BLOCKED-folder')
        calls = Calls()
        found = self.look(folder, calls=calls)[0]
        self.assertEqual({'DONE-link': stat.S_IFLNK, 'DONE-dangling': stat.S_IFLNK, 'QUESTION-fifo': stat.S_IFIFO,
                          'BLOCKED-folder': stat.S_IFDIR},
                         {name: stat.S_IFMT(record[0]) for name, record in found.markers.items()})
        for name, record in found.markers.items():
            self.assertEqual(os.lstat(os.path.join(folder, name)).st_mode, record[0])
            self.assertIn((name, False), calls.names('stat'))

    def test_a_marker_removed_after_its_name_was_read_is_not_there(self):
        folder = self.folder('out', names=['DONE-a', 'DONE-gone', 'DONE-z'])

        def remove(number, name, what):
            if name == 'stat' and what[0] == 'DONE-gone':
                os.unlink(os.path.join(folder, 'DONE-gone'))
        found = self.look(folder, calls=Calls(before=remove))[0]
        self.assertEqual((None, {'DONE-a', 'DONE-z'}, 3, 0, 'whole'),
                         (found.error, set(found.markers), found.read, found.odd, found.ended))

    def test_another_error_of_a_marker_is_an_error_of_its_folder(self):
        folder, second = self.folder('out', names=['DONE-a', 'DONE-b']), self.folder('second', names=['DONE-c'])

        def refuse(number, name, what):
            if name == 'stat' and what[0] == 'DONE-b':
                raise PermissionError(errno.EACCES, 'refused')
        first, other = self.look(folder, second, calls=Calls(before=refuse))
        self.assertEqual(('EACCES', {}), (first.error, first.markers))
        self.assertEqual({'DONE-c'}, set(other.markers))

    def test_a_name_that_is_read_twice_is_one_marker(self):
        folder = self.folder('out', names=['DONE-a'])
        calls = Calls()
        calls.scandir = lambda fd: Entries(['DONE-a', 'DONE-a'])
        self.assertEqual({'DONE-a'}, set(self.look(folder, calls=calls)[0].markers))
        names = ['DONE-%d' % n for n in range(64)]
        folder, calls = self.folder('full', names=names), Calls()
        calls.scandir = lambda fd: Entries(names + names[:1])  # and it takes no second place under the cap
        found = self.look(folder, calls=calls)[0]
        self.assertEqual((set(names), 'whole'), (set(found.markers), found.ended))


@NEEDS_LINUX
class PathTests(Tree):
    def test_a_link_on_the_way_is_never_followed(self):
        self.folder('real', 'task', 'out', names=['DONE-a'])
        for place in range(3):
            with self.subTest(place=place):
                parts = ['real', 'task', 'out']
                target = self.base.joinpath(*parts[:place + 1])
                link = target.with_name('link')
                os.symlink(target, link)
                path = link.joinpath(*parts[place + 1:])
                self.assertTrue((path / 'DONE-a').exists())
                calls = Calls()
                self.assertEqual('LINK', self.look(path, calls=calls)[0].error)
                self.assertEqual('link', calls.names('open')[-1][0])
                self.assertEqual([], calls.names('scandir'))

    def test_a_link_to_nothing_is_a_link(self):
        os.symlink('nowhere', self.base / 'link')
        self.assertEqual(['LINK', 'LINK'], [f.error for f in self.look(self.base / 'link', self.base / 'link' / 'out')])

    def test_a_folder_swapped_for_a_link_during_the_walk_leads_nowhere(self):
        folder = self.folder('task', 'out', names=['DONE-mine'])
        self.folder('elsewhere', 'out', names=['DONE-other'])

        def swap(number, name, what):
            if name == 'open' and what[0] == 'out':
                os.rename(self.base / 'task', self.base / 'moved')
                os.symlink(self.base / 'elsewhere', self.base / 'task')
        self.assertEqual({'DONE-mine'}, set(self.look(folder, calls=Calls(before=swap))[0].markers))
        self.assertEqual('LINK', self.look(folder)[0].error)

    def test_something_else_in_the_place_of_a_folder_is_notdir(self):
        os.mkfifo(self.base / 'fifo')
        (self.base / 'file').write_text('', encoding='utf-8')
        paths = [self.base / 'fifo', self.base / 'fifo' / 'out', self.base / 'file', self.base / 'file' / 'out']
        if os.path.exists('/dev/null'):
            paths.append('/dev/null')
        self.assertEqual(['NOTDIR'] * len(paths), [found.error for found in self.look(*paths)])

    def test_an_error_has_its_real_name(self):
        good = self.folder('good', names=['DONE-a'])
        found = self.look(self.base / 'missing', self.base / 'missing' / 'out', good)
        self.assertEqual(['ENOENT', 'ENOENT', None], [f.error for f in found])
        for number, word in ((errno.EACCES, 'EACCES'), (errno.EIO, 'EIO'), (errno.ESTALE, 'ESTALE'), (99999, 'EIO'),
                             (None, 'EIO')):
            for call in ('open', 'scandir'):
                with self.subTest(word=word, call=call):
                    def refuse(_, name, what):
                        if name == call and (call == 'scandir' or what[0] == 'good'):
                            raise OSError(number, 'refused') if number else OSError('refused')
                    self.assertEqual(word, self.look(good, calls=Calls(before=refuse))[0].error)
        if os.geteuid() != 0:  # root may look anywhere
            os.chmod(good, 0)
            self.addCleanup(os.chmod, good, 0o700)
            self.assertEqual('EACCES', self.look(good)[0].error)

    def test_an_ancestor_needs_search_permission_only(self):
        folder = self.folder('closed', 'out', names=['DONE-a'])
        os.chmod(self.base / 'closed', 0o100)
        self.addCleanup(os.chmod, self.base / 'closed', 0o700)
        self.assertEqual({'DONE-a'}, set(self.look(folder)[0].markers))

    def test_the_flags_of_every_open(self):
        folder, calls = self.folder('task', 'out', names=['DONE-a']), Calls()
        self.look(folder, calls=calls)
        above = os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW
        last = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_NONBLOCK
        *parents, name = folder[1:].split('/')
        self.assertEqual([('/', above, False)] + [(part, above, True) for part in parents] + [(name, last, True)],
                         calls.names('open'))

    def test_no_descriptor_is_left_open_whatever_call_fails(self):
        folder, second = self.folder('task', 'out', names=['DONE-a', 'DONE-b', 'x']), self.folder('second')
        os.symlink('nowhere', self.base / 'link')
        folders = (folder, self.base / 'link', second)
        calls = Calls()
        self.look(*folders, calls=calls)
        total = len(calls.made)
        self.assertGreater(total, 20)
        # The closes that follow the look at the link: the link has been found by then, and stays the answer.
        found_link = calls.made.index(('stat', ('link', False))) + 1
        after_link = set()
        while calls.made[found_link + len(after_link)][0] == 'close':
            after_link.add(found_link + len(after_link) + 1)
        self.assertTrue(after_link)
        before = sorted(os.listdir('/proc/self/fd')) if os.path.isdir('/proc/self/fd') else None
        for bad in range(1, total + 1):
            with self.subTest(bad=calls.made[bad - 1]):
                def fail(number, name, what):
                    if number == bad:
                        raise OSError(errno.EIO, 'refused')
                found = self.look(*folders, calls=Calls(before=fail))  # it asserts that nothing is held
                words = [f.error for f in found]
                if bad in after_link:
                    self.assertEqual([None, 'LINK', None], words)
                    continue
                self.assertEqual(1, words.count('EIO'), words)
                words[words.index('EIO')] = None
                self.assertIn(words, ([None, 'LINK', None], [None, None, None]))
        if before is not None:
            self.assertEqual(before, sorted(os.listdir('/proc/self/fd')))

    def test_a_close_that_fails_after_an_error_does_not_hide_it_and_the_rest_is_closed(self):
        def fail(number, name, what):
            if name == 'close' or (name == 'open' and what[0] == 'missing'):
                raise OSError(errno.EIO if name == 'close' else errno.ENOENT, 'refused')
        # The first close comes when / and the folder below it are both open: it fails, and the other is still closed.
        self.assertEqual('EIO', self.look(self.folder('out'), calls=Calls(before=fail))[0].error)
        self.assertEqual('ENOENT', self.look('/missing', calls=Calls(before=fail))[0].error)

    def test_every_descriptor_is_closed_even_if_one_close_fails(self):
        closed = []

        def close(fd):
            closed.append(fd)
            raise OSError(fd, 'refused')
        held = [5, 6, 7]
        error = donewatch_list.close_all(held, types.SimpleNamespace(close=close))
        self.assertEqual(([7, 6, 5], [], 7), (closed, held, error and error.errno))


@NEEDS_LINUX
class CapTests(Tree):
    def test_1024_names_are_read(self):
        folder = self.folder('out', names=['n%d' % n for n in range(1023)] + ['DONE-a'])
        found = self.look(folder)[0]
        self.assertEqual((1024, 'whole', {'DONE-a'}), (found.read, found.ended, set(found.markers)))
        self.folder('out', names=['one-more'])
        found = self.look(folder)[0]
        self.assertEqual((None, 1024, 'entries'), (found.error, found.read, found.ended))

    def test_what_was_found_before_the_names_ran_out_still_counts(self):
        calls = Calls()
        calls.scandir = lambda fd: Entries(['DONE-a'] + ['n%d' % n for n in range(1500)] + ['DONE-late'])
        found = self.look(self.folder('out', names=['DONE-a', 'DONE-late']), calls=calls)[0]
        self.assertEqual(({'DONE-a'}, 'entries'), (set(found.markers), found.ended))

    def test_64_markers_are_listed(self):
        folder = self.folder('out', names=['DONE-%d' % n for n in range(64)] + ['DONE--odd', 'other'])
        found = self.look(folder)[0]
        self.assertEqual((64, 66, 1, 'whole'), (len(found.markers), found.read, found.odd, found.ended))
        self.folder('out', names=['DONE-64'])
        found = self.look(folder)[0]
        self.assertEqual((None, 64, 'markers'), (found.error, len(found.markers), found.ended))

    def test_the_output_ends_at_200_kib_with_a_word_for_every_folder(self):
        names = ['QUESTIONS-%02d%s' % (n, 'x' * 94) for n in range(64)]
        folder = self.folder('out', names=names)
        one = len(self.answer([folder]))
        for count in (512, CAP // one + 2):
            with self.subTest(folders=count):
                calls = Calls()
                answer = self.answer([folder] * count, calls)
                self.assertLessEqual(len(answer), CAP)
                self.assertGreater(len(answer), CAP - one - 512 * 25)  # and it is used
                found = parsed(answer, count)
                full = [index for index, f in enumerate(found) if f.error]
                self.assertTrue(full)
                self.assertEqual(list(range(full[0], count)), full)
                self.assertEqual({'output-full'}, {found[index].error for index in full})
                self.assertEqual({64}, {len(f.markers) for f in found[:full[0]]})
                self.assertEqual(full[0] + 1, len(calls.names('scandir')))  # nothing is looked at after that

    def test_the_errors_of_512_folders_fit_beside_a_full_answer(self):
        """Room is kept for the longest word an E line can have, not for the one that is likely."""
        longest = max(errno.errorcode.items(), key=lambda item: len(item[1]))
        names = ['QUESTIONS-%02d%s' % (n, 'x' * 94) for n in range(64)]
        full = self.folder('out', names=names)
        count = CAP // len(self.answer([full])) - 1
        bad = str(self.base / 'bad')

        def fail(number, name, what):
            if name == 'open' and what[0] == 'bad':
                raise OSError(longest[0], 'refused')
        ended = set()
        for more in range(0, 65, 8):  # so that the answer comes near the cap in small steps
            with self.subTest(more=more):
                part = self.folder('part%d' % more, names=names[:more])
                answer = self.answer([full] * count + [part] + [bad] * (511 - count), Calls(before=fail))
                self.assertLessEqual(len(answer), CAP)
                ended.add(parsed(answer, 512)[-1].error)
        self.assertEqual({longest[1], 'output-full'}, ended)

    def test_the_numbers_are_those_of_the_plan(self):
        self.assertEqual((512, 1024, 64, CAP, 8, 10),
                         tuple(getattr(donewatch_list, name, None) for name in
                               ('MAX_FOLDERS', 'MAX_NAMES', 'MAX_MARKERS', 'OUTPUT_CAP', 'SOFT_DEADLINE', 'ALARM')))


@NEEDS_LINUX
class DeadlineTests(Tree):
    def test_the_folders_left_at_the_deadline_are_named(self):
        folders = [self.folder('t%d' % n, 'out', names=['DONE-%d' % n]) for n in range(100)]
        for cost in (0.01, 0.4):
            with self.subTest(cost=cost):
                calls = Calls(cost)
                found = self.look(*folders, calls=calls)
                done = [index for index, f in enumerate(found) if not f.error]
                if cost < 0.4:  # at 0.4 s a call, one deep path alone can take the 8 s
                    self.assertTrue(done)
                self.assertLess(len(done), 100)
                self.assertEqual(list(range(len(done))), done)
                self.assertEqual({'deadline'}, {f.error for f in found[len(done):]})
                for index in done:
                    self.assertEqual({'DONE-%d' % index}, set(found[index].markers))
                self.assertLess(calls.now - 1000.0, 10)  # so the alarm would not have come first

    def test_a_deadline_in_the_middle_of_a_folder_leaves_one_e_line_for_it(self):
        first, second, third = (self.folder(name, names=['DONE-a', 'DONE-b']) for name in ('one', 'two', 'three'))
        for place in ('names', 'markers'):
            with self.subTest(place=place):
                calls, listed = Calls(), []

                def late(name):
                    if place == 'names' and len(listed) == 2 and name == 'DONE-b':
                        calls.now += 8

                def scandir(fd):
                    listed.append(Entries(['DONE-a', 'DONE-b'], late))
                    return listed[-1]

                def slow(number, name, what):
                    if place == 'markers' and len(listed) == 2 and name == 'stat' and what[0] == 'DONE-a':
                        calls.now += 8
                calls.scandir, calls.before = scandir, slow
                answer = self.answer([first, second, third], calls)
                found = parsed(answer, 3)
                self.assertEqual([None, 'deadline', 'deadline'], [f.error for f in found])
                self.assertEqual({'DONE-a', 'DONE-b'}, set(found[0].markers))
                self.assertEqual(1, sum(line.startswith((b'F 1', b'M 1', b'E 1')) for line in answer.splitlines()))
                self.assertEqual([True, True], [entries.closed for entries in listed])

    def test_a_deadline_on_the_way_down_stops_the_walk(self):
        folder, calls = self.folder('task', 'out', names=['DONE-a']), Calls()

        def slow(number, name, what):
            if name == 'open' and what[0] == 'task':
                calls.now += 8
        calls.before = slow
        self.assertEqual('deadline', self.look(folder, calls=calls)[0].error)
        self.assertEqual(('task', []), (calls.names('open')[-1][0], calls.names('scandir')))

    def test_no_call_is_made_once_the_deadline_has_passed(self):
        """The clock passes it during one call; the next one, which this names, is not made any more."""
        folder = self.folder('out', names=['DONE-a'])
        os.symlink('nowhere', self.base / 'link')
        for path, last, never in ((folder, ('open', 'out'), ('stat', ('descriptor', True))),
                                  (folder, ('stat', 'descriptor'), ('scandir', True)),
                                  (self.base / 'link', ('open', 'link'), ('stat', ('link', False)))):
            with self.subTest(never=never):
                calls = Calls()

                def slow(number, name, what):
                    if name == last[0] and what[0] == last[1]:
                        calls.now += 8
                calls.before = slow
                self.assertEqual('deadline', self.look(path, calls=calls)[0].error)
                self.assertIn(last, [(name, what[0]) for name, what in calls.made if name in ('open', 'stat')])
                self.assertNotIn(never, calls.made)

    def test_the_folders_own_record_is_read_before_its_names(self):
        calls = Calls()
        self.look(self.folder('out', names=['DONE-a']), calls=calls)
        order = [call for call in calls.made if call in (('stat', ('descriptor', True)), ('scandir', True))]
        self.assertEqual([('stat', ('descriptor', True)), ('scandir', True)], order)

    def test_the_deadline_is_8_seconds_after_the_start(self):
        folder = self.folder('out')
        for passed, word in ((7.99, None), (8, 'deadline')):
            with self.subTest(passed=passed):
                times = iter([50.0])
                out = []
                donewatch_list.listing([folder], out.append, lambda: next(times, 50.0 + passed), Calls())
                self.assertEqual(word, parsed(b''.join(out), 1)[0].error)

    def test_a_blocked_helper_ends_itself(self):
        """The real alarm in a real process, about 10 s. The caller has SIGALRM blocked and ignored."""
        folder = self.folder('out', names=['DONE-a'])
        code = ('import signal, sys, time\n'
                'sys.path.insert(0, %r)\n'
                'import donewatch_list as helper\n'
                'signal.signal(signal.SIGALRM, signal.SIG_IGN)\n'
                'signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGALRM})\n'
                'real = helper.FILES.scandir\n'
                'def blocked(fd):\n'
                '    sys.stderr.write("blocked")\n'
                '    sys.stderr.flush()\n'
                '    time.sleep(20)\n'  # one system call; without the alarm the helper then gives its answer
                '    return real(fd)\n'
                'helper.FILES.scandir = blocked\n'
                'sys.exit(helper.main(sys.argv[1:]))\n' % str(PROGRAM.parent))
        try:
            done = subprocess.run([sys.executable, '-I', '-B', '-c', code, folder], stdin=subprocess.DEVNULL,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=LIMIT)
        except subprocess.TimeoutExpired:
            self.fail('the helper did not end')
        self.assertEqual((-signal.SIGALRM, b'', b'blocked'), (done.returncode, done.stdout, done.stderr))

    def test_a_refusal_into_a_full_pipe_ends_itself(self):
        """As above, about 10 s for both cases together: nobody reads the pipe, so the one line of the refusal waits for
        ever. The caller has SIGALRM blocked and ignored here too, so the refusal must come after both are put right. In
        the second case the system has the alarm and lacks a flag of the file system.
        """
        code = ('import os, signal, sys\n'
                'sys.path.insert(0, %r)\n'
                'import donewatch_list as helper\n'
                'signal.signal(signal.SIGALRM, signal.SIG_IGN)\n'
                'signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGALRM})\n'
                'if sys.argv[1]:\n'
                '    delattr(os, sys.argv[1])\n'
                'sys.exit(helper.main(sys.argv[2:]))\n' % str(PROGRAM.parent))
        started = {}
        for case, arguments in (('a bad argument', ['', 'relative']), ('a missing flag', ['O_PATH', '/a'])):
            reader, writer = os.pipe()
            self.addCleanup(os.close, reader)
            os.set_blocking(writer, False)
            for size in (4096, 1):
                with contextlib.suppress(BlockingIOError):
                    while True:
                        os.write(writer, b'x' * size)
            os.set_blocking(writer, True)  # the helper shares this setting
            started[case] = subprocess.Popen([sys.executable, '-I', '-B', '-c', code] + arguments, stdout=writer,
                                             stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            os.close(writer)
        ends = {}
        for case, process in started.items():
            try:
                ends[case] = process.wait(donewatch_list.ALARM + 10)
            except subprocess.TimeoutExpired:
                ends[case] = 'it did not end'
                process.kill()
                process.wait()
        self.assertEqual(dict.fromkeys(started, -signal.SIGALRM), ends)


@NEEDS_LINUX
class ProgramTests(Tree):
    def test_it_answers_as_a_program(self):
        folder = self.folder('out', names=['DONE-a'])
        done = self.program(folder, self.base / 'missing')
        self.assertEqual((0, b''), (done.returncode, done.stderr))
        found = parsed(done.stdout, 2)
        self.assertEqual({'DONE-a'}, set(found[0].markers))
        self.assertEqual('ENOENT', found[1].error)

    def test_512_folders_are_accepted(self):
        done = self.program(*[self.folder('out')] * 512)
        self.assertEqual(0, done.returncode, done.stderr)
        self.assertEqual(512, len(parsed(done.stdout, 512)))

    def test_bad_arguments_are_refused_in_one_line(self):
        good = self.folder('out', names=['DONE-a'])
        cases = {'none': [], '513': [good] * 513, 'relative': ['out'], 'dots': [good + '/../out'], 'dot': [good + '/.'],
                 'root': ['/'], 'empty': [''], 'double slash': ['/' + good], 'end slash': [good + '/'],
                 'space': [good + '/a b'], 'newline': [good + '\n'], 'option': ['--help'], 'dashes': ['--', good],
                 'escape': ['/\x1b[2J'], 'not utf-8': [b'/\xff\xfe'], 'long part': ['/' + 'a' * 65],
                 'long path': ['/a' * 257], 'hidden': [good + '/.ssh'], 'second': [good, 'out']}
        for name, arguments in cases.items():
            with self.subTest(case=name):
                done = subprocess.run([sys.executable, '-I', '-B', str(PROGRAM)] + arguments, stdin=subprocess.DEVNULL,
                                      stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=LIMIT)
                self.assertEqual((2, b''), (done.returncode, done.stderr))
                self.assertRegex(done.stdout, rb'\Arefused: [ -~]{1,120}\n\Z')

    @unittest.skipUnless(os.path.exists('/dev/full'), 'needs /dev/full')
    def test_a_refusal_that_cannot_be_written_is_exit_1(self):
        for arguments in ([], ['relative']):
            with self.subTest(arguments=arguments), open('/dev/full', 'wb') as full:
                done = subprocess.run([sys.executable, '-I', '-B', str(PROGRAM)] + arguments, stdin=subprocess.DEVNULL,
                                      stdout=full, stderr=subprocess.PIPE, timeout=LIMIT)
                self.assertEqual((1, b''), (done.returncode, done.stderr))

    def test_a_path_has_the_rule_of_donewatch(self):
        import donewatch
        self.assertEqual((donewatch.SEGMENT.pattern, donewatch.SEGMENT.flags, donewatch.ROOT_MAX_BYTES * 2),
                         (donewatch_list.SEGMENT.pattern, donewatch_list.SEGMENT.flags, donewatch_list.MAX_PATH))
        for thing in (None, 5, b'/a', ['/a'], ('/', 'a')):
            with self.subTest(thing=thing):
                try:
                    answer = donewatch_list.closed_path(thing)
                except Exception as error:  # the failure under test: FAIL, not ERROR
                    answer = repr(error)
                self.assertEqual((False, False), (donewatch.closed_path(thing), answer))
        for path in ('/a', '/a/b.c/d_e-f', '/' + 'a' * 64, '/' + 'a' * 65, '/a' * 256, '/a' * 257, '/', '', 'a', '/a/',
                     '//a', '/a/..', '/.a', '/-a', '/a\n', '/\u00e9', '/a b', '/\udcff'):
            with self.subTest(path=path):
                self.assertEqual(donewatch.closed_path(path), donewatch_list.closed_path(path))

    def test_no_marker_is_opened_and_nothing_is_run_or_written(self):
        """The interpreter's own audit events show every open of the process, by whatever function."""
        folder = self.folder('task', 'out', names=['DONE-a', 'BLOCKED-a.md', 'QUESTION-a', 'other', 'DONE--odd'])
        code = ('import os, sys\n'
                'sys.path.insert(0, %r)\n'
                'import donewatch_list as helper\n'
                'seen = []\n'
                'sys.addaudithook(lambda event, args: seen.append((event, args)))\n'
                'code = helper.main(sys.argv[1:])\n'
                'for event, args in list(seen):\n'
                '    sys.stderr.write("%%s %%r\\n" %% (event, args[0] if event == "open" else None))\n'
                'sys.exit(code)\n' % str(PROGRAM.parent))
        done = subprocess.run([sys.executable, '-I', '-B', '-c', code, folder], stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=LIMIT)
        self.assertEqual(0, done.returncode, done.stderr)
        self.assertEqual({'DONE-a', 'BLOCKED-a.md', 'QUESTION-a'}, set(parsed(done.stdout, 1)[0].markers))
        events = done.stderr.decode('utf-8').splitlines()
        self.assertEqual(['open %r' % part for part in ['/'] + folder[1:].split('/')],
                         [event for event in events if event.startswith('open ')])
        self.assertEqual({'os.scandir'}, {event.split(' ')[0] for event in events
                                          if event.startswith(('os.', 'subprocess.', 'socket.', 'shutil.', 'pty.'))})

    def test_an_output_that_cannot_be_written_is_exit_1(self):
        folder = self.folder('out')
        code = 'import os, sys; os.close(1); os.execv(sys.executable, [sys.executable, "-I", "-B"] + sys.argv[1:])'
        done = subprocess.run([sys.executable, '-I', '-c', code, str(PROGRAM), folder], stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=LIMIT)
        self.assertEqual((1, b'', b''), (done.returncode, done.stdout, done.stderr))

    def test_an_output_that_takes_it_in_pieces_gets_all_of_it(self):
        taken = []

        def write(fd, data):
            taken.append((fd, bytes(data[:3])))
            return len(data[:3])
        with mock.patch.object(donewatch_list.os, 'write', write):
            self.assertIs(True, donewatch_list.write_all(b'refused: x\n'))
        self.assertEqual([(1, b'ref'), (1, b'use'), (1, b'd: '), (1, b'x\n')], taken)

    def test_an_output_that_takes_nothing_is_exit_1(self):
        folder, asked = self.folder('out'), []

        def write(fd, data):
            asked.append(fd)
            if len(asked) > 3:
                raise AssertionError('it asks again and again')
            return 0
        # main() arms the alarm. Here it would end the whole test run 10 seconds later, so it is not the real one.
        with mock.patch.multiple(signal, alarm=mock.DEFAULT, signal=mock.DEFAULT, pthread_sigmask=mock.DEFAULT), \
                mock.patch.object(donewatch_list.os, 'write', write):
            self.assertEqual(1, donewatch_list.main([folder]))
        self.assertEqual([1], asked)

    def test_listing_sets_no_alarm_and_reads_no_argument(self):
        folder, used = self.folder('out', names=['DONE-a']), []

        def note(name):
            return lambda *args, **more: used.append(name)
        with mock.patch.object(signal, 'alarm', note('alarm')), mock.patch.object(signal, 'signal', note('signal')), \
                mock.patch.object(signal, 'pthread_sigmask', note('mask')), \
                mock.patch.object(sys, 'exit', note('exit')), mock.patch.object(sys, 'argv', ['x', '/not/this']):
            self.assertEqual({'DONE-a'}, set(self.look(folder)[0].markers))
        self.assertEqual([], used)


class PlatformTests(unittest.TestCase):
    """These run on EVERY system."""

    def setUp(self):
        needs_program(self)

    def test_the_first_line_is_the_isolated_system_python(self):
        self.assertEqual(b'#!/usr/bin/python3 -I\n', PROGRAM.read_bytes().splitlines(True)[0])

    def test_no_module_level_import_is_posix_only(self):
        files = sorted(Path(__file__).parent.glob('test_donewatch_v2_*.py')) + [PROGRAM]
        self.assertIn(Path(__file__).name, [path.name for path in files])
        for path in files:
            for node in ast.parse(path.read_text(encoding='utf-8')).body:
                for item in ast.walk(node) if not isinstance(node, (ast.FunctionDef, ast.ClassDef)) else ():
                    modules = [alias.name for alias in item.names] if isinstance(item, ast.Import) else \
                        [item.module or ''] if isinstance(item, ast.ImportFrom) else []
                    self.assertFalse({m.split('.')[0] for m in modules} & POSIX_ONLY, (path.name, modules))

    def test_it_imports_where_the_posix_parts_are_absent(self):
        code = ('import os, signal, sys\n'
                'sys.modules["fcntl"] = sys.modules["pwd"] = None\n'
                'for place, names in ((signal, ("alarm", "SIGALRM", "pthread_sigmask")),\n'
                '                     (os, ("O_PATH", "O_DIRECTORY", "O_NOFOLLOW", "O_NONBLOCK"))):\n'
                '    for name in names:\n'
                '        if hasattr(place, name):\n'
                '            delattr(place, name)\n'
                'sys.path.insert(0, %r)\n'
                'import donewatch_list\n'
                'sys.exit(donewatch_list.main(["/a"]))\n' % str(PROGRAM.parent))
        done = subprocess.run([sys.executable, '-I', '-B', '-c', code], stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=LIMIT)
        self.assertEqual((2, b'refused: this system lacks what the look needs\n', b''),
                         (done.returncode, done.stdout, done.stderr))

    @NEEDS_LINUX
    def test_a_system_that_lacks_one_part_is_refused(self):
        code = ('import os, signal, sys\n'
                'delattr(signal if sys.argv[1] in dir(signal) else os, sys.argv[1])\n'
                'sys.path.insert(0, %r)\n'
                'import donewatch_list\n'
                'sys.exit(donewatch_list.main(sys.argv[2:]))\n' % str(PROGRAM.parent))
        for name in ('alarm', 'SIGALRM', 'pthread_sigmask', 'O_PATH', 'O_NOFOLLOW'):
            for arguments in (['/a'], ['relative'], []):
                with self.subTest(lacks=name, arguments=arguments):
                    done = subprocess.run([sys.executable, '-I', '-B', '-c', code, name] + arguments, timeout=LIMIT,
                                          stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                    self.assertEqual((2, b'refused: this system lacks what the look needs\n', b''),
                                     (done.returncode, done.stdout, done.stderr))


class RefusalTests(unittest.TestCase):
    """Every refusal of main(), on a system that is made up: these run everywhere, and no real alarm is set."""
    #: The arguments, what the system lacks, and the line.
    CASES = {'no alarm': (['/a'], 'alarm', b'refused: this system lacks what the look needs\n'),
             'no flag': (['/a'], 'O_PATH', b'refused: this system lacks what the look needs\n'),
             'bad argument': (['a'], None, b'refused: not an absolute plain path: a\n')}
    ARMED = [('signal', 'SIGALRM', 'SIG_DFL'), ('pthread_sigmask', 'SIG_UNBLOCK', {'SIGALRM'}), ('alarm', 10)]

    def setUp(self):
        needs_program(self)

    def refuse(self, arguments, lacks, takes):
        """``(exit code, what was done in its order)``. Each write takes the next number of bytes of ``takes``, or
        raises it."""
        done, takes = [], iter(takes)

        def write(fd, data):
            taken = next(takes, None)
            done.append(('write', fd, bytes(data)))
            if taken is None:
                raise AssertionError('it writes once more: %r' % done)
            if isinstance(taken, Exception):
                raise taken
            return min(taken, len(data))

        def note(name):
            return lambda *args: done.append((name,) + args)
        system = {name: 0 for name in donewatch_list.ANCESTOR_FLAGS + donewatch_list.FOLDER_FLAGS}
        signals = {name: name for name in ('SIGALRM', 'SIG_DFL', 'SIG_UNBLOCK')}
        signals.update((name, note(name)) for name in ('signal', 'pthread_sigmask', 'alarm'))
        for names in (system, signals):
            names.pop(lacks, None)
        with mock.patch.object(donewatch_list, 'os', types.SimpleNamespace(write=write, **system)), \
                mock.patch.object(donewatch_list, 'signal', types.SimpleNamespace(**signals)):
            return donewatch_list.main(arguments), done

    def test_the_alarm_is_set_before_a_refusal_wherever_there_is_one(self):
        flags = set(donewatch_list.ANCESTOR_FLAGS + donewatch_list.FOLDER_FLAGS)
        line = self.CASES['no flag'][2]
        cases = [(arguments, lacks, [], line) for lacks in donewatch_list.ALARM_PARTS for arguments in (['/a'], ['a'])]
        cases += [(arguments, lacks, self.ARMED, line) for lacks in sorted(flags) for arguments in (['/a'], ['a'])]
        cases += [(['a'], None, self.ARMED, self.CASES['bad argument'][2])]
        for arguments, lacks, before, line in cases:
            with self.subTest(arguments=arguments, lacks=lacks):
                self.assertEqual((2, before + [('write', 1, line)]), self.refuse(arguments, lacks, [CAP]))

    def test_a_refusal_is_exit_2_only_if_all_of_it_was_written(self):
        error = OSError(errno.EIO, 'refused')
        for name, (arguments, lacks, line) in self.CASES.items():
            for what, takes, code, left in (
                    ('whole', [CAP], 2, [line]), ('in two parts', [3, CAP], 2, [line, line[3:]]),
                    ('nothing', [0], 1, [line]), ('an error', [error], 1, [line]),
                    ('a part, then an error', [3, error], 1, [line, line[3:]]),
                    ('a part, then nothing', [3, 0], 1, [line, line[3:]])):
                with self.subTest(refusal=name, written=what):
                    ended, done = self.refuse(arguments, lacks, takes)
                    self.assertEqual((code, left), (ended, [step[2] for step in done if step[0] == 'write']))


if __name__ == '__main__':
    unittest.main()
