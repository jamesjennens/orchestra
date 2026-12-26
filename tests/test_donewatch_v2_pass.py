"""Register mode of donewatch (kittrial-wxae, slice S4b): the pass, its judging, its limits, and ``run``.

Every test runs on temporary files, as the calling user. There is no real sudo here, no other user and no lane folder.
Most passes run in simulated time: the real helper's listing() looks at temporary folders in this process, and the
answer comes at the time that the test chose. Nothing sleeps there.
"""
import collections
import contextlib
import errno
import io
import itertools
import json
import os
import random
import re
import shutil
import signal
import stat
import sys
import tempfile
import threading
import time
import types
import unittest
from pathlib import Path
from unittest import mock

KIT = Path(__file__).resolve().parents[1]
HELPER = KIT / 'tools' / 'donewatch' / 'donewatch_list.py'
sys.path.insert(0, str(KIT / 'tools' / 'donewatch'))
try:
    import donewatch
    import donewatch_list
except ImportError:
    donewatch = donewatch_list = None

NEEDS_LINUX = unittest.skipUnless(sys.platform.startswith('linux'), 'register mode needs Linux')
NOW = 1790000000  # the wall clock of a test, at its start
HOUR = 3600
STEPS = ('write', 'fsync', 'replace', 'ftruncate', 'unlink')
EVENTS, STATE, BEAT, LOG = ('donewatch.events.jsonl', 'donewatch.v2.state.json', 'donewatch.heartbeat.json',
                            'donewatch.log')
FIRST_LINE = 'not watched by this version: panes, idle lanes, loops, re-arms'
LIMIT = 60


class End(BaseException):
    """Ends the endless loop of ``run`` in a test."""


class Said:
    """A program in simulated time that says all of its output at its end."""

    def __init__(self, world, user, seconds, output=b'', code=0):
        self.world, self.user, self.end, self.code = world, user, world.mono + seconds, code
        self.chunks, self.closed = [output[at:at + 65536] for at in range(0, len(output), 65536)], False

    def begin(self):
        pass

    def has_output(self):
        return self.world.mono >= self.end

    def read(self):
        return self.chunks.pop(0) if self.chunks else b''

    def close(self):
        self.closed = True

    def kill(self):
        self.end = min(self.end, self.world.mono)

    def poll(self):
        return self.code if self.world.mono >= self.end else None


class Rig:
    """Lane folders, a register over them, and a Patrol with simulated clocks.

    ``answers`` is {user: a function of the world, the user and the folders that gives a Said}, for a lane that does not
    simply answer with what is there.
    """
    ME = 'pmuser'

    def __init__(self, test, *lines, users=3, home=None, **document):
        self.test, self.base = test, home or Path(os.path.realpath(tempfile.mkdtemp(prefix='dw')))
        if not home:
            test.addCleanup(self.clean)
        self.home, self.now, self.mono = self.base / 'pm', NOW, 5000.0
        self.home.mkdir(mode=0o700)
        self.users = {'lane%d' % n: [str(self.base / ('lane%d' % n))] for n in range(1, users + 1)}
        for (root,) in self.users.values():
            Path(root).mkdir()
        self.register, self.document = self.home / 'register.txt', dict({'users': self.users}, **document)
        self.document['register'] = str(self.register)
        self.write(self.home / 'donewatch.json', json.dumps(self.document))
        self.set(*(lines or ('t1',)))
        self.answers, self.calls, self.most, self.said, self.programs = {}, [], 0, [], []
        self.config = str(self.home / 'donewatch.json')
        self.check_alone = lambda: None  # main() sets ``alone``, and the suite may have other threads
        self.restart()

    def clean(self):
        for folder, names, _ in os.walk(self.base):
            for name in names:
                if not os.path.islink(os.path.join(folder, name)):
                    os.chmod(os.path.join(folder, name), 0o700)
        shutil.rmtree(self.base, True)

    @staticmethod
    def write(path, text):
        path.write_text(text)
        path.chmod(0o600)

    # The register and the lanes' folders. A task is 'lane2/t1', or 't1' for that of lane1.

    def folder(self, task, tail='out'):
        user, _, name = ('' if '/' in task else 'lane1/').__add__(task).partition('/')
        return self.base / user / name / tail if tail else self.base / user / name

    def line(self, task, tag=None, tail='out'):
        user, _, name = ('' if '/' in task else 'lane1/').__add__(task).partition('/')
        return '%s %s %s' % (user, self.folder(task, tail), tag or name)

    def set(self, *tasks):
        """What the register holds from now on: tasks, or whole lines."""
        self.write(self.register, ''.join((one if ' ' in one else self.line(one)) + '\n' for one in tasks))

    def make(self, *tasks, tail='out'):
        for task in tasks or ('t1',):
            self.folder(task, tail).mkdir(parents=True, exist_ok=True)

    def put(self, name, text='', task='t1', tail='out'):
        path = self.folder(task, tail) / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        return path

    def replace(self, name, text='', **where):
        """Write it anew, as another file. The old one stays under a name of no meaning, so the inode is another."""
        path = self.folder(where.get('task', 't1'), where.get('tail', 'out')) / name
        path.rename(path.parent / ('old%d' % len(list(path.parent.iterdir()))))
        return self.put(name, text, **where)

    # The program.

    def restart(self):
        """A new ``run``, which knows only what is in the files. Its passes are made by pass_()."""
        self.watcher = donewatch.Watcher(self.config, clock=lambda: self.now, monotonic=lambda: self.mono,
                                         out=self.said.append, own_user=self.ME)
        self.batch = donewatch.Batch(str(self.home), self.launch, self.ready, lambda: self.mono)
        self.patrol = donewatch.Patrol(self.watcher, 60, sleep=self.sleep, batch=self.batch)
        self.started = False

    def start(self):
        self.started = True
        return self.patrol.start()

    def sleep(self, seconds):
        self.pass_time(seconds)

    def pass_time(self, seconds):
        self.mono += seconds
        self.now += seconds

    def launch(self, argv, before, record):
        user, folders = argv[3], argv[6:]
        self.calls.append((user, self.mono, folders))
        answer = self.answers.get(user, Rig.listed)
        self.programs = [one for one in self.programs if not one.closed] + [answer(self, user, folders)]
        self.most = max(self.most, len(self.programs))
        return self.programs[-1]

    def listed(self, user, folders, seconds=0.1):
        out = []
        donewatch_list.listing(folders, out.append, lambda: 0, donewatch_list.FILES)
        return Said(self, user, seconds, b''.join(out))

    def hanging(self, user, folders):
        return Said(self, user, 1e9)

    def ready(self, programs, seconds):
        found = [one for one in programs if one.has_output()]
        if not found:
            ends = [one.end for one in programs if one.end > self.mono]
            self.pass_time(min([max(seconds, 1e-6)] + [end - self.mono for end in ends]))
        return [one for one in programs if one.has_output()]

    def pass_(self, after=60):
        """One pass, ``after`` seconds later. Returns its events."""
        if not self.started:
            self.start()
        self.pass_time(after)
        had = len(self.events())
        completed = self.patrol.run_pass()
        self.test.assertTrue(completed, self.said[-1:])
        return self.events()[had:]

    def passes(self, count, after=60):
        return [event for _ in range(count) for event in self.pass_(after)]

    def main(self, *args):
        """The command line, over the simulated clocks and the Batch of this rig."""
        real, out, err = donewatch.Watcher, io.StringIO(), io.StringIO()

        def watcher(path):
            return real(path, clock=lambda: self.now, monotonic=lambda: self.mono, own_user=self.ME)
        with mock.patch.object(donewatch, 'Watcher', watcher), \
                mock.patch.object(donewatch, 'Batch', lambda home: self.batch), \
                mock.patch.object(donewatch, 'check_alone', self.check_alone), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                code = donewatch.main(['--config', self.config] + list(args))
            except SystemExit as error:
                code = 'usage %s' % error.code
            except Exception as error:
                raise AssertionError('main %r crashed: %r' % (args[:1], error))
        return code, out.getvalue(), err.getvalue()

    # What it left.

    def events(self):
        path = self.home / EVENTS
        if not path.exists():
            return []
        lines = path.read_bytes().split(b'\n')
        assert lines[-1] == b'', 'a torn line is left'
        return [json.loads(line) for line in lines[1:-1]]

    def state(self):
        return json.loads((self.home / STATE).read_text())

    def beat(self):
        return json.loads((self.home / BEAT).read_text())

    def id(self, task='t1', **more):
        user, folder, tag = self.line(task, **more).split()
        return donewatch.line_id(donewatch.Line(user, folder, tag, 'register', 1))


def brief(events):
    """``[(kind, file name or folder, change or reason)]``."""
    return [(event['kind'], os.path.basename(event['path'] or ''),
             event['evidence'].get('change') or ''.join(event['cannot_check']) or event['evidence'].get('state'))
            for event in events]


def of_kind(events, *kinds):
    return [event for event in events if event['kind'] in kinds]


def reasons(events):
    return [reason for event in events for reason in event['cannot_check']]


def stamped(at):
    return time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(at))


@NEEDS_LINUX
class Case(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(donewatch, 'tools/donewatch/donewatch.py is absent')
        for name in ('Patrol', 'Heartbeat', 'within_budgets', 'own_listing'):
            self.assertTrue(hasattr(donewatch, name), 'donewatch has no %s' % name)
        self.change('helper_fault', lambda: None)

    def change(self, name, value, thing=None):
        patched = mock.patch.object(thing or donewatch, name, value)
        patched.start()
        self.addCleanup(patched.stop)

    def rig(self, *lines, **more):
        return Rig(self, *lines, **more)


    @contextlib.contextmanager
    def before_record(self, action):
        """``action`` happens once: after a pass has judged, and before it holds the events lock to write."""
        real, left = donewatch.Ledger.record, [action]

        def record(*args, **more):
            if left:
                left.pop()()
            return real(*args, **more)
        with mock.patch.object(donewatch.Ledger, 'record', record):
            yield
        self.assertEqual([], left, 'the pass did not come to its record')

    def removing(self, rig, *names):
        return self.before_record(lambda: [self.assertEqual(0, rig.main('remove', name)[0]) for name in names])


class MarkerTests(Case):
    def test_a_marker_is_an_event_within_120_seconds(self):
        """M1. The bound is 60 seconds to the next pass and 55 for the pass; here the lanes take what they may."""
        rig = self.rig('t1', 'lane2/t1')
        rig.make('t1', 'lane2/t1')
        rig.answers['lane2'] = Rig.hanging
        rig.pass_()
        rig.answers['lane1'] = lambda rig, user, folders: rig.listed(user, folders, 14)
        due = rig.mono + 60 - (rig.now - rig.beat()['pass_started'])
        path, written = rig.put('DONE-t1', '12345'), rig.mono
        rig.pass_(due - rig.mono)
        found = [event for event in rig.events() if event['kind'] == 'MARKER']
        self.assertEqual([('MARKER', 'DONE-t1', 'new')], brief(found))
        self.assertLessEqual(rig.mono - written, 120)
        info = os.stat(path)
        self.assertEqual({'line': rig.id(), 'state': 'DONE', 'change': 'new', 'terminal': True, 'tag_match': True,
                          'inode': info.st_ino, 'mtime_ns': info.st_mtime_ns, 'size': 5}, found[0]['evidence'])
        self.assertEqual(('lane1', 't1', str(path)), tuple(found[0][name] for name in ('lane', 'task', 'path')))

    def test_every_family_is_reported_and_nothing_twice(self):
        rig = self.rig()
        rig.make()
        self.assertEqual([], rig.passes(2))
        for name in ('BLOCKED-t1.md', 'QUESTION-t1.md', 'QUESTIONS-t1-2.md', 'DONE-t1', 'REPORT-t1.md', 'DONE_t1'):
            rig.put(name)
        events = rig.pass_()
        self.assertEqual({'BLOCKED-t1.md': 'BLOCKED', 'QUESTION-t1.md': 'QUESTION', 'QUESTIONS-t1-2.md': 'QUESTION',
                          'DONE-t1': 'DONE'}, {os.path.basename(event['path']): event['evidence']['state']
                                               for event in events})
        self.assertEqual([], rig.passes(3))
        rig.restart()
        self.assertEqual([], rig.passes(3))

    def test_a_marker_rewritten_at_a_seen_path_fires_again(self):
        rig = self.rig()
        rig.make()
        rig.pass_()
        rig.put('QUESTION-t1.md', 'one')
        self.assertEqual(['new'], [event['evidence']['change'] for event in rig.pass_()])
        rig.replace('QUESTION-t1.md', 'two')
        events = rig.pass_()
        self.assertEqual([('MARKER', 'QUESTION-t1.md', 'modified')], brief(events))
        self.assertTrue(events[0]['evidence']['terminal'])
        path = rig.folder('t1') / 'QUESTION-t1.md'
        os.utime(path, ns=(1, 10 ** 18))  # the time alone
        self.assertEqual(['modified'], [event['evidence']['change'] for event in rig.pass_()])

    def test_what_was_there_at_the_start(self):
        """A DONE counts at once. A QUESTION may be of an earlier round: it is no end until it changes."""
        rig = self.rig()
        rig.put('DONE-t1')
        rig.put('QUESTION-t1.md')
        events = {os.path.basename(event['path']): event['evidence'] for event in rig.pass_()}
        self.assertEqual({'DONE-t1': ('present-at-start', True), 'QUESTION-t1.md': ('present-at-start', False)},
                         {name: (one['change'], one['terminal']) for name, one in events.items()})
        rig.replace('QUESTION-t1.md', 'again')
        self.assertEqual([('modified', True)], [(event['evidence']['change'], event['evidence']['terminal'])
                                                for event in rig.pass_()])

    def test_a_folder_made_after_its_line_holds_new_markers(self):
        rig = self.rig()
        rig.make(tail='')
        rig.pass_()
        rig.make()
        rig.pass_()
        rig.put('QUESTION-t1.md')
        self.assertEqual([('new', True)], [(event['evidence']['change'], event['evidence']['terminal'])
                                           for event in rig.pass_()])

    def test_a_marker_that_is_written_with_its_folder_is_new(self):
        """The folder was missing at one look, and holds the marker at the next one. A question must end a wait then."""
        names = ('QUESTION-t1.md', 'BLOCKED-t1.md', 'DONE-t1')
        for name, tail, restart in itertools.product(names, ('out', 'work/out'), (False, True)):
            with self.subTest(name=name, tail=tail, restart=restart):
                rig = self.rig()
                rig.make(tail='')
                self.assertEqual([], rig.pass_())
                rig.put(name, tail=tail)
                if restart:
                    rig.restart()
                kind = 'MARKER' if tail == 'out' else 'DONE-IN-WRONG-FOLDER'
                self.assertEqual([(kind, 'new', True)], [
                    (event['kind'], event['evidence']['change'], event['evidence']['terminal'])
                    for event in rig.pass_()])

    def test_a_look_that_failed_or_was_cut_short_is_no_look(self):
        for word in ('deadline', 'output-full', 'EACCES', 'LINK', 'EIO'):
            with self.subTest(word=word):
                rig = self.rig()
                rig.answers['lane1'] = lambda rig, user, folders: Said(
                    rig, user, 1, ('E 0 %s\nE 1 ENOENT\nEND 2\n' % word).encode())
                rig.pass_()
                rig.answers.clear()
                rig.put('QUESTION-t1.md')
                self.assertEqual([('present-at-start', False)], [
                    (event['evidence']['change'], event['evidence']['terminal'])
                    for event in of_kind(rig.pass_(), 'MARKER')])

    def test_the_markers_of_a_folder_that_went_are_gone_with_it(self):
        rig = self.rig()
        rig.put('DONE-t1')
        rig.pass_()
        rig.folder('t1').rename(rig.base / 'away')
        self.assertEqual([('MARKER', 'DONE-t1', 'removed')], brief(rig.pass_()))
        self.assertEqual([], rig.passes(2))
        (rig.base / 'away').rename(rig.folder('t1'))
        self.assertEqual([('MARKER', 'DONE-t1', 'new')], brief(rig.pass_()))

    def test_a_question_of_the_start_that_goes_and_comes_back_at_once_is_new(self):
        rig = self.rig()
        path = rig.put('QUESTION-t1.md')
        rig.pass_()
        away = path.rename(path.parent / 'away')
        self.assertEqual(['removed'], [event['evidence']['change'] for event in rig.pass_()])
        away.rename(path)
        self.assertEqual([('new', True)], [(event['evidence']['change'], event['evidence']['terminal'])
                                           for event in rig.pass_()])

    def test_a_marker_that_goes_and_comes_back(self):
        rig = self.rig()
        path = rig.put('BLOCKED-t1.md')
        rig.pass_()
        away = path.rename(path.parent / 'away')
        events = rig.pass_()
        self.assertEqual([('MARKER', 'BLOCKED-t1.md', 'removed')], brief(events))
        self.assertFalse(events[0]['evidence']['terminal'])
        self.assertEqual([], rig.pass_())
        away.rename(path)
        self.assertEqual([('MARKER', 'BLOCKED-t1.md', 'new')], brief(rig.pass_()))

    def test_nothing_is_removed_while_the_folder_was_not_listed_whole(self):
        rig = self.rig()
        path = rig.put('DONE-t1')
        rig.pass_()
        path.unlink()
        for number in range(1030):
            (path.parent / ('n%04d' % number)).touch()
        events = rig.pass_()
        self.assertEqual(['too-many-entries'], reasons(events))
        self.assertEqual([], of_kind(events, 'MARKER'))

    def test_a_marker_only_in_a_fallback_folder(self):
        """M2, DONE-IN-WRONG-FOLDER."""
        rig = self.rig()
        rig.make()
        rig.make(tail='work/out')
        rig.pass_()
        rig.put('DONE-t1', tail='work/out')
        events = rig.pass_()
        self.assertEqual([('DONE-IN-WRONG-FOLDER', 'DONE-t1', 'new')], brief(events))
        self.assertEqual(str(rig.folder('t1', 'work/out') / 'DONE-t1'), events[0]['path'])
        rig.put('DONE-t1')
        self.assertEqual([('MARKER', 'DONE-t1', 'new')], brief(rig.pass_()))
        rig.replace('DONE-t1', 'x', tail='work/out')
        self.assertEqual([('MARKER', 'DONE-t1', 'modified')], brief(rig.pass_()))

    def test_a_fallback_beside_a_folder_that_could_not_be_seen_is_a_plain_marker(self):
        rig = self.rig()
        rig.make()
        rig.make(tail='work/out')
        rig.pass_()
        rig.put('DONE-t1', tail='work/out')
        rig.folder('t1').rename(rig.base / 'elsewhere')
        rig.folder('t1').symlink_to(rig.base / 'elsewhere')
        events = rig.pass_()
        self.assertEqual([('CANNOT-CHECK', 'out', 'symlink'), ('MARKER', 'DONE-t1', 'new')], sorted(brief(events)))

    def test_a_fallback_beside_a_folder_that_was_not_read_to_its_end_is_a_plain_marker(self):
        rig = self.rig()
        rig.make()
        rig.make(tail='work/out')
        rig.pass_()
        for number in range(1030):
            (rig.folder('t1') / ('n%04d' % number)).touch()
        rig.put('DONE-t1', tail='work/out')
        self.assertEqual([('CANNOT-CHECK', 'out', 'too-many-entries'), ('MARKER', 'DONE-t1', 'new')],
                         sorted(brief(rig.pass_())))

    def test_a_marker_that_is_a_link_is_cannot_check_and_ends_no_wait(self):
        """MC1a."""
        rig = self.rig()
        rig.make()
        rig.pass_()
        rig.put('real')
        (rig.folder('t1') / 'DONE-t1').symlink_to('real')
        (rig.folder('t1') / 'BLOCKED-t1.md').mkdir()
        events = rig.pass_()
        self.assertEqual([('CANNOT-CHECK', 'BLOCKED-t1.md', 'not-regular'), ('CANNOT-CHECK', 'DONE-t1', 'symlink')],
                         sorted(brief(events)))
        self.assertIsNone(rig.state()['lines'][rig.id()]['newest'])

    def test_a_name_that_turns_into_a_link_is_not_removed(self):
        rig = self.rig()
        path = rig.put('DONE-t1')
        rig.pass_()
        path.rename(path.parent / 'real')
        path.symlink_to('real')
        self.assertEqual([('CANNOT-CHECK', 'DONE-t1', 'symlink')], brief(rig.pass_()))

    def test_an_inode_of_64_bits_is_given_as_a_string(self):
        rig = self.rig()
        path = str(rig.folder('t1'))
        rig.answers['lane1'] = lambda rig, user, folders: Said(
            rig, user, 1, ('F 0 41c0 1 5 7 1 0 whole\nM 0 81a4 %d 7 0 DONE-t1\nE 1 ENOENT\nEND 2\n'
                           % (2 ** 64 - 1)).encode())
        events = of_kind(rig.pass_(), 'MARKER')
        self.assertEqual([(path + '/DONE-t1', str(2 ** 64 - 1))], [(event['path'], event['evidence']['inode'])
                                                                   for event in events])
        self.assertEqual([], of_kind(rig.passes(2), 'MARKER'))

    def test_no_event_holds_marker_content(self):
        """M12n: the word stands in every marker, and nowhere else."""
        rig = self.rig('t1', 'lane2/t1')
        rig.put('DONE-t1', 'canarycanary\n')
        rig.put('QUESTION-t1.md', 'canarycanary\n', task='lane2/t1')
        rig.pass_()
        rig.replace('QUESTION-t1.md', 'canarycanary again\n', task='lane2/t1')
        self.assertEqual(1, len(rig.pass_()))
        for path in rig.home.iterdir():
            self.assertNotIn(b'canary', path.read_bytes(), path.name)
        self.assertNotIn('canary', '\n'.join(rig.said))


class SharedFolderTests(Case):
    """Point 14: each marker goes to the line that line_of() gives, and to no other."""

    def shared(self, *tags):
        rig = self.rig()
        rig.set(*(rig.line('t1', tag=tag) for tag in tags))
        return rig

    def test_each_marker_is_one_event_for_one_line(self):
        rig = self.shared('k1', 'k1-b', 'k2')
        rig.make()
        rig.pass_()
        for name in ('DONE-k1', 'DONE-k1-b', 'QUESTION-k1-b-2.md', 'DONE-k2', 'DONE-other'):
            rig.put(name)
        events = rig.pass_()
        self.assertEqual({'DONE-k1': ('k1', True), 'DONE-k1-b': ('k1-b', True), 'QUESTION-k1-b-2.md': ('k1-b', True),
                          'DONE-k2': ('k2', True), 'DONE-other': ('k2', False)},
                         {os.path.basename(event['path']): (event['task'], event['evidence']['tag_match'])
                          for event in events})
        self.assertEqual(5, len(events))
        self.assertEqual([], rig.passes(2))

    def test_a_marker_of_a_line_that_goes_is_no_news_for_the_other(self):
        rig = self.shared('k1', 'k1-b')
        rig.make()
        rig.pass_()
        rig.put('DONE-k1-b')
        self.assertEqual(['k1-b'], [event['task'] for event in rig.pass_()])
        self.assertEqual(0, rig.main('remove', rig.id(tag='k1-b'))[0])
        self.assertEqual(['WATCH-REMOVED'], [event['kind'] for event in rig.events()[-1:]])
        self.assertEqual([], rig.passes(2))
        rig.replace('DONE-k1-b', 'later')
        self.assertEqual([('MARKER', 'DONE-k1-b', 'new')], brief(rig.pass_()))

    def test_a_newer_line_takes_its_markers_over_once(self):
        rig = self.shared('k1')
        rig.put('DONE-k1-b')
        self.assertEqual(['k1'], [event['task'] for event in rig.pass_()])
        rig.set(rig.line('t1', tag='k1'), rig.line('t1', tag='k1-b'))
        events = rig.pass_()
        self.assertEqual([('k1-b', 'present-at-start')], [(event['task'], event['evidence']['change'])
                                                         for event in events])
        self.assertEqual([], rig.passes(2))
        (rig.folder('t1') / 'DONE-k1-b').rename(rig.folder('t1') / 'gone')
        self.assertEqual([('k1-b', 'removed')], [(event['task'], event['evidence']['change'])
                                                for event in rig.pass_()])

    def test_a_marker_whose_line_is_removed_before_the_record_is_told_to_the_other(self):
        for restart in (False, True):
            with self.subTest(restart=restart):
                rig = self.shared('k1', 'k2')
                rig.make()
                rig.pass_()
                rig.put('QUESTION-other.md')
                with self.removing(rig, rig.id(tag='k2')):
                    self.assertEqual(['WATCH-REMOVED'], [event['kind'] for event in rig.pass_()])
                if restart:
                    rig.restart()
                self.assertEqual([('MARKER', 'k1', 'new', True)], [
                    (event['kind'], event['task'], event['evidence']['change'], event['evidence']['terminal'])
                    for event in rig.passes(3)])

    def test_a_line_that_takes_a_marker_over_and_is_removed_before_the_record_leaves_it_told(self):
        rig = self.shared('k1')
        rig.put('DONE-k1-b')
        self.assertEqual(['k1'], [event['task'] for event in rig.pass_()])
        rig.set(rig.line('t1', tag='k1'), rig.line('t1', tag='k1-b'))
        with self.removing(rig, rig.id(tag='k1-b')):
            self.assertEqual(['WATCH-REMOVED'], [event['kind'] for event in rig.pass_()])
        self.assertEqual([], rig.passes(3))

    def test_a_marker_that_was_told_is_no_news_for_a_line_that_came_later(self):
        rig = self.shared('k1-b')
        rig.make()
        rig.pass_()
        rig.put('DONE-k1-b')
        self.assertEqual(['k1-b'], [event['task'] for event in rig.pass_()])
        rig.set(rig.line('t1', tag='k1-b'), rig.line('t1', tag='k1'))
        self.assertEqual([], rig.passes(2))
        self.assertEqual(0, rig.main('remove', rig.id(tag='k1-b'))[0])
        self.assertEqual([], of_kind(rig.passes(2), 'MARKER'))

    def test_a_marker_that_went_and_comes_back_is_new_for_the_line_that_is_left(self):
        """What the other lines know of a marker goes when it goes."""
        rig = self.shared('k1', 'k1-b')
        rig.make()
        rig.pass_()
        path = rig.put('DONE-k1-b')
        rig.pass_()
        away = path.rename(rig.base / 'away')
        self.assertEqual([('k1-b', 'removed')], [(event['task'], event['evidence']['change'])
                                                 for event in rig.pass_()])
        self.assertEqual(0, rig.main('remove', rig.id(tag='k1-b'))[0])
        away.rename(path)
        self.assertEqual([('k1', 'new')], [(event['task'], event['evidence']['change'])
                                           for event in of_kind(rig.passes(2), 'MARKER')])

    def test_a_marker_that_was_taken_over_belongs_to_the_older_line_no_more(self):
        rig = self.shared('k1')
        rig.put('DONE-k1-b')
        rig.pass_()
        rig.set(rig.line('t1', tag='k1'), rig.line('t1', tag='k1-b'))
        self.assertEqual(['k1-b'], [event['task'] for event in rig.pass_()])
        self.assertEqual(0, rig.main('remove', rig.id(tag='k1-b'))[0])
        self.assertEqual([], of_kind(rig.passes(2), 'MARKER'))
        rig.replace('DONE-k1-b', 'later')
        self.assertEqual([('k1', 'new')], [(event['task'], event['evidence']['change']) for event in rig.pass_()])

    def test_a_folder_that_fails_is_one_event_for_all_of_its_lines(self):
        rig = self.shared('k1', 'k2')
        rig.make(tail='')
        rig.folder('t1').symlink_to(rig.base)
        self.assertEqual(['symlink'], reasons(rig.pass_()))


class CannotCheckTests(Case):
    def test_an_absent_work_out_is_silent(self):
        """M9b."""
        rig = self.rig()
        rig.make()
        self.assertEqual([], rig.passes(40))

    def test_an_absent_declared_folder_is_said_once_after_ten_minutes(self):
        rig = self.rig()
        rig.make(tail='')
        self.assertEqual([], rig.passes(10))
        events = rig.passes(130)
        self.assertEqual([('CANNOT-CHECK', 'out', 'parent-missing')], brief(events))
        rig.make()
        self.assertEqual([], rig.pass_())
        rig.folder('t1').rmdir()
        self.assertEqual([], rig.passes(9))
        self.assertEqual(['parent-missing'], reasons(rig.passes(8)))

    def test_a_program_that_restarts_often_says_that_it_is_missing_too(self):
        rig, found = self.rig(), []
        for _ in range(15):
            rig.restart()
            found += rig.pass_()
        self.assertEqual(['parent-missing'], reasons(found))

    def test_a_clock_that_jumps_ahead_makes_no_missing_folder_old(self):
        """In this process the monotonic clock says how old a line is, also of one that an earlier ``run`` saw first."""
        for restart in (False, True):
            with self.subTest(restart=restart):
                rig = self.rig()
                rig.pass_()
                if restart:
                    rig.restart()
                    rig.pass_()
                rig.now += 5 * HOUR
                self.assertEqual([], rig.pass_())
                rig.set('t1', 't2')
                self.assertEqual([], rig.pass_())
                rig.now += 5 * HOUR
                self.assertEqual([], rig.passes(5))
                self.assertEqual(['t1', 't2'], [event['task'] for event in rig.passes(5)])
                self.assertEqual([], rig.passes(20))

    def test_a_line_that_was_dropped_and_written_again_is_young(self):
        rig = self.rig()
        rig.make()
        rig.passes(12)
        self.assertEqual(0, rig.main('remove', rig.id())[0])
        rig.pass_()
        rig.folder('t1').rmdir()
        rig.set('t1', 't1')
        self.assertEqual([], rig.passes(9))
        self.assertEqual(['parent-missing'], reasons(rig.passes(3)))

    def test_a_missing_folder_that_is_not_looked_at_for_once_is_not_said_again(self):
        for word in ('deadline', 'output-full'):
            with self.subTest(word=word):
                rig = self.rig()
                self.assertEqual(['parent-missing'], reasons(rig.passes(12)))
                rig.answers['lane1'] = lambda rig, user, folders: Said(
                    rig, user, 1, ('E 0 %s\nE 1 %s\nEND 2\n' % (word, word)).encode())
                self.assertEqual([word], reasons(rig.pass_()))
                rig.answers.clear()
                self.assertEqual([], reasons(rig.passes(15)))

    def test_a_line_that_is_removed_during_a_pass_gets_no_event_of_any_kind(self):
        def missing(rig):
            rig.passes(10)

        def link(rig):
            rig.make(tail='')
            rig.folder('t1').symlink_to(rig.base)

        def crowded(rig):
            for number in range(1030):
                rig.put('n%04d' % number)

        def changed(rig):
            rig.make()
            rig.pass_()
            rig.put('review.md')
            os.utime(rig.folder('t1'), ns=(1, 10 ** 18))
            rig.passes(15)

        def deep(rig):
            rig.set('lane1 %s/a/b/c t1' % rig.base.joinpath('lane1'))
            rig.base.joinpath('lane1/a/b/c').mkdir(parents=True)

        def hanging(rig):
            rig.answers['lane1'] = Rig.hanging

        def cut(rig):
            rig.answers['lane1'] = lambda rig, user, folders: Said(rig, user, 1, b'E 0 deadline\nE 1 deadline\nEND 2\n')
        cases = (('parent-missing', missing), ('symlink', link), ('too-many-entries', crowded), ('too-deep', deep),
                 ('bad-name', lambda rig: rig.put('DONE- x')), ('call-timeout', hanging), ('deadline', cut),
                 ('not-regular', lambda rig: rig.make(tail='out/DONE-t1')), ('OUT-FOLDER-CHANGED', changed))
        for what, prepare in cases:
            for remove in (False, True):
                with self.subTest(what=what, remove=remove):
                    rig = self.rig()
                    prepare(rig)
                    name = donewatch.line_id(donewatch.Line(*rig.register.read_text().split(), 'register', 1))
                    with self.removing(rig, name) if remove else contextlib.nullcontext():
                        events = rig.passes(1 if remove else 2)
                    found = {what for event in events for what in event['cannot_check'] or [event['kind']]}
                    self.assertEqual({'WATCH-REMOVED'} if remove else {what}, found - {'SLOW-PASS'})

    def test_the_calls_that_the_fallback_leaves_out_are_no_event_of_a_removed_line(self):
        self.change('helper_fault', lambda: ('absent', '/usr/local'))
        self.change('CEILINGS', dict(donewatch.CEILINGS, markers=1))
        rig = self.rig()
        with self.removing(rig, rig.id()):
            self.assertEqual(['GLOB-UNAVAILABLE', 'WATCH-REMOVED'], sorted(event['kind'] for event in rig.pass_()))

    def test_what_is_of_another_line_too_or_of_none_is_written(self):
        rig = self.rig()
        rig.make(tail='')
        rig.folder('t1').symlink_to(rig.base)
        rig.set(rig.line('t1', tag='k1'), rig.line('t1', tag='k2'), 'lane1 relative t9')
        with self.removing(rig, rig.id(tag='k1')):
            events = rig.pass_()
        self.assertEqual({'WATCH-REMOVED', 'CANNOT-CHECK', 'REGISTER-REFUSED'}, {event['kind'] for event in events})
        self.assertEqual(['symlink'], reasons(events))

    def test_what_names_a_removed_line_is_said_of_the_next_one(self):
        rig = self.rig()
        rig.set(rig.line('t1', tag='k1'), rig.line('t1', tag='k2'))
        rig.passes(10)
        with self.removing(rig, rig.id(tag='k1')):
            self.assertEqual(['WATCH-REMOVED'], [event['kind'] for event in rig.pass_()])
        self.assertEqual([('parent-missing', 'k2')], [(*event['cannot_check'], event['task'])
                                                      for event in rig.passes(12)])

    @unittest.skipIf(hasattr(os, 'getuid') and os.getuid() == 0, 'root may look anywhere')
    def test_a_folder_that_may_not_be_read(self):
        """M9: a lane's folder that the watcher cannot see is said with its path and its reason."""
        rig = self.rig('t1', 't2')
        rig.make('t1', 't2')
        os.chmod(rig.folder('t1'), 0)
        events = rig.pass_()
        self.assertEqual([('CANNOT-CHECK', 'no-permission', str(rig.folder('t1')))],
                         [(event['kind'], *event['cannot_check'], event['path']) for event in events])
        self.assertEqual([], rig.passes(58))
        self.assertEqual(['no-permission'], reasons(rig.passes(3)))
        os.chmod(rig.folder('t1'), 0o700)
        rig.passes(61)
        self.assertEqual({}, rig.state()['conditions'])

    def test_a_call_that_fails_is_one_event_with_five_folders(self):
        rig = self.rig(*['t%d' % number for number in range(9)])
        for reason, answer in (('call-timeout', Rig.hanging),
                               ('route-failed', lambda rig, user, folders: Said(rig, user, 1, b'', 1)),
                               ('bad-output', lambda rig, user, folders: Said(rig, user, 1, b'canary\n', 0))):
            with self.subTest(reason=reason):
                rig.answers['lane1'] = answer
                events = [event for event in rig.pass_() if event['kind'] == 'CANNOT-CHECK']
                self.assertEqual([reason], reasons(events))
                evidence = events[0]['evidence']
                self.assertEqual(18, evidence['folders'])
                self.assertEqual(['folder_%d' % n for n in range(1, 6)],
                                 sorted(name for name in evidence if name.startswith('folder_')))
                self.assertNotIn('canary', json.dumps(events))
                self.assertEqual([], [event for event in rig.pass_(1) if event['kind'] == 'CANNOT-CHECK'])

    def test_what_fails_for_one_lane_hides_nothing_of_the_others(self):
        rig = self.rig('t1', 'lane2/t1', 'lane3/t1')
        rig.answers.update(lane1=Rig.hanging, lane3=lambda rig, user, folders: Said(rig, user, 1, b'?', 0))
        rig.put('DONE-t1', task='lane2/t1')
        self.assertEqual({('CANNOT-CHECK', 'lane1'), ('MARKER', 'lane2'), ('CANNOT-CHECK', 'lane3')},
                         {(event['kind'], event['lane']) for event in rig.pass_()} - {('SLOW-PASS', None)})

    def test_odd_names_are_one_bad_name_per_folder(self):
        """M-05g."""
        rig = self.rig()
        rig.make()
        for name in ('DONE- x', 'QUESTION-\x1b[31m', 'BLOCKED-é', 'DONE-t1'):
            rig.put(name)
        events = rig.pass_()
        self.assertEqual([('CANNOT-CHECK', 'out', 'bad-name'), ('MARKER', 'DONE-t1', 'present-at-start')],
                         sorted(brief(events)))
        self.assertEqual([3], [event['evidence']['names'] for event in events if event['kind'] == 'CANNOT-CHECK'])
        self.assertEqual([], rig.passes(5))

    def test_a_fallback_that_lies_too_deep_is_said_once(self):
        rig = self.rig()
        rig.set('lane1 %s/a/b/c abc' % rig.base.joinpath('lane1'))
        rig.base.joinpath('lane1/a/b/c').mkdir(parents=True)
        self.assertEqual({'too-deep'}, set(reasons(rig.pass_())))
        self.assertEqual([], rig.passes(130))

    def test_an_unsafe_helper_is_not_run_and_glob_unavailable_is_said(self):
        """M-Q4c: the fallback looks for the exact names through stat."""
        rig = self.rig('t1', 'lane2/t1')
        rig.put('DONE-t1')
        path = '/usr/local/libexec/orchestra-donewatch-list'
        self.change('helper_fault', lambda: ('unsafe', path))
        asked = []

        def answer(rig, user, paths):
            asked.append(user)
            paths, lines = rig.stat_paths, []
            for one in paths:
                with contextlib.suppress(OSError):
                    info = os.lstat(one)
                    lines.append('%x %d %d %d.%09d %s\n' % (
                        (info.st_mode, info.st_ino, info.st_size) + divmod(info.st_mtime_ns, 10 ** 9) + (one,)))
            return Said(rig, user, 1, ''.join(lines).encode(), 0 if len(lines) == len(paths) else 1)
        launch = rig.batch.launch

        def noted(argv, before, record):
            self.assertEqual('/usr/bin/stat', argv[5])
            rig.stat_paths = argv[8:]
            return launch(argv, before, record)
        rig.batch.launch, rig.answers = noted, {'lane1': answer, 'lane2': answer}
        rig.base.joinpath('lane2/t1').mkdir()
        events = rig.pass_()
        self.assertEqual([('DONE-t1', 'present-at-start'), ('orchestra-donewatch-list', 'unsafe')],
                         sorted((name, what) for _, name, what in brief(events)))
        self.assertEqual(['GLOB-UNAVAILABLE', 'MARKER'], sorted(event['kind'] for event in events))
        self.assertEqual(['lane1', 'lane2'], asked)
        self.assertEqual([], [event for event in rig.passes(5) if event['kind'] == 'GLOB-UNAVAILABLE'])
        self.assertEqual(6, sum('GLOB-UNAVAILABLE' in line for line in rig.said))
        (rig.folder('t1') / 'DONE-t1').unlink()
        self.assertEqual([], of_kind(rig.pass_(), 'MARKER'))  # stat never shows that a name is gone


class RegisterTests(Case):
    """Point 8 and 10: the register that cannot be read, that changes, and what stays in the state."""

    def broken(self, rig):
        rig.register.chmod(0o666)

    def test_a_register_that_cannot_be_read_stands_as_it_was(self):
        rig = self.rig()
        rig.make()
        rig.pass_()
        self.broken(rig)
        rig.put('DONE-t1')
        events = rig.pass_()
        self.assertEqual([('CANNOT-CHECK', 'register.txt', 'register-unreadable'), ('MARKER', 'DONE-t1', 'new')],
                         sorted(brief(events)))
        self.assertTrue(of_kind(events, 'CANNOT-CHECK')[0]['evidence']['known'])
        self.assertEqual([], rig.passes(3))

    def test_after_a_restart_it_watches_nothing_and_drops_nothing(self):
        rig = self.rig('t1', 't2')
        rig.make('t1', 't2')
        rig.put('DONE-t1')
        rig.pass_()
        self.assertEqual(0, rig.main('remove', rig.id('t2'))[0])
        rig.pass_()
        before = rig.state()
        self.broken(rig)
        rig.restart()
        rig.calls.clear()
        events = rig.pass_()
        self.assertEqual(['register-unreadable'], reasons(events))
        self.assertFalse(events[0]['evidence']['known'])
        self.assertEqual([], rig.calls)
        after = rig.state()
        self.assertEqual((before['lines'], before['dropped']), (after['lines'], after['dropped']))
        self.assertEqual([rig.id('t2')], list(after['dropped']))
        rig.register.chmod(0o600)
        self.assertEqual([], rig.passes(2))

    def test_an_unreadable_migration_list_opens_no_dropped_line(self):
        rig = self.rig()
        names = {field: str(rig.home / field) for field in ('marker_list', 'marker_seen', 'lane_register')}
        done = rig.put('DONE-t1')
        rig.write(rig.home / 'marker_list', '%s\n' % done)
        rig.write(rig.home / 'marker_seen', '')
        rig.write(rig.home / 'lane_register', 'lane1 main\n')
        rig.write(rig.home / 'donewatch.json', json.dumps(dict(rig.document, **names)))
        rig.restart()
        rig.pass_()
        self.assertEqual(0, rig.main('remove', rig.id())[0])
        rig.pass_()
        (rig.home / 'marker_list').chmod(0o666)
        rig.restart()
        self.assertEqual(['register-unreadable'], reasons(rig.pass_()))
        rig.passes(26, HOUR)
        (rig.home / 'marker_list').chmod(0o600)
        self.assertEqual([], of_kind(rig.passes(2), 'MARKER', 'WATCH-STALE'))
        self.assertEqual([rig.id()], list(rig.state()['dropped']))

    def test_no_line_is_stale_while_a_file_was_never_read(self):
        rig = self.rig()
        rig.make()
        rig.pass_()
        names = {field: str(rig.home / field) for field in ('marker_list', 'marker_seen', 'lane_register')}
        rig.write(rig.home / 'donewatch.json', json.dumps(dict(rig.document, **names)))
        rig.restart()
        self.assertEqual([], of_kind(rig.pass_(25 * HOUR), 'WATCH-STALE'))
        for name in names:
            rig.write(rig.home / name, '')
        self.assertEqual(1, len(of_kind(rig.pass_(), 'WATCH-STALE')))

    def test_a_refused_line_is_news_again_after_it_had_left(self):
        rig = self.rig()
        rig.make()
        bad = 'lane1 relative t9'
        rig.set('t1', bad)
        self.assertEqual(['REGISTER-REFUSED'], [event['kind'] for event in rig.pass_()])
        self.assertEqual([], rig.passes(130))
        rig.set('t1')
        self.assertEqual([], rig.pass_())
        self.assertEqual({}, rig.state()['conditions'])
        rig.set('t1', bad)
        self.assertEqual(['REGISTER-REFUSED'], [event['kind'] for event in rig.pass_()])

    def test_a_refused_line_is_not_said_again_after_the_register_could_not_be_read(self):
        rig = self.rig()
        rig.make()
        rig.set('t1', 'lane1 relative t9')
        self.assertEqual(['REGISTER-REFUSED'], [event['kind'] for event in rig.pass_()])
        self.broken(rig)
        rig.restart()
        self.assertEqual(['register-unreadable'], reasons(rig.passes(2)))
        rig.register.chmod(0o600)
        self.assertEqual([], rig.passes(2))

    def test_a_register_that_cannot_be_read_now_makes_no_line_stale(self):
        """How often the line stands there may have changed since, and by that number it would be opened again."""
        rig = self.rig(ttl_hours=1)
        rig.make()
        rig.set('t1', 't1')
        rig.pass_()
        self.broken(rig)
        self.assertEqual(['CANNOT-CHECK'], [event['kind'] for event in rig.pass_(HOUR)])
        rig.write(rig.register, rig.line('t1') + '\n')
        events = rig.pass_()
        self.assertEqual([('WATCH-STALE', 1)], [(event['kind'], event['evidence'].get('copies_register'))
                                                for event in events])
        rig.set('t1', 't1')
        rig.pass_()
        self.assertEqual([rig.id()], list(rig.state()['lines']))

    def test_the_conditions_do_not_grow(self):
        rig = self.rig()
        rig.make()
        rig.pass_()
        for number in range(12):
            rig.set('t1', 'lane1 relative t%d' % number)
            path = rig.folder('t1') / ('DONE-l%d' % number)
            path.symlink_to('x')
            rig.pass_()
            path.unlink()
            rig.pass_(HOUR + 1)
        self.assertLessEqual(len(rig.state()['conditions']), 3)
        rig.set('t1')
        # Two changes within one tick of the filesystem's clock look like one, so the last report may come a pass later.
        rig.passes(2, HOUR + 1)
        self.assertEqual({}, rig.state()['conditions'])

    def test_a_line_that_left_leaves_nothing_behind(self):
        rig = self.rig('t1', 't2')
        rig.put('DONE-t2', task='t2')
        rig.make()
        rig.pass_()
        rig.set('t1')
        self.assertEqual([], rig.pass_())
        state = rig.state()
        self.assertEqual([rig.id('t1')], list(state['lines']))
        self.assertEqual({str(rig.folder('t1'))}, set(state['folders']))


class AgeTests(Case):
    def test_a_line_grows_stale_once(self):
        rig = self.rig(ttl_hours=2)
        rig.put('DONE-t1')
        rig.pass_()
        self.assertEqual([], rig.pass_(2 * HOUR - 60))
        events = rig.pass_()
        self.assertEqual(['WATCH-STALE'], [event['kind'] for event in events])
        self.assertEqual({'line': rig.id(), 'copies_register': 1, 'copies_migration_list': 0, 'hours': 2},
                         events[0]['evidence'])
        rig.calls.clear()
        self.assertEqual([], rig.passes(3))
        self.assertEqual([], rig.calls)
        rig.set('t1', 't1')
        self.assertEqual([('MARKER', 'DONE-t1', 'present-at-start')], brief(rig.pass_()))

    def test_a_line_with_an_open_question_outlives_its_ttl(self):
        """M-B2b."""
        for name in ('QUESTION-t1.md', 'BLOCKED-t1.md'):
            with self.subTest(name=name):
                rig = self.rig(ttl_hours=1)
                rig.put(name)
                rig.pass_()
                self.assertEqual([], of_kind(rig.passes(3, HOUR), 'WATCH-STALE'))
                rig.put('DONE-t1')
                self.assertEqual(['MARKER'], [event['kind'] for event in rig.pass_()][:1])
                self.assertEqual(1, len([event for event in rig.events() if event['kind'] == 'WATCH-STALE']))

    def test_the_newest_of_several_markers_is_the_newest_file(self):
        """Not the last name of the alphabet, and not the last folder: or an answered QUESTION would hold its line."""
        for newest, stale in (('DONE-t1', 1), ('QUESTION-t1.md', 0), ('BLOCKED-t1.md', 0)):
            with self.subTest(newest=newest):
                rig = self.rig(ttl_hours=1)
                for name, tail in (('DONE-t1', 'out'), ('QUESTION-t1.md', 'work/out'), ('BLOCKED-t1.md', 'out')):
                    os.utime(rig.put(name, tail=tail), ns=(1, 10 ** 18 + (name == newest)))
                rig.pass_()
                self.assertEqual(newest.partition('-')[0], rig.state()['lines'][rig.id()]['newest']['state'])
                self.assertEqual(stale, len(of_kind(rig.pass_(HOUR), 'WATCH-STALE')))

    def test_a_question_and_the_end_of_the_age_in_one_pass(self):
        rig = self.rig(ttl_hours=1)
        rig.make()
        rig.pass_()
        rig.put('QUESTION-t1.md')
        self.assertEqual([('MARKER', 'QUESTION-t1.md', 'new')], brief(rig.pass_(HOUR + 1)))

    def test_a_clock_that_was_set_back_makes_nothing_stale_and_silences_nothing(self):
        """Point 11."""
        rig = self.rig(ttl_hours=1)
        rig.make()
        os.symlink('x', rig.folder('t1') / 'BLOCKED-t1.md')
        self.assertEqual(['symlink'], reasons(rig.pass_()))
        rig.now -= 30 * 24 * HOUR
        self.assertEqual(['symlink'], reasons(rig.pass_()))
        self.assertEqual([], rig.pass_())
        rig.put('DONE-t1')
        self.assertEqual([('MARKER', 'DONE-t1', 'new')], brief(rig.pass_()))
        self.assertEqual(1, len(of_kind(rig.pass_(HOUR), 'WATCH-STALE')))  # and it ages from the new time on


class ChangeTests(Case):
    """P11, OUT-FOLDER-CHANGED (M11)."""

    def changed(self, rig, name):
        folder = rig.folder('t1')
        (folder / name).touch()
        os.utime(folder, ns=(1, os.stat(folder).st_mtime_ns + 10 ** 9 * (1 + len(name))))

    def test_a_change_without_a_marker_is_said_after_15_minutes(self):
        rig = self.rig()
        rig.make()
        rig.pass_()
        self.changed(rig, 'DONE_t1')
        self.assertEqual([], rig.passes(15))
        self.assertEqual([('OUT-FOLDER-CHANGED', 'out', None)], brief(rig.passes(2)))
        self.assertEqual([], rig.passes(130))

    def test_it_is_quiet_when_a_marker_follows_and_for_the_rest_of_the_task(self):
        rig = self.rig()
        rig.make()
        rig.pass_()
        self.changed(rig, 'review.md')
        rig.passes(8)
        rig.put('DONE-t1')
        self.assertEqual(['MARKER'], [event['kind'] for event in rig.passes(20)])
        self.changed(rig, 'late.txt')
        self.assertEqual([], rig.passes(20))

    def test_it_holds_across_a_restart_and_a_clock_that_jumps(self):
        rig = self.rig()
        rig.make()
        rig.pass_()
        self.changed(rig, 'x')
        rig.passes(10)
        rig.restart()
        self.assertEqual([], rig.passes(4))
        self.assertEqual(['OUT-FOLDER-CHANGED'], [event['kind'] for event in rig.passes(4)])
        self.changed(rig, 'yy')
        rig.pass_()
        rig.now -= 10 * HOUR
        self.assertEqual([], rig.passes(13))
        self.assertEqual(['OUT-FOLDER-CHANGED'], [event['kind'] for event in rig.passes(4)])


class LimitTests(Case):
    def links(self, rig, count, start=0):
        rig.make()
        for number in range(start, start + count):
            (rig.folder('t1') / ('DONE-l%02d' % number)).symlink_to('x')

    def test_twelve_an_hour_then_one_event_and_the_counts(self):
        """§10.2."""
        rig = self.rig()
        self.links(rig, 20)
        events = rig.pass_()
        self.assertEqual({'CANNOT-CHECK': 12, 'RATE-LIMITED': 1}, collections.Counter(e['kind'] for e in events))
        limited = of_kind(events, 'RATE-LIMITED')[0]
        self.assertEqual(('lane1', 'begin', 12), (limited['lane'], limited['evidence']['state'],
                                                  limited['evidence']['limit']))
        self.assertEqual([], rig.passes(50))
        for path in rig.folder('t1').iterdir():
            path.unlink()
        rig.passes(9)
        events = of_kind(rig.pass_(HOUR), 'RATE-LIMITED')
        self.assertEqual([('end', 8, 8, 12)], [tuple(event['evidence'][name] for name in (
            'state', 'dropped', 'dropped_cannot_check', 'written')) for event in events])
        self.assertEqual([], rig.passes(3))

    def test_a_marker_is_never_dropped(self):
        """M14."""
        rig = self.rig()
        self.links(rig, 20)
        rig.pass_()
        for number in range(30):
            rig.put('QUESTION-t1-%d.md' % number)
        self.assertEqual(30, len(of_kind(rig.pass_(), 'MARKER')))

    def test_a_lane_at_its_limit_does_not_touch_the_others(self):
        rig = self.rig('t1', 'lane2/t1')
        self.links(rig, 20)
        rig.make('lane2/t1')
        rig.pass_()
        rig.folder('lane2/t1').joinpath('DONE-t1').symlink_to('x')
        self.assertEqual([('lane2', 'CANNOT-CHECK')], [(event['lane'], event['kind']) for event in rig.pass_()])

    def test_the_hour_holds_across_a_restart_and_a_lost_state(self):
        """Point 9."""
        for lost in (False, True):
            with self.subTest(lost=lost):
                rig = self.rig()
                self.links(rig, 20)
                rig.pass_()
                if lost:
                    (rig.home / STATE).unlink()
                rig.restart()
                self.assertEqual([], rig.passes(3))
                self.assertEqual(12, rig.state()['budgets']['lane1']['written'])

    def test_events_that_wait_over_the_end_of_an_hour_count_in_the_next_one(self):
        """They are judged in the last second of the hour and let through in the first one of the next."""
        for lost in (None, False, True):
            with self.subTest(lost=lost):
                rig = self.rig()
                self.links(rig, 12)
                self.assertEqual(12, len(rig.pass_()))
                over = rig.state()['budgets']['lane1']['start'] + HOUR

                def renew(start, count):
                    for path in rig.folder('t1').iterdir():
                        path.unlink()
                    self.links(rig, count, start)
                renew(20, 20)
                judge = rig.patrol.judge

                def late(lines):
                    rig.now = over - 1
                    judge(lines)
                    self.assertEqual({stamped(over - 1)}, {event['at'] for event in rig.patrol.events})
                    rig.now = over
                rig.patrol.judge = late
                events = rig.pass_(1800)
                del rig.patrol.judge
                self.assertEqual({'CANNOT-CHECK': 12, 'RATE-LIMITED': 1},
                                 collections.Counter(event['kind'] for event in events))
                self.assertEqual({stamped(over)}, {event['at'] for event in events})
                self.assertEqual((over, 12), tuple(rig.state()['budgets']['lane1'][name]
                                                   for name in ('start', 'written')))
                if lost is not None:
                    if lost:
                        (rig.home / STATE).unlink()
                    rig.restart()
                renew(50, 12)
                self.assertEqual([], of_kind(rig.passes(3), 'CANNOT-CHECK'))

    def test_the_end_of_a_line_is_never_dropped(self):
        rig = self.rig(ttl_hours=1)
        rig.make()
        rig.pass_()
        self.links(rig, 20)
        self.assertEqual('RATE-LIMITED', rig.pass_(HOUR // 2)[-1]['kind'])
        self.assertEqual(['WATCH-STALE'], [event['kind'] for event in rig.pass_(HOUR // 2)])

    def test_the_counts_of_an_hour_are_said_when_nothing_else_happens(self):
        rig = self.rig()
        self.links(rig, 20)
        rig.put('DONE-t1')
        rig.pass_()
        for path in rig.folder('t1').glob('DONE-l*'):
            path.unlink()
        rig.pass_()
        judged = []
        judge = rig.patrol.judge
        rig.patrol.judge = lambda lines: (judge(lines), judged.extend(rig.patrol.events))
        self.assertEqual([('RATE-LIMITED', 'end')], [(event['kind'], event['evidence']['state'])
                                                     for event in rig.pass_(HOUR)])
        self.assertEqual([], judged)

    def test_a_clock_that_was_set_back_begins_a_new_hour(self):
        rig = self.rig()
        self.links(rig, 20)
        rig.pass_()
        rig.now -= 5 * HOUR
        self.assertIn('CANNOT-CHECK', [event['kind'] for event in rig.pass_()])


class BeatTests(Case):
    """Point 6, and the back-off."""

    def test_the_heartbeat_has_every_field_at_every_step(self):
        rig = self.rig()
        rig.make()
        self.assertEqual(0, rig.start())
        beat = rig.beat()
        self.assertEqual({'pass_done', 'waiting_since', 'starts', 'pass_started', 'interval', 'pid', 'at'}, set(beat))
        self.assertEqual((None, NOW, 1, None, 60), tuple(beat[name] for name in (
            'pass_done', 'waiting_since', 'starts', 'pass_started', 'interval')))
        rig.pass_time(10)
        rig.restart()
        rig.start()
        self.assertEqual((NOW, 2), (rig.beat()['waiting_since'], rig.beat()['starts']))
        self.assertEqual(0o600, stat.S_IMODE(os.stat(rig.home / BEAT).st_mode))
        seen = []
        judge = rig.patrol.judge
        rig.patrol.judge = lambda lines: (seen.append(rig.beat()), judge(lines))
        rig.pass_()
        self.assertEqual((None, NOW, 2, NOW + 70), tuple(seen[0][name] for name in (
            'pass_done', 'waiting_since', 'starts', 'pass_started')))
        beat = rig.beat()
        self.assertEqual((None, 0, NOW + 70, os.getpid()), tuple(beat[name] for name in (
            'waiting_since', 'starts', 'pass_started', 'pid')))
        self.assertGreaterEqual(beat['pass_done'], NOW + 70)

    def test_a_pass_that_breaks_is_not_completed_and_the_next_one_goes_on(self):
        rig = self.rig()
        rig.make()
        rig.pass_()
        done = rig.beat()['pass_done']
        rig.put('DONE-t1')
        rig.pass_time(60)
        with mock.patch.object(donewatch.Journal, 'append', side_effect=OSError(errno.ENOSPC, 'x')):
            self.assertFalse(rig.patrol.run_pass())
        self.assertIn('ABORTED', rig.said[-1])
        self.assertEqual(done, rig.beat()['pass_done'])
        self.assertEqual([('MARKER', 'DONE-t1', 'new')], brief(rig.pass_()))

    def test_after_a_pass_that_breaks_only_what_is_in_the_files_is_known(self):
        """A marker went, and this could not be written. So the line that is left still knows it from its event."""
        rig = self.rig()
        rig.set(rig.line('t1', tag='k1'), rig.line('t1', tag='k1-b'))
        rig.make()
        rig.pass_()
        path = rig.put('DONE-k1-b')
        self.assertEqual(['k1-b'], [event['task'] for event in rig.pass_()])
        away = path.rename(rig.base / 'away')
        rig.pass_time(60)
        real, wanted = donewatch.Journal.append, []

        def full(files, events):
            wanted.extend(events)
            if events:
                raise OSError(errno.ENOSPC, 'x')
            return real(files, events)
        with mock.patch.object(donewatch.Journal, 'append', staticmethod(full)):
            self.assertFalse(rig.patrol.run_pass())
        self.assertEqual([('MARKER', 'DONE-k1-b', 'removed')], brief(wanted))
        away.rename(path)
        self.assertEqual(0, rig.main('remove', rig.id(tag='k1-b'))[0])
        self.assertEqual([], of_kind(rig.passes(2), 'MARKER'))

    def test_a_pass_is_one_record_also_when_the_interval_changes(self):
        rig = self.rig()
        rig.answers['lane1'] = Rig.hanging
        records, real = [], donewatch.Ledger.record

        def noted(ledger, events, *args):
            records.append([event['kind'] for event in events])
            return real(ledger, events, *args)
        with mock.patch.object(donewatch.Ledger, 'record', noted):
            rig.pass_()
        self.assertEqual([['CANNOT-CHECK', 'SLOW-PASS']], records)

    def test_a_record_that_fails_changes_no_interval(self):
        rig = self.rig()
        rig.answers['lane1'] = Rig.hanging
        real = donewatch.Ledger.record

        def failing(ledger, events, *args):
            if any(event['kind'] == 'SLOW-PASS' for event in events):
                raise OSError(errno.ENOSPC, 'x')
            return real(ledger, events, *args)
        rig.start()
        with mock.patch.object(donewatch.Ledger, 'record', failing):
            for _ in range(2):
                rig.pass_time(60)
                self.assertFalse(rig.patrol.run_pass())
                self.assertEqual((60, 60, 0), (rig.patrol.beat.interval, rig.beat()['interval'],
                                               rig.patrol.good_passes))
        self.assertEqual([], of_kind(rig.events(), 'SLOW-PASS'))
        self.assertEqual([120], [event['evidence']['interval'] for event in of_kind(rig.pass_(), 'SLOW-PASS')])
        rig.answers.clear()
        self.assertEqual([], of_kind(rig.passes(2), 'SLOW-PASS'))
        with mock.patch.object(donewatch.Ledger, 'record', side_effect=OSError(errno.ENOSPC, 'x')):
            rig.pass_time(60)
            self.assertFalse(rig.patrol.run_pass())
        self.assertEqual((120, 2), (rig.patrol.beat.interval, rig.patrol.good_passes))
        self.assertEqual([60], [event['evidence']['interval'] for event in of_kind(rig.pass_(), 'SLOW-PASS')])

    def test_a_change_of_the_interval_that_was_written_counts_though_the_state_was_not_saved(self):
        rig = self.rig()
        rig.pass_()
        rig.answers['lane1'] = Rig.hanging
        rig.pass_time(60)
        with mock.patch.object(donewatch.Progress, 'save', side_effect=OSError(errno.ENOSPC, 'x')):
            self.assertFalse(rig.patrol.run_pass())
        self.assertEqual(60, rig.patrol.beat.interval)
        rig.answers.clear()
        self.assertEqual([], of_kind(rig.pass_(), 'SLOW-PASS'))
        self.assertEqual(120, rig.beat()['interval'])
        self.assertEqual([120], [event['evidence']['interval'] for event in of_kind(rig.events(), 'SLOW-PASS')])

    def test_a_slow_pass_is_said_once(self):
        rig = self.rig()
        rig.make()
        rig.pass_()
        real = donewatch.Ledger.catch_up
        with mock.patch.object(donewatch.Ledger, 'catch_up', lambda ledger: (rig.pass_time(35), real(ledger))):
            self.assertEqual([120], [event['evidence']['interval'] for event in rig.pass_()])
        self.assertEqual([], rig.passes(2))
        self.assertEqual(120, rig.beat()['interval'])

    def test_the_time_of_a_slow_record_is_said_once_by_the_next_pass(self):
        rig = self.rig()
        rig.make()
        rig.pass_()
        with self.before_record(lambda: rig.pass_time(40)):
            events = rig.pass_()
        events += rig.passes(2)
        self.assertEqual([('SLOW-PASS', 'slower', 40)], [(event['kind'], *(event['evidence'][name] for name in (
            'state', 'seconds'))) for event in events])
        self.assertEqual(120, rig.beat()['interval'])

    def test_a_damaged_heartbeat_is_made_anew(self):
        for text in ('{', '[]', '{"interval": 1}'):
            with self.subTest(text=text):
                rig = self.rig()
                rig.write(rig.home / BEAT, text)
                self.assertEqual(0, rig.start())
                self.assertEqual((NOW, 1, 60), tuple(rig.beat()[name] for name in ('waiting_since', 'starts',
                                                                                  'interval')))

    def test_an_overrun_doubles_the_interval_and_says_so(self):
        """M-CAP2."""
        rig = self.rig('t1', 'lane2/t1')
        rig.make('t1', 'lane2/t1')
        rig.answers['lane1'] = Rig.hanging
        found = []
        for interval in (120, 240, 300):
            found += of_kind(rig.pass_(), 'SLOW-PASS')
            self.assertEqual(interval, rig.beat()['interval'])
        self.assertEqual([('slower', 120, 175), ('slower', 240, 295), ('slower', 300, 355)], [tuple(
            event['evidence'][name] for name in ('state', 'interval', 'bound')) for event in found])
        self.assertEqual([], of_kind(rig.passes(2), 'SLOW-PASS'))
        rig.answers.clear()
        found = of_kind(rig.passes(9), 'SLOW-PASS')
        self.assertEqual([('faster', 240), ('faster', 120), ('faster', 60)], [tuple(
            event['evidence'][name] for name in ('state', 'interval')) for event in found])
        self.assertEqual([], rig.passes(5))

    def test_one_slow_lane_of_three_is_no_overrun(self):
        rig = self.rig('t1', 'lane2/t1', 'lane3/t1')
        rig.make('t1', 'lane2/t1', 'lane3/t1')
        rig.answers['lane1'] = Rig.hanging
        self.assertEqual([], of_kind(rig.passes(4), 'SLOW-PASS'))
        self.assertEqual(60, rig.beat()['interval'])

    def test_a_crash_loop_makes_no_extra_calls(self):
        """M-CAP3: started again every 10 seconds, it still makes one pass a minute."""
        rig = self.rig()
        rig.make()
        for _ in range(60):
            rig.restart()
            due = rig.patrol.start()
            if due < 10:
                rig.pass_time(due)
                rig.patrol.run_pass()
                rig.pass_time(10 - due)
            else:
                rig.pass_time(10)
        self.assertLessEqual(len(rig.calls), 11)
        self.assertGreaterEqual(len(rig.calls), 9)

    def test_a_restart_keeps_the_interval(self):
        rig = self.rig()
        rig.make()
        rig.answers['lane1'] = Rig.hanging
        rig.pass_()
        rig.restart()
        self.assertGreater(rig.start(), 100)
        self.assertEqual(120, rig.beat()['interval'])

    def test_a_last_pass_that_lies_ahead_holds_up_nothing(self):
        rig = self.rig()
        rig.make()
        rig.pass_()
        rig.now -= 5 * HOUR
        rig.restart()
        self.assertEqual(0, rig.start())


class RunTests(Case):
    def test_run_once_says_first_what_is_not_watched(self):
        rig = self.rig()
        rig.put('DONE-t1')
        code, out, err = rig.main('run', '--once')
        self.assertEqual((0, ''), (code, err))
        self.assertTrue(out.splitlines()[0].endswith(FIRST_LINE), out)
        self.assertTrue((rig.home / LOG).read_text().splitlines()[0].endswith(FIRST_LINE))
        self.assertEqual([('MARKER', 'DONE-t1', 'present-at-start')], brief(rig.events()))
        self.assertTrue(rig.batch.alone)

    def test_a_second_thread_is_refused(self):
        """The mask of this thread would not hold a signal back, so no call is made."""
        rig, go = self.rig(), threading.Event()
        rig.check_alone = donewatch.check_alone
        rig.put('DONE-t1')
        thread = threading.Thread(target=go.wait, daemon=True)
        thread.start()
        try:
            code, out, err = rig.main('run', '--once')
        finally:
            go.set()
            thread.join()
        self.assertEqual((0, ''), (code, err), out)
        self.assertEqual({('CANNOT-CHECK', 'route-failed')}, {(kind, what) for kind, _, what in brief(rig.events())})
        self.assertEqual([], rig.calls)

    def test_a_pass_that_was_aborted_is_exit_code_4(self):
        rig = self.rig()
        rig.put('DONE-t1')
        with mock.patch.object(donewatch.Journal, 'append', side_effect=OSError(errno.ENOSPC, 'x')):
            self.assertEqual(4, rig.main('run', '--once')[0])

    def test_the_interval(self):
        rig = self.rig()
        rig.make()
        for given in ('59', '301', '99999999'):
            code, out, err = rig.main('run', '--once', '--interval', given)
            self.assertEqual((2, '', 1), (code, out, len(err.splitlines())))
            self.assertIn('from 60 to 300', err)
        self.assertFalse((rig.home / BEAT).exists())
        self.assertEqual(0, rig.main('run', '--once', '--interval', '300')[0])
        self.assertEqual(300, rig.beat()['interval'])

    def test_there_is_one_run_at_a_time(self):
        rig = self.rig()
        with rig.watcher.run_lock():
            self.assertEqual(2, rig.main('run', '--once')[0])
        self.assertFalse((rig.home / BEAT).exists())

    def test_passes_start_at_a_fixed_rate(self):
        """By the monotonic clock: a wall clock that jumps changes nothing."""
        rig, starts = self.rig(), []
        rig.make()
        rig.answers['lane1'] = lambda rig, user, folders: rig.listed(user, folders, 7)
        real = rig.patrol.run_pass

        def noted():
            starts.append(rig.mono)
            rig.now += 86400 * (-1) ** len(starts)
            if len(starts) > 6:
                raise End
            return real()
        rig.patrol.run_pass = noted
        with self.assertRaises(End):
            rig.patrol.run(rig.start())
        self.assertEqual([60] * 6, [round(b - a, 6) for a, b in zip(starts, starts[1:])])

    def test_after_a_long_stop_the_passes_that_were_missed_are_not_made_up_for(self):
        rig, starts = self.rig(), []

        def stalled():
            starts.append(rig.mono)
            if len(starts) == 6:
                raise End
            rig.pass_time(1000 if len(starts) == 2 else 1)
            return True
        rig.patrol.run_pass = stalled
        with self.assertRaises(End):
            rig.patrol.run(rig.start())
        self.assertEqual([60, 1000, 60, 60], [round(b - a, 6) for a, b in zip(starts, starts[1:])][:4])

    def test_a_refused_start_changes_no_file(self):
        """Neither the heartbeat, which would then look like that of a watcher that is alive, nor the log."""
        for name in (STATE, EVENTS):
            with self.subTest(name=name):
                rig = self.rig()
                rig.put('DONE-t1')
                rig.pass_()
                rig.write(rig.home / name, '{"bad": true}\n')
                with rig.watcher.run_lock():
                    pass  # a ``run`` before this one has made its file
                before = {path.name: path.read_bytes() for path in rig.home.iterdir()}
                for _ in range(2):
                    rig.pass_time(60)
                    code, out, err = rig.main('run', '--once')
                    self.assertEqual((2, '', 1), (code, out, len(err.splitlines())), err)
                    self.assertTrue(err.startswith('donewatch: refused to start: '), err)
                self.assertEqual(before, {path.name: path.read_bytes() for path in rig.home.iterdir()})

    def full(self):
        """A rig whose events file is full, and in which the start of ``run`` has something to write."""
        rig = self.rig()
        rig.make()
        rig.pass_()
        with open(rig.home / EVENTS, 'ab') as handle:
            handle.write(b'damaged\n')
        self.change('EVENTS_STOP', os.stat(rig.home / EVENTS).st_size + 1)
        rig.restart()
        return rig

    def test_a_full_events_file_at_the_start_waits_for_the_pass_that_is_due(self):
        rig = self.full()
        try:
            due = rig.start()
        except donewatch.EventsFull:
            self.fail('it ended before the first pass was due')
        self.assertGreater(due, 50)
        self.assertTrue(any('start ABORTED the events file has reached' in line for line in rig.said), rig.said)
        self.assertEqual(1, rig.beat()['starts'])
        begun = rig.mono
        with self.assertRaises(donewatch.EventsFull):
            rig.patrol.run(due)
        self.assertGreaterEqual(rig.mono - begun, due)

    def test_a_full_events_file_at_the_start_is_logged_as_later_in_the_run(self):
        rig = self.full()
        rig.pass_time(60)
        code, out, err = rig.main('run', '--once')
        self.assertEqual((7, '', 1), (code, err, sum('STOPPED' in line for line in out.splitlines())), out)
        self.assertIn('STOPPED', (rig.home / LOG).read_text())

    def test_a_full_events_file_is_one_sentence_and_exit_code_7_and_loses_nothing(self):
        """Point 13."""
        rig = self.rig()
        rig.make()
        rig.pass_()
        for name in ('DONE-t1', 'QUESTION-t1.md'):
            rig.put(name)
        rig.pass_time(60)
        rig.restart()
        size = os.stat(rig.home / EVENTS).st_size
        with mock.patch.object(donewatch, 'EVENTS_STOP', size + 100):
            code, out, err = rig.main('run', '--once')
        self.assertEqual((7, ''), (code, err))
        self.assertEqual(1, sum('STOPPED' in line for line in out.splitlines()), out)
        self.assertEqual([], rig.events())
        rig.pass_time(60)
        rig.restart()
        self.assertEqual(0, rig.main('run', '--once')[0])
        self.assertEqual([('MARKER', 'DONE-t1', 'new'), ('MARKER', 'QUESTION-t1.md', 'new')], brief(rig.events()))

    def test_it_runs_with_real_processes(self):
        """The one real Batch here: a script stands in the place of sudo and starts the real helper."""
        rig = self.rig('t1', 'lane2/t1')
        rig.put('DONE-t1')
        rig.put('BLOCKED-t1.md', task='lane2/t1')
        sudo = rig.base / 'sudo'
        sudo.write_text('#!/bin/sh\nshift 5\nexec %s -I -B %s "$@"\n' % (sys.executable, HELPER))
        sudo.chmod(0o700)
        rig.batch = donewatch.Batch(str(rig.home))
        self.change('SUDO', str(sudo))
        code, out, err = rig.main('run', '--once')
        self.assertEqual((0, ''), (code, err), out)
        self.assertEqual({'DONE-t1', 'BLOCKED-t1.md'}, {name for _, name, _ in brief(rig.events())})
        self.assertEqual([], [path.name for path in rig.home.iterdir() if path.name.startswith('donewatch.call.')])


class OwnUserTests(Case):
    """The program's own user is looked at by a child, without a call."""

    def test_the_own_folders_are_listed_like_the_others(self):
        rig = self.rig(users=1)
        rig.users[Rig.ME] = [str(rig.base / Rig.ME)]
        rig.make(Rig.ME + '/t1')
        rig.write(rig.home / 'donewatch.json', json.dumps(rig.document))
        rig.set('t1', Rig.ME + '/t1')
        rig.make()
        rig.restart()
        rig.watcher.monotonic = rig.patrol.monotonic = time.monotonic
        self.assertEqual([], rig.pass_())
        rig.put('DONE-t1', '123', task=Rig.ME + '/t1')
        rig.put('QUESTION- x', task=Rig.ME + '/t1')
        (rig.folder(Rig.ME + '/t1') / 'BLOCKED-t1.md').symlink_to('x')
        events = rig.pass_()
        self.assertEqual([('CANNOT-CHECK', 'BLOCKED-t1.md', 'symlink'), ('CANNOT-CHECK', 'out', 'bad-name'),
                          ('MARKER', 'DONE-t1', 'new')], sorted(brief(events)))
        self.assertEqual({'lane1'}, {user for user, _, _ in rig.calls})

    def test_the_answer_is_that_of_the_helper(self):
        rig = self.rig()
        for name in ('DONE-t1', 'DONE- x', 'other'):
            rig.put(name)
        rig.folder('t1').joinpath('QUESTION-l').symlink_to('x')
        rig.base.joinpath('lane1/link').symlink_to(rig.base)
        rig.base.joinpath('lane1/file').touch()
        folders = [str(rig.folder('t1'))] + [str(rig.base / 'lane1' / name) for name in ('none', 'link', 'file')]
        theirs = []
        donewatch_list.listing(folders, theirs.append, time.monotonic, donewatch_list.FILES)
        own = donewatch.own_listing([str(rig.base / 'lane1')], folders)
        self.assertEqual(sorted(b''.join(theirs).split(b'\n')), sorted(own.split(b'\n')))


    def own(self, lanes, child):
        """A rig with a line of the own user, whose look ``child`` stands in for, and one of each of ``lanes`` lanes."""
        rig = self.rig(users=max(lanes, 1))
        rig.users[Rig.ME] = [str(rig.base / Rig.ME)]
        rig.write(rig.home / 'donewatch.json', json.dumps(rig.document))
        tasks = [Rig.ME + '/t1'] + ['lane%d/t1' % number for number in range(1, lanes + 1)]
        rig.make(*tasks)
        rig.set(*tasks)
        rig.restart()

        class Child:
            alone, left, broke = False, None, None

            def __call__(self, work, limit):
                return child(rig, self, work, limit)
        rig.watcher.child = Child()
        return rig

    def test_a_look_that_fails_counts_for_the_back_off_like_a_call(self):
        def hangs(rig, child, work, limit):
            rig.pass_time(limit)

        def cut(rig, child, work, limit):
            return b'F 0 41c0 1 5 7 0 0 whole\nE 1 deadline\nEND 2\n'

        def breaks(rig, child, work, limit):
            child.broke = 'x'

        def unread(rig, child, work, limit):
            return b'?'

        def left(rig, child, work, limit):
            child.left = 1
        for child, lanes, reason, interval in (
                (hangs, 0, 'call-timeout', 120), (hangs, 1, 'call-timeout', 120), (hangs, 2, 'call-timeout', 60),
                (cut, 0, 'deadline', 120), (cut, 2, 'deadline', 60), (breaks, 0, 'io-error', 60),
                (unread, 0, 'bad-output', 60), (left, 0, 'call-outstanding', 60)):
            with self.subTest(child=child.__name__, lanes=lanes):
                rig = self.own(lanes, child)
                events = rig.pass_()
                self.assertEqual([reason], reasons(events))
                self.assertEqual(interval, rig.beat()['interval'])
                self.assertEqual(interval > 60, bool(of_kind(events, 'SLOW-PASS')))

    def test_a_good_look_of_the_own_user_counts_as_a_call_in_time(self):
        rig = self.own(2, lambda rig, child, work, limit: work())
        rig.answers['lane1'] = Rig.hanging
        self.assertEqual(['call-timeout'], reasons(rig.pass_()))
        self.assertEqual(60, rig.beat()['interval'])

    def test_a_look_for_which_no_time_is_left_is_an_overrun(self):
        rig = self.own(0, lambda rig, child, work, limit: work())
        rig.pass_()
        self.change('SLOW', 1000)
        real = donewatch.Ledger.catch_up
        with mock.patch.object(donewatch.Ledger, 'catch_up', lambda ledger: (rig.pass_time(45), real(ledger))):
            self.assertEqual(['pass-deadline'], reasons(rig.pass_()))
        self.assertEqual(120, rig.beat()['interval'])

    def both(self, roots, folders, step=0.0):
        """``[(answer, [(name, flags, is it below a folder?) of each open])]`` of the helper and of the own look.

        Each reading of the clock is ``step`` seconds after the one before.
        """
        found = []
        for own in (False, True):
            opened, times = [], itertools.count()
            real = os.open

            def noted(name, flags, *args, **more):
                opened.append((name, flags & ~os.O_CLOEXEC, more.get('dir_fd') is not None))
                return real(name, flags, *args, **more)

            def clock():
                return next(times) * step
            if own:
                with mock.patch.object(donewatch, 'time', types.SimpleNamespace(monotonic=clock)), \
                        mock.patch.object(donewatch.os, 'open', noted):
                    answer = donewatch.own_listing(roots, folders)
            else:
                parts, files = [], donewatch_list.FILES
                donewatch_list.listing(folders, parts.append, clock, types.SimpleNamespace(
                    open=noted, stat=files.stat, scandir=files.scandir, close=files.close))
                answer = b''.join(parts)
            found.append((answer, opened))
        return found

    def tree(self):
        """``(base, {what: (root, folder)})``."""
        base = Path(os.path.realpath(tempfile.mkdtemp(prefix='dw')))

        def clean():
            for folder in ('hidden', 'closed', 'blind/out'):
                os.chmod(base / 'root' / folder, 0o700)
            shutil.rmtree(base)
        root = base / 'root'
        for folder in ('good/out', 'hidden/out', 'closed/out', 'blind/out', 'many/out', 'full/out', 'empty/out'):
            (root / folder).mkdir(parents=True)
        self.addCleanup(clean)
        for name in ('DONE-t1', 'QUESTION-t1.md', 'DONE- x', 'BLOCKED-\x1b', 'other'):
            (root / 'good/out' / name).write_text('123')
        (root / 'good/out/BLOCKED-l').symlink_to('DONE-t1')
        (root / 'good/out/BLOCKED-d').mkdir()
        (root / 'hidden/out/DONE-t1').touch()
        for number in range(1030):
            (root / 'many/out' / ('n%04d' % number)).touch()
        for number in range(70):
            (root / 'full/out' / ('DONE-%02d' % number)).touch()
        (root / 'file').touch()
        os.mkfifo(root / 'pipe')
        (root / 'link').symlink_to('good')
        (root / 'loop').symlink_to('loop')
        (root / 'good/away').symlink_to('out')
        (base / 'above').symlink_to('root')
        os.chmod(root / 'hidden', 0o111)
        os.chmod(root / 'closed', 0)
        os.chmod(root / 'blind/out', 0o300)
        cases = {name: (root, root / name / 'out') for name in (
            'good', 'hidden', 'closed', 'blind', 'many', 'full', 'empty', 'none', 'file', 'pipe', 'link', 'loop')}
        cases.update({'no root': (base / 'none', base / 'none/t1/out'), 'a last link': (root, root / 'good/away'),
                      'a last file': (root, root / 'file'), 'a last pipe': (root, root / 'pipe'),
                      'a link above the root': (base / 'above/good', base / 'above/good/out'),
                      'the root is a link': (base / 'above', base / 'above/good/out'),
                      'the root is a file': (root / 'file', root / 'file/t1/out'),
                      'the root is of another user': (Path('/usr'), Path('/usr/bin'))})
        return base, cases

    def test_the_walk_and_the_answer_are_those_of_the_helper(self):
        """The same parts of the path are opened with the same flags, and the bytes of the answer are the same."""
        _, cases = self.tree()
        words = {}
        for what, (root, folder) in cases.items():
            with self.subTest(what=what):
                theirs, own = self.both([str(root)], [str(folder)])
                self.assertEqual(theirs, own)
                words[what] = theirs[0].split(b'\n')[0].split()[-1].decode()
        if os.getuid():
            self.assertEqual({'hidden': 'whole', 'closed': 'EACCES', 'blind': 'EACCES'},
                             {what: words.get(what) for what in ('hidden', 'closed', 'blind')})
        self.assertEqual({'good': 'whole', 'many': 'entries', 'full': 'markers', 'none': 'ENOENT', 'no root': 'ENOENT',
                          'link': 'LINK', 'loop': 'LINK', 'a link above the root': 'LINK', 'the root is a link': 'LINK',
                          'pipe': 'NOTDIR', 'a last pipe': 'NOTDIR', 'the root is a file': 'NOTDIR'},
                         {what: words.get(what) for what in (
                             'good', 'many', 'full', 'none', 'no root', 'link', 'loop', 'a link above the root',
                             'the root is a link', 'pipe', 'a last pipe', 'the root is a file')})

    def test_the_time_is_looked_at_where_the_helper_does(self):
        base, cases = self.tree()
        folders = [str(folder) for what, (root, folder) in cases.items() if root == base / 'root' and what != 'many']
        seen = collections.Counter()
        for step in list(range(3, 40)) + [150, 400, 810]:  # hundredths of a second
            with self.subTest(step=step):
                theirs, own = self.both([str(base / 'root')], folders, step / 100)
                self.assertEqual(theirs, own)
                seen[theirs[0].count(b'deadline')] += 1
        self.assertGreater(len(seen), 5, seen)
        first = self.both([str(base / 'root')], folders[:1], 1.5)[1]
        self.assertEqual((b'E 0 deadline\nEND 1\n', True), (first[0], len(first[1]) < len(Path(folders[0]).parts)))

    def test_the_answer_is_never_longer_than_its_bound(self):
        base, cases = self.tree()
        folders = [str(cases[what][1]) for what in ('good', 'full', 'none', 'good', 'empty', 'hidden')]
        whole = len(self.both([str(base / 'root')], folders)[0][0])
        self.assertEqual(donewatch_list.OUTPUT_CAP, donewatch.OWN_OUTPUT)
        cut = 0
        for bound in range(200, whole + 200, 37):
            self.change('OWN_OUTPUT', bound)
            self.change('OUTPUT_CAP', bound, donewatch_list)
            theirs, own = self.both([str(base / 'root')], folders)
            self.assertEqual(theirs[0], own[0], bound)
            self.assertLessEqual(len(own[0]), bound)
            cut += b'output-full' in own[0]
        self.assertGreater(cut, 5)

    def test_a_folder_below_no_root_is_not_looked_at(self):
        _, cases = self.tree()
        _, folder = cases['good']
        try:
            answer = donewatch.own_listing(['/no-such-root'], [str(folder)])
        except Exception as error:
            answer = repr(error)
        self.assertEqual(b'E 0 EPERM\nEND 1\n', answer)


class FakeFiles:
    """The four calls of the helper over a made-up tree, each of which takes ``cost`` seconds of the helper's clock."""

    def __init__(self, world):
        self.world, self.now, self.handles, self.numbers = world, world.mono, {}, itertools.count(3)

    def clock(self):
        return self.now

    def spend(self):
        self.now += self.world.cost

    def place(self, name, dir_fd):
        return os.path.join(self.handles[dir_fd], name) if dir_fd is not None else name

    def open(self, name, flags, dir_fd=None):
        self.spend()
        path = self.place(name, dir_fd)
        self.world.opened.add(path)
        if path not in self.world.tree:
            raise FileNotFoundError(errno.ENOENT, 'x')
        if self.world.tree[path] is None:
            raise NotADirectoryError(errno.ENOTDIR, 'x')
        number = next(self.numbers)
        self.handles[number] = path
        return number

    def close(self, number):
        self.spend()
        del self.handles[number]

    def stat(self, name, dir_fd=None, follow_symlinks=True):
        self.spend()
        path = self.handles[name] if isinstance(name, int) else self.place(name, dir_fd)
        mode = stat.S_IFREG | 0o644 if self.world.tree[path] is None else stat.S_IFDIR | 0o700
        return types.SimpleNamespace(st_mode=mode, st_ino=1 + sorted(self.world.tree[os.path.dirname(path)] or [
            '']).index(os.path.basename(path)) if path != '/' else 1, st_uid=1000, st_mtime_ns=10 ** 18, st_size=0)

    @contextlib.contextmanager
    def scandir(self, number):
        self.spend()
        yield iter([types.SimpleNamespace(name=name) for name in self.world.tree[self.handles[number]]])


class CapTests(Case):
    """The simulation of §3.3: 500 lines over 20 users, and a slow filesystem. It tests no pipe and no process."""

    def world(self, cost):
        roots = {'lane%d' % n: ['/home/lane%d/rev' % n] for n in range(1, 21)}
        rig = self.rig(users=1)
        tree = rig.tree = {}

        def add(path, folder=True):
            while path not in tree:
                tree[path] = [] if folder else None
                parent, name = os.path.split(path)
                if parent != path:
                    known = parent in tree
                    if known:
                        tree[parent].append(name)
                    else:
                        add(parent)
                        tree[parent].append(name)
                folder = True
        lines = []
        rig.watched = set()
        for user, (root,) in roots.items():
            for number in range(25):
                out = '%s/t%d/out' % (root, number)
                lines.append('%s %s t%d' % (user, out, number))
                rig.watched |= {out, '%s/t%d/work/out' % (root, number)}
                add(out + '/DONE-t%d' % number, False)
                add(out + '/sub/deep/deeper/file', False)
        rig.document['users'] = roots
        rig.write(rig.home / 'donewatch.json', json.dumps(rig.document))
        rig.set(*lines)
        rig.restart()
        rig.cost, rig.opened, rig.took, rig.looked = cost, set(), [], collections.Counter()
        for user in roots:
            rig.answers[user] = CapTests.call
        return rig

    @staticmethod
    def call(rig, user, folders):
        files, out = FakeFiles(rig), []
        begun = files.now
        donewatch_list.listing(folders, out.append, files.clock, types.SimpleNamespace(
            open=files.open, close=files.close, stat=files.stat, scandir=files.scandir))
        took = files.now - begun
        rig.took.append(took)
        for line in b''.join(out).split(b'\n'):
            if line[:2] in (b'F ', b'E ') and not line.endswith((b'deadline', b'output-full')):
                rig.looked[folders[int(line.split()[1])]] += 1
        return Said(rig, user, took, b''.join(out)) if took < 10 else Said(rig, user, 10, b'', -14)

    def check(self, rig, calls):
        self.assertEqual(20, len(calls))
        self.assertEqual(20, len({user for user, _, _ in calls}))
        self.assertLessEqual(rig.most, 8)
        self.assertLess(max(rig.took), 10)
        above = {str(parent) for folder in rig.watched for parent in Path(folder).parents}
        self.assertEqual(set(), rig.opened - rig.watched - above)

    def test_a_pass_with_500_lines_on_a_slow_filesystem_stays_within_its_caps(self):
        """M-CAP."""
        rig = self.world(0.01)
        events = rig.pass_()
        self.check(rig, rig.calls)
        self.assertLess(rig.mono - rig.calls[0][1], 55)
        self.assertEqual(rig.watched, set(rig.looked))
        self.assertEqual({'MARKER': 500}, collections.Counter(event['kind'] for event in events))

    def test_with_calls_that_take_400_ms_every_folder_gets_its_turn(self):
        rig = self.world(0.4)
        for number in range(80):
            begun, had, looked = rig.mono + 60, len(rig.calls), collections.Counter(rig.looked)
            events = rig.pass_()
            self.check(rig, rig.calls[had:])
            self.assertLess(rig.mono - begun, 55)
            if not number:
                count = sum(event['evidence']['folders'] for event in events if event['kind'] == 'CANNOT-CHECK')
                self.assertEqual(1000, count + len(rig.looked - looked))
                self.assertEqual(['SLOW-PASS'], [event['kind'] for event in events
                                                 if event['kind'] not in ('CANNOT-CHECK', 'MARKER')])
            if rig.watched == set(rig.looked):
                break
        self.assertEqual(set(), rig.watched - set(rig.looked))
        self.assertEqual(300, rig.beat()['interval'])

    def test_twenty_hanging_users_fit_in_one_pass(self):
        """M-CAP4."""
        rig = self.world(0.01)
        for user in rig.answers:
            rig.answers[user] = Rig.hanging
        begun = rig.mono + 60
        events = rig.pass_()
        self.assertLessEqual(rig.mono - begun, 50)
        self.assertEqual({'call-timeout': 20}, collections.Counter(reasons(events)))

    def test_time_that_is_spent_on_a_lock_is_taken_from_the_calls(self):
        """Point 12: ``emit`` holds the events lock for 45 seconds. No call is started late, and those left go first."""
        rig = self.world(0.01)
        rig.pass_()
        real = donewatch.Ledger.catch_up
        for wait, started in ((45, 0), (25, 20)):
            rig.calls.clear()

            def slow(ledger):
                self.assertEqual(set(), signal.pthread_sigmask(signal.SIG_BLOCK, ()))
                self.assertEqual([], [one for one in rig.programs if not one.closed])
                rig.pass_time(wait)
                return real(ledger)
            with mock.patch.object(donewatch.Ledger, 'catch_up', slow):
                events, begun = rig.pass_(), rig.mono
            self.assertEqual(started, len(rig.calls))
            self.assertLessEqual(begun, rig.mono)
            self.assertEqual(['pass-deadline'] * (20 - started), reasons(events))
        self.assertEqual(240, rig.beat()['interval'])

    def test_who_was_left_out_goes_first(self):
        rig = self.world(0.01)
        for user in rig.answers:
            rig.answers[user] = Rig.hanging
        with mock.patch.object(donewatch, 'CALLS_SECONDS', 20):
            rig.pass_()
            first = {user for user, _, _ in rig.calls}
            rig.calls.clear()
            rig.pass_()
        self.assertEqual(8, len(first))
        self.assertEqual(set(), first & {user for user, _, _ in rig.calls[:8]})

    def test_no_lock_is_held_while_calls_run(self):
        rig, held = self.rig(), []
        rig.make()

        def answer(rig, user, folders):
            with donewatch.Journal(str(rig.home)).lock(blocking=False):
                held.append(False)
            return rig.listed(user, folders)
        rig.answers['lane1'] = answer
        rig.passes(2)
        self.assertEqual([False, False], held)


def stopped(action, step, half=False):
    """Run ``action`` in a forked child that is killed after its step number ``step``; False if it ended before that.

    With ``half`` the steps are the writes alone, and the last one writes only a part of its bytes.
    """
    child = os.fork()
    if not child:
        try:
            left = [step]

            def counted(real, name):
                def call(*args, **more):
                    if half and name != 'write':
                        return real(*args, **more)
                    left[0] -= 1
                    if half and not left[0]:
                        real(args[0], args[1][:max(1, len(args[1]) * 2 // 3)])
                    else:
                        try:
                            answer = real(*args, **more)
                        except OSError:
                            left[0] += 1  # it changed nothing
                            raise
                    if not left[0]:
                        os.kill(os.getpid(), signal.SIGKILL)
                    return answer
                return call
            for name in STEPS:
                setattr(os, name, counted(getattr(os, name), name))
            action()
            os._exit(0)
        except BaseException as error:
            os.write(2, ('the child crashed: %r\n' % error).encode())
        finally:
            os._exit(9)
    status = os.waitpid(child, 0)[1]
    if os.WIFSIGNALED(status) and os.WTERMSIG(status) == signal.SIGKILL:
        return True
    assert status == 0, 'the child ended with %d' % status
    return False


class StopTests(Case):
    """M12, M12b: a pass that is killed at any step loses and repeats nothing."""

    def every_stop(self, prepare, action, after, least):
        for half in (False, True):
            for step in itertools.count(1):
                rig = self.rig('t1', 't2')
                prepare(rig)
                if not stopped(lambda: action(rig), step, half):
                    break
                with self.subTest(step=step, half=half):
                    rig.restart()
                    after(rig)
            self.assertGreater(step, 1 if half else least, 'too few steps were counted')

    @staticmethod
    def markers(rig):
        return sorted((name, change) for kind, name, change in brief(rig.events()) if kind == 'MARKER')

    def test_a_stop_at_any_step_of_a_pass_loses_and_repeats_nothing(self):
        def prepare(rig):
            rig.make('t1', 't2')
            rig.put('BLOCKED-t1.md')
            rig.put('DONE-t2', task='t2')
            rig.pass_()
            rig.put('DONE-t1')
            rig.put('QUESTION-t1.md')
            rig.replace('BLOCKED-t1.md', 'again')
            path = rig.folder('t2') / 'DONE-t2'
            path.rename(path.parent / 'gone')

        def after(rig):
            rig.passes(2)
            self.assertEqual([('BLOCKED-t1.md', 'modified'), ('BLOCKED-t1.md', 'present-at-start'), ('DONE-t1', 'new'),
                              ('DONE-t2', 'present-at-start'), ('DONE-t2', 'removed'), ('QUESTION-t1.md', 'new')],
                             self.markers(rig))
        self.every_stop(prepare, lambda rig: rig.patrol.run_pass(), after, 10)

    def test_a_stop_in_the_first_pass_makes_no_old_question_a_new_one(self):
        def prepare(rig):
            rig.put('QUESTION-t1.md')
            rig.put('DONE-t2', task='t2')

        def after(rig):
            rig.passes(2)
            self.assertEqual([('DONE-t2', 'present-at-start'), ('QUESTION-t1.md', 'present-at-start')],
                             self.markers(rig))
            self.assertEqual([False], [event['evidence']['terminal'] for event in rig.events()
                                       if event['evidence'].get('state') == 'QUESTION'])
        self.every_stop(prepare, lambda rig: (rig.start(), rig.patrol.run_pass()), after, 15)

    def test_a_question_that_comes_after_a_stop_in_a_look_at_a_missing_folder(self):
        """If the state holds that look, the question is new. If not, there was none."""
        seen = collections.Counter()

        def after(rig):
            looked = (rig.home / STATE).exists() and str(rig.folder('t1')) in \
                [folder for line in rig.state()['lines'].values() for folder in line['listed']]
            rig.put('QUESTION-t1.md')
            rig.passes(2)
            self.assertEqual([('QUESTION-t1.md', 'new' if looked else 'present-at-start')], self.markers(rig))
            seen[looked] += 1
        self.every_stop(lambda rig: rig.start(), lambda rig: rig.patrol.run_pass(), after, 5)
        self.assertEqual({False, True}, set(seen))

    def test_a_question_that_comes_after_a_stop_in_the_first_pass_is_new(self):
        """The first look was saved before its events were written. So the next ``run`` knows what was there then."""
        rig = self.rig()
        rig.put('QUESTION-t1.md')
        rig.start()
        with mock.patch.object(donewatch.Ledger, 'record', side_effect=End), self.assertRaises(End):
            rig.patrol.run_pass()
        rig.put('QUESTION-t1-2.md')
        rig.restart()
        self.assertEqual({'QUESTION-t1.md': ('present-at-start', False), 'QUESTION-t1-2.md': ('new', True)},
                         {os.path.basename(event['path']): (event['evidence']['change'], event['evidence']['terminal'])
                          for event in rig.pass_()})

    def test_stops_at_random_beside_two_emitters(self):
        """All three are killed at random moments and started again. It ends by the count of the kills, not by time."""
        rig = self.rig('t1')
        rig.make()
        rig.pass_()
        rig.make('notes')
        chance = random.Random(7)

        def watch(_):
            while True:
                with rig.watcher.run_lock():
                    rig.restart()
                    rig.start()
                    for _ in range(5):
                        names = len(list(rig.folder('t1').iterdir()))
                        if names < 60:
                            rig.put('QUESTION-t1-%d.md' % names)
                        rig.patrol.run_pass()

        def emitter(me):
            note = rig.folder('notes') / ('n%d' % me)
            number = int(note.read_text()) if note.exists() else 0
            while True:
                raw = json.dumps({'kind': 'LANE-MISSING', 'lane': 'w%d' % me, 'task': None, 'path': None,
                                  'evidence': {'session': str(number)}, 'cannot_check': []}).encode()
                donewatch.emit(str(rig.home), lambda: rig.now, donewatch.read_report(raw, 'lane-check', rig.now))
                number += 1
                note.with_suffix('.new').write_text(str(number))
                os.replace(note.with_suffix('.new'), note)

        def begin(work, me):
            child = os.fork()
            if not child:
                try:
                    signal.alarm(LIMIT)
                    work(me)
                except BaseException as error:
                    os.write(2, ('a job crashed: %r\n' % error).encode())
                finally:
                    os._exit(9)
            return child
        works = [(watch, 0), (emitter, 1), (emitter, 2)]
        jobs = [begin(*work) for work in works]
        try:
            for _ in range(60):
                time.sleep(chance.random() * 0.04)
                one = chance.randrange(3)
                os.kill(jobs[one], signal.SIGKILL)
                status = os.waitpid(jobs[one], 0)[1]
                jobs[one] = None
                self.assertTrue(os.WIFSIGNALED(status) and os.WTERMSIG(status) == signal.SIGKILL, status)
                jobs[one] = begin(*works[one])
        finally:
            for job in filter(None, jobs):
                os.kill(job, signal.SIGKILL)
                os.waitpid(job, 0)
        rig.restart()
        rig.passes(2)
        keys = collections.Counter(event['key'] for event in rig.events())
        self.assertEqual([], [key for key, count in keys.items() if count > 1])
        found = {os.path.basename(event['path']) for event in rig.events() if event['kind'] == 'MARKER'}
        self.assertEqual({path.name for path in rig.folder('t1').iterdir()}, found)
        for me in (1, 2):
            note = rig.folder('notes') / ('n%d' % me)
            for number in range(int(note.read_text()) if note.exists() else 0):
                self.assertIn('["lane-check","LANE-MISSING","w%d","","%d",""]' % (me, number), keys)


class NormalRoundTests(Case):
    def test_a_normal_round_gives_no_false_report(self):
        """§13.1: three rounds of a line, its folder five minutes later, other files before the DONE; one restart."""
        rig, expected = self.rig('t0'), []
        rig.make('t0')
        for number in range(1, 4):
            task = 't%d' % number
            rig.set(*('t%d' % n for n in range(number + 1)))
            rig.passes(5)
            rig.make(task)
            rig.passes(80)
            rig.put('REVIEW.md', task=task)
            rig.passes(4)
            rig.put('SHA256SUMS', task=task)
            if number == 2:
                rig.restart()
            rig.passes(5)
            rig.put('DONE-' + task, task=task)
            expected.append(('MARKER', 'DONE-' + task, 'new'))
            rig.passes(60)
        self.assertEqual(expected, brief(rig.events()))


if __name__ == '__main__':
    unittest.main()
