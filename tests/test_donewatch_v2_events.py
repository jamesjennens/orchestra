"""Register mode of donewatch (kittrial-wxae, slice S3): the events files, their locks, the state, emit and remove.

Every test runs on temporary files, as the calling user. There is no sudo here, no other user and no lane folder. A stop
is a real one: a forked child is killed with SIGKILL after each of its steps in turn, a step being one call that changes
something on the disk.
"""
import ast
import contextlib
import hashlib
import io
import itertools
import json
import os
import shutil
import signal
import sys
import tempfile
import time
import tracemalloc
import unittest
from pathlib import Path
from unittest import mock

KIT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(KIT / 'tools' / 'donewatch'))
sys.path.insert(0, str(KIT / 'tools' / 'lanecheck'))
try:
    import donewatch
except ImportError:
    donewatch = None

NEEDS_LINUX = unittest.skipUnless(sys.platform.startswith('linux'), 'register mode needs Linux')
ROOT = '/home/codext/rev'
FOLDER = ROOT + '/t1/out'
LINE = 'codext %s t1' % FOLDER
ID = 'r-' + hashlib.sha256(LINE.encode()).hexdigest()[:12]
NOW = 1798200000
STEPS = ('write', 'fsync', 'replace', 'ftruncate', 'unlink')
EVENTS, OLD, MEMORY, STATE, READ = ('donewatch.events.jsonl', 'donewatch.events.jsonl.1', 'donewatch.emit.json',
                                    'donewatch.v2.state.json', 'donewatch.read.json')


def called(function, *arguments, **more):
    """What it returns, or the text of its refusal. Any other exception is the failure under test: FAIL, not ERROR."""
    try:
        return function(*arguments, **more)
    except donewatch.Refused as error:
        return 'REFUSED ' + str(error)
    except Exception as error:
        raise AssertionError('%s crashed: %r' % (getattr(function, '__name__', function), error))


def report(kind='LANE-MISSING', lane='codext', task=None, path=None, cannot_check=(), **evidence):
    return {'kind': kind, 'lane': lane, 'task': task, 'path': path, 'evidence': evidence,
            'cannot_check': list(cannot_check)}


def marker(name='DONE-t1', number=1, state='DONE', change='new', line=ID, kind='MARKER', at=NOW, **more):
    path = FOLDER + '/' + name
    evidence = dict({'line': line, 'state': state, 'change': change, 'terminal': True, 'tag_match': True}, **more)
    return donewatch.make_event(at, 'watcher', kind, 'm|%s|%d|%d|%d' % (path, number, number, number), 'codext', 't1',
                                path, evidence)


class Rig:
    """A temporary config folder with a register, a clock that the test sets, and the command line over both."""

    def __init__(self, test, text=LINE + '\n'):
        self.home = Path(os.path.realpath(tempfile.mkdtemp(prefix='dw')))
        test.addCleanup(shutil.rmtree, self.home, True)
        self.now, self.register = NOW, self.home / 'register.txt'
        self.write('register.txt', text)
        self.document = {'register': str(self.register), 'users': {'codext': [ROOT]}}
        self.write('donewatch.json', json.dumps(self.document))

    def write(self, name, data):
        path = self.home / name
        path.write_bytes(data if isinstance(data, bytes) else data.encode('latin-1'))
        os.chmod(path, 0o600)
        return str(path)

    def main(self, *args, stdin=b''):
        real, out, err = donewatch.Watcher, io.StringIO(), io.StringIO()
        with mock.patch.object(donewatch, 'Watcher', lambda path: real(path, clock=lambda: self.now)), \
                mock.patch.object(sys, 'stdin', mock.Mock(buffer=io.BytesIO(stdin))), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                code = donewatch.main(['--config', str(self.home / 'donewatch.json')] + list(args))
            except SystemExit as error:
                code = 'usage %s' % error.code
            except Exception as error:
                raise AssertionError('main %r crashed: %r' % (args[:1], error))
        return code, out.getvalue(), err.getvalue()

    def emit(self, thing):
        return self.main('emit', '--source', 'lane-check',
                         stdin=thing if isinstance(thing, bytes) else json.dumps(thing).encode())

    def journal(self):
        return donewatch.Journal(str(self.home))

    def ledger(self):
        return donewatch.Ledger(str(self.home), clock=lambda: self.now)

    def lines(self, name):
        path = self.home / name
        return path.read_bytes().split(b'\n') if path.exists() else [b'']

    def header(self, name=EVENTS):
        return json.loads(self.lines(name)[0])

    def events(self, *names):
        """The events of the files, oldest first, without the headers. The files must end with a newline."""
        found = []
        for name in names or (OLD, EVENTS):
            lines = self.lines(name)
            assert lines[-1] == b'', 'a torn line is left in %s' % name
            for line in lines[1:-1]:
                try:
                    found.append(json.loads(line))
                except ValueError:
                    raise AssertionError('%s holds a line that is no event: %r' % (name, line[:200]))
        return found

    def kinds(self):
        return [event['kind'] for event in self.events()]

    def files(self):
        return {path.name: path.read_bytes() for path in self.home.iterdir() if not path.name.endswith('.lock')}

    def add(self, *events):
        """Append as any writer does."""
        journal = self.journal()
        with journal.lock(), journal.files(writing=True) as files:
            return journal.append(files, list(events))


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


class Failing:
    """A call that fails, or falls short, at the chosen times and works at the others."""

    def __init__(self, real, *plan):
        self.real, self.plan, self.calls = real, list(plan), 0

    def __call__(self, *args):
        self.calls += 1
        what = self.plan.pop(0) if self.plan else None
        if what == 'short':
            return self.real(args[0], args[1][:-5])
        if what:
            raise OSError(what, os.strerror(what))
        return self.real(*args)


@NEEDS_LINUX
class Case(unittest.TestCase):
    def setUp(self):
        self.assertTrue(hasattr(donewatch, 'Journal'), 'donewatch.py has no events files')

    def check_refused(self, code, word, answer):
        """One line on stderr that holds ``word``, nothing on stdout."""
        self.assertEqual((code, ''), answer[:2], answer)
        self.assertEqual(1, len(answer[2].splitlines()), answer[2])
        self.assertIn(word, answer[2])

    def check_said(self, word, answer):
        self.assertEqual((0, word + '\n', ''), answer)

    def check_once(self, keys, rig):
        self.assertEqual(sorted(keys), sorted(event['key'] for event in rig.events()))

    def check_chain(self, rig):
        """The current file names the one before, if there is one."""
        old = rig.header(OLD)['gen'] if (rig.home / OLD).exists() else None
        self.assertEqual(old, rig.header()['prev'])

    def every_stop(self, action, after, least):
        """``action(rig)`` stopped after each step, and in each write; ``after(rig)`` then judges what follows."""
        for half in (False, True):
            for step in itertools.count(1):
                rig = self.rig()
                if not stopped(lambda: action(rig), step, half):
                    break
                with self.subTest(step=step, half=half):
                    after(rig)
            self.assertGreater(step, 1 if half else least, 'too few steps were counted')

    def rig(self):
        return Rig(self)


class FileTests(Case):
    """The files, their header, and the one function that appends."""

    def test_the_first_writer_makes_the_file_with_a_header(self):
        rig = Rig(self)
        self.check_said('written', rig.emit(report()))
        raw = rig.lines(EVENTS)[0]
        self.assertRegex(raw.decode(), r'\A\{"gen":"[0-9a-f]{16}","kind":"EVENTS-START","prev":null,"v":1\}\Z')
        self.assertEqual(0o600, os.stat(rig.home / EVENTS).st_mode & 0o7777)
        self.assertEqual([], [name for name in rig.files() if '.tmp' in name])

    def test_an_event_is_one_ascii_line_with_sorted_members(self):
        rig = Rig(self)
        ends = rig.add(marker(), marker(number=2))
        raw = rig.lines(EVENTS)[1]
        event = json.loads(raw)
        self.assertEqual(json.dumps(event, sort_keys=True, separators=(',', ':')).encode('ascii'), raw)
        self.assertEqual({'v', 'at', 'source', 'kind', 'lane', 'task', 'path', 'key', 'evidence', 'cannot_check'},
                         set(event))
        self.assertEqual((1, donewatch.stamp(NOW), 'watcher'), (event['v'], event['at'], event['source']))
        generation, sizes = rig.header()['gen'], [len(line) + 1 for line in rig.lines(EVENTS)[:-1]]
        self.assertEqual(['%s:%d' % (generation, sum(sizes[:2])), '%s:%d' % (generation, sum(sizes))], ends)

    def test_a_torn_last_line_is_cut_and_reported_once(self):
        for torn in (b'{"at":"2026-12-25T12:0', b'x', b'y' * (600 * 1024)):
            with self.subTest(size=len(torn)):
                rig = Rig(self)
                rig.add(marker())
                with open(rig.home / EVENTS, 'ab') as handle:
                    handle.write(torn)
                rig.add(marker(number=2))
                self.check_once([marker()['key'], marker(number=2)['key']], rig)
                self.assertEqual(4, len(rig.lines(EVENTS)))  # the header, two events, and nothing after

    def test_a_write_that_fails_is_taken_back(self):
        import errno
        for name, plan in (('write', ['short']), ('write', [errno.ENOSPC]), ('fsync', [errno.EIO])):
            with self.subTest(name=name, plan=plan):
                rig = Rig(self)
                rig.add(marker())
                before, fake = rig.files(), Failing(getattr(os, name), *plan)
                with mock.patch.object(donewatch.os, name, fake):
                    answer = rig.emit(report())
                self.check_refused(1, 'nothing was written: OSError E', answer)
                self.assertGreaterEqual(fake.calls, 1)
                self.assertEqual(before, rig.files())
                self.check_said('written', rig.emit(report()))
                self.assertEqual(['MARKER', 'LANE-MISSING'], rig.kinds())

    def test_the_events_are_synced_before_the_state_is_saved(self):
        rig, order = Rig(self), []
        ledger = rig.ledger()
        ledger.catch_up()
        inode = os.stat(rig.home / EVENTS).st_ino
        reals = {name: getattr(os, name) for name in ('write', 'fsync', 'replace')}

        def spy(name):
            def call(first, *rest):
                about = os.path.basename(str(rest[0])) if name == 'replace' else \
                    'events' if os.fstat(first).st_ino == inode else 'other'
                order.append((name, about))
                return reals[name](first, *rest)
            return call
        with mock.patch.multiple(donewatch.os, **{name: spy(name) for name in reals}):
            called(ledger.record, [marker(), marker(number=2)])
        self.assertEqual([('write', 'events'), ('fsync', 'events'), ('write', 'other'), ('fsync', 'other'),
                          ('replace', STATE)], order[:5])
        self.assertEqual([('fsync', 'other')], order[5:])  # the folder

    def test_after_an_append_that_failed_the_shortened_file_is_synced(self):
        """Or a power failure could bring back what no reader was given."""
        rig, order = Rig(self), []
        rig.add(marker())
        inode, size = os.stat(rig.home / EVENTS).st_ino, os.stat(rig.home / EVENTS).st_size
        for name in ('ftruncate', 'fsync'):
            real = getattr(os, name)

            def noted(fd, *rest, real=real, name=name):
                if os.fstat(fd).st_ino == inode:
                    order.append((name, os.fstat(fd).st_size))
                return real(fd, *rest)
            patched = mock.patch.object(donewatch.os, name, noted)
            patched.start()
            self.addCleanup(patched.stop)
        with mock.patch.object(donewatch.os, 'write', Failing(os.write, 'short')), self.assertRaises(OSError):
            rig.add(marker(number=2))
        self.assertEqual('ftruncate', order[0][0] if order else None)
        self.assertEqual([('fsync', size)], order[1:])

    def test_a_whole_number_has_at_most_64_bits(self):
        for number in (2 ** 63 - 1, -2 ** 63, 0):
            with self.subTest(number=number):
                self.assertIsNone(donewatch.event_fault(marker(size=number)))
        for number in (2 ** 63, -2 ** 63 - 1, int('9' * 4299)):
            with self.subTest(digits=len(str(number))):
                rig = Rig(self)
                self.assertIsNotNone(donewatch.event_fault(marker(size=number)))
                self.check_refused(3, 'at most 64 bits', rig.emit(report(size=number)))
                self.assertFalse((rig.home / EVENTS).exists())

    def test_nobody_writes_past_the_last_size(self):
        self.assertEqual((48 << 20, 64 << 20), (donewatch.EVENTS_ROTATE, donewatch.EVENTS_STOP))
        rig = Rig(self)
        rig.add(marker())
        ledger = rig.ledger()
        ledger.catch_up()
        size = os.stat(rig.home / EVENTS).st_size
        before = rig.files()
        with mock.patch.object(donewatch, 'EVENTS_STOP', size + 50):
            self.check_refused(7, 'nothing was written', rig.emit(report()))
            self.check_refused(7, 'nothing was written', rig.main('remove', ID))
            with self.assertRaises(donewatch.EventsFull):
                ledger.record([marker(number=2)])
        self.assertEqual(before, rig.files())
        self.check_said('written', rig.emit(report()))
        size = os.stat(rig.home / EVENTS).st_size
        with mock.patch.object(donewatch, 'EVENTS_STOP', size + len(donewatch.event_line(marker(number=2)))):
            self.assertEqual(1, len(rig.add(marker(number=2))))  # exactly at the size

    def test_a_file_without_our_header_is_refused_and_left(self):
        for name in (EVENTS, OLD):
            for text in ('', 'x\n', '{"gen":"%s","kind":"EVENTS-START","prev":null,"v":1}' % ('a' * 16),
                         '{"gen":"XY","kind":"EVENTS-START","prev":null,"v":1}\n',
                         '{"gen":"%s","kind":"EVENTS-START","prev":null,"v":2}\n' % ('a' * 16)):
                with self.subTest(name=name, text=text):
                    rig = Rig(self)
                    rig.write(name, text)
                    before = rig.files()
                    self.check_refused(2, 'does not begin with a header', rig.emit(report()))
                    self.check_refused(3, 'does not begin with a header', rig.main('remove', ID))
                    self.assertEqual(before, rig.files())

    def test_the_files_are_private_and_no_links(self):
        rig = Rig(self)
        rig.add(marker())
        os.chmod(rig.home / EVENTS, 0o640)
        self.check_refused(2, 'the events file is readable by its group', rig.emit(report()))
        os.rename(rig.home / EVENTS, rig.home / 'real')
        os.symlink('real', rig.home / EVENTS)
        self.check_refused(2, 'the events file is a symbolic link', rig.emit(report()))

    def test_no_event_is_written_that_the_reader_would_not_take(self):
        good = marker()
        self.assertIsNone(donewatch.event_fault(good))
        cases = (dict(good, v=True), dict(good, v=2), dict(good, at='2026-13-01T00:00:00Z'), dict(good, at=5),
                 dict(good, source='x'), dict(good, source=[]), dict(good, kind='LANE-OK'), dict(good, kind={}),
                 dict(good, lane='A b'), dict(good, task='-x'), dict(good, path='home'), dict(good, path=None),
                 dict(good, path='/\x1b'),
                 dict(good, key='\n'), dict(good, key=None), dict(good, evidence=[]), dict(good, evidence={}),
                 dict(good, evidence=dict(good['evidence'], x=1.5)),
                 dict(good, evidence=dict(good['evidence'], x=None)),
                 dict(good, evidence=dict(good['evidence'], x='\xe9')),
                 dict(good, evidence=dict(good['evidence'], X=1)),
                 dict(good, evidence=dict(good['evidence'], line='t1')),
                 dict(good, cannot_check=['x']), dict(good, cannot_check=[[]]), dict(good, cannot_check='symlink'),
                 dict(good, more=1), {name: value for name, value in good.items() if name != 'lane'}, [], None)
        rig = Rig(self)
        rig.add(good)
        before = rig.files()
        for event in cases:
            with self.subTest(event=event):
                self.assertIn('REFUSED the event is refused', str(called(rig.add, event)))
                self.assertIsNone(donewatch.read_event(json.dumps(event).encode()))
        self.assertIn('REFUSED', str(called(rig.add, good, dict(good, v=2))))  # all or none
        self.assertEqual(before, rig.files())

    def test_an_event_line_has_at_most_8_kib(self):
        event = marker()
        room = 8192 - len(donewatch.event_line(event))
        event['key'] += 'k' * room
        self.assertEqual(8192, len(donewatch.event_line(event)))
        rig = Rig(self)
        rig.add(event)
        journal = rig.journal()
        with journal.lock(shared=True), journal.files() as files:
            found = [donewatch.read_event(raw) for raw, _, _ in files[0].lines(files[0].begin)]
        self.assertEqual([event], found)
        event['key'] += 'k'
        self.assertIn('longer than 8192 bytes', str(called(rig.add, event)))

    def test_the_lines_are_read_in_pieces(self):
        rig = Rig(self)
        rig.add(*[marker(number=n, more='x' * 200) for n in range(1500)])
        asked, real = [], os.pread

        def pread(fd, size, offset):
            asked.append(size)
            return real(fd, size, offset)
        with mock.patch.object(donewatch.os, 'pread', pread):
            ledger = rig.ledger()
            called(ledger.catch_up)
        self.assertGreater(os.stat(rig.home / EVENTS).st_size, 2 * donewatch.PIECE)
        self.assertLessEqual(max(asked), donewatch.PIECE)
        self.assertEqual(marker(number=1499)['key'], ledger.progress.lines[ID]['paths'][marker()['path']]['key'])
        whole = rig.lines(EVENTS)
        for piece in (1, 7, 300):
            with mock.patch.object(donewatch, 'PIECE', piece):
                rig.write('small', b'\n'.join(whole[:4]) + b'\n' + b'z' * 9000 + b'\nlast\ntorn')
                fd = os.open(rig.home / 'small', os.O_RDONLY)
                self.addCleanup(os.close, fd)
                one = donewatch.EventsFile(fd, 'x')
                found = list(one.lines(one.begin))
            self.assertEqual(whole[1:4] + [None, b'last'], [raw for raw, _, _ in found])
            starts = [start for _, start, _ in found]
            self.assertEqual([one.begin] + [end for _, _, end in found][:-1], starts)
            self.assertEqual(one.size - len('torn'), found[-1][2])


class LockTests(Case):
    def test_the_shared_form_of_the_lock(self):
        rig = Rig(self)
        journal = rig.journal()
        with journal.lock(shared=True):
            with journal.lock(shared=True, blocking=False):
                pass
            self.assertIn('is in use', str(called(self.enter, journal.lock(blocking=False))))
        with journal.lock():
            for shared in (True, False):
                self.assertIn('is in use', str(called(self.enter, journal.lock(shared=shared, blocking=False))))

    @staticmethod
    def enter(lock):
        with lock:
            return 'entered'

    def test_a_reader_beside_a_writer_gets_no_bytes_that_are_taken_back(self):
        rig = Rig(self)
        rig.add(marker())
        journal, rounds = rig.journal(), 150
        child = os.fork()
        if not child:
            try:
                real = os.fsync
                for number in range(2, rounds):
                    state = {'bad': number % 2}

                    def fsync(fd):
                        if state.pop('bad', 0):
                            time.sleep(0.002)  # the bytes are there for all to see, and will go
                            raise OSError(5, 'made to fail')
                        real(fd)
                    os.fsync = fsync
                    with contextlib.suppress(OSError):
                        rig.add(marker(number=number))
                os._exit(0)
            finally:
                os._exit(9)
        seen, ends, status, last = [], set(), None, False
        while not last:
            last = status is not None
            with journal.lock(shared=True), journal.files() as files:
                for raw, _, end in files[-1].lines(files[-1].begin):
                    if end not in ends:
                        ends.add(end)
                        seen.append(raw)
            if status is None:
                pid, code = os.waitpid(child, os.WNOHANG)
                status = code if pid else None
        self.assertEqual(0, status)
        self.assertEqual(rig.lines(EVENTS)[1:-1], seen)
        self.assertEqual(1 + len(range(2, rounds, 2)), len(seen))


class StopTests(Case):
    """A stop after each step of every writer; then the next writer. Each event is there once, and none is lost."""

    def test_a_stop_at_any_step_of_an_emit(self):
        first, second = report(session='a'), report(session='b')

        def after(rig):
            self.assertIn(rig.emit(first)[1], ('written\n', 'unchanged\n'))
            self.check_said('written', rig.emit(second))
            self.check_said('unchanged', rig.emit(first))
            self.assertEqual(['a', 'b'], [event['evidence']['session'] for event in rig.events()])
            self.assertEqual([], [name for name in rig.files() if '.tmp' in name])
        self.every_stop(lambda rig: rig.emit(first), after, 8)

    def test_an_emit_stopped_before_its_memory_was_saved_repeats_nothing(self):
        rig = Rig(self)
        rig.emit(report(session='a'))
        memory = (rig.home / MEMORY).read_bytes()
        rig.emit(report(session='b'))
        rig.write(MEMORY, memory)  # as if it had been stopped just before
        self.check_said('unchanged', rig.emit(report(session='b')))
        self.assertEqual(2, len(rig.events()))

    def test_a_stop_at_any_step_of_a_remove(self):
        def after(rig):
            answer = rig.main('remove', ID)
            self.assertIn(answer[0], (0, 3), answer)
            self.assertEqual(['WATCH-REMOVED'], rig.kinds())
            self.check_refused(3, 'no line that is watched', rig.main('remove', ID))
        self.every_stop(lambda rig: rig.main('remove', ID), after, 4)

    def markers(self):
        return [marker(), marker('QUESTION-t1.md', 2, 'QUESTION'), marker('BLOCKED-t1.md', 3, 'BLOCKED')]

    def restart(self, rig, events):
        """What a new run does: it takes in the files, and its first pass reports what it does not know."""
        ledger = rig.ledger()
        ledger.catch_up()
        paths = ledger.progress.lines.get(ID, {'paths': {}})['paths']
        new = [event for event in events if paths.get(event['path'], {}).get('key') != event['key']]
        if new:
            ledger.record(new)
        return ledger

    def test_a_stop_at_any_step_of_the_append_and_of_the_state(self):
        events = self.markers()

        def after(rig):
            ledger = self.restart(rig, events)
            self.check_once([event['key'] for event in events], rig)
            self.assertEqual({event['path']: event['key'] for event in events},
                             {path: one['key'] for path, one in ledger.progress.lines[ID]['paths'].items()})
            again = rig.ledger()
            self.assertEqual(ledger.progress.data(), again.progress.data())
        self.every_stop(lambda rig: rig.ledger().record(events), after, 8)

    def full(self, read=True):
        """A rig whose current file is due for a new one, has one before it, and was read as far as ``read`` says."""
        rig = Rig(self)
        rig.add(marker(number=1))
        journal = rig.journal()
        with journal.lock(), journal.files(writing=True) as files:
            journal.start_new_file(files)
        rig.add(marker(number=2), marker(number=3))
        rig.emit(report())
        if read:
            rig.write(READ, json.dumps({'gen': rig.header()['gen'], 'offset': 78, 'at': NOW}))
        return rig

    def test_a_stop_at_any_step_of_the_start_of_a_new_file(self):
        """The first new file, with none before it; the next writer is an emit, or run."""
        def begin(rig):
            with mock.patch.object(donewatch, 'EVENTS_ROTATE', 1):
                rig.ledger().catch_up()
        keys = [event['key'] for event in self.markers()]
        for next_one in ('emit', 'run'):
            def after(rig):
                if next_one == 'emit':
                    self.check_said('written', rig.emit(report()))
                else:
                    self.restart(rig, self.markers())
                self.check_chain(rig)
                self.assertEqual(keys, [event['key'] for event in rig.events()][:3])
                self.assertEqual(3 + (next_one == 'emit'), len(rig.events()))
                ledger = self.restart(rig, self.markers())
                self.assertEqual(3, len(ledger.progress.lines[ID]['paths']))
                self.assertEqual(3 + (next_one == 'emit'), len(rig.events()))
            with self.subTest(next_one=next_one):
                self.rig = lambda: self.with_events(self.markers())
                self.every_stop(begin, after, 5)

    def with_events(self, events):
        rig = Rig(self)
        rig.add(*events)
        return rig

    def test_a_stop_at_any_step_when_a_file_before_is_replaced(self):
        def begin(rig):
            with mock.patch.object(donewatch, 'EVENTS_ROTATE', 1):
                rig.ledger().catch_up()

        def after(rig):
            self.check_said('unchanged', rig.emit(report()))
            self.restart(rig, [marker(number=3)])
            self.check_chain(rig)
            keys = [event['key'] for event in rig.events()]
            self.assertEqual(len(set(keys)), len(keys))
            self.assertLessEqual({marker(number=2)['key'], marker(number=3)['key']}, set(keys))
        self.rig = self.full
        self.every_stop(begin, after, 5)

    def test_only_the_file_before_is_there(self):
        rig = Rig(self)
        rig.add(marker(), marker(number=2))
        generation = rig.header()['gen']
        os.rename(rig.home / EVENTS, rig.home / OLD)
        ledger = rig.ledger()
        self.check_said('written', rig.emit(report()))
        self.assertEqual(generation, rig.header()['prev'])
        self.assertEqual(['LANE-MISSING'], [event['kind'] for event in rig.events(EVENTS)])
        ledger.catch_up()
        self.assertEqual({ID}, set(ledger.progress.lines))
        self.assertEqual(marker(number=2)['key'], ledger.progress.lines[ID]['paths'][marker()['path']]['key'])
        self.assertTrue(ledger.progress.applied.startswith(rig.header()['gen'] + ':'))
        self.assertEqual(3, len(rig.events()))


class NewFileTests(Case):
    full = StopTests.full

    def catch_up(self, rig, rotate=1):
        ledger = rig.ledger()
        with mock.patch.object(donewatch, 'EVENTS_ROTATE', rotate):
            called(ledger.catch_up)
        return ledger

    def test_a_new_file_begins_at_the_size_and_not_before(self):
        rig = Rig(self)
        rig.add(marker())
        size, generation = os.stat(rig.home / EVENTS).st_size, rig.header()['gen']
        self.catch_up(rig, size + 1)
        self.assertFalse((rig.home / OLD).exists())
        self.catch_up(rig, size)  # the very first one needs no read record
        self.assertTrue((rig.home / OLD).exists())
        self.assertEqual((generation, generation), (rig.header(OLD)['gen'], rig.header()['prev']))
        self.assertEqual([], rig.events(EVENTS))

    def test_an_unread_previous_file_is_never_replaced(self):
        for what in ('none', 'the old one', 'damaged', 'unknown'):
            with self.subTest(record=what):
                rig = self.full(read=False)
                record = {'gen': rig.header(OLD)['gen'] if what == 'the old one' else 'f' * 16, 'offset': 10 ** 6,
                          'at': NOW}
                if what != 'none':
                    rig.write(READ, '{' if what == 'damaged' else json.dumps(record))
                before = rig.files()
                for _ in range(2):
                    self.catch_up(rig)
                self.assertEqual(before[OLD], rig.files()[OLD])
                self.assertEqual(before[EVENTS], rig.files()[EVENTS][:len(before[EVENTS])])
                added = rig.events()[4:]
                self.assertEqual([('EVENTS-NEAR-CAP', 'previous-file-not-read')],  # one, and not one a pass
                                 [(event['kind'], event['evidence']['state']) for event in added])

    def test_a_read_previous_file_is_replaced(self):
        rig = self.full()
        generation = rig.header()['gen']
        ledger = self.catch_up(rig)
        self.assertEqual((generation, generation), (rig.header(OLD)['gen'], rig.header()['prev']))
        self.assertEqual(3, len(rig.events(OLD)))
        ledger.record([marker(number=4)])
        self.assertEqual([marker(number=4)['key']], [event['key'] for event in rig.events(EVENTS)])
        self.assertEqual(ledger.progress.data(), rig.ledger().progress.data())

    def test_a_file_that_the_current_one_does_not_name_is_never_replaced(self):
        rig = self.full()
        rig.write(OLD, '{"gen":"%s","kind":"EVENTS-START","prev":null,"v":1}\n' % ('c' * 16))
        before = rig.files()[OLD]
        self.catch_up(rig)
        self.assertEqual(before, rig.files()[OLD])
        self.assertEqual('EVENTS-NEAR-CAP', rig.kinds()[-1])

    def test_a_full_file_goes_on_by_itself_once_it_was_read(self):
        rig = self.full(read=False)
        with open(rig.home / EVENTS, 'ab') as handle:
            handle.write(b'damaged\n')
        size = os.stat(rig.home / EVENTS).st_size
        with mock.patch.object(donewatch, 'EVENTS_STOP', size), mock.patch.object(donewatch, 'EVENTS_ROTATE', 1):
            with self.assertRaises(donewatch.EventsFull):
                rig.ledger().catch_up()
            rig.write(READ, json.dumps({'gen': rig.header()['gen'], 'offset': size, 'at': NOW}))
            called(rig.ledger().catch_up)
        self.assertEqual(['CANNOT-CHECK'], [event['kind'] for event in rig.events(EVENTS)])


class ReplayTests(Case):
    def test_the_state_is_the_same_when_it_is_lost(self):
        rig = Rig(self)
        ledger = rig.ledger()
        ledger.record([marker(), marker('QUESTION-t1.md', 2, 'QUESTION', 'present-at-start', terminal=False),
                       marker('BLOCKED-t1.md', 3, 'BLOCKED', tag_match=False)])
        ledger.record([marker('BLOCKED-t1.md', 3, 'BLOCKED', 'removed'),
                       ledger.event('SLOW-PASS', 'slow|1', evidence={'interval': 120})])
        line = ledger.progress.lines[ID]
        self.assertEqual({FOLDER + '/DONE-t1', FOLDER + '/QUESTION-t1.md'}, set(line['paths']))
        self.assertEqual({FOLDER + '/QUESTION-t1.md': marker('QUESTION-t1.md', 2)['key']}, line['baselines'])
        self.assertEqual(line['paths'][FOLDER + '/DONE-t1']['token'], line['done'])
        self.assertEqual(('BLOCKED', False), (line['newest']['state'], line['newest']['tag_match']))
        self.assertEqual({'slow|1': NOW}, ledger.progress.conditions)
        first = ledger.progress.data()
        (rig.home / STATE).unlink()
        again = rig.ledger()
        again.catch_up()
        self.assertEqual(first, again.progress.data())
        self.assertEqual(first, (rig.home / STATE).read_bytes())
        (rig.home / STATE).unlink()
        rig.now += 100
        again = rig.ledger()
        again.catch_up()
        self.assertEqual(NOW + 100, again.progress.lines[ID]['first_seen'])

    def test_what_others_wrote_during_a_pass_is_not_passed_over(self):
        rig = Rig(self, LINE + '\ncodext %s/t2 t2\n' % ROOT)
        ledger, second = rig.ledger(), 'r-' + hashlib.sha256(('codext %s/t2 t2' % ROOT).encode()).hexdigest()[:12]
        ledger.catch_up()
        rig.emit(report())
        self.assertEqual(0, rig.main('remove', ID)[0])
        kept = ledger.record([marker(), marker('DONE-t2', 2, line=second)])
        self.assertEqual({ID: {'register': 1, 'migration-list': 0}}, ledger.progress.dropped)
        self.assertEqual([second], [event['evidence']['line'] for event in kept])  # the first was removed meanwhile
        self.assertEqual(['LANE-MISSING', 'WATCH-REMOVED', 'MARKER'], rig.kinds())
        again = rig.ledger()
        again.catch_up()
        self.assertEqual(ledger.progress.data(), again.progress.data())

    def test_a_marker_after_a_drop_shows_that_the_line_was_opened_again(self):
        rig = Rig(self)
        rig.main('remove', ID)
        ledger = rig.ledger()
        ledger.catch_up()
        self.assertEqual([ID], ledger.progress.settle({ID: {'register': 2, 'migration-list': 0}}))
        rig.add(marker())  # and it is stopped before it saves its state
        again = rig.ledger()
        again.catch_up()
        self.assertEqual(({}, {ID}), (again.progress.dropped, set(again.progress.lines)))

    def test_a_done_of_another_round_does_not_end_its_line(self):
        rig = Rig(self)
        ledger = rig.ledger()
        ledger.record([marker('DONE-zz', tag_match=False)])
        self.assertIsNone(ledger.progress.lines[ID]['done'])
        ledger.record([marker()])
        self.assertEqual(ledger.progress.applied, ledger.progress.lines[ID]['done'])

    def test_a_line_removed_during_a_pass_gets_no_event_of_its_own(self):
        rig = Rig(self)
        ledger = rig.ledger()
        ledger.record([marker()])
        self.assertEqual(0, rig.main('remove', ID)[0])
        counts = {'line': ID, 'copies_register': 1, 'copies_migration_list': 0}
        events = [ledger.event('WATCH-STALE', 'stale', lane='codext', task='t1', path=FOLDER, evidence=counts),
                  marker(number=2), ledger.event('SLOW-PASS', 'slow')]
        self.assertEqual(['SLOW-PASS'], [event['kind'] for event in called(ledger.record, events)])
        self.assertEqual(['MARKER', 'WATCH-REMOVED', 'SLOW-PASS'], rig.kinds())

    def test_many_damaged_lines_take_no_memory(self):
        """Each place that passes over damaged lines: run, emit and remove."""
        def peak(action):
            tracemalloc.start()
            try:
                action()
                return tracemalloc.get_traced_memory()[1]
            finally:
                tracemalloc.stop()
        actions = {'run': lambda rig: rig.ledger().catch_up(), 'emit': lambda rig: rig.emit(report()),
                   'remove': lambda rig: rig.main('remove', ID)}
        for name, action in actions.items():
            with self.subTest(name=name), mock.patch.object(donewatch, 'PIECE', 4096):
                peaks = []
                for lines in (100, 100, 100000):  # the first one fills the caches of the interpreter
                    rig = Rig(self)
                    rig.add(marker())
                    with open(rig.home / EVENTS, 'ab') as handle:
                        handle.write(b'xx\n' * lines)
                    peaks.append(peak(lambda: action(rig)))
                self.assertLess(peaks[2], 6000000)  # 4 MB are the buffer for one of the files of the config folder
                self.assertLess(peaks[2] - peaks[1], 300000)  # a token of each would be 7 MB

    def test_a_damaged_state_is_refused(self):
        rig = Rig(self)
        rig.ledger().record([marker()])
        good = json.loads((rig.home / STATE).read_bytes())
        before = rig.files()
        cases = ['{', '[]', '{}', json.dumps(dict(good, schema=1)), json.dumps(dict(good, applied='x')),
                 json.dumps(dict(good, more=1)), json.dumps(dict(good, lines={'x': {}})),
                 json.dumps(dict(good, lines={ID: dict(good['lines'][ID], paths={'/a': 1})})),
                 json.dumps(dict(good, dropped={ID: {'register': -1, 'migration-list': 0}})),
                 json.dumps(dict(good, conditions={'a': True})), json.dumps(dict(good, spools={'codext': 1})),
                 json.dumps(dict(good, cursors=[]))]
        for text in cases:
            with self.subTest(text=text[:60]):
                rig.write(STATE, text)
                self.assertIn('REFUSED the state file of register mode', str(called(rig.ledger)))
                self.check_refused(3, 'the state file of register mode', rig.main('remove', ID))
        self.assertEqual(before[EVENTS], rig.files()[EVENTS])
        rig.write(STATE, json.dumps(dict(good, cursors={'codext': FOLDER},
                                         spools={'codext': {'gen': 'a' * 16, 'read': 5}})))
        self.assertIsInstance(called(rig.ledger), donewatch.Ledger)

    def test_a_damaged_line_is_passed_and_said_once(self):
        other = json.dumps(dict(marker(number=9), kind='NEWS')).encode()
        for damage in (b'rubbish', b'', b'\xff\x00', b'[1]', other, b'z' * 20000, b'\n'.join([b'a', b'b', b'c'])):
            with self.subTest(damage=damage[:20]):
                rig = Rig(self)
                rig.add(marker())
                size = os.stat(rig.home / EVENTS).st_size
                with open(rig.home / EVENTS, 'ab') as handle:
                    handle.write(damage + b'\n')
                rig.add(marker('BLOCKED-t1.md', 2, 'BLOCKED'))
                for time_of in range(3):  # at first, again with its state, and as if it was stopped before it saved it
                    ledger = rig.ledger()
                    called(ledger.catch_up)
                    self.assertEqual(2, len(ledger.progress.lines[ID]['paths']))
                    if time_of == 1:
                        (rig.home / STATE).unlink()
                said = [json.loads(raw) for raw in rig.lines(EVENTS) if b'CANNOT-CHECK' in raw]
                self.assertEqual(1, len(said))
                self.assertEqual((['events-replaced'], str(rig.home / EVENTS)),
                                 (said[0]['cannot_check'], said[0]['path']))
                self.assertEqual({'state': 'damaged-line', 'first': '%s:%d' % (rig.header()['gen'], size),
                                  'count': damage.count(b'\n') + 1}, said[0]['evidence'])

    def test_no_damaged_line_is_passed_in_silence(self):
        """Not behind one that was said before the state was lost, and not when the event about it was not written."""
        def damage(rig):
            with open(rig.home / EVENTS, 'ab') as handle:
                handle.write(b'damaged\n')

        def said(rig):
            return [json.loads(raw)['evidence']['count'] for raw in rig.lines(EVENTS) if b'CANNOT-CHECK' in raw]
        rig = Rig(self)
        rig.add(marker())
        damage(rig)
        called(rig.ledger().catch_up)
        (rig.home / STATE).unlink()
        damage(rig)
        damage(rig)
        called(rig.ledger().catch_up)
        self.assertEqual([1, 2], said(rig))
        ledger = rig.ledger()
        damage(rig)
        with mock.patch.object(donewatch.os, 'fsync', Failing(os.fsync, 5)):
            with self.assertRaises(OSError):
                ledger.record([marker(number=2)])
        self.assertEqual([1, 2], said(rig))
        called(ledger.record, [marker(number=2)])
        self.assertEqual([1, 2, 1], said(rig))
        self.assertEqual(marker(number=2)['key'], json.loads(rig.lines(EVENTS)[-2])['key'])

    def test_files_that_were_moved_away_are_said_and_unread_markers_come_again(self):
        rig = Rig(self)
        ledger = rig.ledger()
        ledger.record([marker()])
        middle = ledger.progress.applied
        ledger.record([marker('BLOCKED-t1.md', 2, 'BLOCKED')])
        applied = ledger.progress.applied
        generation, offset = middle.split(':')
        rig.write(READ, json.dumps({'gen': generation, 'offset': int(offset), 'at': NOW}))
        (rig.home / EVENTS).unlink()
        rig.emit(report())
        for _ in range(2):
            ledger = rig.ledger()
            called(ledger.catch_up)
            self.assertEqual({FOLDER + '/DONE-t1'}, set(ledger.progress.lines[ID]['paths']))  # that one was read
            self.assertIsNone(ledger.progress.lines[ID]['newest'])
            self.assertEqual(middle, ledger.progress.lines[ID]['done'])
        said = rig.events()[1:]
        self.assertEqual([['events-replaced']], [event['cannot_check'] for event in said])
        self.assertEqual({'state': 'files-replaced', 'applied': applied}, said[0]['evidence'])

    def test_what_was_read_is_known_across_generations(self):
        def forget(record):
            progress = donewatch.Progress()
            progress.applied = 'b' * 16 + ':900'
            for number, token in enumerate(('a' * 16 + ':100', 'b' * 16 + ':100', 'b' * 16 + ':900')):
                progress.apply(marker('DONE-%d' % number, number), token, NOW)
            progress.forget_unread(record)
            return sorted(path[-1] for path in progress.lines[ID]['paths'])
        self.assertEqual([], forget(None))
        self.assertEqual([], forget(('c' * 16, 10 ** 9)))
        self.assertEqual(['0'], forget(('a' * 16, 100)))
        self.assertEqual([], forget(('a' * 16, 99)))
        self.assertEqual(['0', '1'], forget(('b' * 16, 100)))
        self.assertEqual(['0', '1', '2'], forget(('b' * 16, 900)))


class EmitTests(Case):
    def test_it_adds_the_rest_and_says_what_it_did(self):
        rig = Rig(self)
        self.check_said('written', rig.emit(report('LANE-STALE', task='t1', path='/a b', session='orc-main', panes=2,
                                                   other=True)))
        self.assertEqual([{'v': 1, 'at': donewatch.stamp(NOW), 'source': 'lane-check', 'kind': 'LANE-STALE',
                           'lane': 'codext', 'task': 't1', 'path': '/a b', 'cannot_check': [],
                           'evidence': {'session': 'orc-main', 'panes': 2, 'other': True},
                           'key': '["lane-check","LANE-STALE","codext","/a b","orc-main",""]'}], rig.events())
        self.assertFalse((rig.home / STATE).exists())  # that is run's alone

    def test_it_needs_a_register_and_no_run(self):
        rig = Rig(self)
        rig.write('donewatch.json', json.dumps({'users': {'codext': [ROOT]}}))
        before = rig.files()
        self.check_refused(2, 'emit needs register mode', rig.emit(report()))
        self.assertEqual(before, rig.files())
        rig.write('donewatch.json', json.dumps(rig.document))
        with donewatch.file_lock(str(rig.home / 'donewatch.run.lock'), blocking=False):
            self.check_said('written', rig.emit(report()))

    def test_emit_cannot_write_a_marker(self):
        rig = Rig(self)
        kinds = {kind for source in donewatch.KINDS.values() for kind in source}
        for kind in sorted(kinds - set(donewatch.KINDS['lane-check'])) + ['RATE-LIMITED', 'NEWS', '', 5, None, []]:
            with self.subTest(kind=kind):
                self.check_refused(3, 'kind is not one that lane-check reports', rig.emit(report(kind)))
        for source in ('watcher', 'lanesup', ''):
            with self.subTest(source=source):
                self.assertEqual('usage 2',
                                 rig.main('emit', '--source', source, stdin=json.dumps(report()).encode())[0])
        self.assertEqual([], rig.events())

    def test_emit_refuses_unknown_missing_and_repeated_members(self):
        rig, good = Rig(self), report()
        for name in sorted(good):
            self.check_refused(3, 'lacks a member: ' + name,
                               rig.emit({key: value for key, value in good.items() if key != name}))
        for name in ('v', 'at', 'source', 'key', 'session', '\x1b[31m'):
            with self.subTest(name=name):
                self.check_refused(3, 'unknown member: ' + name.replace('\x1b', '?'),
                                   rig.emit(dict(good, **{name: 1})))
        text = json.dumps(good)
        for raw, word in ((text[:-1] + ', "lane": "agy"}', 'gives one member twice'),
                          (text.replace('"evidence": {}', '"evidence": {"a": 1, "a": 2}'), 'gives one member twice'),
                          (text.replace('"evidence": {}', '"evidence": {"a": NaN}'), 'NaN or Infinity'),
                          (text.replace('"evidence": {}', '"evidence": {"a": -Infinity}'), 'NaN or Infinity'),
                          (text + text, 'not valid JSON'), ('', 'not valid JSON'), ('\xff', 'not valid JSON'),
                          ('[]', 'not a JSON object'),
                          ('null', 'not a JSON object')):
            with self.subTest(raw=raw[:30]):
                self.check_refused(3, word, rig.emit(raw.encode('latin-1')))
        answer = rig.emit(b'[' * 5000)  # which of the two is found first depends on the version of Python
        self.check_refused(3, 'nested too deeply' if 'nested' in answer[2] else 'not valid JSON', answer)
        self.assertFalse((rig.home / EVENTS).exists())

    def test_deeply_nested_json_is_refused_and_is_a_damaged_line(self):
        """Valid JSON. How much of it the parser takes depends on the version of Python; the answer does not."""
        for depth in (500, 3000):
            nested = '[' * depth + ']' * depth
            with self.subTest(depth=depth, what='emit'):
                rig = Rig(self)
                text = json.dumps(report(session='deep')).replace('"deep"', nested)
                self.assertLess(len(text), 8192)
                self.check_refused(3, 'donewatch: refused: ', rig.emit(text.encode()))
                self.assertFalse((rig.home / EVENTS).exists())
            for line in (text, json.dumps(marker(session='deep')).replace('"deep"', nested)):
                with self.subTest(depth=depth, what='line', line=line[:30]):
                    self.assertIn(nested, line)
                    rig = Rig(self)
                    rig.add(marker())
                    with open(rig.home / EVENTS, 'ab') as handle:
                        handle.write(line.encode() + b'\n')
                    rig.add(marker('BLOCKED-t1.md', 2, 'BLOCKED'))
                    ledger = rig.ledger()
                    called(ledger.catch_up)
                    self.assertEqual(2, len(ledger.progress.lines[ID]['paths']))
                    self.assertEqual([1], [json.loads(raw)['evidence']['count'] for raw in rig.lines(EVENTS)
                                           if b'CANNOT-CHECK' in raw])

    def test_a_parser_that_takes_more_than_the_writer_changes_nothing(self):
        """A newer Python may read a deeper nesting than it writes. The values are checked before the key is made."""
        deep = []
        for _ in range(3000):
            deep = [deep]
        for place in ('session', 'subkey', 'lane', 'path'):
            with self.subTest(place=place):
                rig, given = Rig(self), report()
                given['evidence' if place in ('session', 'subkey') else place] = \
                    {place: deep} if place in ('session', 'subkey') else deep
                with mock.patch.object(donewatch, 'strict_json', side_effect=[rig.document, given]):
                    self.check_refused(3, 'donewatch: refused: ', rig.emit(b'{}'))
                self.assertFalse((rig.home / EVENTS).exists())
        while deep:  # one by one, or the end of it would nest as deeply
            deep = deep[0]

    def test_every_value_is_checked(self):
        rig = Rig(self)
        long_name = 'a' * 33
        for change, word in (({'lane': 'Codext'}, 'lane'), ({'lane': ''}, 'lane'), ({'lane': 5}, 'lane'),
                             ({'lane': 'a\n'}, 'lane'), ({'task': ''}, 'task'), ({'task': 'a' * 65}, 'task'),
                             ({'task': 'a/b'}, 'task'), ({'path': 'a'}, 'path'), ({'path': '/' + 'a' * 512}, 'path'),
                             ({'path': '/\u00e9'}, 'path'), ({'path': '/a\n'}, 'path'), ({'path': '/\x7f'}, 'path'),
                             ({'evidence': []}, 'evidence'), ({'evidence': {'A': 1}}, 'evidence'),
                             ({'evidence': {long_name: 1}}, 'evidence'), ({'evidence': {'a': 1.0}}, 'evidence'),
                             ({'evidence': {'a': None}}, 'evidence'), ({'evidence': {'a': [1]}}, 'evidence'),
                             ({'evidence': {'a': {}}}, 'evidence'), ({'evidence': {'a': 'x\ny'}}, 'evidence'),
                             ({'evidence': {'a': '\u2028'}}, 'evidence'),
                             ({'evidence': {'a%d' % n: n for n in range(17)}}, 'evidence'),
                             ({'cannot_check': None}, 'cannot_check'), ({'cannot_check': ['x']}, 'cannot_check'),
                             ({'cannot_check': [['symlink']]}, 'cannot_check'),
                             ({'cannot_check': ['symlink'] * 5}, 'cannot_check'),
                             ({'kind': 'CANNOT-CHECK'}, 'cannot_check')):
            with self.subTest(change=change):
                self.check_refused(3, word, rig.emit(dict(report(), **change)))
        self.assertFalse((rig.home / EVENTS).exists())
        for number, change in enumerate(({'evidence': {'a%d' % n: n for n in range(16)}}, {'path': '/' + 'a' * 511},
                                         {'evidence': {'a' * 32: -5}}, {'evidence': {'a': ''}}, {'task': 'a' * 64},
                                         {'cannot_check': ['symlink'] * 4})):
            with self.subTest(change=change):
                self.check_said('written', rig.emit(dict(report(lane='lane%d' % number), **change)))
        self.assertTrue((rig.home / EVENTS).read_bytes().isascii())

    def test_stdin_is_read_to_8_kib_and_one_byte(self):
        class Endless(io.RawIOBase):
            given = 0

            def readable(self):
                return True

            def readinto(self, room):
                room[:] = b' ' * len(room)
                self.given += len(room)
                return len(room)
        rig, endless = Rig(self), Endless()
        with mock.patch.object(io, 'BytesIO', lambda data: endless):
            answer = rig.emit(b'')
        self.check_refused(3, 'longer than 8192 bytes', answer)
        self.assertEqual(8193, endless.given)
        text = json.dumps(report()).encode()
        self.check_said('written', rig.emit(text + b' ' * (8192 - len(text))))
        self.check_refused(3, 'longer than 8192 bytes', rig.emit(text + b' ' * (8193 - len(text))))

    def test_a_string_of_200_characters_is_accepted_and_201_refused(self):
        rig = Rig(self)
        self.check_said('written', rig.emit(report(subkey='s' * 200)))
        self.check_refused(3, 'evidence', rig.emit(report(subkey='s' * 201)))
        self.assertEqual(['s' * 200], [event['evidence']['subkey'] for event in rig.events()])

    def test_emit_takes_a_null_lane_and_an_account_that_is_not_configured(self):
        rig = Rig(self)
        for lane in (None, 'nobody-configured', '_x'):
            self.check_said('written', rig.emit(report('LANE-EXTRA', lane=lane)))
        self.assertEqual([None, 'nobody-configured', '_x'], [event['lane'] for event in rig.events()])

    def test_two_objects_that_differ_only_in_subkey_are_two_events(self):
        rig = Rig(self)
        pairs = [dict(subkey='a'), dict(subkey='b'), dict(session='a'), dict(session='a', subkey='a'), {},
                 dict(session='a","b'), dict(session='a', subkey='b')]
        for evidence in pairs:
            self.check_said('written', rig.emit(report(**evidence)))
        self.check_said('written', rig.emit(report(path='/a')))
        for evidence in pairs + [dict(session='', subkey=''), dict(session='a', subkey='a', panes=5)]:
            self.check_said('unchanged', rig.emit(report(**evidence)))
        self.check_said('unchanged', rig.emit(report(task='t9')))
        self.assertEqual(8, len(rig.events()))

    def test_lane_ok_is_taken_for_a_whole_lane_user_only(self):
        rig, why = Rig(self), 'LANE-OK speaks for all sessions of one lane user'
        before = rig.files()
        for more in ({'session': 'a'}, {'subkey': 'a'}, {'session': 'a', 'subkey': 'b'}, {'session': ''},
                     {'lane': None}, {'lane': None, 'sessions': 2}):
            with self.subTest(more=more):
                self.check_refused(3, why, rig.emit(report('LANE-OK', **more)))
                self.assertEqual(before, rig.files())
        self.check_said('written', rig.emit(report('LANE-OK', sessions=2, host='h1')))
        self.assertEqual([{'sessions': 2, 'host': 'h1'}], [event['evidence'] for event in rig.events()])
        # The rule is for what emit takes. One that stands in a file is read as before, and is no damage.
        rig.add(donewatch.make_event(NOW, 'lane-check', 'LANE-OK', 'k', 'agy', evidence={'session': 'a'}))
        self.check_said('written', rig.emit(report()))

    def test_every_reason_of_the_lane_check_is_accepted(self):
        """The words are taken from the source of tools/lanecheck, where each stands as the program gives it."""
        import lane_check
        found = set()
        for name in ('lane_check.py', 'lane_io.py', 'lane_register.py'):
            for node in ast.walk(ast.parse((KIT / 'tools' / 'lanecheck' / name).read_text(encoding='utf-8'))):
                values = []
                if isinstance(node, ast.Call):
                    called_name = getattr(node.func, 'id', getattr(node.func, 'attr', None))
                    if called_name in ('Refused', 'Look', 'Answer'):
                        values = node.args[:1]
                    elif called_name == '_reason':  # what an absent file or folder is called
                        values = node.args[2:3]
                    values += [one.value for one in node.keywords if one.arg == 'reason']
                elif isinstance(node, ast.Assign) and 'reason' in {
                        name.id for target in node.targets for name in ast.walk(target) if isinstance(name, ast.Name)}:
                    values = [node.value]
                for value in values:
                    found |= {one.value for one in ast.walk(value)
                              if isinstance(one, ast.Constant) and isinstance(one.value, str)
                              and donewatch.re.fullmatch('[a-z]+(-[a-z]+)+|symlink', one.value)}
        self.assertLessEqual({'register-row', 'proc-hidden', 'file-too-large', 'unsafe-folder', 'unsafe-file',
                              'io-error', 'call-timeout', 'route-failed', 'register-unreadable', 'pass-deadline'},
                             found)
        self.assertIn("('io-error', 'ENOENT') if error.reason == 'no-such-file'",
                      (KIT / 'tools' / 'lanecheck' / 'lane_check.py').read_text(encoding='utf-8'))
        found.remove('no-such-file')  # as that line says, it never leaves the program as a reason
        rig = Rig(self)
        for number, reason in enumerate(sorted(found)):
            with self.subTest(reason=reason):
                self.check_said('written', rig.emit(report('CANNOT-CHECK', 'lane%d' % number, cannot_check=[reason])))
        kinds = [word if word == 'CANNOT-CHECK' else 'LANE-' + word for word in lane_check.PRINTED] + ['LANE-OK']
        self.assertEqual(set(kinds), set(donewatch.KINDS['lane-check']) - {'RATE-LIMITED'})
        for kind in kinds:
            with self.subTest(kind=kind):
                self.check_said('written', rig.emit(report(
                    kind, 'kinds', cannot_check=['symlink'] if kind == 'CANNOT-CHECK' else [])))


class RepeatTests(Case):
    """What emit remembers. Each rule is tried with its memory, and with one that is built again from the files."""

    @staticmethod
    def times(keys):
        """{hash: last time} of a memory's keys, whatever their lanes."""
        return {name: at for both in keys.values() for some in both.values() for name, at in some.items()}

    def both(self, rig):
        for lost in (False, True):
            if lost:
                (rig.home / MEMORY).unlink()
            yield lost

    def test_the_same_missing_lane_is_one_event_an_hour(self):
        rig = Rig(self)
        self.check_said('written', rig.emit(report()))
        for _ in self.both(rig):
            for later in (0, 1, 3599):
                rig.now = NOW + later
                self.check_said('unchanged', rig.emit(report()))
        rig.now = NOW + 3600
        self.check_said('written', rig.emit(report()))
        self.assertEqual(2, len(rig.events()))

    def test_a_good_session_beside_a_missing_one_makes_no_loop(self):
        """A check every 5 minutes: one event, whether or not each check also tries a LANE-OK for the good session."""
        for tries in (False, True):
            with self.subTest(tries=tries):
                rig, said = Rig(self), []
                for number in range(6):
                    rig.now = NOW + number * 300
                    if tries:
                        rig.emit(report('LANE-OK', session='a'))
                    said.append(rig.emit(report(session='b'))[1])
                self.assertEqual(['written\n'] + ['unchanged\n'] * 5, said)
                self.assertEqual(['LANE-MISSING'], [event['kind'] for event in rig.events()])

    def test_a_key_whose_time_lies_ahead_does_not_silence(self):
        for lost in (False, True):
            with self.subTest(lost=lost):
                rig = Rig(self)
                rig.emit(report())
                rig.now = NOW - 1  # the clock was set back
                if lost:
                    (rig.home / MEMORY).unlink()
                self.check_said('written', rig.emit(report()))
                self.check_said('unchanged', rig.emit(report()))

    def test_a_clock_that_was_set_back_starts_a_new_hour_of_a_budget(self):
        rig = Rig(self)
        for number in range(12):
            self.check_said('written', rig.emit(report('LANE-EXTRA', subkey='%d' % number)))
        self.check_said('rate-limited', rig.emit(report('LANE-EXTRA', subkey='x')))
        rig.now = NOW - 7200
        self.check_said('written', rig.emit(report('LANE-EXTRA', subkey='y')))

    def test_lane_ok_ends_the_conditions_of_its_lane_only(self):
        for lost in (False, True):
            with self.subTest(lost=lost):
                rig = Rig(self)

                def emit(*args, **more):
                    if lost:
                        with contextlib.suppress(FileNotFoundError):
                            (rig.home / MEMORY).unlink()
                    return rig.emit(report(*args, **more))
                for lane in ('codext', 'agy', None):
                    self.check_said('written', emit(lane=lane))
                    self.check_said('written', emit('LANE-STALE', lane=lane, session='a'))
                self.check_said('written', emit('LANE-OK'))
                self.check_said('unchanged', emit('LANE-OK'))
                self.check_said('unchanged', emit(lane='agy'))
                self.check_said('unchanged', emit(lane=None))
                self.check_said('written', emit())
                self.check_said('unchanged', emit())
                self.check_said('written', emit('LANE-OK'))  # news again, after a condition
                self.check_said('written', emit('LANE-STALE', session='a'))
                self.check_said('unchanged', emit('LANE-STALE', lane='agy', session='a'))

    def test_thirteen_missing_lanes_of_one_user_are_thirteen_events(self):
        rig = Rig(self)
        for number in range(13):
            self.check_said('written', rig.emit(report(session='s%d' % number)))
        for number in range(12):  # and they took nothing of the budget
            self.check_said('written', rig.emit(report('LANE-STALE', session='s%d' % number)))
        self.check_said('rate-limited', rig.emit(report('LANE-STALE', session='s12')))
        self.check_said('written', rig.emit(report(session='s13')))

    def test_null_lanes_share_one_budget(self):
        rig = Rig(self)
        for number in range(12):
            self.check_said('written', rig.emit(report('LANE-EXTRA', lane=None, subkey='%d' % number)))
        self.check_said('rate-limited', rig.emit(report('LANE-STALE-PROMPT', lane=None, path='/a')))
        self.check_said('written', rig.emit(report('LANE-EXTRA', lane='agy')))
        self.check_said('written', rig.emit(report(lane=None)))

    def test_the_first_drop_and_the_next_event_after_the_hour_say_the_counts(self):
        for lost in (False, True):
            with self.subTest(lost=lost):
                rig = Rig(self)
                for number in range(12):
                    rig.now = NOW + number
                    self.check_said('written', rig.emit(report('LANE-EXTRA', subkey='%d' % number)))
                for number in range(3):
                    self.check_said('rate-limited', rig.emit(report('LANE-STALE', session='%d' % number)))
                self.check_said('rate-limited', rig.emit(report('LANE-NO-LAUNCHER')))
                self.check_said('written', rig.emit(report('LANE-EXTRA', lane='agy')))
                self.check_said('unchanged', rig.emit(report('LANE-EXTRA', subkey='3')))
                limited = [event for event in rig.events() if event['kind'] == 'RATE-LIMITED']
                self.assertEqual([('codext', {'state': 'begin', 'limit': 12, 'dropped_kind': 'LANE-STALE'})],
                                 [(event['lane'], event['evidence']) for event in limited])
                if lost:
                    (rig.home / MEMORY).unlink()  # then only the first drop is known: the file holds no other
                    self.check_said('rate-limited', rig.emit(report('LANE-STALE', session='x')))
                rig.now = NOW + 3600
                self.check_said('written', rig.emit(report('LANE-STALE', session='0')))
                last = rig.events()[-2:]
                counts = {'dropped': 2, 'dropped_lane_stale': 2} if lost else \
                    {'dropped': 4, 'dropped_lane_stale': 3, 'dropped_lane_no_launcher': 1}
                self.assertEqual(['RATE-LIMITED', 'LANE-STALE'], [event['kind'] for event in last])
                self.assertEqual(dict(counts, state='end', written=12), last[0]['evidence'])
                for number in range(11):
                    self.check_said('written', rig.emit(report('LANE-EXTRA', subkey='n%d' % number)))
                self.check_said('rate-limited', rig.emit(report('LANE-EXTRA', subkey='n11')))

    def test_a_memory_built_again_is_the_one_that_was_lost(self):
        rig = Rig(self)
        for number in range(40):
            rig.now = NOW + number * 200
            kind, lane = ('LANE-MISSING', 'LANE-STALE', 'LANE-OK', 'LANE-EXTRA')[number % 4], number % 3
            one = report(kind, ('codext', 'agy')[lane % 2]) if kind == 'LANE-OK' else \
                report(kind, ('codext', 'agy', None)[lane], session='s%d' % (number % 5))
            self.assertEqual(0, rig.emit(one)[0])
        memory = (rig.home / MEMORY).read_bytes()
        (rig.home / MEMORY).unlink()
        journal = rig.journal()
        with journal.lock(), journal.files(writing=True) as files:
            again = donewatch.Memory.load(journal)
            again.catch_up(journal, files, rig.now)
        kept = json.loads(memory)
        self.assertEqual((kept['applied'], kept['budgets']), (again.applied, again.budgets))
        self.assertEqual({name: at for name, at in self.times(kept['keys']).items() if rig.now - at < 3600},
                         self.times(again.keys))

    def test_a_damaged_memory_is_built_again(self):
        for text in ('{', '[]', '{"v":1}', '{"applied":"x","budgets":{},"keys":{},"v":1}',
                     '{"applied":"%s:78","budgets":{},"keys":{"a":[1]},"v":1}' % ('a' * 16)):
            with self.subTest(text=text):
                rig = Rig(self)
                rig.emit(report())
                rig.write(MEMORY, text)
                self.check_said('unchanged', rig.emit(report()))
                json.loads((rig.home / MEMORY).read_bytes())
        rig = Rig(self)
        rig.emit(report())
        os.rename(rig.home / MEMORY, rig.home / 'real')
        os.symlink('real', rig.home / MEMORY)
        self.check_said('unchanged', rig.emit(report()))
        self.assertFalse((rig.home / MEMORY).is_symlink())

    def test_the_memory_is_bounded(self):
        self.assertEqual(4096, donewatch.KEYS_MAX)
        rig = Rig(self)
        with mock.patch.object(donewatch, 'KEYS_MAX', 5):
            for number in range(9):
                rig.now = NOW + number
                rig.emit(report(session='s%d' % number))
            rig.emit(report(session='s8'))
            self.assertEqual({NOW + number for number in range(4, 9)},
                             set(self.times(json.loads((rig.home / MEMORY).read_bytes())['keys']).values()))
        rig.now = NOW + 5000
        rig.emit(report(session='last'))
        self.assertEqual(1, len(self.times(json.loads((rig.home / MEMORY).read_bytes())['keys'])))

    def test_a_long_file_is_taken_in_within_seconds(self):
        """The time grows with the events, not with the events times the keys: 20000 of them, all of the last hour."""
        rig = Rig(self)
        rig.add(*[donewatch.make_event(NOW, 'lane-check', 'LANE-MISSING', 'k%d' % n, 'codext') for n in range(20000)])
        begun = time.process_time()
        self.check_said('written', rig.emit(report()))
        self.assertLess(time.process_time() - begun, 20)  # it takes about one; with the product it took minutes
        self.assertEqual(4096, len(self.times(json.loads((rig.home / MEMORY).read_bytes())['keys'])))

    def test_a_damaged_line_may_have_been_a_lane_ok(self):
        rig = Rig(self)
        rig.emit(report())
        with open(rig.home / EVENTS, 'ab') as handle:
            handle.write(b'damaged\n')
        code, out, err = rig.emit(report())
        self.assertEqual((0, 'written\n', 1), (code, out, len(err.splitlines())))
        self.assertIn('1 damaged lines', err)
        self.check_said('unchanged', rig.emit(report()))

    def test_a_memory_that_cannot_be_saved_loses_nothing(self):
        rig, real = Rig(self), os.replace
        rig.emit(report())

        def replace(source, target):
            if target.endswith(MEMORY):
                raise OSError(28, 'No space left on device')
            return real(source, target)
        with mock.patch.object(donewatch.os, 'replace', replace):
            code, out, err = rig.emit(report(session='b'))
        self.assertEqual((0, 'written\n', 1), (code, out, len(err.splitlines())))
        self.assertIn('the memory of emit was not saved', err)
        self.check_said('unchanged', rig.emit(report(session='b')))


class RemoveTests(Case):
    def test_it_writes_one_event_and_nothing_else(self):
        rig = Rig(self, LINE + '\n' + LINE + '\n')
        before = rig.files()
        self.assertEqual((0, 'removed %s\n' % ID, ''), rig.main('remove', ID))
        after = rig.files()
        after.pop(EVENTS)
        self.assertEqual(before, after)
        event = rig.events()[0]
        self.assertEqual(('watcher', 'WATCH-REMOVED', 'codext', 't1', FOLDER),
                         tuple(event[name] for name in ('source', 'kind', 'lane', 'task', 'path')))
        self.assertEqual({'line': ID, 'copies_register': 2, 'copies_migration_list': 0}, event['evidence'])

    def test_an_unknown_id_is_refused(self):
        rig = Rig(self)
        for name in ('r-000000000000', 'w-000000000000', 'x', ''):
            self.check_refused(3, 'no line that is watched has that id', rig.main('remove', name))
        self.assertEqual([], rig.events())

    def test_a_refusal_makes_and_changes_no_file(self):
        def everything(rig):
            return {path.name: (path.read_bytes(), path.stat().st_mtime_ns) for path in rig.home.iterdir()}
        rig = Rig(self)
        before = everything(rig)
        self.check_refused(3, 'no line that is watched', rig.main('remove', 'r-000000000000'))
        self.assertEqual(before, everything(rig))
        self.assertEqual(0, rig.main('remove', ID)[0])
        with open(rig.home / EVENTS, 'ab') as handle:
            handle.write(b'torn')  # the next writer cuts it off, and this is none
        before = everything(rig)
        for name in ('r-000000000000', ID):
            self.check_refused(3, 'no line that is watched', rig.main('remove', name))
            self.assertEqual(before, everything(rig))

    def test_it_says_that_it_passed_over_damaged_lines(self):
        rig = Rig(self)
        rig.add(marker())
        size = os.stat(rig.home / EVENTS).st_size
        with open(rig.home / EVENTS, 'ab') as handle:
            handle.write(b'a\nb\n')
        code, out, err = rig.main('remove', ID)
        self.assertEqual((0, 'removed %s\n' % ID), (code, out))
        self.assertEqual('donewatch: 2 damaged lines of the events files were passed over, the first at %s:%d\n'
                         % (rig.header()['gen'], size), err)

    def test_a_second_remove_is_refused_before_and_after_run_applied_the_first(self):
        rig = Rig(self)
        self.assertEqual(0, rig.main('remove', ID)[0])
        self.check_refused(3, 'no line that is watched', rig.main('remove', ID))
        ledger = rig.ledger()
        ledger.catch_up()
        self.assertEqual({ID: {'register': 1, 'migration-list': 0}}, ledger.progress.dropped)
        self.check_refused(3, 'no line that is watched', rig.main('remove', ID))
        self.assertEqual(1, len(rig.events()))

    def test_a_line_appended_again_before_run_applied_the_remove_opens_again(self):
        rig = Rig(self)
        rig.main('remove', ID)
        rig.write('register.txt', LINE + '\n' + LINE + '\n')
        ledger = rig.ledger()
        ledger.catch_up()
        counts = donewatch.counts_of(donewatch.read_lines(donewatch.load_config(str(rig.home / 'donewatch.json'))))
        self.assertEqual([ID], ledger.progress.settle(counts))
        self.assertEqual({}, ledger.progress.dropped)

    def test_a_line_that_was_appended_again_can_be_removed_again(self):
        rig = Rig(self)
        rig.main('remove', ID)
        rig.write('register.txt', LINE + '\n' + LINE + '\n')
        self.assertEqual(0, rig.main('remove', ID)[0])
        self.check_refused(3, 'no line that is watched', rig.main('remove', ID))
        self.assertEqual([1, 2], [event['evidence']['copies_register'] for event in rig.events()])

    def test_the_counts_of_each_file(self):
        progress = donewatch.Progress()

        def settle(register, migration, then=(2, 1)):
            progress.drop(ID, {'register': then[0], 'migration-list': then[1]})
            opened = progress.settle({ID: {'register': register, 'migration-list': migration}})
            return opened, [tuple(one.values()) for one in progress.dropped.values()]
        self.assertEqual(([], [(2, 1)]), settle(2, 1))
        self.assertEqual(([ID], []), settle(3, 1))
        self.assertEqual(([ID], []), settle(1, 2))  # each file is compared with itself
        self.assertEqual(([], [(1, 1)]), settle(1, 1))  # a trimmed file is the new measure
        self.assertEqual(([ID], []), settle(2, 1, (1, 1)))
        progress.drop(ID, {'register': 1, 'migration-list': 0})
        self.assertEqual(([], {}), (progress.settle({}), progress.dropped))

    def test_a_line_of_the_migration_list(self):
        rig = Rig(self, '')
        for field, text in (('marker_list', FOLDER + '/DONE-t1\n'), ('marker_seen', ''),
                            ('lane_register', 'codext m\n')):
            rig.document[field] = rig.write(field, text)
        rig.write('donewatch.json', json.dumps(rig.document))
        self.assertEqual(0, rig.main('remove', ID)[0])
        self.assertEqual({'line': ID, 'copies_register': 0, 'copies_migration_list': 1}, rig.events()[0]['evidence'])
        self.check_refused(3, 'no line that is watched', rig.main('remove', ID))

    def test_list_leaves_a_removed_line_out(self):
        rig = Rig(self)
        self.assertIn(ID, rig.main('list')[1])
        rig.main('remove', ID)
        before = rig.files()
        self.assertNotIn(ID, rig.main('list')[1])
        self.assertEqual(before, rig.files())
        rig.write('register.txt', LINE + '\n' + LINE + '\n')
        self.assertIn(ID, rig.main('list')[1])


if __name__ == '__main__':
    unittest.main()
