"""The coordinator watch of the reference nudge supervisor (kittrial-5bb.747).

Three things are pinned here: when it fires (sources, intake, the hour, the clocks), what it takes for a pane to be
typed into (identity, the empty box, the lock, the intent on disk before each key), and what it says. The panes are
fakes drawn from the real captures in tests/fixtures/k747, or programs on a private tmux server. The file rules are
the production ones, so the tests need a directory below $HOME that only this user can change, up to the root; they
skip with that reason when there is none.
"""
import ast
import contextlib
import copy
import io
import json
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

KIT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(KIT))
sys.path.insert(0, str(KIT / 'tools' / 'nudge'))

import nudge_messages
import supervisor

try:
    import trusted_files
    import send_lock
    import coordinators
except ImportError:
    trusted_files = send_lock = coordinators = None

FIXTURES = KIT / 'tests' / 'fixtures' / 'k747'
TOKEN = 'tok-secret-7f3a9c1e5b'
LANE = 'usr_0123456789abcdef'
TEXT = 'Orchestra: a dated item has passed. Run your intake now.'
NBSP = '\u00a0'
WALL = 1766404800.0  # 2025-12-22T12:00:00Z
PAST, SOON = '2025-12-22T11:00Z', '2025-12-22T13:00Z'
RULE = '\u2500' * 120


def iso(wall):
    return datetime.fromtimestamp(wall, timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def unclean(path):
    """Why the chain of directories down to ``path`` is not one the watch trusts, or ``None``."""
    for one in [Path(path)] + list(Path(path).parents):
        info = os.lstat(str(one))
        if stat.S_ISLNK(info.st_mode) or info.st_uid not in (0, os.getuid()) or info.st_mode & 0o022:
            return 'the chain to $HOME is not clean: %s can be changed by others' % one
    return None


#: The closed table of plan 3.6: what may follow ``<prefix> <label>: ``.
WHY = r'[a-z-]+'
MESSAGES = {
    '-': r'up|enrolled|nudge submitted|intake-none',
    '!': r'down \((no-pane|identity-changed|no-process)\) since \d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z'
         r'|NOT-SUBMITTED ' + WHY + '|possible-send|submit-unknown|submit-unconfirmed ' + WHY +
         r'|BLOCKED-ON-DIALOG|INPUT-HELD|duplicate-pane|pane-unreadable|classifier-unknown|human-unknown'
         r'|snooze-file-unreadable|due-file-unreadable|items-unreadable n=\d+|intake-unchecked missing'
         r'|intake-unchecked unreadable:' + WHY + r'|intake-bad n=\d+|intake-unterminated|intake-future n=\d+'
         r'|state-unreadable|state-write-failed|clock-stepped|cooldown-recovered|lock-busy holder=[A-Za-z0-9_.:-]+'}


def assert_report_line(case, line):
    """One line is exactly lanesup's shape with the values of the revised Q13. Returns its message."""
    value = json.loads(line)
    case.assertNotIn('\n', line)
    case.assertEqual({'at', 'detail', 'dry_run', 'items', 'message', 'ok', 'priority', 'title'}, set(value))
    case.assertRegex(value['at'], r'\A\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z\Z')
    for name, kind in (('detail', str), ('message', str), ('title', str), ('dry_run', bool), ('ok', bool),
                       ('items', int), ('priority', int)):
        case.assertIs(kind, type(value[name]), name)
    case.assertEqual((False, True, 0), (value['dry_run'], value['ok'], value['priority']))
    case.assertEqual('no sender configured: logged only', value['detail'])
    case.assertEqual('Coordinators: %d item%s' % (value['items'], '' if value['items'] == 1 else 's'), value['title'])
    found = re.fullmatch(r'([!-]) [A-Za-z0-9_.-]{1,64}: (.*)', value['message'])
    case.assertTrue(found and re.fullmatch(MESSAGES[found.group(1)], found.group(2)), value['message'])
    return value['message']


class Clean(unittest.TestCase):
    """A private directory below $HOME, as the watch demands (Q12), and the module under test."""

    def setUp(self):
        self.assertIsNotNone(coordinators, 'the coordinator watch is not there')
        why = unclean(Path.home())
        if why:
            self.skipTest(why)
        self.dir = Path(tempfile.mkdtemp(prefix='k747-', dir=str(Path.home())))
        self.addCleanup(shutil.rmtree, str(self.dir), True)

    def put(self, name, content, mode=0o600):
        path = self.dir / name
        path.write_text(content if isinstance(content, str) else json.dumps(content), encoding='utf-8')
        os.chmod(str(path), mode)
        return str(path)


# --- slice 2: the files, the sources, the hour, the lock ----------------------------------------------------------

class ParseTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(coordinators, 'the coordinator watch is not there')

    def test_the_strict_time(self):
        for text, want in (('2025-12-22T11:00Z', 11 * 3600), ('2025-12-22T11:00:00Z', 11 * 3600),
                           ('2025-12-22T11:00:00.5Z', 11 * 3600 + .5), ('2025-12-22T12:00+01:00', 11 * 3600),
                           ('2025-12-22T10:30:00-00:30', 11 * 3600)):
            with self.subTest(text=text):
                self.assertEqual(WALL - 12 * 3600 + want, coordinators.parse_time(text).timestamp())
        for bad in ('2025-12-22T11:00', '2025-12-22t11:00Z', '2025-12-22T11:00z', '2025-12-22 11:00Z', '2025-12-22',
                    '2025-02-30T11:00Z', '2025-12-22T23:59:60Z', '2025-12-22T24:00Z', '2025-12-22T11:00+25:00',
                    '2025-12-22T11:00+01:60', '2025-12-22T11:00:00.1234567Z', '2025-12-22T11:00Z\n', ' 2025-12-22T11:00Z',
                    '\u0662025-12-22T11:00Z', '0001-01-01T00:00+01:00', 5, None, [], True):
            with self.subTest(bad=bad):
                self.assertIsNone(coordinators.parse_time(bad))


class DecideTests(unittest.TestCase):
    """The decision, with one gate closed at a time."""

    def setUp(self):
        self.assertIsNotNone(coordinators, 'the coordinator watch is not there')

    def decide(self, until=PAST, intake='2025-12-22T10:00Z', kind='at', cooldown='none', hold=False, result='up',
               covered=None):
        instant = coordinators.parse_time(until)
        event = coordinators.Event('due', '.9001', instant.isoformat(), instant)
        found = coordinators.decide(
            {'result': result, 'covered': covered or {}}, {'due': coordinators.Source(True, [event], 0)},
            coordinators.Intake(kind, coordinators.parse_time(intake) if kind == 'at' else None, None, 0, 0, False),
            cooldown, hold, coordinators.Now(WALL, 50.0, 'boot-a'))
        return found.why

    def test_the_gates(self):
        self.assertEqual('fire', self.decide())
        self.assertEqual('fire', self.decide(cooldown='over'))
        self.assertEqual('fire', self.decide(until='2025-12-22T12:00:00Z'))
        self.assertEqual('not-pending', self.decide(until=SOON))
        self.assertEqual('not-pending', self.decide(covered={'due': [['.9001', '2025-12-22T11:00:00+00:00']]}))
        self.assertEqual('fire', self.decide(covered={'snooze': [['.9001', '2025-12-22T11:00:00+00:00']]}))
        self.assertEqual('cooldown', self.decide(cooldown='running'))
        self.assertEqual('cooldown', self.decide(cooldown='recover'))
        self.assertEqual('clock-hold', self.decide(hold=True))
        self.assertEqual('not-up', self.decide(result='unsettled'))
        for kind in ('missing', 'unreadable', 'none'):
            self.assertEqual('fire', self.decide(kind=kind))

    def test_an_intake_within_the_hour_holds_and_a_later_one_settles_the_item(self):
        self.assertEqual('intake-recent', self.decide(until='2025-12-22T11:30Z', intake='2025-12-22T11:01Z'))
        self.assertEqual('fire', self.decide(until='2025-12-22T11:30Z', intake='2025-12-22T10:59Z'))
        # M12: older than an hour, but at or after the item's time.
        self.assertEqual('not-pending', self.decide(until='2025-12-22T10:00Z', intake='2025-12-22T10:30Z'))
        self.assertEqual('not-pending', self.decide(until='2025-12-22T10:30Z', intake='2025-12-22T10:30Z'))

    def test_the_hour_is_measured_on_the_monotonic_clock_of_one_boot(self):
        record = {'wall': WALL, 'mono': 1000.0, 'boot_id': 'a', 'attempt': 'x'}
        for mono, wall, boot, want in (
                (3599, 3600, 'a', 'running'), (3540, 3540, 'a', 'running'), (3600, 3600, 'a', 'over'),
                (4000, 4060, 'a', 'over'), (4000, 4061, 'a', 'recover'), (4000, 3939, 'a', 'recover'),
                (-1, -1, 'a', 'recover'), (7200, 7200, 'b', 'recover'), (7200, 7200, None, 'recover')):
            with self.subTest(mono=mono, wall=wall, boot=boot):
                self.assertEqual(want, coordinators.cooldown_state(
                    record, coordinators.Now(WALL + wall, 1000.0 + mono, boot)))
        self.assertEqual('none', coordinators.cooldown_state(None, coordinators.Now(WALL, 1.0, None)))


class SourceTests(Clean):
    def test_one_bad_item_never_drops_its_siblings(self):
        items = {'.9001': {'reason': 'r', 'until': PAST, 'set': 's'}, '.9002': {'until': SOON}}
        bad = {'a': None, 'b': [], 'c': 5, 'd': {}, 'e': {'until': 5}, 'f': {'until': '2025-12-22'},
               'g' * 129: {'until': PAST}}
        found = coordinators.read_source('due', self.put('due.json', dict(items, **bad)))
        self.assertEqual((True, ['.9001', '.9002'], len(bad)), (found.readable, [e.task for e in found.events], found.bad))
        self.assertEqual({'2025-12-22T11:00:00+00:00', '2025-12-22T13:00:00+00:00'}, {e.until for e in found.events})

    def test_a_file_that_is_not_such_a_map_is_unreadable(self):
        for body in ('', '[]', '5', '{', '{"a": NaN}', '[' * 100000):
            with self.subTest(body=body[:10]):
                self.assertFalse(coordinators.read_source('due', self.put('due.json', body)).readable)
        self.assertFalse(coordinators.read_source('due', str(self.dir / 'none.json')).readable)
        self.assertFalse(coordinators.read_source('due', self.put('due.json', '{}' + ' ' * 262143)).readable)
        self.assertTrue(coordinators.read_source('due', self.put('due.json', '{}' + ' ' * 262142)).readable)


class IntakeTests(Clean):
    def read(self, body):
        found = coordinators.read_intake(self.put('intake.log', body), WALL)
        return found.kind, found.at and iso(found.at.timestamp()), found.bad, found.future, found.unterminated

    def test_the_last_record_in_file_order_wins(self):
        self.assertEqual(('at', '2025-12-22T09:00:00Z', 0, 0, False), self.read(
            'started\n2025-12-22T11:00Z INTAKE\n2025-12-22T09:00Z INTAKE all done\n2025-12-22T11:30Z note\n'))

    def test_only_the_whole_word_after_a_time_is_a_record(self):
        self.assertEqual(('none', None, 5, 0, False), self.read(
            '2025-12-22T11:00Z INTAKE_PENDING\n2025-12-22T11:00Z INTAKEx\n2025-12-22 11:00Z INTAKE\n'
            '2025-12-22T11:00 INTAKE\n2025-12-22T11:00Z INTAKE\r\n INTAKE\nx INTAKE\n'))
        self.assertEqual('at', self.read('2025-12-22T11:00Z INTAKE\tx\n')[0])

    def test_a_last_line_that_is_not_finished_is_not_a_record(self):
        self.assertEqual(('none', None, 0, 0, True), self.read('2025-12-22T11:00Z INTAKE'))

    def test_a_record_from_the_future_never_silences(self):
        self.assertEqual(('at', '2025-12-22T10:00:00Z', 0, 1, False),
                         self.read('2025-12-22T10:00Z INTAKE\n2025-12-22T12:05:01Z INTAKE\n'))
        self.assertEqual(('at', '2025-12-22T12:05:00Z', 0, 0, False),
                         self.read('2025-12-22T10:00Z INTAKE\n2025-12-22T12:05:00Z INTAKE\n'))

    def test_the_three_results_are_distinct(self):
        self.assertEqual('missing', coordinators.read_intake(str(self.dir / 'no.log'), WALL).kind)
        self.assertEqual('none', self.read('hello\n')[0])
        path = self.put('intake.log', '')
        Path(path).write_bytes(b'\xff\n')
        self.assertEqual(('unreadable', 'encoding'), coordinators.read_intake(path, WALL)[0:3:2])
        os.chmod(path, 0o644)
        self.assertEqual(('unreadable', 'mode'), coordinators.read_intake(path, WALL)[0:3:2])

    def test_a_long_log_is_read_from_its_tail(self):
        self.assertEqual('at', self.read('filler line\n' * 65000 + '2025-12-22T11:00Z INTAKE\n')[0])

    def test_the_edge_of_the_window(self):
        record = '2025-12-22T11:00Z INTAKE\n'
        window = record + 'x' * (262144 - len(record) - 1) + '\n'
        self.assertEqual(262144, len(window))
        self.assertEqual('at', self.read('before\n' + window)[0])                   # M84: a whole first line is kept
        self.assertEqual('none', self.read('before\n' + window + '\n')[0])          # one byte of it is outside
        with mock.patch.object(coordinators.os, 'pread', side_effect=OSError('io')):
            self.assertEqual('unreadable', self.read('before\n' + window)[0])


class FileTrustTests(Clean):
    def refused(self, path, why, single=False):
        with self.assertRaises(trusted_files.Unsafe) as refused:
            os.close(trusted_files.open_file(path, single)[0])
        self.assertEqual(why, str(refused.exception))

    def test_what_is_not_a_private_regular_file_of_ours_is_refused(self):
        good = self.put('good', 'x')
        os.close(trusted_files.open_file(good)[0])
        for mode in (0o604, 0o640, 0o602, 0o620):
            self.refused(self.put('open', 'x', mode), 'mode')
        (self.dir / 'link').symlink_to(good)
        self.refused(str(self.dir / 'link'), 'link')
        self.refused(str(self.dir), 'not-regular')
        os.mkfifo(str(self.dir / 'fifo'), 0o600)
        self.refused(str(self.dir / 'fifo'), 'not-regular')
        os.link(good, str(self.dir / 'second'))
        self.refused(good, 'links', single=True)
        with open(good) as handle, mock.patch.object(trusted_files.os, 'getuid', return_value=os.getuid() + 1):
            with self.assertRaises(trusted_files.Unsafe) as refused:
                trusted_files.judge(handle.fileno())
            self.assertEqual('owner', str(refused.exception))

    def test_the_whole_chain_of_directories_must_be_ours(self):
        inner = self.dir / 'inner'
        inner.mkdir(0o700)
        path = self.put('inner/file', 'x')
        os.close(trusted_files.open_file(path)[0])
        (self.dir / 'way').symlink_to(inner)
        self.refused(str(self.dir / 'way' / 'file'), 'directory')
        for mode in (0o720, 0o702, 0o1777):
            os.chmod(str(inner), mode)
            self.refused(path, 'directory')
        for odd in ('relative', '/a/../b', '//a', '/a/', '/a\0', None):
            with self.assertRaises(trusted_files.Unsafe):
                trusted_files.open_file(odd)

    def test_a_write_replaces_the_file_whole_or_not_at_all(self):
        path = self.put('state', 'old')
        order, unlinked = [], os.listdir(str(self.dir))
        with mock.patch.object(trusted_files, 'fsync_file', side_effect=lambda fd: order.append(Path(path).read_text())), \
                mock.patch.object(trusted_files, 'fsync_directory',
                                  side_effect=lambda fd: order.append(Path(path).read_text())):
            trusted_files.write_atomic(path, b'new')
        self.assertEqual(['old', 'new'], order)
        self.assertEqual(0o600, stat.S_IMODE(os.stat(path).st_mode))
        for name in ('fsync_file', 'fsync_directory'):
            with self.subTest(name=name), mock.patch.object(trusted_files, name, side_effect=OSError('io')):
                with self.assertRaises(trusted_files.WriteFailed) as failed:
                    trusted_files.write_atomic(path, b'newer')
                self.assertEqual(name == 'fsync_directory', failed.exception.renamed)
        with mock.patch.object(trusted_files, 'read_private', return_value=b'other'):
            with self.assertRaises(trusted_files.WriteFailed) as failed:
                trusted_files.write_atomic(path, b'newer')
            self.assertTrue(failed.exception.renamed)
        self.assertEqual(unlinked, os.listdir(str(self.dir)))
        with self.assertRaises(trusted_files.WriteFailed):
            trusted_files.write_atomic(path, b'x', {trusted_files.identity(path).key})
        self.assertEqual('newer', Path(path).read_text())

    def test_a_fifo_as_the_config_is_refused_and_never_waited_for(self):
        path = str(self.dir / 'nudge.json')
        os.mkfifo(path, 0o600)
        code = 'import sys; sys.path[:0] = [%r, %r]\nimport supervisor\ntry:\n    supervisor.load_config(%r)\n' \
               'except supervisor.Refused as error:\n    print(error)' % (str(KIT), str(KIT / 'tools' / 'nudge'), path)
        child = subprocess.Popen([sys.executable, '-c', code], stdout=subprocess.PIPE)
        try:
            shown = child.communicate(timeout=10)[0]
        except subprocess.TimeoutExpired:
            child.kill()
            child.communicate()
            self.fail('the start waits for a FIFO')
        self.assertEqual(b'the config file is not a regular file\n', shown)


class LockTests(Clean):
    CHILD = 'import sys, time\nsys.path.insert(0, %r)\nimport send_lock\n' \
            'got = send_lock.acquire(sys.argv[1], "child")\n' \
            'print("busy" if isinstance(got, send_lock.Busy) else "held", flush=True)\ntime.sleep(float(sys.argv[2]))\n'

    def child(self, path, seconds):
        child = subprocess.Popen([sys.executable, '-c', self.CHILD % str(KIT / 'tools' / 'nudge'), path, str(seconds)],
                                 stdout=subprocess.PIPE)
        self.addCleanup(child.stdout.close)
        self.addCleanup(child.wait)
        self.addCleanup(child.kill)
        return child, child.stdout.readline().strip().decode()

    def test_one_holder_at_a_time_and_a_dead_one_lets_go(self):
        path = str(self.dir / 'lock')
        lease = send_lock.acquire(path, 'first:1')
        self.assertTrue(lease.valid())
        self.assertEqual('first:1', send_lock.acquire(path, 'second').holder)
        self.assertEqual('busy', self.child(path, 0)[1])
        inode = os.stat(path).st_ino
        lease.release()
        lease.release()
        self.assertFalse(lease.valid())
        child, word = self.child(path, 60)
        self.assertEqual('held', word)
        self.assertEqual('child', send_lock.acquire(path, 'x').holder)
        child.send_signal(signal.SIGKILL)
        child.wait()
        again = send_lock.acquire(path, 'again')
        self.addCleanup(again.release)
        self.assertEqual((True, inode, 0o600), (again.valid(), os.stat(path).st_ino, stat.S_IMODE(os.stat(path).st_mode)))

    def test_the_file_is_never_unlinked_or_replaced(self):
        path = str(self.dir / 'lock')
        with mock.patch.object(os, 'unlink') as unlink, mock.patch.object(os, 'rename') as rename:
            send_lock.acquire(path, 'a').release()
            send_lock.acquire(path, 'b').release()
        self.assertEqual((0, 0), (unlink.call_count, rename.call_count))

    def test_a_replaced_file_ends_the_lease(self):
        path = str(self.dir / 'lock')
        lease = send_lock.acquire(path, 'a')
        self.addCleanup(lease.release)
        os.rename(path, path + '.old')
        self.assertFalse(lease.valid())
        self.put('lock', '')
        self.assertFalse(lease.valid())

    def test_a_file_replaced_while_it_was_being_locked_gives_no_lease(self):
        import fcntl
        path, real = str(self.dir / 'lock'), fcntl.flock
        def swap(fd, how):
            os.rename(path, path + '.old')
            self.put('lock', '')
            real(fd, how)
        with mock.patch.object(fcntl, 'flock', side_effect=swap), self.assertRaises(trusted_files.Unsafe):
            send_lock.acquire(path, 'a')

    def test_a_lock_others_can_open_or_a_link_is_refused(self):
        with self.assertRaises(trusted_files.Unsafe):
            send_lock.acquire(self.put('lock', '', 0o644), 'a')
        target = self.put('target', 'keep')
        (self.dir / 'link').symlink_to(target)
        os.link(target, str(self.dir / 'hard'))
        for name in ('link', 'hard'):
            with self.assertRaises(trusted_files.Unsafe):
                send_lock.acquire(str(self.dir / name), 'a')
        self.assertEqual('keep', Path(target).read_text())

    def test_what_a_holder_wrote_is_sanitised(self):
        self.assertEqual('ab:1', send_lock.sanitised(b'a\x1b\xffb :1\n"{'))
        self.assertIsNone(send_lock.sanitised(b'\n'))


class StateFileTests(Clean):
    def test_what_is_not_a_valid_state_is_refused_and_never_written(self):
        good = coordinators.empty_state()
        good['labels']['kitco'] = copy.deepcopy(coordinators.FRESH)
        path = self.put('state', '')
        Path(path).write_bytes(coordinators.state_bytes(good))
        self.assertEqual(good, coordinators.read_state(path)[0])
        entry = {'binding': {'server_pid': '1', 'pane_id': '%1},1', 'pane_pid': '2', 'harness': 'claude'}}
        for change in ({'binding': {}}, entry, {'latch': 'x'}, {'covered': {'x': []}}, {'covered': {'due': [['a']]}},
                       {'cooldown': {'wall': 1, 'mono': 1, 'boot_id': 'a'}}, {'unsettled_count': True},
                       {'attempt': {'phase': 'done'}}, {'report_marks': {'a': 1}}, {'episode': {}}, {'more': 1}):
            with self.subTest(change=change):
                broken = copy.deepcopy(good)
                broken['labels']['kitco'].update(change)
                with self.assertRaises(trusted_files.WriteFailed):
                    coordinators.state_bytes(broken)
                self.put('state', broken)
                with self.assertRaises(trusted_files.Unsafe):
                    coordinators.read_state(path)
        for wall in (10 ** 400, -9e10, 1e300, -1):
            broken = dict(good, last_tick={'wall': wall, 'mono': 1, 'boot_id': 'a'})
            self.put('state', broken)
            with self.assertRaises(trusted_files.Unsafe):
                coordinators.read_state(path)
        for broken in ([], {}, dict(good, version=2), dict(good, version=True), dict(good, last_tick=5), dict(good, x=1)):
            self.put('state', broken)
            with self.assertRaises(trusted_files.Unsafe):
                coordinators.read_state(path)

    def test_a_state_over_one_mebibyte_is_not_written(self):
        state = coordinators.empty_state()
        for label in ('a', 'b'):
            state['labels'][label] = copy.deepcopy(coordinators.FRESH)
            state['labels'][label]['covered']['due'] = [['t' * 120, 'u' * 20]] * 3600
        with self.assertRaises(trusted_files.WriteFailed):
            coordinators.state_bytes(state)
        del state['labels']['b']
        self.assertTrue(coordinators.state_bytes(state))


class PromptLineTests(unittest.TestCase):
    def test_the_coordinator_prompt_asks_for_the_intake_line(self):
        text = (KIT / 'templates' / 'COORDINATOR_PROMPT.md').read_text(encoding='utf-8')
        self.assertIn('After each intake pass, append `<ISO UTC time> INTAKE` to your intake log, '
                      'if your host names one.', text.split('```')[1])


if __name__ == '__main__':
    unittest.main()
