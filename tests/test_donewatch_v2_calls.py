"""Register mode of donewatch (kittrial-wxae, slice S4a): the calls of a pass, their records, and what they say.

Every test runs on temporary files, as the calling user. There is no real sudo here, no other user and no lane folder: a
script stands in the place of sudo and is started by the program's own function. Where time matters the clock is a
simulated one. A test of signals runs in a forked child, which has one thread whatever runs the suite.
"""
import ast
import contextlib
import errno
import json
import os
import re
import shutil
import signal
import stat
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path
from unittest import mock

KIT = Path(__file__).resolve().parents[1]
PROGRAM, HELPER = (KIT / 'tools' / 'donewatch' / name for name in ('donewatch.py', 'donewatch_list.py'))
sys.path.insert(0, str(KIT / 'tools' / 'donewatch'))
try:
    import donewatch
except ImportError:
    donewatch = None

NEEDS_LINUX = unittest.skipUnless(sys.platform.startswith('linux'), 'register mode needs Linux')
SUDO, STAT = '/usr/bin/sudo', '/usr/bin/stat'
LIST = '/usr/local/libexec/orchestra-donewatch-list'
NEEDED = ('Batch', 'CallRecords', 'ListCall', 'StatCall', 'Program', 'launch', 'helper_fault', 'next_cursor',
          'list_folders', 'stat_calls', 'NoEvidence')
#: Seconds until a test gives up. Nothing here takes more than a few; a busy machine may.
LIMIT = 60
ROOT = '/home/lane1/rev'
#: Two times in ns that a floating-point number holds exactly: the stat of uutils passes a time through one.
HALF, LATER = 1700000000500000000, 1700000100500000000


def eventually(what, limit=LIMIT):
    """What ``what()`` returns once that is true, or its last value at the limit."""
    end = time.monotonic() + limit
    while True:
        found = what()
        if found or time.monotonic() > end:
            return found
        time.sleep(0.01)


def in_child(action):
    """What ``action()`` returns in a forked child, by way of JSON. A crash there is a failure here, and no error."""
    reader, writer = os.pipe()
    child = os.fork()
    if not child:
        try:
            os.close(reader)
            signal.alarm(LIMIT * 2)
            for number in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
                signal.signal(number, signal.default_int_handler)
            signal.pthread_sigmask(signal.SIG_SETMASK, ())
            try:
                answer = json.dumps(action())
            except BaseException as error:
                answer = json.dumps('CRASHED %r' % error)
            data = answer.encode()
            while data:
                data = data[os.write(writer, data):]
        finally:
            os._exit(0)
    os.close(writer)
    with os.fdopen(reader, 'rb') as stream:
        said = stream.read()
    os.waitpid(child, 0)
    if not said:
        raise AssertionError('the child said nothing')
    return json.loads(said)


def alive(pid):
    try:
        return donewatch.process_state(pid)[0] != 'Z'
    except OSError:
        return False


class Case(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(donewatch, 'tools/donewatch/donewatch.py is absent')
        for name in NEEDED:
            self.assertTrue(hasattr(donewatch, name), 'donewatch has no %s' % name)
        self.base = Path(os.path.realpath(tempfile.mkdtemp(prefix='dw')))
        self.addCleanup(shutil.rmtree, self.base, True)
        self.home, self.calls = self.base / 'pm', self.base / 'calls.txt'
        self.home.mkdir(mode=0o700)

    def sudo(self, body, name='sudo'):
        """A script that takes the place of sudo. It notes its call; then $user is the lane user, $@ the program."""
        path = self.base / name
        path.write_text('#!/bin/sh\nuser=$3\necho "$user $$" >> %s\nshift 5\n%s\n' % (self.calls, body))
        path.chmod(0o700)
        return str(path)

    def batch(self, sudo, **more):
        def launch(argv, before, record):
            self.assertEqual(SUDO, argv[0])
            return donewatch.Program(donewatch.launch([sudo] + argv[1:], before, record))
        return donewatch.Batch(str(self.home), **dict({'launch': launch}, **more))

    @staticmethod
    def jobs(*users):
        return {user: donewatch.ListCall(user, ['/home/%s/out' % user]).argv for user in users}

    def called(self):
        """``[(user, process number)]`` of the calls that sudo's stand-in has noted."""
        lines = self.calls.read_text().splitlines() if self.calls.exists() else []
        return [(user, int(pid)) for user, pid in map(str.split, lines)]

    def record_path(self, user='lane1'):
        return self.home / ('donewatch.call.%s.json' % user)

    def records(self):
        return sorted(path.name for path in self.home.iterdir() if path.name.startswith('donewatch.call.'))

    def write_record(self, document, user='lane1', mode=0o600):
        path = self.record_path(user)
        path.write_bytes(document if isinstance(document, bytes) else json.dumps(document).encode())
        path.chmod(mode)

    def record_of(self, pid, **changed):
        return dict({'pid': pid, 'start': donewatch.process_state(pid)[1], 'boot': donewatch.boot_id(), 'at': 0},
                    **changed)

    def sleeper(self):
        """The number of a child that sleeps; it is killed in the end."""
        pid = os.fork()
        if not pid:
            try:
                time.sleep(LIMIT * 2)
            finally:
                os._exit(0)

        def end():
            with contextlib.suppress(OSError):
                os.kill(pid, signal.SIGKILL)
            with contextlib.suppress(OSError):
                os.waitpid(pid, 0)
        self.addCleanup(end)
        return pid

    def kill_calls(self):
        for _, pid in self.called():
            with contextlib.suppress(OSError):
                os.kill(pid, signal.SIGKILL)


@NEEDS_LINUX
class RecordTests(Case):
    def test_a_call_is_recorded_before_it_runs(self):
        sudo = self.sudo('cat %s/donewatch.call.$user.json; cut -d" " -f22 /proc/$$/stat' % self.home)
        answer = self.batch(sudo)(self.jobs('lane1'))['lane1']
        self.assertEqual((None, 0), (answer.reason, answer.code))
        lines = answer.output.decode().splitlines()
        self.assertEqual(2, len(lines), lines)
        record = json.loads(lines[0])
        self.assertEqual({'pid', 'start', 'boot', 'at'}, set(record))
        self.assertEqual((self.called()[0][1], int(lines[1]), donewatch.boot_id()),
                         (record['pid'], record['start'], record['boot']))
        self.assertLess(abs(time.time() - record['at']), LIMIT)

    def test_the_record_of_a_call_that_has_ended_is_gone(self):
        for body in ('echo good', 'exit 3', 'kill -9 $$'):
            with self.subTest(body=body):
                self.batch(self.sudo(body))(self.jobs('lane1', 'lane2'))
                self.assertEqual([], self.records())

    def test_a_record_that_cannot_be_written_is_io_error_and_starts_no_program(self):
        (self.home / 'donewatch.call.lane1.json.tmp').mkdir()  # so the temporary file cannot be made
        answers = self.batch(self.sudo('echo good'))(self.jobs('lane1', 'lane2'))
        self.assertEqual(('io-error', str(self.record_path())), (answers['lane1'].reason, answers['lane1'].path))
        self.assertEqual((None, 0, b'good\n'), answers['lane2'][:3])
        self.assertEqual(['lane2'], [user for user, _ in self.called()])
        self.assertFalse(self.record_path().exists())

    def test_the_record_is_removed_when_the_program_cannot_be_started(self):
        answer = self.batch(str(self.base / 'absent'))(self.jobs('lane1'))['lane1']
        self.assertEqual(('route-failed', {'errno': 'ENOENT'}), (answer.reason, answer.evidence))
        self.assertEqual([], self.records())

    def test_what_a_new_run_makes_of_a_record(self):
        sleeper, ended = self.sleeper(), self.sleeper()
        zombie = self.sleeper()
        good = self.record_of(sleeper)
        gone, dead = self.record_of(ended), self.record_of(zombie)
        os.kill(ended, signal.SIGKILL)
        os.waitpid(ended, 0)
        os.kill(zombie, signal.SIGKILL)
        self.assertTrue(eventually(lambda: donewatch.process_state(zombie)[0] == 'Z'))
        records, running = donewatch.CallRecords(str(self.home)), {'pid': sleeper}
        cases = {'the same process': (good, running), 'another boot': (dict(good, boot='x'), None),
                 'no such process': (gone, None), 'a zombie': (dead, None),
                 'another start': (dict(good, start=good['start'] + 1), None),
                 'empty': (b'', {}), 'no object': (b'[]', {}), 'a member too few': ({'pid': sleeper}, {}),
                 'a member too many': (dict(good, more=1), {}), 'a torn one': (json.dumps(good)[:-9].encode(), {}),
                 'number 0': (dict(good, pid=0), {}), 'a group': (dict(good, pid=-1), {}),
                 'a boolean': (dict(good, pid=True), {}), 'a huge number': (dict(good, pid=2 ** 70), {}),
                 'a text': (dict(good, pid=str(sleeper)), {}),
                 'too large': (b' ' * 5000 + json.dumps(good).encode(), {})}
        for name, (document, expected) in cases.items():
            with self.subTest(case=name):
                self.write_record(document)
                self.assertEqual(expected, records.outstanding('lane1'))
                self.assertEqual(expected is not None, self.record_path().exists())
        with self.subTest(case='others may read it'):
            self.write_record(gone, mode=0o644)
            self.assertEqual({}, records.outstanding('lane1'))
        self.record_path().unlink()
        with self.subTest(case='a link'):
            (self.base / 'elsewhere').write_text(json.dumps(gone))
            self.record_path().symlink_to(self.base / 'elsewhere')
            self.assertEqual({}, records.outstanding('lane1'))
            self.record_path().unlink()
        with self.subTest(case='none'):
            self.assertIsNone(records.outstanding('lane1'))

    def test_a_call_that_proc_does_not_show_is_still_running(self):
        """As with hidepid. That a process does not exist is said by kill(), which does not depend on /proc."""
        sleeper, ended = self.sleeper(), self.sleeper()
        there, gone = self.record_of(sleeper), self.record_of(ended)
        os.kill(ended, signal.SIGKILL)
        os.waitpid(ended, 0)
        records = donewatch.CallRecords(str(self.home))
        with mock.patch.object(donewatch, 'PROC', str(self.base / 'no-proc')):
            self.write_record(there)
            self.assertEqual({'pid': sleeper}, records.outstanding('lane1'))
            with mock.patch.object(donewatch.os, 'kill', side_effect=PermissionError(errno.EPERM, 'not yours')):
                self.assertEqual({'pid': sleeper}, records.outstanding('lane1'))
            self.write_record(gone)
            self.assertIsNone(records.outstanding('lane1'))

    def test_a_process_of_another_user_is_judged_by_its_start(self):
        sleeper = self.sleeper()
        records = donewatch.CallRecords(str(self.home))
        with mock.patch.object(donewatch.os, 'kill', side_effect=PermissionError(errno.EPERM, 'not yours')):
            self.write_record(self.record_of(sleeper))
            self.assertEqual({'pid': sleeper}, records.outstanding('lane1'))
            self.write_record(self.record_of(sleeper, start=1))
            self.assertIsNone(records.outstanding('lane1'))

    def test_a_process_name_with_spaces_and_brackets(self):
        folder = self.base / 'proc' / '77'
        folder.mkdir(parents=True)
        (folder / 'stat').write_text('77 (a) S 1) R 1 ' + ' '.join(map(str, range(4, 52))))
        with mock.patch.object(donewatch, 'PROC', str(self.base / 'proc')):
            self.assertEqual(('R', 21), donewatch.process_state(77)[:1] + (donewatch.process_state(77)[1],))


    def test_a_line_of_a_process_without_a_bracket_is_none(self):
        """Addition 4, point 6. The name in brackets is what the fields are counted from."""
        sleeper = self.sleeper()
        self.write_record(self.record_of(sleeper))
        with self.proc(sleeper, '%d a S %s' % (sleeper, ' '.join(map(str, range(4, 52))))):
            try:
                found = donewatch.process_state(sleeper)
            except ValueError:
                found = 'refused'
            self.assertEqual('refused', found)
            self.assertEqual({'pid': sleeper}, donewatch.CallRecords(str(self.home)).outstanding('lane1'))

    @contextlib.contextmanager
    def proc(self, pid, text):
        """A /proc in which the line of ``pid`` is ``text``."""
        folder = self.base / 'proc' / str(pid)
        folder.mkdir(parents=True, exist_ok=True)
        (folder / 'stat').write_text(text)
        with mock.patch.object(donewatch, 'PROC', str(self.base / 'proc')):
            yield

    def test_a_damaged_line_of_a_process_counts_as_running(self):
        """Addition 4, point 7."""
        sleeper = self.sleeper()
        record, records = self.record_of(sleeper), donewatch.CallRecords(str(self.home))
        numbers = ' '.join(map(str, range(4, 52)))
        for text in ('', '%d (a)' % sleeper, '%d (a) S 1 2 3' % sleeper, '%d (a) S %s' % (sleeper, 'x ' * 48),
                     '%d (a) S %s' % (sleeper, numbers.replace(' 22 ', ' 2-2 '))):
            with self.subTest(text=text), self.proc(sleeper, text):
                self.write_record(record)
                self.assertEqual({'pid': sleeper}, records.outstanding('lane1'))
                self.assertTrue(self.record_path().exists())

    def damaged(self, **changed):
        """A record of a process that has gone, but for ``changed``: only a damaged one still counts as running."""
        ended = self.sleeper()
        gone, records = self.record_of(ended), donewatch.CallRecords(str(self.home))
        os.kill(ended, signal.SIGKILL)
        os.waitpid(ended, 0)
        self.write_record(dict(gone, **changed))
        self.assertEqual(({}, True), (records.outstanding('lane1'), self.record_path().exists()))

    def test_a_record_with_a_start_that_is_no_whole_number_counts_as_running(self):
        """Addition 4, point 7."""
        for start in ('1', 1.5, None, True, -1, [1]):
            with self.subTest(start=start):
                self.damaged(start=start)

    def test_a_record_with_an_empty_boot_counts_as_running(self):
        """Addition 4, point 3: it is no other start of the machine."""
        self.damaged(boot='')

    def test_a_record_with_a_time_that_is_no_whole_number_counts_as_running(self):
        """Addition 4, point 3."""
        for at in ('1', 1.5, None, True, -1, [1]):
            with self.subTest(at=at):
                self.damaged(at=at)

    def test_a_record_cannot_be_asked_for_where_none_would_be_written(self):
        """Addition 4, point 4: without a mask to be born with there is no step before the program."""
        said, noted = self.base / 'ran', []
        try:
            process = donewatch.launch(['/bin/sh', '-c', 'echo >"$0"', str(said)], None, lambda: noted.append(True))
            process.communicate()
            raised = None
        except Exception as error:
            raised = type(error)
        self.assertEqual((ValueError, False), (raised, said.exists()))


@NEEDS_LINUX
class RestartTests(Case):
    def watcher(self, sudo, prepare=lambda: None):
        """The number of a forked process that holds the run lock and runs one batch, as ``run`` does."""
        pid = os.fork()
        if not pid:
            try:
                prepare()
                with donewatch.file_lock(str(self.home / 'donewatch.run.lock'), blocking=False):
                    self.batch(sudo)(self.jobs('lane1'))
            finally:
                os._exit(0)
        self.addCleanup(self.end, pid)
        return pid

    @staticmethod
    def end(pid):
        with contextlib.suppress(OSError):
            os.kill(pid, signal.SIGKILL)
        with contextlib.suppress(OSError):
            os.waitpid(pid, 0)

    def run_lock(self):
        """Can a new ``run`` begin?"""
        try:
            with donewatch.file_lock(str(self.home / 'donewatch.run.lock'), blocking=False):
                return True
        except donewatch.Refused:
            return False

    def test_a_watcher_killed_during_a_call_starts_no_second_one(self):
        """And the call that is left over does not stop a new ``run``: it holds no copy of the run lock."""
        self.addCleanup(self.kill_calls)
        sudo = self.sudo('exec sleep %d' % LIMIT)
        watcher = self.watcher(sudo)
        self.assertTrue(eventually(self.called), 'no call was made')
        self.assertFalse(self.run_lock())
        self.end(watcher)
        [(_, pid)] = self.called()
        self.assertTrue(alive(pid))
        self.assertTrue(self.run_lock(), 'the call that is left over keeps the run lock')
        batch = self.batch(sudo)
        for _ in range(2):
            answer = batch(self.jobs('lane1'))['lane1']
            self.assertEqual(('call-outstanding', str(self.record_path()), {'pid': pid}),
                             (answer.reason, answer.path, answer.evidence))
        self.assertEqual(1, len(self.called()))
        os.kill(pid, signal.SIGKILL)
        self.assertTrue(eventually(lambda: not alive(pid)))
        self.assertEqual((None, 0, b'good\n'), self.batch(self.sudo('echo good'))(self.jobs('lane1'))['lane1'][:3])

    def test_a_watcher_killed_before_the_record_is_there_leaves_no_gap(self):
        """The new process holds a copy of the run lock until it is recorded, so no new ``run`` starts before that."""
        self.addCleanup(self.kill_calls)
        real = donewatch.CallRecords.write

        def slow(records, user):
            (self.base / 'stalled').write_text(str(os.getpid()))
            eventually(lambda: (self.base / 'go').exists())
            real(records, user)
        sudo = self.sudo('exec sleep %d' % LIMIT)
        watcher = self.watcher(sudo, lambda: setattr(donewatch.CallRecords, 'write', slow))
        self.assertTrue(eventually((self.base / 'stalled').exists))
        self.end(watcher)
        self.assertEqual([], self.records())
        self.assertFalse(self.run_lock(), 'a new run could start beside a call that nobody has recorded')
        (self.base / 'go').write_text('')
        self.assertTrue(eventually(self.run_lock))
        self.assertTrue(eventually(self.called))
        self.assertEqual({'pid': self.called()[0][1]}, donewatch.CallRecords(str(self.home)).outstanding('lane1'))

    def test_a_call_gets_no_descriptor_of_the_watcher(self):
        with donewatch.file_lock(str(self.home / 'donewatch.run.lock')):
            answer = self.batch(self.sudo('exec ls -l /proc/self/fd'))(self.jobs('lane1'))['lane1']
        names = re.findall(r' ([0-9]+) -> (\S+)', answer.output.decode())
        held = {number for number, target in names if not target.startswith('/proc/')}  # ls opens the list itself
        self.assertEqual({'0', '1', '2'}, held, names)


class FakeProgram:
    """A program in simulated time: it says ``chunks``, one a read, and then ends at ``end`` with ``code``."""

    def __init__(self, world, user, seconds, chunks=(), code=0, dies=True):
        self.world, self.user, self.end, self.code, self.dies = world, user, world.now + seconds, code, dies
        self.chunks, self.closed, self.failing = list(chunks), 0, {}

    def note(self, what):
        self.world.notes.append((what, self.user))
        if what in self.failing:
            raise self.failing[what]

    def begin(self):
        self.note('begin')

    def has_output(self):
        return bool(self.chunks) or self.world.now >= self.end

    def read(self):
        self.note('read')
        return self.chunks.pop(0) if self.chunks else b''

    def close(self):
        self.closed += 1
        self.note('close')

    def kill(self):
        self.note('kill')
        if self.dies:
            self.end = min(self.end, self.world.now)

    def poll(self):
        self.note('poll')
        return self.code if self.world.now >= self.end else None


class World:
    """The simulated clock, and the launch and ready of a Batch over it."""

    def __init__(self, case, make):
        self.now, self.notes, self.made, self.most = 1000.0, [], {}, 0
        self.make, self.before_ready = make, lambda: None
        self.batch = donewatch.Batch(str(case.home), self.launch, self.ready, lambda: self.now)

    def launch(self, argv, before, record):
        user = argv[3]
        self.made[user] = self.make(self, user)
        self.made[user].started = self.now
        self.most = max(self.most, len(self.running()))
        return self.made[user]

    def running(self):
        return [one for one in self.made.values() if not one.closed]

    def ready(self, programs, seconds):
        self.before_ready()
        found = [one for one in programs if one.has_output()]
        if not found:
            ends = [one.end for one in self.made.values() if one.end > self.now]
            self.now = min([self.now + max(seconds, 1e-6)] + ends)
        return [one for one in programs if one.has_output()]


@NEEDS_LINUX
class BatchTests(Case):
    users = ['lane%d' % n for n in range(1, 21)]

    def test_twenty_hanging_users_are_at_most_eight_at_once_and_take_46_seconds(self):
        world = World(self, lambda world, user: FakeProgram(world, user, 1e6))
        answers = world.batch(self.jobs(*self.users))
        self.assertEqual({'call-timeout'}, {answer.reason for answer in answers.values()})
        self.assertEqual((20, 8), (len(world.made), world.most))
        self.assertLessEqual(world.now - 1000, 46.5)
        self.assertGreater(world.now - 1000, 44.9)

    def test_no_call_starts_that_could_pass_the_limit_of_all_calls(self):
        users = ['lane%d' % n for n in range(1, 41)]
        world = World(self, lambda world, user: FakeProgram(world, user, 1e6, dies=False))
        answers = world.batch(self.jobs(*users))
        self.assertEqual(users[:24], list(world.made))
        self.assertEqual({'pass-deadline'}, {answers[user].reason for user in users[24:]})
        self.assertEqual({1000, 1015, 1030}, {round(one.started) for one in world.made.values()})
        self.assertLessEqual(world.now - 1000, 51)
        for seconds, reason, limit in ((10.9, 'pass-deadline', 0), (11, 'call-timeout', 12.1)):
            with self.subTest(seconds=seconds):
                world = World(self, lambda world, user: FakeProgram(world, user, 1e6))
                self.assertEqual(reason, world.batch(self.jobs('lane1'), seconds)['lane1'].reason)
                self.assertLessEqual(world.now - 1000, limit)

    def test_the_users_start_in_the_order_that_is_given(self):
        world = World(self, lambda world, user: FakeProgram(world, user, 1))
        order = self.users[7:] + self.users[:7]
        self.assertEqual(order, list(world.batch(self.jobs(*order))))
        self.assertEqual(order, list(world.made))

    def test_a_call_that_floods_does_not_hold_up_the_others(self):
        def make(world, user):
            return FakeProgram(world, user, 1, [b'x' * 65536] * 9 if user == 'lane1' else [b'a', b'b'])
        world = World(self, make)
        answers = world.batch(self.jobs('lane1', 'lane2', 'lane3'))
        reads = [user for what, user in world.notes if what == 'read']
        self.assertEqual(['lane1', 'lane2', 'lane3'] * 2, reads[:6])
        self.assertEqual(('bad-output', {'bytes': 5 * 65536}), (answers['lane1'].reason, answers['lane1'].evidence))
        self.assertEqual([(None, 0, b'ab')] * 2, [answers[user][:3] for user in ('lane2', 'lane3')])

    def test_a_real_flood_ends_alone(self):
        sudo = self.sudo('[ $user = lane1 ] && exec yes; sleep 0.2; echo good')
        answers = self.batch(sudo)(self.jobs('lane1', 'lane2'))
        self.assertEqual(('bad-output', (None, 0, b'good\n')), (answers['lane1'].reason, answers['lane2'][:3]))
        self.assertGreater(answers['lane1'].evidence['bytes'], donewatch.OUTPUT_LIMIT)
        self.assertEqual([], self.records())

    def test_the_limit_of_the_output_is_exact(self):
        for size, reason in ((donewatch.OUTPUT_LIMIT, None), (donewatch.OUTPUT_LIMIT + 1, 'bad-output')):
            with self.subTest(size=size):
                answer = self.batch(self.sudo('head -c %d /dev/zero' % size))(self.jobs('lane1'))['lane1']
                self.assertEqual(reason, answer.reason)

    def test_an_answer_counts_only_when_its_program_has_ended(self):
        answer = self.batch(self.sudo('echo good; exec >&-; sleep 0.3; exit 3'))(self.jobs('lane1'))['lane1']
        self.assertEqual((None, 3, b'good\n'), answer[:3])
        world = World(self, lambda world, user: FakeProgram(world, user, 1e6, [b'good\n', b'']))
        self.assertEqual('call-timeout', world.batch(self.jobs('lane1'))['lane1'].reason)

    def test_a_read_that_fails_ends_that_call_alone(self):
        def make(world, user):
            one = FakeProgram(world, user, 1, [b'a'])
            if user == 'lane1':
                one.failing['read'] = OSError(errno.EIO, 'broken')
            return one
        world = World(self, make)
        answers = world.batch(self.jobs('lane1', 'lane2'))
        self.assertEqual(('io-error', {'errno': 'EIO'}), (answers['lane1'].reason, answers['lane1'].evidence))
        self.assertIn(('kill', 'lane1'), world.notes)
        self.assertEqual((None, 0, b'a'), answers['lane2'][:3])

    def steps(self, failing, users=('lane1', 'lane2')):
        """A batch in which steps of lane1's program fail: its World, the answers, and lane1's steps in their order."""
        def make(world, user):
            one = FakeProgram(world, user, 1, [b'a'])
            one.failing = dict(failing) if user == 'lane1' else {}
            return one
        world = World(self, make)
        answers = world.batch(self.jobs(*users))
        self.assertEqual('io-error', answers['lane1'].reason)
        self.assertEqual({(None, 0, b'a')}, {answers[user][:3] for user in users[1:]})
        return world, [what for what, user in world.notes if user == 'lane1']

    def test_a_program_that_cannot_begin_is_ended_at_once(self):
        """Addition 4, point 2: not when the batch ends, and each step by itself."""
        broken = OSError(errno.EIO, 'broken')
        for more in ({}, {'kill': RuntimeError('x')}, {'close': RuntimeError('x')}):
            with self.subTest(more=more):
                world, steps = self.steps(dict(more, begin=broken))
                self.assertEqual(['begin', 'kill', 'close'], steps[:3])
                self.assertLess(world.notes.index(('close', 'lane1')), world.notes.index(('begin', 'lane2')))
                self.assertEqual({}, world.batch.left)
        world, _ = self.steps({'begin': broken}, ['lane%d' % n for n in range(1, 13)])
        self.assertEqual(8, world.most)

    def test_the_end_of_a_program_that_cannot_begin_is_seen(self):
        """Addition 4, point 2, with a real program: it is killed before the next one begins, and no record of it stays."""
        real, seen = donewatch.Program.begin, []

        def begin(program):
            if not seen:
                seen.append(program.process)
                raise OSError(errno.EIO, 'broken')
            seen.append(bool(eventually(lambda: donewatch.process_state(seen[0].pid)[0] == 'Z', 5)))
            real(program)
        batch = self.batch(self.sudo('[ $user = lane2 ] || exec sleep %d; echo good' % LIMIT))
        with mock.patch.object(donewatch.Program, 'begin', begin):
            answers = batch(self.jobs('lane1', 'lane2'))
        self.assertEqual((['io-error', None], True), ([answers[u].reason for u in ('lane1', 'lane2')], seen[1]))
        self.assertEqual(([], {}, -signal.SIGKILL), (self.records(), batch.left, seen[0].returncode))

    def test_a_kill_that_fails_does_not_keep_the_pipe_open(self):
        """Addition 4, point 5: the pipe is closed at once, and not when the batch ends."""
        _, steps = self.steps({'read': OSError(errno.EIO, 'broken'), 'kill': RuntimeError('x')})
        self.assertEqual(['begin', 'read', 'kill', 'close'], steps[:4])

    def test_a_call_that_times_out_leaves_nothing_if_it_can_be_ended(self):
        before = set(os.listdir('/proc/self/fd'))
        with mock.patch.object(donewatch, 'CALL_TIMEOUT', 3):
            batch = self.batch(self.sudo('[ $user = lane2 ] || exec sleep %d; echo good' % LIMIT))
            answers = batch(self.jobs('lane1', 'lane2'))
        self.assertEqual(['call-timeout', None], [answers[user].reason for user in ('lane1', 'lane2')])
        self.assertEqual(([], {}), (self.records(), batch.left))
        self.assertFalse(any(alive(pid) for _, pid in self.called()))
        self.assertEqual(before, set(os.listdir('/proc/self/fd')))

    def test_a_lane_with_an_outstanding_call_gets_no_second_one_even_after_a_restart(self):
        """The program may not signal what belongs to root. The other lanes get their calls."""
        self.addCleanup(self.kill_calls)
        sudo = self.sudo('[ $user = lane2 ] || exec sleep %d; echo good' % LIMIT)
        first, second = self.batch(sudo), self.batch(sudo)
        with mock.patch.object(donewatch, 'CALL_TIMEOUT', 3), mock.patch.object(donewatch, 'KILL_WAIT', 0.1), \
                mock.patch.object(donewatch.Program, 'kill', lambda self: None):
            self.assertEqual('call-timeout', first(self.jobs('lane1'))['lane1'].reason)
            [(_, pid)] = self.called()
            for batch in (first, second, first):
                answers = batch(self.jobs('lane1', 'lane2'))
                self.assertEqual(('call-outstanding', str(self.record_path()), {'pid': pid}),
                                 (answers['lane1'].reason, answers['lane1'].path, answers['lane1'].evidence))
                self.assertEqual((None, 0, b'good\n'), answers['lane2'][:3])
            self.assertEqual(1, [user for user, _ in self.called()].count('lane1'))
            os.kill(pid, signal.SIGKILL)
            self.assertTrue(eventually(lambda: not alive(pid)))
            self.assertEqual(['donewatch.call.lane1.json'], self.records())
            first(self.jobs('lane2'))  # the pass has no call for lane1, and its program is reaped all the same
        self.assertEqual(([], {}), (self.records(), first.left))
        with self.assertRaises(ChildProcessError):
            os.waitpid(pid, os.WNOHANG)

    def test_no_lock_is_held_while_the_calls_run(self):
        journal, tried = donewatch.Journal(str(self.home)), []

        def ready(programs, seconds):
            with journal.lock(blocking=False), donewatch.file_lock(journal.path('donewatch.lock'), blocking=False):
                tried.append(True)
            return donewatch.readable(programs, seconds)
        answers = self.batch(self.sudo('sleep 0.1; echo good'), ready=ready)(self.jobs('lane1'))
        self.assertEqual((None, 0, b'good\n'), answers['lane1'][:3])
        self.assertTrue(tried)

    def test_where_signals_cannot_be_held_back_nothing_is_started(self):
        batch = self.batch(self.sudo('echo good'))
        with mock.patch.object(donewatch.signal, 'pthread_sigmask', side_effect=OSError(errno.EINVAL, 'no')):
            answers = batch(self.jobs('lane1', 'lane2'))
        self.assertEqual(['route-failed'] * 2, [answer.reason for answer in answers.values()])
        with mock.patch.object(donewatch.os, 'listdir', return_value=['1', '2']):  # another thread
            batch.alone = True
            self.assertEqual('route-failed', batch(self.jobs('lane1'))['lane1'].reason)
        self.assertEqual([], self.called())

    def test_no_jobs_are_no_answers(self):
        self.assertEqual({}, self.batch(self.sudo('echo good'))({}))


@NEEDS_LINUX
class SignalTests(Case):
    def test_a_call_is_not_born_with_blocked_signals(self):
        sudo = self.sudo('exec cat /proc/self/status')
        found = in_child(lambda: self.batch(sudo)(self.jobs('lane1'))['lane1'].output.decode())
        masks = {name: int(value, 16) for name, value in re.findall(r'^(Sig[A-Z][a-z]+):\s+([0-9a-f]+)$', found, re.M)}
        wanted = sum(1 << number - 1 for number in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP, signal.SIGCHLD))
        self.assertEqual((0, 0), (masks['SigBlk'] & wanted, masks['SigIgn'] & wanted), found)

    def test_a_signal_that_comes_before_the_program_never_runs_the_watchers_handler(self):
        """It ends the new process as it would end the program. With the handler it would be an error of the record."""
        def interrupted(records, user):
            os.kill(os.getpid(), signal.SIGINT)  # masked until the last step

        def action():
            with mock.patch.object(donewatch.CallRecords, 'write', interrupted):
                return self.batch(self.sudo('echo good'))(self.jobs('lane1'))['lane1'][:2]
        self.assertEqual([None, -signal.SIGINT], in_child(action))
        self.assertEqual([], self.called())

    def test_an_interrupt_ends_a_batch_and_leaves_no_child_and_no_descriptor(self):
        sudo = self.sudo('exec sleep %d' % LIMIT)

        def action():
            batch, before = self.batch(sudo), sorted(os.listdir('/proc/self/fd'))
            mask, begun = signal.pthread_sigmask(signal.SIG_BLOCK, ()), time.monotonic()
            signal.signal(signal.SIGCHLD, signal.SIG_IGN)
            signal.signal(signal.SIGALRM, lambda *_: os.kill(os.getpid(), signal.SIGINT))
            real, armed = batch.ready, []

            def ready(programs, seconds):
                if len(programs) == 3 and not armed:
                    armed.append(signal.setitimer(signal.ITIMER_REAL, 0.05, 0.05))
                return real(programs, seconds)
            batch.ready = ready
            try:
                batch(self.jobs('lane1', 'lane2', 'lane3'))
                said = 'it was not interrupted'
            except KeyboardInterrupt:
                said = 'interrupted'
            while True:  # one more may come while this is written
                try:
                    signal.setitimer(signal.ITIMER_REAL, 0)
                    break
                except KeyboardInterrupt:
                    pass
            try:
                os.waitpid(-1, os.WNOHANG)
                children = 'some'
            except ChildProcessError:
                children = 'none'
            return [said, children, time.monotonic() - begun < 14, before == sorted(os.listdir('/proc/self/fd')),
                    self.records(), len(batch.left), signal.getsignal(signal.SIGCHLD) == signal.SIG_IGN,
                    mask == signal.pthread_sigmask(signal.SIG_BLOCK, ())]
        self.assertEqual(['interrupted', 'none', True, True, [], 0, True, True], in_child(action))
        self.assertEqual(3, len(self.called()))
        self.assertFalse(any(alive(pid) for _, pid in self.called()))

    def test_an_ignored_sigchld_does_not_hide_an_exit_code(self):
        def action():
            signal.signal(signal.SIGCHLD, signal.SIG_IGN)
            code = self.batch(self.sudo('exit 3'))(self.jobs('lane1'))['lane1'].code
            return [code, signal.getsignal(signal.SIGCHLD) == signal.SIG_IGN]
        self.assertEqual([3, True], in_child(action))

    def interrupted(self, failing):
        """Three calls that hang, the first with steps that fail, and an interrupt: what raised, and what was done."""
        def make(world, user):
            one = FakeProgram(world, user, 1e6)
            one.failing = dict(failing) if user == 'lane1' else {}
            return one
        world, rounds = World(self, make), []

        def before_ready():
            rounds.append(True)
            if len(rounds) == 3:
                raise KeyboardInterrupt('the real one')
        world.before_ready = before_ready
        raised = None
        try:
            world.batch(self.jobs('lane1', 'lane2', 'lane3'))
        except BaseException as error:
            raised = error
        self.assertIsInstance(raised, KeyboardInterrupt)
        self.assertEqual('the real one', str(raised))
        return world

    def test_a_cleanup_that_fails_for_one_call_is_done_for_the_others(self):
        for what in ('kill', 'close', 'poll'):
            for error in (OSError(errno.EIO, 'broken'), RuntimeError('broken'), SystemExit('broken')):
                with self.subTest(what=what, error=error):
                    world = self.interrupted({what: error})
                    for step in ('kill', 'close', 'poll'):
                        self.assertEqual({'lane1', 'lane2', 'lane3'},
                                         {user for name, user in world.notes if name == step}, step)
                    self.assertEqual([1, 1, 1], [one.closed for one in world.made.values()])
                    self.assertEqual(set() if what == 'close' else {'lane1'}, set(world.batch.left))

    def test_a_program_that_cannot_be_asked_does_not_end_the_wait_for_the_others(self):
        """Addition 4, point 1. lane2 and lane3 end 0.5 and 0.9 seconds after they are killed, lane4 never does."""
        slow = {'lane2': 0.5, 'lane3': 0.9}
        for first, then, wanted in ((SystemExit('1'), SystemExit('2'), '1'), (SystemExit('1'), OSError('2'), '1'),
                                    (donewatch.MaskLost('1'), SystemExit('2'), '2'),
                                    (SystemExit('1'), donewatch.MaskLost('2'), '1')):
            with self.subTest(first=first, then=then):
                errors = iter([first])
                for name in self.records():
                    (self.home / name).unlink()

                def make(world, user):
                    one = FakeProgram(world, user, 1e6, dies=False)

                    def poll():
                        if user == 'lane1':
                            raise next(errors, then)
                        return FakeProgram.poll(one)

                    def kill():
                        one.end = min(one.end, world.now + slow.get(user, 1e6))
                    one.poll, one.kill = poll, kill
                    self.write_record({}, user)
                    return one
                world = World(self, make)
                try:
                    raised = world.batch(self.jobs('lane1', 'lane2', 'lane3', 'lane4'))
                except BaseException as error:
                    raised = error
                self.assertIsInstance(raised, (SystemExit, donewatch.MaskLost))
                self.assertEqual(wanted, str(raised))
                self.assertEqual({'lane1', 'lane4'}, set(world.batch.left))
                self.assertEqual(['donewatch.call.lane1.json', 'donewatch.call.lane4.json'], self.records())
                self.assertAlmostEqual(1000 + donewatch.CALL_TIMEOUT + donewatch.KILL_WAIT, world.now, delta=0.01)

    def test_an_interrupt_between_two_starts_stops_the_second(self):
        """Addition 4, point 7."""
        def action():
            world = World(self, lambda world, user: FakeProgram(world, user, 1))
            real = world.batch.launch

            def launch(argv, before, record):
                os.kill(os.getpid(), signal.SIGINT)  # masked until the batch has ended
                return real(argv, before, record)
            world.batch.launch = launch
            try:
                world.batch(self.jobs('lane1', 'lane2', 'lane3'))
                said = 'it was not interrupted'
            except KeyboardInterrupt:
                said = 'interrupted'
            return [said, list(world.made), len(world.batch.left)]
        self.assertEqual(['interrupted', ['lane1'], 0], in_child(action))

    def test_an_ignored_signal_stays_ignored_in_the_program(self):
        """Addition 4, point 7: as under nohup. One that has a handler gets its default."""
        sudo = self.sudo('exec cat /proc/self/status')

        def action():
            signal.signal(signal.SIGHUP, signal.SIG_IGN)
            return self.batch(sudo)(self.jobs('lane1'))['lane1'].output.decode()
        said = in_child(action)
        ignored = int(re.search(r'^SigIgn:\s+([0-9a-f]+)$', said, re.M).group(1), 16)
        self.assertEqual([True, False, False], [bool(ignored >> number - 1 & 1) for number in
                                                (signal.SIGHUP, signal.SIGINT, signal.SIGTERM)])

    def test_the_steps_of_the_cleanup_are_in_order(self):
        world = self.interrupted({})
        steps = [what for what, _ in world.notes if what in ('kill', 'close', 'poll')]
        self.assertEqual(['kill'] * 3 + ['close'] * 3 + ['poll'] * 3, steps)

    def test_all_that_is_left_gets_one_second_together(self):
        world = World(self, lambda world, user: FakeProgram(world, user, 1e6, dies=False))
        world.batch(self.jobs(*['lane%d' % n for n in range(1, 9)]))
        self.assertLessEqual(world.now - 1000, 15 + 1.1)
        self.assertEqual(8, len(world.batch.left))


def f_line(index=0, mode='41c0', uid=1000, inode=5, mtime=10 ** 18, names=3, odd=0, ended='whole'):
    return 'F %d %s %d %d %d %d %d %s\n' % (index, mode, uid, inode, mtime, names, odd, ended)


def m_line(name='DONE-t1', index=0, mode='81a4', inode=7, mtime=10 ** 18, size=0):
    return 'M %d %s %d %d %d %s\n' % (index, mode, inode, mtime, size, name)


@NEEDS_LINUX
class ListingTests(Case):
    A, B = ROOT + '/a/out', ROOT + '/b/out'

    def read(self, text, code=0, folders=None):
        """The looks, or the NoEvidence as ``(reason, evidence)``."""
        output = text if isinstance(text, bytes) else text.encode('latin-1')
        try:
            return donewatch.ListCall('lane1', folders or [self.A, self.B]).read(code, output)
        except donewatch.NoEvidence as error:
            self.assertEqual({'code': code, 'bytes': len(output)}, error.evidence)
            return error.reason

    def listed(self, *folders):
        """What the real helper says of real folders, through the stand-in of sudo and a Batch."""
        call = donewatch.ListCall('lane1', [str(folder) for folder in folders])
        self.assertEqual([SUDO, '-n', '-u', 'lane1', '--', LIST] + call.folders, call.argv)
        sudo = self.sudo('exec %s -I -B %s "$@"' % (sys.executable, HELPER))
        answer = self.batch(sudo)({'lane1': call.argv})['lane1']
        self.assertEqual((None, 0), (answer.reason, answer.code))
        try:
            return call.read(answer.code, answer.output)
        except donewatch.NoEvidence as error:
            raise AssertionError('the answer of the real helper does not count: %s' % error)

    def folder(self, *parts):
        path = self.base.joinpath('lane', *parts)
        path.mkdir(parents=True)
        return path

    def test_what_the_real_helper_says(self):
        first, missing = self.folder('a', 'out'), self.base / 'lane' / 'b' / 'out'
        (first / 'DONE-t1').write_text('12345')
        (first / 'DONE- odd').write_text('')
        (first / 'QUESTION-l').symlink_to(first / 'DONE-t1')
        (first / 'BLOCKED-d.md').mkdir()
        os.mkfifo(first / 'QUESTIONS-f.md')
        link = self.base / 'lane' / 'link'
        link.symlink_to(first)
        looks = self.listed(first, missing, link, first / 'DONE-t1')
        info, own = os.lstat(first / 'DONE-t1'), os.stat(first)
        look = looks[str(first)]
        self.assertEqual((None, True, own.st_mtime_ns, False, 1),
                         (look.reason, look.whole, look.mtime, look.limited, look.odd))
        self.assertEqual({'DONE-t1': (info.st_ino, info.st_mtime_ns, 5)}, look.markers)
        self.assertEqual({'QUESTION-l': 'symlink', 'BLOCKED-d.md': 'not-regular', 'QUESTIONS-f.md': 'not-regular'},
                         look.faults)
        self.assertEqual(['missing', 'symlink', 'not-directory'],
                         [looks[str(one)].reason for one in (missing, link, first / 'DONE-t1')])

    @unittest.skipIf(hasattr(os, 'getuid') and os.getuid() == 0, 'root may look anywhere')
    def test_a_folder_that_may_be_read_and_not_entered(self):
        folder = self.folder('a', 'out')
        self.addCleanup(folder.chmod, 0o700)
        for marker, reason in ((False, None), (True, 'no-permission')):
            with self.subTest(marker=marker):
                folder.chmod(0o700)
                if marker:
                    (folder / 'DONE-t1').write_text('')
                folder.chmod(0o400)
                look = self.listed(folder)[str(folder)]
                self.assertEqual((reason, not marker, {}), (look.reason, look.whole, look.markers))

    def test_a_marker_of_any_time_is_one_fault_and_the_rest_counts(self):
        folder = self.folder('a', 'out')
        for name, when in (('DONE-old', -5 * 10 ** 9), ('DONE-good', 10 ** 18), ('BLOCKED-far', None)):
            (folder / name).write_text('')
            if when is not None:
                os.utime(folder / name, ns=(when, when))
        look = self.listed(folder)[str(folder)]
        self.assertEqual({'DONE-old': 'bad-output'}, look.faults)
        self.assertEqual({'DONE-good', 'BLOCKED-far'}, set(look.markers))
        for mtime in (-1, 2 ** 63, 9223372036854775807 * 10 ** 9, -10 ** 28):
            with self.subTest(mtime=mtime):
                looks = self.read(f_line() + m_line('DONE-x', mtime=mtime) + m_line() + f_line(1, mtime=mtime)
                                  + m_line('DONE-y', 1) + 'END 2\n')
                self.assertEqual(({'DONE-x': 'bad-output'}, {'DONE-t1'}),
                                 (looks[self.A].faults, set(looks[self.A].markers)))
                self.assertEqual((None, True, {None: 'bad-output'}, {'DONE-y'}),
                                 (looks[self.B].mtime, looks[self.B].whole, looks[self.B].faults,
                                  set(looks[self.B].markers)))
        looks = self.read(f_line() + m_line(mtime=2 ** 63 - 1) + m_line('DONE-0', mtime=0) + 'E 1 ENOENT\nEND 2\n')
        self.assertEqual({'DONE-t1', 'DONE-0'}, set(looks[self.A].markers))

    def test_a_helper_that_exits_1_is_no_evidence(self):
        good = f_line() + m_line() + 'E 1 ENOENT\nEND 2\n'
        self.assertEqual({'DONE-t1'}, set(self.read(good)[self.A].markers))
        for code in (1, 2, 3, 127, 128 + signal.SIGALRM, -signal.SIGALRM, -signal.SIGKILL):
            with self.subTest(code=code):
                self.assertEqual('bad-output', self.read(good, code))

    def test_a_refused_sudo_is_route_failed_and_a_refusal_is_not_read(self):
        self.assertEqual('route-failed', self.read('', 1))
        for text in ('', 'refused: not an absolute plain path: x\n'):
            self.assertEqual('bad-output', self.read(text, 2))
        self.assertEqual('bad-output', self.read('', 0))

    def test_a_whole_answer_and_then_the_alarm_is_no_evidence(self):
        good = f_line() + m_line() + 'E 1 ENOENT\nEND 2\n'
        (self.base / 'answer').write_text(good)
        answer = self.batch(self.sudo('cat %s; kill -ALRM $$' % (self.base / 'answer')))(self.jobs('lane1'))['lane1']
        self.assertEqual((None, -signal.SIGALRM, good.encode()), answer[:3])
        self.assertEqual('bad-output', self.read(answer.output, answer.code))

    def test_an_answer_counts_only_when_it_is_whole(self):
        lines = [f_line(), m_line(), m_line('BLOCKED-t1.md'), f_line(1, ended='entries'), m_line('DONE-t2', 1),
                 'END 2\n']
        good = ''.join(lines)
        self.assertEqual([{'DONE-t1', 'BLOCKED-t1.md'}, {'DONE-t2'}],
                         [set(look.markers) for look in self.read(good).values()])
        bad = {'no last newline': good[:-1], 'more after END': good + '\n', 'END twice': good + 'END 2\n',
               'another number': good.replace('END 2', 'END 3'), 'text before': 'hello\n' + good, 'empty': '',
               'only END': 'END 2\n', 'a carriage return': good.replace('\n', '\r\n'),
               'M before its F': m_line() + good, 'M of another folder': good.replace('M 1 ', 'M 0 '),
               'the folders in another order': f_line(1) + f_line(0) + 'END 2\n',
               'F and E of one folder': f_line() + 'E 0 ENOENT\nE 1 ENOENT\nEND 2\n',
               'M after E': 'E 0 ENOENT\n' + m_line() + 'E 1 ENOENT\nEND 2\n',
               'a name twice': good.replace('BLOCKED-t1.md', 'DONE-t1'),
               'an unknown word': 'E 0 EWHAT\nE 1 ENOENT\nEND 2\n',
               'a third folder': good.replace('END', 'E 2 EIO\nEND')}
        bad.update(('without line %d' % n, ''.join(lines[:n] + lines[n + 1:])) for n in (0, 3, 5))
        bad.update(('cut at %d' % n, good[:n]) for n in range(len(good)))
        for name, text in bad.items():
            with self.subTest(case=name):
                self.assertEqual('bad-output', self.read(text))

    def test_every_field_is_in_its_domain(self):
        rest = 'E 1 ENOENT\nEND 2\n'
        self.assertIsInstance(self.read(f_line(uid=2 ** 32 - 1, inode=2 ** 64 - 1, names=1024, odd=1024)
                                        + m_line(inode=2 ** 64 - 1, size=2 ** 63 - 1) + rest), dict)
        bad = [f_line(mode='81a4'), f_line(mode='1f1ed'), f_line(uid=2 ** 32), f_line(inode=2 ** 64),
               f_line(names=1025), f_line(names=2, odd=3), f_line(ended='nearly'), f_line(inode=-1),
               f_line(mtime=10 ** 30)]
        bad += [f_line() + line for line in (m_line(mode='1a4'), m_line(mode='fffff'), m_line(inode=2 ** 64),
                                             m_line(size=2 ** 63), m_line(size=-1), m_line(mtime=10 ** 30))]
        bad.append(f_line() + ''.join(m_line('DONE-%d' % n) for n in range(65)))
        for text in bad:
            with self.subTest(text=text[:90]):
                self.assertEqual('bad-output', self.read(text + rest))
        most = f_line(mtime=-1) + ''.join(m_line('DONE-%d' % n) for n in range(64)) + rest
        self.assertEqual(64, len(self.read(most)[self.A].markers))

    def test_a_name_counts_only_if_it_is_a_marker_name(self):
        for name in ('DONE-', 'DONE-t 1', 'DONE-t1\x1b[2J', 'DONE-' + 'x' * 97, 'done-t1', 'NOTE-x', '../DONE-t1',
                     'DONE-\xe9', 'DONE-.x'):
            with self.subTest(name=name):
                self.assertEqual('bad-output', self.read(f_line() + m_line(name) + 'E 1 ENOENT\nEND 2\n'))
        long = 'QUESTIONS-' + 'x' * 96
        self.assertEqual({long}, set(self.read(f_line() + m_line(long) + 'E 1 ENOENT\nEND 2\n')[self.A].markers))

    def test_what_is_not_an_answer_is_never_shown(self):
        call, canary = donewatch.ListCall('lane1', [self.A]), 'canary-of-the-lane'
        for code, text in ((0, canary), (0, f_line() + canary + '\nEND 1\n'), (2, 'refused: ' + canary), (1, canary)):
            with self.subTest(code=code, text=text):
                with self.assertRaises(donewatch.NoEvidence) as caught:
                    call.read(code, text.encode())
                self.assertNotIn('canary', repr((caught.exception.args, vars(caught.exception))))

    def test_the_words_of_a_folder_that_was_not_listed(self):
        cases = {'ENOENT': ('missing', None), 'EACCES': ('no-permission', None), 'EPERM': ('no-permission', None),
                 'LINK': ('symlink', None), 'NOTDIR': ('not-directory', None), 'EIO': ('io-error', 'EIO'),
                 'ESTALE': ('io-error', 'ESTALE'), 'deadline': ('deadline', None), 'output-full': ('output-full', None)}
        for word, expected in cases.items():
            with self.subTest(word=word):
                look = self.read('E 0 %s\nE 1 ENOENT\nEND 2\n' % word)[self.A]
                # What is not there has no entries, so that look is whole. No other one of these is.
            self.assertEqual(expected + (word == 'ENOENT', {}), (look.reason, look.error, look.whole, look.markers))
        for reason in set(donewatch.E_REASONS.values()) - {'missing'}:
            self.assertIn(reason, donewatch.CHECK_REASONS)

    def test_the_names_of_the_system_for_a_link_and_for_no_folder(self):
        """Addition 4, point 7: a folder may be changed between two looks of the helper, and then the errno says it."""
        for word, reason in (('ENOTDIR', 'not-directory'), ('ELOOP', 'symlink')):
            with self.subTest(word=word):
                look = self.read('E 0 %s\nE 1 ENOENT\nEND 2\n' % word)[self.A]
                self.assertEqual((reason, None, False), (look.reason, look.error, look.whole))

    def test_a_folder_that_was_not_read_to_its_end_is_not_whole(self):
        for word, whole in (('whole', True), ('entries', False), ('markers', False)):
            with self.subTest(word=word):
                look = self.read(f_line(ended=word) + m_line() + 'E 1 ENOENT\nEND 2\n')[self.A]
                self.assertEqual((whole, not whole, {'DONE-t1'}), (look.whole, look.limited, set(look.markers)))


@NEEDS_LINUX
class CursorTests(Case):
    folders = [ROOT + '/t%d/out' % n for n in range(6)]

    def turns(self, passes, listed):
        """The folders that were finished in each pass. ``listed(call)`` says how many of a call's folders are."""
        cursor, done = None, []
        for _ in range(passes):
            call = donewatch.list_folders(self.folders, cursor)
            self.assertEqual(sorted(self.folders), sorted(call))
            number = listed(call)
            looks = {folder: donewatch.no_look('missing' if place < number else 'deadline')
                     for place, folder in enumerate(call)}
            done.append(call[:number])
            cursor = donewatch.next_cursor(call, looks)
            self.assertEqual(number == len(call), cursor is None)
        return done

    def test_after_output_full_every_folder_gets_its_turn(self):
        done = self.turns(3, lambda call: 2)
        self.assertEqual(self.folders, [folder for some in done for folder in some])

    def test_one_very_slow_folder_does_not_hide_the_others(self):
        slow = self.folders[2]
        done = self.turns(4, lambda call: call.index(slow))
        self.assertEqual(set(self.folders) - {slow}, {folder for some in done for folder in some})
        self.assertEqual([2, 0, 5, 0], list(map(len, done)))

    def test_a_folder_alone_stays_the_first(self):
        looks = {self.folders[0]: donewatch.no_look('output-full')}
        self.assertEqual(self.folders[0], donewatch.next_cursor(self.folders[:1], looks))

    def test_a_cursor_on_a_folder_that_is_gone_goes_on_after_it(self):
        self.assertEqual(self.folders[3:] + self.folders[:2],
                         donewatch.list_folders(self.folders[:2] + self.folders[3:], self.folders[2]))
        self.assertEqual(self.folders, donewatch.list_folders(self.folders[::-1], '/zz'))


@NEEDS_LINUX
class StatTests(Case):
    def setUp(self):
        super().setUp()
        self.root = self.base / 'lane'
        self.out = self.root / 'k1' / 'out'
        self.out.mkdir(parents=True)
        self.config = {'users': {'lane1': [str(self.root)]}, 'limits': {'arg_bytes': 32768}}

    def call(self, folder=None, tag='k1'):
        calls, left_out = donewatch.stat_calls(self.config, [self.line(folder, tag)])
        self.assertEqual({}, left_out)
        return calls['lane1']

    def line(self, folder=None, tag='k1', user='lane1'):
        return donewatch.Line(user, str(folder or self.out), tag, 'register', 1)

    def looked(self, call=None):
        """What the real stat says, through the stand-in of sudo and a Batch: ``(exit code, looks or the reason)``."""
        call = call or self.call()
        answer = self.batch(self.sudo('exec %s "$@"' % STAT))({'lane1': call.argv})['lane1']
        self.assertIsNone(answer.reason)
        return answer.code, self.read(call, answer.code, answer.output)

    @staticmethod
    def read(call, code, output):
        try:
            return call.read(code, output)
        except donewatch.NoEvidence as error:
            return error.reason

    def test_the_call_is_v1s_with_the_exact_names(self):
        call, out = self.call(), str(self.out)
        work = str(self.root / 'k1' / 'work')
        self.assertEqual([SUDO, '-n', '-u', 'lane1', '--', STAT, '--printf=%f %i %s %.9Y %n\\n', '--'], call.argv[:8])
        names = ['DONE-k1', 'BLOCKED-k1.md', 'BLOCKED-k1', 'QUESTION-k1.md']
        markers = {folder + '/' + name for folder in (out, work + '/out') for name in names}
        self.assertEqual({str(self.root), str(self.root / 'k1'), out, work, work + '/out'} | markers,
                         set(call.argv[8:]))
        self.assertEqual(len(call.argv[8:]), len(set(call.argv[8:])))

    def test_the_stat_fallback_accepts_a_missing_marker(self):
        for name in ('DONE-k1', 'BLOCKED-k1.md', 'BLOCKED-k1', 'QUESTION-k1.md'):
            (self.out / name).write_text('123')
            os.utime(self.out / name, ns=(HALF, HALF))
            os.utime(self.out, ns=(LATER, LATER))
            code, looks = self.looked()
            info = os.lstat(self.out / name)
            with self.subTest(name=name):
                self.assertEqual(1, code)
                self.assertIsInstance(looks, dict)
                look = looks[str(self.out)]
                self.assertEqual((HALF, LATER), (info.st_mtime_ns, os.stat(self.out).st_mtime_ns))
                self.assertEqual({name: (info.st_ino, HALF, 3)}, look.markers)
                self.assertEqual((None, LATER), (look.reason, look.mtime))
                self.assertFalse(look.whole, 'a name without a record may be hidden, and is not shown to be gone')
                absent = looks[str(self.root / 'k1' / 'work' / 'out')]
                self.assertEqual(('missing', False), (absent.reason, absent.whole))
            (self.out / name).unlink()

    def test_exit_code_0_needs_every_record(self):
        (self.root / 'k1' / 'work' / 'out').mkdir(parents=True)
        for folder in (self.out, self.root / 'k1' / 'work' / 'out'):
            for name in donewatch.StatCall.marker_names('k1'):
                (folder / name).write_text('')
        call = self.call()
        answer = self.batch(self.sudo('exec %s "$@"' % STAT))({'lane1': call.argv})['lane1']
        self.assertEqual(0, answer.code)
        self.assertEqual(4, len(call.read(0, answer.output)[str(self.out)].markers))
        lines = answer.output.splitlines(keepends=True)
        self.assertEqual('bad-output', self.read(call, 0, b''.join(lines[:-1])))
        self.assertEqual('bad-output', self.read(call, 1, answer.output + lines[-1]))
        self.assertEqual('bad-output', self.read(call, 1, answer.output[:-1]))
        self.assertEqual('bad-output', self.read(call, 1, answer.output + b'81a4 1 1 1.000000000 /etc/passwd\n'))
        self.assertEqual('bad-output', self.read(call, 1, b''.join(lines[1:])), 'the root has no record')
        for code in (2, 126, -signal.SIGKILL):
            self.assertEqual('bad-output', self.read(call, code, answer.output))
        self.assertEqual('route-failed', self.read(call, 1, b''))

    def test_every_folder_from_the_root_down_must_be_a_real_one(self):
        elsewhere = self.base / 'elsewhere' / 'out'
        elsewhere.mkdir(parents=True)
        (elsewhere / 'DONE-k2').write_text('')
        (self.root / 'k2').symlink_to(elsewhere.parent)
        (self.root / 'k3').write_text('')
        for tag, reason in (('k2', 'symlink'), ('k3', 'not-directory'), ('k4', 'missing')):
            folder = self.root / tag / 'out'
            with self.subTest(tag=tag):
                look = self.looked(self.call(folder, tag))[1][str(folder)]
                self.assertEqual((reason, {}), (look.reason, look.markers))

    def test_a_root_must_be_a_real_folder_too(self):
        """Addition 4, point 7."""
        (self.out / 'DONE-k1').write_text('')
        link, file = self.base / 'link', self.base / 'file'
        link.symlink_to(self.root)
        file.write_text('')
        for root, reason in ((link, 'symlink'), (file, 'not-directory')):
            with self.subTest(root=root.name):
                self.config['users']['lane1'] = [str(root)]
                folder = root / 'k1' / 'out'
                look = self.looked(self.call(folder))[1][str(folder)]
                self.assertEqual((reason, {}), (look.reason, look.markers))

    def test_a_number_that_no_file_has_makes_the_answer_bad(self):
        """Addition 4, point 7."""
        call, name = self.call(), str(self.out / 'DONE-k1')
        folders = ''.join('41c0 5 4096 1.000000000 %s\n' % one for one in call.chains[str(self.out)])
        for inode, size, good in ((2 ** 64 - 1, 2 ** 63 - 1, True), (2 ** 64, 0, False), (7, 2 ** 63, False)):
            with self.subTest(inode=inode, size=size):
                said = self.read(call, 1, ('%s81a4 %d %d 1.000000000 %s\n' % (folders, inode, size, name)).encode())
                self.assertEqual({'DONE-k1': (inode, 10 ** 9, size)} if good else 'bad-output',
                                 said[str(self.out)].markers if isinstance(said, dict) else said)

    def test_only_a_regular_file_of_a_possible_time_is_a_marker(self):
        (self.out / 'DONE-k1').symlink_to('/etc/passwd')
        (self.out / 'BLOCKED-k1').mkdir()
        (self.out / 'QUESTION-k1.md').write_text('')
        os.utime(self.out / 'QUESTION-k1.md', ns=(-86400 * 10 ** 9,) * 2)  # a whole second: see HALF
        (self.out / 'BLOCKED-k1.md').write_text('')
        look = self.looked()[1][str(self.out)]
        self.assertEqual({'DONE-k1': 'symlink', 'BLOCKED-k1': 'not-regular', 'QUESTION-k1.md': 'bad-output'},
                         look.faults)
        self.assertEqual({'BLOCKED-k1.md'}, set(look.markers))

    def test_a_time_just_before_1970_is_refused(self):
        """Written here, for it depends on the tool whether stat says it so."""
        call, name = self.call(), str(self.out / 'DONE-k1')
        for said, fault in (('-0.000000001', 'bad-output'), ('-1.999999999', 'bad-output'), ('0.000000000', None)):
            with self.subTest(said=said):
                folders = ''.join('41c0 5 4096 1.000000000 %s\n' % one for one in call.chains[str(self.out)])
                look = self.read(call, 1, ('%s81a4 7 0 %s %s\n' % (folders, said, name)).encode())[str(self.out)]
                self.assertEqual({'DONE-k1': fault} if fault else {}, look.faults)
                self.assertEqual({} if fault else {'DONE-k1': (7, 0, 0)}, look.markers)

    def test_v1s_ceiling_and_the_size_of_a_call_hold(self):
        config = {'users': {'lane1': ['/r'], 'lane2': ['/s']}, 'limits': {'arg_bytes': 32768}}
        lines = [self.line('/%s/t%d/out' % ('rs'[n % 2], n), 't%d' % n, 'lane%d' % (n % 2 + 1)) for n in range(150)]
        calls, left_out = donewatch.stat_calls(config, lines)  # 8 names for each line
        self.assertEqual(1000, sum(call.count() for call in calls.values()))
        self.assertEqual({'lane1': 12, 'lane2': 13}, left_out)
        config['limits']['arg_bytes'] = 1000
        calls, left_out = donewatch.stat_calls(config, lines[:40])
        self.assertTrue(all(0 < sum(len(one) + 1 for one in call.argv) <= 1000 for call in calls.values()))
        self.assertEqual(40 * 8, sum(call.count() for call in calls.values()) + 8 * sum(left_out.values()))


@NEEDS_LINUX
class HelperPathTests(Case):
    def fault(self, **changed):
        """helper_fault() over a table of what lstat says; ``changed`` is by the last name of a path, '' for /."""
        def lstat(path):
            name = path.rsplit('/', 1)[1]
            info = changed.get(name, {})
            if isinstance(info, Exception):
                raise info
            kind = {'st_mode': 0o100755 if name == 'orchestra-donewatch-list' else 0o40755, 'st_uid': 0}
            return types.SimpleNamespace(**dict(kind, **info))
        return donewatch.helper_fault(LIST, lstat)

    def test_a_good_one(self):
        self.assertIsNone(self.fault())
        self.assertIsNone(self.fault(**{'orchestra-donewatch-list': {'st_mode': 0o100711}}))

    def test_a_link_above_the_helper_makes_it_unsafe(self):
        for name, path in (('usr', '/usr'), ('local', '/usr/local'), ('libexec', '/usr/local/libexec')):
            with self.subTest(name=name):
                self.assertEqual(('unsafe', path), self.fault(**{name: {'st_mode': 0o120777 & ~0o022}}))

    def test_a_folder_that_others_can_change_makes_it_unsafe(self):
        for name, path in (('', '/'), ('usr', '/usr'), ('local', '/usr/local'), ('libexec', '/usr/local/libexec')):
            for bad in ({'st_uid': 1000}, {'st_mode': 0o40775}, {'st_mode': 0o40757}, {'st_mode': 0o41777},
                        PermissionError(errno.EACCES, 'no')):
                with self.subTest(name=name, bad=bad):
                    self.assertEqual(('unsafe', path), self.fault(**{name: bad}))

    def test_the_helper_itself(self):
        for bad in ({'st_uid': 1000}, {'st_mode': 0o100775}, {'st_mode': 0o100757}, {'st_mode': 0o120755},
                    {'st_mode': 0o40755}, {'st_mode': 0o100754}):
            with self.subTest(bad=bad):
                self.assertEqual(('unsafe', LIST), self.fault(**{'orchestra-donewatch-list': bad}))

    def test_a_real_link_on_the_way(self):
        """Addition 4, point 7: by default the path is looked at without following a link."""
        ways = [path for path in ('/bin/sh', '/sbin/init', '/lib/os-release', '/sys/class/net/lo/address')
                if os.path.islink(os.path.dirname(path))]
        self.assertTrue(ways, 'this system has no link that the test knows')
        for path in ways:
            with self.subTest(path=path):
                self.assertEqual(('unsafe', os.path.dirname(path)), donewatch.helper_fault(path))

    def test_absent(self):
        gone = FileNotFoundError(errno.ENOENT, 'no')
        for name, path in (('libexec', '/usr/local/libexec'), ('orchestra-donewatch-list', LIST)):
            self.assertEqual(('absent', path), self.fault(**{name: gone}))
        self.assertEqual(('unsafe', '/usr/local'), self.fault(local={'st_mode': 0o40775}, libexec=gone))

    def test_the_path_is_a_constant_and_a_real_tree_of_ours_is_unsafe(self):
        self.assertEqual(LIST, donewatch.LIST_HELPER)
        path = self.base / 'helper'
        path.write_text('')
        path.chmod(0o755)
        self.assertEqual('unsafe', donewatch.helper_fault(str(path))[0])


class PlatformTests(unittest.TestCase):
    def test_no_thread_is_started(self):
        """preexec_fn is safe only because of that. ``threading`` is there to count, by check_alone()."""
        tree = ast.parse(PROGRAM.read_text(encoding='utf-8'))
        used = {node.attr for node in ast.walk(tree) if isinstance(node, ast.Attribute)
                and isinstance(node.value, ast.Name) and node.value.id == 'threading'}
        self.assertEqual({'active_count'}, used)
        names = {alias.name for node in ast.walk(tree) if isinstance(node, (ast.Import, ast.ImportFrom))
                 for alias in node.names}
        self.assertFalse(names & {'_thread', 'multiprocessing', 'concurrent.futures', 'Thread', 'asyncio'})


if __name__ == '__main__':
    unittest.main()
