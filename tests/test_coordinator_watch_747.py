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
import inspect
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
    if not hasattr(os, 'getuid'):
        return 'files have no POSIX owner on this system; the watch refuses to run here (NotPosixTests)'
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
         r'|nudge-held (busy|blocked|narrow-pane|human-active|guard|box-changed|identity-changed)'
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
        # K9: no boot id then or now. A reboot shows only in clocks that disagree, or in one that ran backwards.
        for mono, wall, want in ((3599, 3599, 'running'), (3600, 3660, 'over'), (3600, 3661, 'recover'),
                                 (-900, 7200, 'recover'), (4000, 7200, 'recover'), (7200, 4000, 'recover')):
            with self.subTest(boot=None, mono=mono, wall=wall):
                self.assertEqual(want, coordinators.cooldown_state(
                    dict(record, boot_id=None), coordinators.Now(WALL + wall, 1000.0 + mono, None)))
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

    def test_each_directory_on_the_way_is_judged_by_its_owner_and_the_root_too(self):
        path, real = self.put('file', 'x'), os.fstat
        for label, place, change in (('another owner on the way', str(self.dir), {'st_uid': os.getuid() + 1}),
                                     ('another owner of the root', '/', {'st_uid': os.getuid() + 1}),
                                     ('a root that others can change', '/', {'st_mode': stat.S_IFDIR | 0o777})):
            wanted = os.stat(place)
            def fstat(fd):
                info = real(fd)
                if (info.st_dev, info.st_ino) != (wanted.st_dev, wanted.st_ino):
                    return info
                return mock.Mock(**dict({name: getattr(info, name) for name in ('st_dev', 'st_ino', 'st_uid', 'st_mode')}, **change))
            with self.subTest(label=label), mock.patch.object(trusted_files.os, 'fstat', side_effect=fstat):
                self.refused(path, 'directory')
        os.close(trusted_files.open_file(path)[0])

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


@contextlib.contextmanager
def without(*names):
    """``os`` as a system that is not POSIX has it. What such a system lacks already stays away. What needs
    one of the names all the same is a crash where a refusal belongs: that is a failure."""
    kept = {name: getattr(os, name) for name in names if hasattr(os, name)}
    try:
        for name in kept:
            delattr(os, name)
        yield
    except (AttributeError, ImportError) as error:
        raise AssertionError('it crashed: %r' % error)
    finally:
        for name, value in kept.items():
            setattr(os, name, value)


class NotPosixTests(unittest.TestCase):
    """CI-1: where there is no owner to check and no way to refuse a link, everything refuses and nothing crashes. Not a
    ``Clean`` test: it also runs on Windows, where the names are really missing."""
    LACKS = (('getuid', 'O_NOFOLLOW'), ('getuid',), ('O_NOFOLLOW',))

    def setUp(self):
        self.assertIsNotNone(coordinators, 'the coordinator watch is not there')
        self.dir = Path(tempfile.mkdtemp(prefix='k747-'))
        self.addCleanup(shutil.rmtree, str(self.dir), True)
        self.files = {name: str(self.dir / name) for name in ('lock', 'state', 'status')}
        self.config = {'coordinator_files': self.files, 'coordinators': {'kitco': {
            'kind': 'tmux', 'target': '=kitco:', 'harness': 'claude', 'due_file': str(self.dir / 'due'),
            'intake_log': str(self.dir / 'log')}}}
        self.path = str(self.dir / 'nudge.json')
        Path(self.path).write_text(json.dumps(self.config), encoding='utf-8')
        os.chmod(self.path, 0o600)

    def test_each_file_check_refuses(self):
        for names in self.LACKS:
            with self.subTest(lacks=names), without(*names):
                with open(self.path, encoding='utf-8') as handle:
                    for check in (lambda: trusted_files.open_file(self.path), lambda: trusted_files.identity(self.path),
                                  lambda: trusted_files.read_private(self.path, 9999),
                                  lambda: trusted_files.judge(handle.fileno()),
                                  lambda: trusted_files.refuse_aliases([self.path], [self.path]),
                                  lambda: send_lock.acquire(self.files['lock'], 'a')):
                        with self.assertRaises(trusted_files.Unsafe) as refused:
                            check()
                        self.assertEqual('not-posix', str(refused.exception))
                with self.assertRaises(trusted_files.WriteFailed) as failed:
                    trusted_files.write_atomic(self.path, b'new')
                self.assertFalse(failed.exception.renamed)
                self.assertEqual(self.config, json.loads(Path(self.path).read_text(encoding='utf-8')))
        self.assertEqual(['nudge.json'], os.listdir(str(self.dir)))

    def test_the_program_refuses_to_start_and_says_why(self):
        for names in self.LACKS:
            with self.subTest(lacks=names), without(*names):
                with contextlib.redirect_stderr(io.StringIO()) as shown:
                    self.assertEqual(2, supervisor.main(['--config', self.path, '--once']))
                self.assertEqual('nudge supervisor: refused to start: the permissions of the config file cannot be checked on '
                                 'this system\n', shown.getvalue())

    def test_a_watch_that_is_used_as_a_library_says_so_and_touches_no_pane(self):
        for names in self.LACKS:
            with self.subTest(lacks=names), without(*names):
                lines, pane = [], mock.Mock()
                watch = coordinators.Watch(self.config, self.path, {'kitco': pane}, clock=lambda: WALL, log=lines.append)
                watch.tick()
                self.assertEqual(['! kitco: state-unreadable'], [assert_report_line(self, line) for line in lines])
                with self.assertRaises(trusted_files.Unsafe):
                    watch.init_state()
                self.assertEqual([], pane.mock_calls)
        self.assertEqual(['nudge.json'], os.listdir(str(self.dir)))

    def test_no_answer_of_tmux_is_an_absence_when_the_socket_has_no_name(self):
        gone = subprocess.CompletedProcess([], 1, b'', b'no server running on /tmp/tmux-0/default\n')
        with mock.patch.dict(os.environ), mock.patch.object(supervisor.subprocess, 'run', return_value=gone):
            os.environ.pop('TMUX', None)
            for names in self.LACKS:
                with self.subTest(lacks=names), without(*names):
                    if not hasattr(os, 'getuid'):
                        self.assertEqual('unchecked', supervisor.TmuxTerminal('=kitco:').resolve().kind)

    def test_each_name_the_file_rules_are_made_of_is_needed(self):
        for name in ('getuid', 'O_NOFOLLOW', 'O_DIRECTORY', 'O_NONBLOCK'):
            with self.subTest(lacks=name), without(name):
                with self.assertRaises(trusted_files.Unsafe) as refused:
                    trusted_files.need_posix()
                self.assertEqual('not-posix', str(refused.exception))

    def test_aliases_are_refused_also_when_nothing_is_written(self):
        for names in self.LACKS:
            for paths in ([self.path], [self.path, self.path], []):
                with self.subTest(lacks=names, paths=len(paths)), without(*names):
                    with self.assertRaises(trusted_files.Unsafe) as refused:
                        trusted_files.refuse_aliases(paths, [])
                    self.assertEqual('not-posix', str(refused.exception))

    def test_the_boot_id_is_not_looked_for(self):
        opened, watch = [], coordinators.Watch(self.config, self.path, {'kitco': mock.Mock()}, clock=lambda: WALL,
                                               log=lambda line: None)
        with without('getuid', 'O_NOFOLLOW'), mock.patch.object(os, 'name', 'nt'), \
                mock.patch('builtins.open', side_effect=lambda path, *a, **k: opened.append(path) or io.StringIO('boot-a')):
            found = coordinators.read_boot_id()
            watch.tick()
        self.assertEqual((None, []), (found, opened))

    def test_a_socket_with_no_name_matches_no_sentence_of_tmux(self):
        said = subprocess.CompletedProcess([], 1, b'', b'error connecting to  (No such file or directory)\n')
        with mock.patch.object(supervisor.subprocess, 'run', return_value=said), \
                mock.patch.object(supervisor, 'default_socket', return_value=''):
            self.assertEqual(('error', ''), supervisor.TmuxTerminal('=kitco:')._call(['display-message'], 5))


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


# --- slice 1: registration, identity, what is down, the reports ----------------------------------------------------

class Clocks:
    def __init__(self):
        self.wall, self.mono, self.boot = WALL, 5000.0, 'boot-a'

    def sleep(self, seconds):
        self.wall += seconds
        self.mono += seconds


class FakePane:
    """One pane that behaves as Claude Code 2.1.357 on tmux 3.2a does, drawn into the rows of a real capture (S02).

    ``calls`` holds every call with the pane id it was given; ``hooks``: what else happens at the n-th observation."""

    def __init__(self, clocks, number=1, server='100'):
        self.clocks, self.server, self.pane, self.pid, self.dead = clocks, server, '%%%d' % number, str(200 + number), False
        self.command, self.kind, self.blocked, self.width, self.gap = 'claude', 'found', '0', 120, NBSP
        self.clients, self.box, self.style, self.above, self.busy = [], '', '', [], False
        self.calls, self.hooks, self.keys = [], {}, []
        self.answers = {'type': 'typed', 'enter': 'typed'}
        self.fields_after = None
        self.lands, self.after_enter, self.unreadable, self.screen, self.plain = True, 'done', False, None, None

    def look_now(self):
        if self.kind != 'found':
            return coordinators.Look(self.kind, self.server if self.kind == 'absent' else None)
        return coordinators.Look('found', self.server, self.pane, self.pid, self.dead, self.command)

    def resolve(self):
        self.calls.append(('resolve', None))
        return self.look_now()

    def look(self, binding):
        self.calls.append(('look', binding['pane_id']))
        return self.look_now()

    def draw(self):
        if self.screen is not None:
            return self.screen
        rows = (FIXTURES / 'S02-idle-after-reply.txt').read_text(encoding='utf-8').split('\n')
        for number, line in enumerate(self.above):
            rows[20 + number] = '\x1b[37m\x1b[40m\u276f \x1b[97m' + line + '\x1b[39m\x1b[49m   '
        if self.busy:
            rows[34] = '\x1b[31m\u273b Gesticulating\u2026\x1b[39m'
        rows[37:38] = ['\x1b[39m' + ('\u276f' + self.gap if number == 0 else '  ') + self.style + part + '\x1b[0m   '
                       for number, part in enumerate(self.box.split('\n'))]
        return '\n'.join(rows)

    def observe(self, binding, seconds):
        self.calls.append(('observe', binding['pane_id']))
        number = sum(call[0] == 'observe' for call in self.calls)
        self.hooks.pop(number, lambda: None)()
        if self.unreadable:
            return None
        fields = '|'.join([self.server, self.pane, self.pid, self.blocked, '1' if self.dead else '0', str(self.width),
                           self.command])
        styled = self.draw()
        return coordinators.Shot(''.join('%s\n' % one for one in self.clients), fields, styled,
                                 re.sub('\x1b\\[[0-9;]*m', '', styled) if self.plain is None else self.plain,
                                 self.fields_after or fields)

    def type_text(self, binding, text, seconds):
        self.calls.append(('type', binding['pane_id']))
        self.hooks.pop('type', lambda: None)()
        if self.answers['type'] != 'refused' and self.lands:
            self.keys.append(text)
            self.box, self.style = (text if self.style else self.box + text), ''
        return self.answers['type']

    def press_enter(self, binding, *row_and_seconds):
        self.calls.append(('enter', binding['pane_id']))
        self.row = row_and_seconds[0]
        self.hooks.pop('enter', lambda: None)()
        if self.answers['enter'] != 'refused':
            self.keys.append('Enter')
            if self.after_enter in ('done', 'busy'):
                self.above.append(self.box)
            if self.after_enter != 'stuck':
                self.box, self.busy = '', self.after_enter == 'busy'
        return self.answers['enter']

    def held_as(self, look):
        return self


class Rig(Clean):
    """A watch on real files with fake panes and clocks: one coordinator, kitco, with one item that has passed."""
    LABELS = ('kitco',)

    def setUp(self):
        super().setUp()
        self.assertTrue(hasattr(coordinators, 'Watch'), 'there is no watch yet')
        self.clocks, self.lines, self.panes, self.lanes = Clocks(), [], {}, {}
        self.config = {'coordinator_files': {name: str(self.dir / ('watch.' + name)) for name in ('lock', 'state', 'status')},
                       'coordinators': {}, 'lanes': {}}
        for number, label in enumerate(self.LABELS, 1):
            self.panes[label] = FakePane(self.clocks, number)
            self.config['coordinators'][label] = {
                'kind': 'tmux', 'target': '=%s:' % label, 'harness': 'claude',
                'due_file': self.put(label + '.due', {'.9001': {'reason': 'r', 'until': PAST, 'set': 's'}}),
                'intake_log': self.put(label + '.log', '2025-12-22T10:00Z INTAKE\n')}
        self.pane = self.panes[self.LABELS[0]]
        self.path = self.put('nudge.json', self.config)
        self.watch = self.new_watch()
        self.watch.init_state()

    def new_watch(self, holder='test:1'):
        return coordinators.Watch(self.config, self.path, self.panes, lanes=self.lanes, log=self.lines.append,
                                  clock=lambda: self.clocks.wall, mono=lambda: self.clocks.mono,
                                  boot_id=lambda: self.clocks.boot, sleep=self.clocks.sleep, holder=holder)

    def tick(self, watch=None, after=30):
        """One tick; its messages, each checked for its shape. The clocks then move on."""
        del self.lines[:]
        (watch or self.watch).tick()
        self.clocks.sleep(after)
        return [assert_report_line(self, line) for line in self.lines]

    def disk(self, label='kitco'):
        return json.loads(Path(self.config['coordinator_files']['state']).read_text())['labels'][label]

    def attempt(self, name):
        return (self.disk()['attempt'] or {}).get(name)

    def covered(self):
        return self.disk()['covered'].get('due', [])

    def lose(self):
        """The lock file is taken away under its holder."""
        if (self.dir / 'watch.lock').exists():
            os.rename(str(self.dir / 'watch.lock'), str(self.dir / 'gone'))

    def status(self, label='kitco'):
        return json.loads(Path(self.config['coordinator_files']['status']).read_text())['coordinators'][label]

    def due(self, items, label='kitco'):
        self.put(label + '.due', items if isinstance(items, str) else {task: {'until': until} for task, until in items.items()})

    def log(self, body, label='kitco'):
        self.put(label + '.log', body)

    def enrolled(self, **pane):
        """Bind every pane; then the panes are changed as asked."""
        self.tick()
        for name, value in pane.items():
            setattr(self.pane, name, value)
        for one in self.panes.values():
            del one.calls[:]
        return self


class ConfigTests(Clean):
    def setUp(self):
        super().setUp()
        self.assertTrue(hasattr(supervisor, 'check_coordinators'), 'the config knows no coordinators yet')
        self.good = {
            'coordinator_files': {name: str(self.dir / name) for name in ('lock', 'state', 'status')},
            'coordinators': {'kitco': self.entry('=kitco:'), 'desk': {'kind': 'desktop'}}}

    def entry(self, target, **more):
        name = re.sub('[^a-z]', '', target)
        return dict({'kind': 'tmux', 'target': target, 'harness': 'claude', 'due_file': str(self.dir / (name + '.due')),
                     'intake_log': str(self.dir / (name + '.log'))}, **more)

    def loaded(self, config):
        try:
            return supervisor.load_config(self.put('nudge.json', config))
        except supervisor.Refused as refused:
            self.fail(str(refused))

    def refusal(self, config):
        try:
            supervisor.load_config(self.put('nudge.json', config))
        except supervisor.Refused as refused:
            self.assertNotIn(TOKEN, str(refused))
            return str(refused)
        self.fail('the config was accepted')

    def lanes(self, target='%7'):
        return {'server': 'https://x.invalid', 'token': TOKEN,
                'lanes': {LANE: {'target': target, 'harness': 'copilot', 'prompt': '^> $'}}}

    def test_a_config_with_coordinators_only_needs_no_server_and_no_token(self):
        self.assertEqual({}, self.loaded(self.good)['lanes'])
        self.loaded(dict(self.good, **self.lanes()))

    def test_each_refusal(self):
        def changed(**more):
            entry = dict(self.entry('=kitco:'), **more)
            return dict(self.good, coordinators={'kitco': {k: v for k, v in entry.items() if v is not None}})
        for label, config in {
                'a label': dict(self.good, coordinators={TOKEN + ' x': self.entry('=a:')}),
                'a long label': dict(self.good, coordinators={'a' * 65: self.entry('=a:')}),
                'a kind': changed(kind='screen'), 'no target': changed(target=None), 'no harness': changed(harness=None),
                'no log': changed(intake_log=None), 'no source': changed(due_file=None),
                'a relative path': changed(due_file='x'), 'a crooked path': changed(due_file='/a/../b'),
                'two lanes on one target': dict(self.good, server='https://x.invalid', token=TOKEN, lanes={
                    name: {'target': '%7', 'harness': 'copilot', 'prompt': '^> $'} for name in (LANE, LANE[:-1] + '0')}),
                'a loose target': changed(target='kitco'), 'a window target': changed(target='=kitco:0.1'),
                'too many': dict(self.good, coordinators={str(n): {'kind': 'desktop'} for n in range(51)}),
                'none': dict(self.good, coordinators={}), 'a list': dict(self.good, coordinators=[]),
                'no files': {'coordinators': self.good['coordinators']},
                'the label of a lane': dict(self.good, coordinators={LANE: self.entry('=a:')}, **self.lanes()),
                'the target of a lane': dict(self.good, **self.lanes('=kitco:')),
                'one target twice': dict(self.good, coordinators={'a': self.entry('=a:'), 'b': dict(
                    self.entry('=b:'), target='=a:')}),
                'one file twice': changed(due_file=str(self.dir / 'state')),
                'the config as a file': changed(due_file=str(self.dir / 'nudge.json'))}.items():
            with self.subTest(label=label):
                self.refusal(config)
        for harness in ('a b', 'x},1', 'a,b', '#a', '', 'h' * 65, 'a\n'):
            with self.subTest(harness=harness):
                self.assertIn('harness', self.refusal(changed(harness=harness)))

    def test_a_second_name_of_a_file_is_refused_and_nothing_is_written(self):
        source = self.put('kitco.due', '{"keep": 1}')
        for role in ('lock', 'state', 'status'):
            with self.subTest(role=role):
                os.link(source, str(self.dir / role))
                self.refusal(self.good)
                self.assertEqual('{"keep": 1}', Path(source).read_text())
                os.unlink(str(self.dir / role))
        # Two files that are only read: one name each, one inode.
        os.link(source, str(self.dir / 'kitco.log'))
        self.assertIn('one file', self.refusal(self.good))

    def test_a_config_in_a_directory_others_can_change_is_refused(self):
        os.chmod(str(self.dir), 0o770)
        self.assertIn('directory', self.refusal(self.good))

    def test_the_two_commands_by_hand(self):
        path = self.put('nudge.json', self.good)
        def run(*args):
            with contextlib.redirect_stderr(io.StringIO()) as shown:
                return supervisor.main(['--config', path] + list(args)), shown.getvalue()
        self.assertEqual(2, run('--enroll', 'kitco')[0])
        self.assertEqual((0, ''), run('--init-coordinator-state'))
        before = (self.dir / 'state').read_bytes()
        self.assertEqual(2, run('--init-coordinator-state')[0])
        self.assertEqual(before, (self.dir / 'state').read_bytes())
        self.assertEqual((0, ''), run('--enroll', 'kitco'))
        self.assertEqual(2, run('--enroll', 'other')[0])

    def test_an_enroll_that_cannot_be_written_is_reported_on_stdout(self):
        path = self.put('nudge.json', self.good)
        self.assertEqual(0, supervisor.main(['--config', path, '--init-coordinator-state']))
        with mock.patch.object(trusted_files, 'fsync_file', side_effect=OSError('full')), \
                contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(2, supervisor.main(['--config', path, '--enroll', 'kitco']))
        self.assertEqual(['! kitco: state-write-failed'], [assert_report_line(self, line) for line in out.getvalue().splitlines()])
        self.assertIn('refused: state-write-failed', err.getvalue())


class EnrollTests(Rig):
    def test_the_first_look_binds_and_from_then_on_only_the_pane_id_is_used(self):
        self.assertEqual(['- kitco: enrolled'], self.tick())
        self.assertEqual({'server_pid': '100', 'pane_id': '%1', 'pane_pid': '201', 'harness': 'claude'},
                         self.disk()['binding'])
        del self.pane.calls[:]
        self.due({})
        self.assertEqual([], self.tick(self.new_watch()))
        self.assertEqual([('look', '%1')], self.pane.calls)

    def test_a_replacement_is_down_until_it_is_enrolled_by_hand(self):
        for change in ({'pid': '999'}, {'server': '101'}, {'server': '101', 'pid': '999'}, {'pane': '%9'}, {'dead': True},
                       {'kind': 'no-server'}, {'kind': 'absent', 'server': '101'}):
            with self.subTest(change=change):
                self.setUp()
                self.enrolled(**change)
                self.assertEqual(['! kitco: down (identity-changed) since %s' % iso(self.clocks.wall)], self.tick())
                self.assertEqual([], self.tick())
                self.assertEqual([], self.pane.keys)
                self.pane.kind = 'found'
                self.assertEqual([], self.tick())
                self.assertEqual(('down', 'identity-changed'), (self.status()['state'], self.status()['reason']))
                self.pane.dead = False
                self.watch.enroll('kitco')
                self.assertEqual(['- kitco: enrolled', '- kitco: up'], self.tick())
                self.assertEqual(self.pane.pid, self.disk()['binding']['pane_pid'])


    def test_a_harness_changed_in_the_config_is_down_until_it_is_enrolled(self):
        self.enrolled()
        self.config['coordinators']['kitco']['harness'] = 'other'
        self.assertEqual(['! kitco: down (identity-changed) since %s' % iso(self.clocks.wall)], self.tick(self.new_watch()))
        self.assertEqual(([], 'down'), (self.pane.keys, self.status()['state']))
        self.pane.command = 'other'
        self.assertEqual([], self.tick())
        self.watch.enroll('kitco')
        self.assertEqual(['- kitco: enrolled', '- kitco: up'], self.tick())
        self.assertEqual('other', self.disk()['binding']['harness'])


class DownTests(Rig):
    def setUp(self):
        super().setUp()
        self.due({})

    def test_the_cold_first_tick_says_down_and_the_coming_back_says_up(self):
        for kind in ('absent', 'no-server'):
            with self.subTest(kind=kind):
                self.setUp()
                self.pane.kind = kind
                since = iso(self.clocks.wall)
                self.assertEqual(['! kitco: down (no-pane) since ' + since], self.tick())
                self.assertEqual(([], []), (self.tick(), self.tick(self.new_watch())))
                self.pane.kind = 'found'
                self.assertEqual(['- kitco: enrolled', '- kitco: up'], self.tick())

    def test_a_bound_pane_that_is_gone(self):
        self.enrolled(kind='absent')
        self.assertEqual(['! kitco: down (no-pane) since ' + iso(self.clocks.wall)], self.tick())
        self.pane.kind = 'found'
        self.assertEqual([], self.tick())

    def test_another_program_in_front_is_down_on_the_second_tick_only(self):
        for bound in (True, False):
            with self.subTest(bound=bound):
                self.setUp()
                if bound:
                    self.enrolled()
                self.pane.command = 'bash'
                self.assertEqual([], self.tick())
                self.pane.kind = 'unchecked'
                self.assertEqual([], self.tick())
                self.pane.kind = 'found'
                self.assertEqual(['! kitco: down (no-process) since ' + iso(self.clocks.wall)], self.tick())
                self.pane.kind = 'unchecked'
                self.assertEqual([], self.tick())
                self.pane.kind, self.pane.command = 'found', 'claude'
                self.assertIn('- kitco: up', self.tick())

    def test_a_program_that_passes_by_is_not_down(self):
        self.enrolled(command='git')
        self.tick()
        self.pane.command = 'claude'
        self.tick()
        self.pane.command = 'git'
        self.assertEqual([], self.tick())

    def test_unreadable_is_neither_down_nor_up(self):
        self.pane.kind = 'unchecked'
        self.assertEqual([], self.tick())
        self.assertEqual('unchecked', self.status()['state'])
        self.assertEqual(['! kitco: pane-unreadable'], self.tick(self.new_watch(), after=21600))
        self.assertEqual(['! kitco: pane-unreadable'], self.tick(self.new_watch()))
        self.assertEqual([], self.tick(self.new_watch()))
        self.assertIsNone(self.disk()['episode'])
        self.pane.kind = 'found'
        self.assertEqual(['- kitco: enrolled'], self.tick())
        self.pane.kind = 'unchecked'
        self.assertEqual([], self.tick())
        self.assertEqual(['! kitco: pane-unreadable'], self.tick())

    def test_the_reminder_comes_after_six_hours_of_one_boot(self):
        self.pane.kind = 'absent'
        line = self.tick(after=21599)
        self.assertEqual([], self.tick(after=1))
        self.assertEqual(line, self.tick(after=21600))
        self.assertEqual(line, self.tick(self.new_watch(), after=20000))
        self.clocks.boot, self.clocks.mono = 'boot-b', 10.0
        self.assertEqual([], self.tick(self.new_watch(), after=21599))
        self.assertEqual([], self.tick(after=1))
        self.assertEqual(line, self.tick())

    def test_a_desktop_coordinator_is_listed_and_never_looked_at(self):
        self.config['coordinators']['desk'] = {'kind': 'desktop'}
        self.put('nudge.json', self.config)
        self.assertEqual(['- kitco: enrolled'], self.tick(self.new_watch()))
        self.assertEqual({'state': 'not-watched (other host)'}, self.status('desk'))


class DuplicateTests(Rig):
    LABELS = ('kitco', 'rmco')

    def test_two_entries_on_one_pane_are_both_refused(self):
        self.panes['rmco'].pane = '%1'
        self.assertEqual(['! kitco: duplicate-pane', '! rmco: duplicate-pane'], self.tick())
        self.assertEqual([], self.tick())
        self.assertIsNone(self.disk()['binding'])
        self.panes['rmco'].pane = '%2'
        self.tick()
        # The same after both are bound: the pane id is what counts.
        state = json.loads((self.dir / 'watch.state').read_text())
        state['labels']['rmco']['binding']['pane_id'] = '%1'
        self.put('watch.state', state)
        self.assertEqual(['! kitco: duplicate-pane', '! rmco: duplicate-pane'],
                         [line for line in self.tick() if 'duplicate' in line])
        self.assertEqual([], self.pane.keys + self.panes['rmco'].keys)

    def test_a_lane_on_the_same_pane_or_one_that_cannot_be_read(self):
        self.tick()
        lane = self.lanes[LANE] = FakePane(self.clocks, 1)
        self.assertEqual(['! kitco: duplicate-pane'], [m for m in self.tick(self.new_watch()) if 'kitco' in m])
        lane.kind = 'unchecked'
        self.assertIn('! kitco: pane-unreadable', self.tick(self.new_watch()))
        self.assertEqual([], self.pane.keys)
        lane.kind = 'absent'
        self.tick(self.new_watch())
        self.assertEqual([TEXT, 'Enter'], self.pane.keys + self.panes['rmco'].keys[2:])


class ReportLineTests(Rig):
    def test_the_whole_line(self):
        self.pane.kind = 'absent'
        self.watch.tick()
        self.assertEqual(1, len(self.lines))
        self.assertEqual({'at': '2025-12-22T12:00:00Z', 'detail': 'no sender configured: logged only', 'dry_run': False,
                          'items': 1, 'message': '! kitco: down (no-pane) since 2025-12-22T12:00:00Z', 'ok': True,
                          'priority': 0, 'title': 'Coordinators: 1 item'}, json.loads(self.lines[0]))
        for items in (1, 2, 0):
            assert_report_line(self, coordinators.report_line(WALL, '-', 'kitco', 'up', items))
        self.assertEqual('Coordinators: 2 items', coordinators.report_title(2))

    def test_what_the_sources_hold_leaves_neither_by_a_report_nor_by_the_status(self):
        self.due({'secret-task-id': PAST, 'bad-task-id': 'bad-until-text', 'other': SOON})
        self.log('2025-12-22T10:00Z INTAKE secret-note\n2025-12-22x secret\n')
        shown = self.tick() + self.tick()
        self.assertIn('! kitco: items-unreadable n=1', shown)
        self.assertIn('! kitco: intake-bad n=1', shown)
        shown = ' '.join(shown) + (self.dir / 'watch.status').read_text()
        for word in ('secret', 'bad-', str(self.dir), 'other"'):
            self.assertNotIn(word, shown)
        self.assertEqual((1, 1), (self.status()['pending_events'], self.status()['unreadable_items']))

    def test_each_trouble_with_a_file_is_said_once_and_again_when_it_comes_back(self):
        entry = self.config['coordinators']['kitco']
        entry['snooze_file'] = self.put('kitco.snooze', '{')
        self.due({'t%d' % number: 'bad' for number in range(4000)})
        os.unlink(entry['intake_log'])
        watch = self.new_watch()
        self.assertEqual(['- kitco: enrolled', '! kitco: snooze-file-unreadable', '! kitco: items-unreadable n=4000',
                          '! kitco: intake-unchecked missing'], self.tick(watch))
        self.assertEqual([], self.tick(watch))
        self.put('kitco.snooze', '{}')
        self.due('[]')
        self.log('hello\n2025-12-22T18:00Z INTAKE\nhalf')
        self.assertEqual(['! kitco: due-file-unreadable', '- kitco: intake-none', '! kitco: intake-unterminated',
                          '! kitco: intake-future n=1'], self.tick(watch))
        self.put('kitco.snooze', '{')
        os.chmod(entry['intake_log'], 0o644)
        self.assertEqual(['! kitco: snooze-file-unreadable', '! kitco: intake-unchecked unreadable:mode'], self.tick(watch))

    def test_a_line_that_cannot_be_written_is_counted(self):
        def broken(line):
            raise OSError('full')
        self.watch.log = broken
        self.watch.tick()
        self.assertEqual(1, json.loads((self.dir / 'watch.status').read_text())['report_write_failures'])


class StateTests(Rig):
    def test_a_state_that_is_missing_or_damaged_stops_everything_and_is_left_as_it_is(self):
        self.enrolled()
        path = self.dir / 'watch.state'
        whole = path.read_bytes()
        for body, mode in ((b'{', 0o600), (whole, 0o644), (whole.replace(b'"version": 1', b'"version": 2'), 0o600), (None, 0)):
            with self.subTest(body=body and body[:9], mode=mode):
                path.write_bytes(body or b'')
                os.chmod(str(path), mode or 0o600)
                if body is None:
                    path.unlink()
                self.assertEqual(['! kitco: state-unreadable'], self.tick(self.new_watch()))
                self.assertEqual(('unchecked', 'state-unreadable'), (self.status()['state'], self.status()['reason']))
                self.assertEqual(body, path.read_bytes() if path.exists() else None)
        self.assertEqual([], self.pane.keys)

    def test_a_second_name_made_while_it_runs_is_refused_before_a_byte_is_written(self):
        self.enrolled()
        source = self.config['coordinators']['kitco']['due_file']
        before = Path(source).read_bytes()
        self.lose()
        os.link(source, str(self.dir / 'watch.lock'))
        self.assertEqual(['! kitco: state-unreadable'], self.tick())
        self.assertEqual((before, []), (Path(source).read_bytes(), self.pane.keys))

    def test_a_clock_that_was_set_holds_every_nudge_for_an_hour_also_across_a_restart(self):
        self.enrolled()
        self.clocks.wall += 7200
        self.log('')
        self.assertIn('! kitco: clock-stepped', self.tick(self.new_watch(), after=3599))
        self.assertEqual([], self.pane.keys)
        self.assertEqual([], self.tick(after=1))
        self.assertEqual([], self.pane.keys)
        self.tick()
        self.assertEqual([TEXT, 'Enter'], self.pane.keys)

    def test_a_hold_starts_again_once_after_a_boot(self):
        self.enrolled()
        self.clocks.wall += 7200
        self.tick(after=3000)
        self.clocks.boot, self.clocks.mono = 'boot-b', 99999.0
        self.tick(self.new_watch(), after=3599)
        self.tick(after=1)
        self.assertEqual([], self.pane.keys)
        self.tick()
        self.assertEqual([TEXT, 'Enter'], self.pane.keys)

    def test_without_a_boot_id_the_hour_still_ends(self):
        self.clocks.boot = None
        self.enrolled()
        self.tick(after=3600)
        self.due({'.9002': PAST})
        self.assertEqual(['- kitco: nudge submitted'], self.tick())
        self.assertEqual(4, len(self.pane.keys))
        self.pane.kind = 'absent'
        self.assertEqual(1, len(self.tick(after=21600)))
        self.assertEqual(1, len(self.tick()))

    def test_a_reboot_without_a_boot_id_starts_the_hour_again_once(self):
        self.clocks.boot = None
        self.enrolled()
        self.tick(after=600)
        self.assertEqual([TEXT, 'Enter'], self.pane.keys)
        # Uptime 4500 s again, but three hours have passed: that hour was not measured by this clock.
        self.clocks.wall, self.clocks.mono = self.clocks.wall + 10800, 9500.0
        self.due({'.9002': PAST})
        self.assertEqual(['! kitco: cooldown-recovered'], self.tick(self.new_watch(), after=3590))
        self.assertEqual([], self.tick(after=10))
        self.assertEqual(2, len(self.pane.keys))
        self.assertEqual(['- kitco: nudge submitted'], self.tick())

    def test_a_watch_that_lost_its_lock_writes_nothing_more(self):
        self.enrolled()
        def other():
            self.lose()
            state = json.loads((self.dir / 'watch.state').read_text())
            state['labels']['kitco']['covered'] = {'due': [['other', 'u']]}
            self.put('watch.state', state)
        self.pane.hooks['type'] = other
        self.tick()
        self.assertEqual([['other', 'u']], self.covered())
        self.assertEqual([TEXT], self.pane.keys)

    def test_a_watch_that_lost_its_lock_to_another_never_writes_the_status_of_the_other(self):
        self.enrolled()
        second, seen = self.new_watch('second:2'), {}
        def other():
            # The lock file is replaced; the second watch takes the new one, runs a whole pass and is still at it.
            self.lose()
            self.pane.kind = 'absent'
            second.tick()
            seen.update({name: (self.dir / ('watch.' + name)).read_bytes() for name in ('state', 'status')})
            self.lease = send_lock.acquire(str(self.dir / 'watch.lock'), 'second:2')
        self.pane.hooks['type'] = other
        with mock.patch.object(trusted_files, 'write_atomic', wraps=trusted_files.write_atomic) as write:
            self.tick()
            self.assertEqual({'state', 'status'}, set(seen), 'the first watch did not get as far as its text')
            self.assertNotIsInstance(self.lease, send_lock.Busy)
            # One intent by the first watch, then the second one's own; nothing by the first one after that.
            self.assertEqual('watch.status', os.path.basename(write.call_args_list[-1][0][0]))
            self.assertEqual(1, sum(call[0][0].endswith('status') for call in write.call_args_list))
        self.assertEqual('down', json.loads(seen['status'].decode())['coordinators']['kitco']['state'])
        self.assertEqual(seen, {name: (self.dir / ('watch.' + name)).read_bytes() for name in ('state', 'status')})
        self.assertEqual([TEXT], self.pane.keys)
        self.lease.release()

    def test_a_lock_that_is_lost_while_a_file_is_being_written_leaves_the_old_file(self):
        self.enrolled()
        self.due({})
        real = trusted_files.fsync_file
        for wanted in (1, 2):  # the state, then the status file
            with self.subTest(write=wanted):
                self.tick()
                before, count = {name: (self.dir / ('watch.' + name)).read_bytes() for name in ('state', 'status')}, []
                def flush(fd):
                    count.append(fd)
                    if len(count) == wanted:
                        before.update(state=(self.dir / 'watch.state').read_bytes())
                        self.lose()
                    real(fd)
                with mock.patch.object(trusted_files, 'fsync_file', side_effect=flush):
                    self.tick()
                self.assertEqual(before, {name: (self.dir / ('watch.' + name)).read_bytes() for name in ('state', 'status')})
                self.assertEqual([], [name for name in os.listdir(str(self.dir)) if name.startswith('.')])
                (self.dir / 'gone').unlink()

    def test_the_place_of_the_old_state_on_the_disk_may_be_used_again(self):
        """A state write gives the state a new inode. When the status file then has the old one, it is no alias."""
        self.enrolled()
        self.due({})
        self.tick()
        state, status, kept = (str(self.dir / name) for name in ('watch.state', 'watch.status', 'kept'))
        old, calls = os.stat(state).st_ino, []
        flush, flush_directory = trusted_files.fsync_file, trusted_files.fsync_directory
        def aside(fd):
            flush(fd)
            calls.append('file')
            if len(calls) == 1:
                os.rename(state, kept)
        def back(fd):
            flush_directory(fd)
            calls.append('directory')
            if len(calls) == 2:
                os.rename(kept, status)
                self.assertEqual(old, os.stat(status).st_ino)
        with mock.patch.object(trusted_files, 'fsync_file', side_effect=aside), \
                mock.patch.object(trusted_files, 'fsync_directory', side_effect=back):
            self.assertEqual([], self.tick())
        self.assertEqual(['file', 'directory'] * 2, calls)
        self.assertEqual('up', self.status()['state'])

    def test_the_lock_is_let_go_whatever_happens(self):
        for name in ('_pass', '_write_status', '_load'):
            with self.subTest(name=name), mock.patch.object(coordinators.Watch, name, side_effect=KeyError(name)):
                with self.assertRaises(KeyError):
                    self.watch.tick()
            lease = send_lock.acquire(str(self.dir / 'watch.lock'), 'x')
            self.assertNotIsInstance(lease, send_lock.Busy, name)
            lease.release()

    def test_while_nothing_can_be_written_a_pane_that_goes_is_still_said_once(self):
        self.enrolled()
        with mock.patch.object(trusted_files, 'fsync_file', side_effect=OSError('full')):
            self.assertEqual(['! kitco: state-write-failed'], self.tick()[-1:])
            self.pane.kind, self.clocks.wall = 'absent', self.clocks.wall + 7200
            shown = [line for _ in range(4) for line in self.tick()]
        self.assertEqual(['! kitco: clock-stepped', '! kitco: down (no-pane) since ' + iso(self.clocks.wall - 120)], shown)

    def test_a_new_boot_is_no_clock_step(self):
        self.enrolled()
        self.clocks.wall += 7200
        self.clocks.boot, self.clocks.mono = 'boot-b', 7.0
        self.assertNotIn('! kitco: clock-stepped', self.tick(self.new_watch()))
        self.assertIsNone(json.loads((self.dir / 'watch.state').read_text())['hold'])


class FakeApi:
    def __init__(self, items=()):
        self.items, self.calls, self.answers, self.fail = list(items), [], [], None

    def step(self, name, value=None):
        self.calls.append(name)
        if self.fail == name:
            raise ValueError(name)
        return value

    def heartbeat(self, lanes):
        self.beat = sorted(lanes)
        return self.step('heartbeat')

    def pending(self):
        return self.step('pending', self.items)

    def claim(self, nudge_id):
        return self.step('claim', {'claimed': True})

    def outcome(self, nudge_id, outcome, detail=None):
        self.answers.append((outcome, detail))
        return self.step('outcome')


class FakeLane(supervisor.Terminal):
    """A lane's terminal, at its prompt, on a pane of its own."""

    def __init__(self, number):
        self.pane, self.kind, self.typed, self.started = '%%%d' % number, 'found', [], []

    def exists(self):
        return self.kind == 'found'

    def foreground(self):
        return 'copilot'

    def screen(self):
        return '> '

    def type_line(self, text):
        self.typed.append(text)
        return True

    def restart(self, command):
        self.started.append(command)

    def resolve(self):
        return coordinators.Look(self.kind, '100', self.pane, '300', False, 'copilot') if self.kind == 'found' \
            else coordinators.Look(self.kind)

    def held_as(self, look):
        return self if look.pane_id == self.pane else None


def request(message='resume', lane=LANE):
    return {'id': 'nudge-' + '0' * 24, 'lane': lane, 'message': message, 'message_set': nudge_messages.MESSAGE_SET}


class Wired(Rig):
    """The whole supervisor: a lane on pane %7 and a coordinator."""

    def setUp(self):
        super().setUp()
        self.lane, self.api = FakeLane(7), FakeApi([request()])
        self.lanes[LANE] = self.lane
        self.config.update(token=TOKEN, lanes={LANE: {'target': '=lane:', 'harness': 'copilot', 'prompt': '^> $',
                                                      'start_command': ['copilot']}})
        self.supervisor = supervisor.Supervisor(self.api, self.config, self.lanes, clock=lambda: self.clocks.wall,
                                                sleep=self.clocks.sleep, log=self.lines.append, watch=self.new_watch())


class WiringTests(Wired):
    def run_whole(self):
        try:
            self.supervisor.run_once()
        except Exception as error:
            self.fail('%s came out of the pass' % type(error).__name__)

    def test_neither_half_keeps_the_other_from_running(self):
        for step in ('heartbeat', 'pending', 'claim', 'outcome'):
            with self.subTest(step=step):
                self.setUp()
                self.api.fail = step
                self.run_whole()
                self.assertIn('poll failed: ValueError', self.lines)
                self.assertTrue(any('kitco: enrolled' in line for line in self.lines))
        self.setUp()
        with mock.patch.object(self.supervisor.watch, 'tick', side_effect=KeyError(TOKEN)):
            self.run_whole()
        self.assertEqual([('delivered', None)], self.api.answers)
        self.assertEqual('coordinator watch failed: KeyError', self.lines[-1])

    def test_the_heartbeat_names_lanes_only(self):
        self.supervisor.run_once()
        self.assertEqual([LANE], self.api.beat)

    def test_nothing_new_is_imported_at_module_level_that_only_posix_has(self):
        for name in ('coordinators', 'send_lock', 'trusted_files', 'pane_classifier'):
            tree = ast.parse((KIT / 'tools' / 'nudge' / (name + '.py')).read_text(encoding='utf-8'))
            for node in tree.body:
                modules = [alias.name for alias in node.names] if isinstance(node, ast.Import) else \
                    [node.module] if isinstance(node, ast.ImportFrom) else []
                self.assertFalse({'fcntl', 'pwd', 'termios'} & set(modules))


# --- slice 3: the box, the sequence, the lane path, tmux itself ----------------------------------------------------

class CompareTests(unittest.TestCase):
    """RULING C1 on the box of the real captures: exact, but for the side border and the spaces at a row's end."""

    def setUp(self):
        self.assertTrue(coordinators and hasattr(coordinators, 'box_lines'), 'there is no compare yet')
        import pane_classifier
        self.classifier = pane_classifier
        self.empty = self.lines('S02-idle-after-reply.txt')

    def lines(self, name, change=lambda plain: plain):
        styled = (FIXTURES / name).read_text(encoding='utf-8')
        rows = self.classifier.classify(styled, 'claude').box_rows
        return coordinators.box_lines(change(self.classifier.strip_sgr(styled)), rows)

    def gap(self, name):
        styled = (FIXTURES / name).read_text(encoding='utf-8')
        return coordinators.prompt_separator(self.classifier.strip_sgr(styled), self.classifier.classify(styled, 'claude').box_rows)

    def test_the_expected_row_keeps_the_separator_the_harness_draws(self):
        self.assertEqual(['\u276f' + NBSP], self.empty)
        self.assertEqual(['\u276f' + NBSP + TEXT], coordinators.expected_lines(self.empty, NBSP, TEXT))
        self.assertEqual(['\u276f ' + TEXT, ''], coordinators.expected_lines(['\u276f', ''], ' ', TEXT))
        self.assertIsNone(coordinators.expected_lines(['!'], ' ', TEXT))
        self.assertIsNone(coordinators.expected_lines(['\u276f'], None, TEXT))
        for drawn, want in ((' ', ' '), (NBSP, NBSP), ('\t', None), ('\u2007', None), ('', None), ('x', None)):
            self.assertEqual(want, coordinators.prompt_separator('%s\n\u276f%s\n%s' % (RULE, drawn, RULE), (0, 2)))
        for name in ('S01-empty-box.txt', 'S03-idle-with-suggestion.txt'):
            self.assertEqual(NBSP, self.gap(name))
            self.assertEqual(['\u276f' + NBSP + TEXT], coordinators.expected_lines(self.lines(name), NBSP, TEXT))
        typed = self.lines('S04-input-typed.txt')
        self.assertEqual(coordinators.expected_lines(self.empty, NBSP, 'please look at the queue and'), typed)

    def test_every_difference_but_the_space_at_the_end_counts(self):
        want = coordinators.expected_lines(self.empty, NBSP, TEXT)
        def shown(*rows):
            body = [('\u276f' + NBSP if number == 0 else '') + row for number, row in enumerate(rows)]
            return coordinators.box_lines('\n'.join([RULE] + body + [RULE]), (0, len(rows) + 1))
        self.assertEqual(want, shown(TEXT))
        self.assertEqual(want, shown(TEXT + ' ' * 40))
        for rows in ((TEXT.replace('a dated', 'a  dated'),), (TEXT.replace(' Run', ''), 'Run your intake now.'), (TEXT, ''),
                     (TEXT, 'x'), (TEXT + '|',), (TEXT + NBSP,), (' ' + TEXT,), (TEXT[:-1],), (TEXT.replace(' ', NBSP),)):
            with self.subTest(rows=rows):
                self.assertNotEqual(want, shown(*rows))
        self.assertEqual([' \u276f a'], coordinators.box_lines(RULE + '\n\u2502 \u276f a   \u2502\n' + RULE, (0, 2)))
        self.assertIsNone(coordinators.box_lines('x\n\u276f\n' + RULE, (0, 2)))
        # A border on one side only is text.
        self.assertEqual(['\u276f a|', '| b'], coordinators.box_lines(RULE + '\n\u276f a|\n| b\n' + RULE, (0, 3)))

    def test_the_line_in_a_real_transcript_is_found_and_raw_equality_would_not_find_it(self):
        styled = (FIXTURES / 'S15-just-after-submission.txt').read_text(encoding='utf-8')
        box = self.classifier.classify(styled, 'claude').box_rows
        line = "Reply with exactly these eight lines and nothing else: line 1 'the footer says esc to interrupt', then " \
               'line 2 to line'
        self.assertEqual(1, coordinators.count_submitted(styled, box[0], line))
        self.assertNotIn(line, styled.split('\n'))
        self.assertEqual(0, coordinators.count_submitted(styled, box[0], line[:-1]))
        rows = [TEXT, RULE, '\u276f' + NBSP + TEXT, RULE, TEXT]
        self.assertEqual(1, coordinators.count_submitted('\n'.join(rows), 1, TEXT))


class SequenceTests(Rig):
    """Every row of the table of plan 3.5: what was sent, what is on disk, what is said, now, next and after a restart."""

    def setUp(self):
        super().setUp()
        self.assertTrue(hasattr(coordinators.Watch, '_nudge'), 'nothing is typed yet')
        self.enrolled()

    def ends(self, keys, message, phase, hour, covered=False, later=None):
        """One tick, then two more, one of them by a new process: nothing further is sent."""
        shown = self.tick()
        self.assertEqual([message] if message else [], shown)
        self.assertEqual(keys, self.pane.keys)
        self.assertEqual(phase, self.attempt('phase'))
        self.assertEqual((hour, covered), (self.disk()['cooldown'] is not None, bool(self.disk()['covered'].get('due'))))
        if hour:
            anchor = self.disk()['cooldown']
            self.pane.hooks.clear()
            self.assertEqual([later] if later else [], self.tick(self.new_watch()))
            self.assertEqual([], [line for line in self.tick() if 'INPUT-HELD' not in line])
            self.assertEqual((keys, anchor), (self.pane.keys, self.disk()['cooldown']))
            self.assertEqual('done', self.attempt('phase'))

    def test_a_nudge_into_an_empty_box_and_over_a_suggestion(self):
        for style, box in (('', ''), ('\x1b[2m', 'check the sleep output')):
            with self.subTest(box=box):
                self.setUp()
                self.pane.box, self.pane.style = box, style
                self.ends([TEXT, 'Enter'], '- kitco: nudge submitted', 'done', True, covered=True)
                self.assertEqual({'%1'}, {call[1] for call in self.pane.calls})
                self.clocks.sleep(3700)
                self.assertEqual([], self.tick(self.new_watch()))
                self.assertEqual([TEXT, 'Enter'], self.pane.keys)

    def test_nothing_is_typed_into_anything_else(self):
        captures = {name: (FIXTURES / name).read_text(encoding='utf-8') for name in os.listdir(str(FIXTURES))
                    if name.startswith('S')}
        def changed(rows):
            screen = captures['S02-idle-after-reply.txt'].split('\n')
            for number, row in rows.items():
                screen[number] = row
            return '\n'.join(screen)
        for change, message in (
                ({'box': 'half a thought'}, 'INPUT-HELD'), ({'busy': True}, None), ({'blocked': '1'}, None),
                ({'blocked': ''}, None), ({'fields_after': '100|%9|201|0|0|120|claude'}, None),
                ({'gap': '\t'}, 'classifier-unknown'), ({'gap': '\u2007'}, 'classifier-unknown'),
                ({'width': 63}, None),
                ({'unreadable': True}, 'pane-unreadable'), ({'clients': ['x']}, 'human-unknown'),
                ({'clients': [-1]}, 'human-unknown'),
                ({'screen': captures['S10-permission-dialog.txt']}, 'BLOCKED-ON-DIALOG'),
                ({'screen': captures['S11-folder-trust.txt']}, 'BLOCKED-ON-DIALOG'),
                ({'screen': captures['S14-raw-shell.txt']}, 'classifier-unknown'),
                ({'screen': captures['S13-bash-mode.txt']}, 'classifier-unknown'),
                ({'screen': captures['S07-pasted-placeholder.txt']}, 'INPUT-HELD'),
                ({'screen': captures['S12-slash-popup.txt']}, 'INPUT-HELD'),
                ({'screen': captures['S08-busy-above-empty-box.txt']}, None),
                ({'screen': captures['S09-busy-queued-message.txt']}, None),
                # Round 4: the reviewer's screens, constructed from S02.
                ({'screen': changed({35: '\u273b Thinking\u2026 4s'})}, None),
                # Round 7: a running turn that shows only in the colour of the prompt sign.
                ({'screen': changed({37: '\x1b[2m\u276f' + NBSP + '\x1b[0m'})}, None),
                ({'screen': changed({37: '\u276f' + NBSP + 'mine\n\u2500\u2500\u2500\n\u276f' + NBSP})}, 'classifier-unknown')):
            with self.subTest(message=message, change=str(change)[-60:]):
                self.setUp()
                for name, value in change.items():
                    setattr(self.pane, name, value)
                self.ends([], message and '! kitco: ' + message, None, False)
                self.assertEqual([], self.tick())

    def test_a_constructed_box_with_a_plain_space_is_typed_into(self):
        self.pane.gap = ' '
        self.ends([TEXT, 'Enter'], '- kitco: nudge submitted', 'done', True, covered=True)

    def test_the_width_of_the_text_and_eight_is_enough(self):
        self.pane.width = 64
        self.ends([TEXT, 'Enter'], '- kitco: nudge submitted', 'done', True, covered=True)

    def test_a_blocked_pane_is_not_even_classified(self):
        self.pane.blocked, self.pane.box = '1', 'typed'
        with mock.patch.object(coordinators.pane_classifier, 'classify', wraps=coordinators.pane_classifier.classify) as classify:
            self.assertEqual([], self.tick())
        self.assertEqual(0, classify.call_count)
        self.assertEqual('blocked', self.status()['last_outcome'])

    def test_nobody_is_typed_under_who_was_active_within_ten_seconds(self):
        for ages, keys in (([9], 0), ([10], 0), ([11], 2), ([-5], 0), ([600, 3], 0), ([600], 2), ([], 2)):
            with self.subTest(ages=ages):
                self.setUp()
                self.pane.clients = [int(self.clocks.wall) - age for age in ages]
                self.tick()
                self.assertEqual(keys, len(self.pane.keys))
        self.setUp()
        self.pane.hooks[4] = lambda: self.pane.clients.append(int(self.clocks.wall))
        self.ends([TEXT], '! kitco: NOT-SUBMITTED human-active', 'done', True)

    def test_what_a_dialog_shows_is_never_said(self):
        self.pane.screen = 'Do you want to proceed with /secret/path tok-1 kittrial-5bb.1?\n\u276f 1. Yes tok-1\n  2. No\n'
        shown = ' '.join(self.tick()) + (self.dir / 'watch.status').read_text()
        self.assertIn('BLOCKED-ON-DIALOG', shown)
        for word in ('secret', 'tok-1', '5bb', 'proceed'):
            self.assertNotIn(word, shown)

    def test_when_nothing_is_due_any_more_the_next_held_box_is_a_new_episode(self):
        self.pane.box = 'mine'
        self.assertEqual(['! kitco: INPUT-HELD'], self.tick())
        self.log(iso(self.clocks.wall) + ' INTAKE\n')
        self.assertEqual([], self.tick(after=3700))
        self.due({'later': iso(self.clocks.wall - 5)})
        self.assertEqual(['! kitco: INPUT-HELD'], self.tick())

    def test_a_change_before_the_text_sends_nothing_and_gives_the_hour_back(self):
        def person():
            self.pane.box = 'x'
        def other():
            self.pane.pid = '999'
        for label, hook, outcome in (('a person', person, 'input-typed'), ('another pane', other, 'identity-changed'),
                                     ('the lease', self.lose, 'lease-lost')):
            with self.subTest(label=label):
                self.setUp()
                self.during_write('text-intent', hook)
                self.tick()
                self.assertEqual([], self.pane.keys)
                if label != 'the lease':
                    self.assertEqual(('refused-before-send', outcome, None),
                                     (self.attempt('phase'), self.attempt('outcome'), self.disk()['cooldown']))
        # Another suggestion is still a free box, but not the one that was looked at.
        self.setUp()
        self.pane.box, self.pane.style = 'one suggestion', '\x1b[2m'
        self.during_write('text-intent', lambda: setattr(self.pane, 'box', 'another suggestion'))
        self.tick()
        self.assertEqual(([], 'box-changed', None), (self.pane.keys, self.attempt('outcome'), self.disk()['cooldown']))
        self.setUp()
        self.pane.answers['type'] = 'refused'
        self.ends([], None, 'refused-before-send', False)

    def during_write(self, phase, hook):
        """Run ``hook`` while the state that holds ``phase`` is being flushed to the disk."""
        real, done = trusted_files.fsync_directory, []
        def flush(fd):
            real(fd)
            state = json.loads((self.dir / 'watch.state').read_text())['labels']
            attempt = state['kitco']['attempt'] if 'kitco' in state else None
            if attempt and attempt['phase'] == phase and not done:
                done.append(hook())
        patch = mock.patch.object(trusted_files, 'fsync_directory', side_effect=flush)
        patch.start()
        self.addCleanup(patch.stop)

    def test_a_change_before_enter_leaves_the_text_and_presses_nothing(self):
        def box(text):
            return lambda: setattr(self.pane, 'box', text)
        for label, hook, why in (
                ('a second space', box(TEXT.replace('a dated', 'a  dated')), 'box-changed'),
                ('a new line', box(TEXT + '\nand'), 'box-changed'), ('an empty row', box(TEXT + '\n'), 'box-changed'),
                ('one more letter', box(TEXT + 'x'), 'box-changed'),
                ('the same words in grey', lambda: setattr(self.pane, 'style', '\x1b[2m'), 'box-changed'),
                ('a busy turn', lambda: setattr(self.pane, 'busy', True), 'busy'),
                ('another pane', lambda: setattr(self.pane, 'pid', '999'), 'identity-changed'),
                ('a scroll', lambda: setattr(self.pane, 'blocked', '1'), 'blocked')):
            with self.subTest(label=label):
                self.setUp()
                self.during_write('enter-intent', hook)
                self.assertEqual(['! kitco: NOT-SUBMITTED ' + why], self.tick())
                self.assertEqual(([TEXT], 'done'), (self.pane.keys, self.attempt('phase')))
                self.assertTrue(self.pane.box)
        self.setUp()
        self.during_write('enter-intent', self.lose)
        self.tick()
        self.assertEqual([TEXT], self.pane.keys)

    def test_the_text_must_come_to_stand_in_the_box(self):
        self.pane.lands = False
        self.ends([], '! kitco: NOT-SUBMITTED text-not-in-box', 'done', True)
        self.setUp()
        self.pane.hooks['type'] = lambda: setattr(self.pane, 'box', 'mine ')
        self.ends([TEXT], '! kitco: NOT-SUBMITTED box-changed', 'done', True)
        # Still being drawn: a first part of the text is waited for.
        self.setUp()
        self.pane.hooks[3] = lambda: setattr(self.pane, 'box', TEXT[:20])
        self.pane.hooks[4] = lambda: setattr(self.pane, 'box', TEXT)
        self.assertEqual(['- kitco: nudge submitted'], self.tick())

    def test_each_answer_to_a_key(self):
        self.pane.answers['type'] = 'ambiguous'
        self.ends([TEXT], '! kitco: possible-send', 'text-ambiguous', True)
        self.setUp()
        self.pane.answers['enter'] = 'refused'
        self.ends([TEXT], '! kitco: NOT-SUBMITTED enter-refused', 'done', True)
        self.setUp()
        self.pane.answers['enter'] = 'ambiguous'
        self.ends([TEXT, 'Enter'], '! kitco: submit-unknown', 'enter-ambiguous', True)

    def test_what_became_of_the_enter(self):
        def other():
            self.pane.box = 'and then'
        def pane(name, value):
            return lambda: setattr(self.pane, name, value)
        for label, after, hook, message in (
                ('it stays', 'stuck', None, '! kitco: NOT-SUBMITTED still-in-box'),
                ('no trace', 'cleared', None, '! kitco: submit-unconfirmed no-history'),
                ('at work on something else', 'cleared', pane('busy', True), '! kitco: submit-unconfirmed busy'),
                ('someone types', 'done', other, '! kitco: submit-unconfirmed other-input'),
                ('someone types and there is no trace', 'cleared', other, '! kitco: submit-unconfirmed other-input'),
                ('at work with the line still in the box', 'stuck', pane('busy', True), '! kitco: submit-unconfirmed busy'),
                ('a dialog', 'done', pane('screen', '\u276f 1. Yes\n'), '! kitco: submit-unconfirmed dialog'),
                ('another pane', 'done', pane('pid', '9'), '! kitco: submit-unconfirmed identity-changed'),
                ('unreadable', 'done', pane('unreadable', True), '! kitco: submit-unconfirmed pane-unreadable')):
            with self.subTest(label=label):
                self.setUp()
                self.pane.after_enter, self.pane.above = after, [TEXT]  # an older copy is already in the transcript
                if hook:
                    self.pane.hooks[5] = hook
                self.assertEqual([message], self.tick())
                self.assertEqual([TEXT, 'Enter'], self.pane.keys)
                self.assertEqual({}, self.disk()['covered'])
                self.assertIsNotNone(self.disk()['cooldown'])

    def test_a_harness_that_is_already_at_work_on_the_line_has_it(self):
        self.pane.after_enter, self.pane.above = 'busy', [TEXT]
        self.assertEqual(['- kitco: nudge submitted'], self.tick())
        self.assertEqual((True, True, 1), (self.attempt('busy'), self.status()['busy'], len(self.covered())))
        self.pane.busy = False
        self.clocks.sleep(3700)
        self.assertEqual([], self.tick())
        self.assertEqual([TEXT, 'Enter'], self.pane.keys)

    def test_the_whole_sequence_has_forty_seconds(self):
        # Each look takes four seconds: the budget ends before the ten seconds of the last step do.
        for number in range(1, 40):
            self.pane.hooks[number] = lambda: self.clocks.sleep(4)
        self.pane.after_enter, start = 'stuck', self.clocks.mono
        self.assertEqual(['! kitco: NOT-SUBMITTED still-in-box'], self.tick(after=0))
        self.assertLessEqual(self.clocks.mono - start, 40)
        self.setUp()
        for number in range(1, 4):
            self.pane.hooks[number] = lambda: self.clocks.sleep(15)
        self.assertEqual(['! kitco: NOT-SUBMITTED pane-unreadable'], self.tick())
        self.assertEqual([TEXT], self.pane.keys)
        # The last look itself was good, but it took so long that less than a second is left for Enter.
        for left, keys in ((0.5, [TEXT]), (1, [TEXT, 'Enter'])):
            with self.subTest(left=left):
                self.setUp()
                self.pane.hooks[4] = lambda: self.clocks.sleep(40 - left)
                self.assertEqual(1, len(self.tick()))
                self.assertEqual(keys, self.pane.keys)
                self.assertEqual(left >= 1, self.attempt('outcome') != 'NOT-SUBMITTED pane-unreadable')

    def test_enter_is_asked_for_with_the_row_that_must_be_on_the_screen(self):
        for gap in (' ', NBSP):
            with self.subTest(gap=gap):
                self.setUp()
                self.pane.gap = gap
                self.assertEqual(['- kitco: nudge submitted'], self.tick())
                self.assertEqual('\u276f' + gap + TEXT, self.pane.row)

    def test_the_intent_is_on_disk_before_each_key(self):
        seen = []
        def look():
            seen.append((self.attempt('phase'), self.disk()['cooldown'] is not None))
        self.pane.hooks.update(type=look, enter=look)
        self.tick()
        self.assertEqual([('text-intent', True), ('enter-intent', True)], seen)

    def test_a_write_that_fails_stops_every_key_until_one_succeeds(self):
        """The write of each phase in turn: before the rename, and after it when the directory is flushed."""
        said = {'text-intent': None, 'text-sent': None, 'enter-intent': '! kitco: NOT-SUBMITTED state-write-failed',
                'enter-sent': None, 'done': None}
        keys = {'text-intent': [], 'text-sent': [TEXT], 'enter-intent': [TEXT], 'enter-sent': [TEXT, 'Enter'],
                'done': [TEXT, 'Enter']}
        early = {'text-intent': None, 'text-sent': 'possible-send', 'enter-intent': 'NOT-SUBMITTED interrupted',
                 'enter-sent': 'submit-unknown', 'done': 'submit-unknown'}
        late = dict(early, **{'text-intent': 'possible-send', 'text-sent': 'NOT-SUBMITTED interrupted',
                              'enter-intent': 'submit-unknown'})
        for step, settled in (('fsync_file', early), ('fsync_directory', late)):
            for phase in keys:
                with self.subTest(step=step, phase=phase):
                    self.setUp()
                    real, saves = coordinators.state_bytes, []
                    def note(state):
                        attempt = state['labels']['kitco']['attempt']
                        saves.append(attempt and attempt['phase'])
                        return real(state)
                    flush = getattr(trusted_files, step)
                    def broken(fd):
                        if saves and saves[-1] == phase:
                            raise OSError('io')
                        flush(fd)
                    with mock.patch.object(coordinators, 'state_bytes', side_effect=note), \
                            mock.patch.object(trusted_files, step, side_effect=broken):
                        shown = self.tick()
                    self.assertEqual(['! kitco: state-write-failed'] + ([said[phase]] if said[phase] else []), shown)
                    self.assertEqual(keys[phase], self.pane.keys)
                    self.assertTrue(self.watch.inhibited)
                    self.assertEqual(['! kitco: ' + settled[phase]] if settled[phase] else [], self.tick())
                    self.assertFalse(self.watch.inhibited)
                    self.assertEqual((keys[phase], {}), (self.pane.keys, self.disk()['covered']))

    def test_a_process_that_died_at_any_phase_is_settled_and_nothing_is_resumed(self):
        for phase, message in (('text-intent', 'possible-send'), ('text-sent', 'NOT-SUBMITTED interrupted'),
                               ('text-ambiguous', 'possible-send'), ('enter-intent', 'submit-unknown'),
                               ('enter-sent', 'submit-unknown'), ('enter-ambiguous', 'submit-unknown')):
            with self.subTest(phase=phase):
                self.setUp()
                hour = {'wall': self.clocks.wall - 4000, 'mono': self.clocks.mono - 4000, 'boot_id': 'boot-a', 'attempt': 'a'}
                state = json.loads((self.dir / 'watch.state').read_text())
                state['labels']['kitco'].update(cooldown=hour, attempt={
                    'id': 'a', 'phase': phase, 'events': [['due', '.9001', 'u']], 'at': WALL, 'prev_cooldown': None,
                    'outcome': None, 'said': False, 'busy': False})
                self.put('watch.state', state)
                watch = self.new_watch()
                self.assertEqual(['! kitco: ' + message], self.tick(watch))
                self.assertEqual(([], hour, {}, 'done'), (self.pane.keys, self.disk()['cooldown'], self.disk()['covered'],
                                                          self.attempt('phase')))
                self.assertEqual(['- kitco: nudge submitted'], self.tick(watch))

    def test_the_lock_is_held_until_the_last_byte_is_down(self):
        child = LockTests.CHILD % str(KIT / 'tools' / 'nudge')
        words, real = [], trusted_files.fsync_directory
        def ask():
            return subprocess.check_output([sys.executable, '-c', child, str(self.dir / 'watch.lock'), '0']).strip()
        def flush(fd):
            words.append(ask())
            real(fd)
        with mock.patch.object(trusted_files, 'fsync_directory', side_effect=flush):
            self.tick()
        self.assertEqual({b'busy'}, set(words))
        self.assertEqual(b'held', ask())

    def test_two_watches_type_once(self):
        other = self.new_watch('other:2')
        shown = []
        self.pane.hooks['type'] = lambda: (other.tick(), shown.extend(self.lines))
        self.tick()
        self.assertEqual('! kitco: lock-busy holder=test:1', shown and json.loads(shown[0])['message'])
        self.tick(other)
        self.assertEqual([TEXT, 'Enter'], self.pane.keys)

    def test_the_files_are_read_after_the_lock_is_taken(self):
        real = send_lock.acquire
        for change in (lambda: self.log('2025-12-22T11:59Z INTAKE\n'), lambda: self.due({'.9001': SOON})):
            self.setUp()
            def acquire(path, holder):
                change()
                return real(path, holder)
            with mock.patch.object(send_lock, 'acquire', side_effect=acquire):
                self.assertEqual([], self.tick())
            self.assertEqual([], self.pane.keys)

    def test_at_most_one_nudge_an_hour_whatever_passes(self):
        self.tick(after=3599)
        self.due({'.9002': PAST})
        self.tick(self.new_watch(), after=1)
        self.assertEqual(2, len(self.pane.keys))
        self.tick()
        self.assertEqual(4, len(self.pane.keys))

    def test_after_a_boot_or_a_step_the_hour_starts_again(self):
        self.tick(after=4000)
        self.due({'.9002': PAST})
        self.clocks.boot = 'boot-b'
        self.assertEqual(['! kitco: cooldown-recovered'], self.tick(self.new_watch(), after=3599))
        self.assertEqual([], self.tick(after=1))
        self.assertEqual(2, len(self.pane.keys))
        self.assertEqual(['- kitco: nudge submitted'], self.tick())
        for step, message in ((61, '! kitco: cooldown-recovered'), (60, '- kitco: nudge submitted')):
            self.setUp()
            self.tick(after=4000)
            self.due({'.9002': PAST})
            self.clocks.wall += step
            state = json.loads((self.dir / 'watch.state').read_text())
            state['last_tick'] = {'wall': self.clocks.wall, 'mono': self.clocks.mono, 'boot_id': 'boot-a'}
            self.put('watch.state', state)
            self.assertEqual([message], self.tick())

    def test_only_a_clean_read_forgets_what_was_covered(self):
        self.tick(after=4000)
        self.due('{')
        self.tick()
        self.assertEqual(1, len(self.covered()))
        self.due({'.9001': '2025-12-22T12:00:00+01:00'})  # the same instant: the same event
        self.tick()
        self.assertEqual(2, len(self.pane.keys))
        self.due({'.9001': '2025-12-22T11:01Z'})          # a new time: a new event
        self.assertEqual(['- kitco: nudge submitted'], self.tick())
        self.assertEqual([['.9001', '2025-12-22T11:01:00+00:00']], self.covered())

    def test_the_text_is_the_fixed_line_and_no_server_can_ask_for_it(self):
        self.assertEqual(TEXT, nudge_messages.COORDINATOR_TEXTS['intake'])
        self.assertTrue(len(TEXT) == 56 and TEXT.isascii() and TEXT.isprintable())
        self.assertIsNone(nudge_messages.text_for('intake', nudge_messages.MESSAGE_SET))


class Died(BaseException):
    """The process ends here. No handler of the watch may take it for an error."""


class SaidTests(Rig):
    """An outcome is stored as not yet said, said, then marked: wherever the watch dies, somebody says it."""
    ENDINGS = {
        '! kitco: NOT-SUBMITTED still-in-box': lambda pane: setattr(pane, 'after_enter', 'stuck'),
        '! kitco: possible-send': lambda pane: pane.answers.update(type='ambiguous'),
        '! kitco: submit-unknown': lambda pane: pane.answers.update(enter='ambiguous'),
        '! kitco: NOT-SUBMITTED enter-refused': lambda pane: pane.answers.update(enter='refused'),
        '! kitco: NOT-SUBMITTED text-not-in-box': lambda pane: setattr(pane, 'lands', False),
        '! kitco: NOT-SUBMITTED box-changed': lambda pane: pane.hooks.update(type=lambda: setattr(pane, 'box', 'mine ')),
        '- kitco: nudge submitted': lambda pane: None}
    #: What is said of an attempt whose end is not on the disk, by its phase.
    OPEN = {'text-intent': 'possible-send', 'text-ambiguous': 'possible-send', 'text-sent': 'NOT-SUBMITTED interrupted',
            'enter-intent': 'submit-unknown', 'enter-sent': 'submit-unknown', 'enter-ambiguous': 'submit-unknown'}

    def setUp(self):
        super().setUp()
        self.assertTrue(hasattr(coordinators.Watch, '_nudge'), 'nothing is typed yet')
        self.enrolled()

    @staticmethod
    def about_the_nudge(lines):
        return [line for line in lines if re.search('NOT-SUBMITTED|possible-send|submit', line)]

    def dies(self, stop):
        """One tick of a watch that ends at its ``stop``-th moment: after each file it wrote, before and after each
        line. Returns the moments that came and the lines that were said."""
        moments, said, write = [], [], trusted_files.write_atomic
        def moment(name):
            moments.append(name)
            if len(moments) == stop:
                raise Died(name)
        def wrote(*args, **more):
            write(*args, **more)
            moment('wrote ' + os.path.basename(args[0]))
        def log(line):
            moment('before a line')
            said.append(assert_report_line(self, line))
            moment('after a line')
        watch = self.new_watch()
        watch.log = log
        with mock.patch.object(trusted_files, 'write_atomic', side_effect=wrote):
            try:
                watch.tick()
            except Died:
                pass
        self.clocks.sleep(30)
        return moments, said

    def test_each_outcome_is_said_wherever_the_watch_dies(self):
        for name in ('fsync_file', 'fsync_directory'):  # many small runs, and no power is cut here
            patch = mock.patch.object(trusted_files, name)
            patch.start()
            self.addCleanup(patch.stop)
        for ending, prepare in self.ENDINGS.items():
            self.setUp()
            prepare(self.pane)
            whole, said = self.dies(None)
            self.assertEqual([ending], said)
            self.assertIn('before a line', whole)
            for stop in range(1, len(whole) + 1):
                with self.subTest(ending=ending, stop=stop, moment=whole[stop - 1]):
                    self.setUp()
                    prepare(self.pane)
                    moments, said = self.dies(stop)
                    self.assertEqual(whole[:stop], moments)
                    keys, attempt = list(self.pane.keys), self.disk()['attempt']
                    want = ending if attempt['phase'] == 'done' else '! kitco: ' + self.OPEN[attempt['phase']]
                    watch, later = self.new_watch(), []
                    for _ in range(3):
                        later += self.about_the_nudge(self.tick(watch))
                    self.assertIn(want, said + later)
                    self.assertLessEqual(len(later), 1)
                    self.assertEqual(keys, self.pane.keys, 'a second key')
                    self.assertTrue(self.attempt('said'))
                    self.assertEqual([], self.about_the_nudge(self.tick(self.new_watch())))

    def test_the_outcome_is_on_the_disk_as_not_said_until_the_line_is_out(self):
        for ending, prepare in self.ENDINGS.items():
            with self.subTest(ending=ending):
                self.setUp()
                prepare(self.pane)
                seen = []
                watch = self.new_watch()
                watch.log = lambda line: seen.append((json.loads(line)['message'], self.attempt('said')))
                watch.tick()
                self.assertEqual([(ending, False)], seen)
                self.assertTrue(self.attempt('said'))

    def test_on_a_full_disk_an_open_attempt_is_said_once_and_then_every_six_hours(self):
        self.pane.answers['type'] = 'ambiguous'
        self.dies(2)  # what became of the text is on the disk, and nobody has said it
        self.assertEqual(('text-ambiguous', False), (self.attempt('phase'), self.attempt('said')))
        with mock.patch.object(trusted_files, 'fsync_file', side_effect=OSError('full')):
            shown = [self.about_the_nudge(self.tick(after=1200)) for _ in range(20)]
        self.assertEqual([number for number, lines in enumerate(shown) if lines], [0, 18])
        self.assertEqual([['! kitco: possible-send']] * 2, [lines for lines in shown if lines])
        # The disk is free again: the mark goes down, and the line is not said another time.
        self.assertEqual([], self.about_the_nudge(self.tick()))
        self.assertTrue(self.attempt('said'))
        self.assertEqual({}, self.watch.loose)
        # The next attempt with the same end is another one. It is said at once.
        self.pane.box = ''
        self.assertEqual(['! kitco: possible-send'], self.about_the_nudge(self.tick()))

    def test_a_disk_that_fills_up_right_after_the_line_does_not_bring_it_back_at_every_pass(self):
        self.pane.after_enter = 'stuck'
        real = trusted_files.fsync_file
        def full(fd):
            if self.lines:
                raise OSError('full')
            real(fd)
        with mock.patch.object(trusted_files, 'fsync_file', side_effect=full):
            first = self.tick()
        with mock.patch.object(trusted_files, 'fsync_file', side_effect=OSError('full')):
            later = [line for _ in range(5) for line in self.tick()]
        self.assertEqual(['! kitco: NOT-SUBMITTED still-in-box'], self.about_the_nudge(first + later))
        self.assertEqual([TEXT, 'Enter'], self.pane.keys)


class HeldTests(Rig):
    """K7: a nudge that nothing lets through is said, once an item has been held for an hour without a break."""
    HOLDS = (('busy', 'busy', True), ('blocked', 'blocked', '1'), ('narrow-pane', 'width', 63),
             ('human-active', 'clients', 'now'), ('guard', 'answers', {'type': 'refused', 'enter': 'typed'}),
             ('box-changed', 'plain', 'not the same screen'), ('identity-changed', 'fields_after', 'another pane'))
    SAID = ['! kitco: nudge-held blocked']

    def setUp(self):
        super().setUp()
        self.assertTrue(hasattr(coordinators.Watch, '_nudge'), 'nothing is typed yet')
        self.enrolled()

    def held(self, name='blocked', value='1'):
        setattr(self.pane, name, [int(self.clocks.wall)] if value == 'now' else value)

    def free(self):
        self.pane.busy, self.pane.blocked, self.pane.width, self.pane.clients, self.pane.box = False, '0', 120, [], ''
        self.pane.answers, self.pane.plain, self.pane.fields_after = {'type': 'typed', 'enter': 'typed'}, None, None

    def since(self, **ages):
        """The items that are due, by how long ago."""
        self.due({task: iso(self.clocks.wall - age) for task, age in ages.items()})

    def stalled(self):
        """An hour of holds, and the message at its end."""
        self.held()
        self.assertEqual([], self.tick(after=3600))
        self.assertEqual(self.SAID, self.tick())

    def test_an_old_item_that_is_held_once_is_not_reported(self):
        for code, name, value in self.HOLDS:
            with self.subTest(code=code):
                self.setUp()
                self.since(old=7000)
                self.held(name, value)
                self.assertEqual([], self.tick())
                self.assertEqual(code, self.status()['last_outcome'])
                self.free()
                self.assertEqual(['- kitco: nudge submitted'], self.tick())

    def test_each_hold_is_said_after_sixty_minutes_and_never_before(self):
        for code, name, value in self.HOLDS:
            with self.subTest(code=code):
                self.setUp()
                self.since(old=7000)
                for after in (1800, 1799, 1):
                    self.held(name, value)
                    self.assertEqual([], self.tick(self.new_watch(), after=after))
                self.held(name, value)
                self.assertEqual(['! kitco: nudge-held ' + code], self.tick())
                self.held(name, value)
                self.assertEqual([], self.tick(self.new_watch()))
                self.assertEqual([], self.pane.keys)

    def test_an_attempt_that_ends_in_another_way_at_minute_59_starts_the_run_again(self):
        def box():
            self.pane.box = 'mine'
        def dialog():
            self.pane.screen = (FIXTURES / 'S10-permission-dialog.txt').read_text(encoding='utf-8')
        for change, message in ((box, 'INPUT-HELD'), (dialog, 'BLOCKED-ON-DIALOG')):
            with self.subTest(message=message):
                self.setUp()
                self.held()
                self.assertEqual([], self.tick(after=3540))
                self.free()
                change()
                self.assertEqual(['! kitco: ' + message], self.tick(after=60))
                self.free()
                self.pane.screen = None
                self.held()
                self.assertEqual([], self.tick(after=3599))
                self.assertEqual([], self.tick(self.new_watch(), after=1))
                self.assertEqual(self.SAID, self.tick())

    def test_the_run_is_that_of_the_item(self):
        # The second item is old too, but nobody tried to wake anyone for it before the first one went.
        self.held()
        self.assertEqual([], self.tick(after=3000))
        self.since(second=7000)
        self.assertEqual([], self.tick(after=3599))
        self.assertEqual([], self.tick(after=1))
        self.assertEqual(self.SAID, self.tick())

    def test_an_item_that_goes_does_not_take_the_run_of_another_with_it(self):
        old, new = iso(self.clocks.wall - 9000), iso(self.clocks.wall - 60)
        self.held()
        self.due({'first': old, 'second': new})
        self.assertEqual([], self.tick(after=1800))
        self.due({'second': new})
        self.assertEqual([], self.tick(after=1800))
        self.assertEqual(self.SAID, self.tick())

    def test_a_hold_that_begins_after_the_intent_counts_too(self):
        # The first look finds a free box, the second one a person: nothing was typed, so this is a hold.
        self.pane.hooks[2] = self.held
        self.assertEqual([], self.tick(after=3600))
        self.assertEqual(('refused-before-send', None, []), (self.attempt('phase'), self.disk()['cooldown'], self.pane.keys))
        self.assertEqual(self.SAID, self.tick())

    def test_it_is_said_again_every_six_hours_with_the_last_code(self):
        self.stalled()
        self.free()
        self.held('busy', True)
        self.assertEqual([], self.tick(after=21569))
        self.assertEqual([], self.tick(self.new_watch(), after=1))
        self.assertEqual(['! kitco: nudge-held busy'], self.tick(after=21599))
        self.assertEqual([], self.tick(after=1))
        self.assertEqual(['! kitco: nudge-held busy'], self.tick())

    def test_another_ending_does_not_shorten_the_six_hours(self):
        self.stalled()
        self.free()
        self.pane.box = 'mine'
        self.assertEqual(['! kitco: INPUT-HELD'], self.tick(after=60))
        self.free()
        self.held()
        self.assertEqual([], self.tick(after=3600))
        self.assertEqual([], self.tick(after=17910))
        self.assertEqual(self.SAID, self.tick())

    def test_a_submitted_nudge_ends_it(self):
        self.config['coordinators']['kitco']['snooze_file'] = self.put('kitco.snooze', {})
        self.watch = self.new_watch()
        self.stalled()
        self.free()
        self.assertEqual(['- kitco: nudge submitted'], self.tick(after=3600))
        # Whatever is held next is a new stall, also when the file of the first item cannot be read any more.
        self.due('{')
        self.put('kitco.snooze', {'next': {'until': PAST}})
        self.held()
        self.assertEqual(['! kitco: due-file-unreadable'], self.tick(after=3600))
        self.assertEqual(self.SAID, self.tick())

    def test_an_item_that_is_no_longer_due_ends_it(self):
        def intake():
            self.log(iso(self.clocks.wall) + ' INTAKE\n')
        for how in (intake, lambda: self.due({}), lambda: self.since(other=7000)):
            self.setUp()
            self.stalled()
            how()
            self.assertEqual([], self.tick(after=3700 if how is intake else 30))
            if how is intake:
                self.since(other=60)
                self.assertEqual([], self.tick(after=3600))
            else:
                self.since(other=7000)
                self.assertEqual([], self.tick(after=3600))
            self.assertEqual(self.SAID, self.tick())

    def test_a_second_item_of_the_same_stall_is_not_said_when_the_first_goes(self):
        self.due({'first': PAST, 'second': PAST})
        self.stalled()
        self.due({'second': PAST})
        self.assertEqual([], self.tick())
        self.assertEqual([], self.tick())

    def test_a_source_that_cannot_be_read_does_not_end_it(self):
        self.stalled()
        self.due('{')
        self.assertEqual(['! kitco: due-file-unreadable'], self.tick())
        self.due({'.9001': PAST})
        self.assertEqual([], self.tick())
        # Nor does it end a run that has not lasted an hour yet.
        self.setUp()
        self.held()
        self.assertEqual([], self.tick(after=1800))
        self.due('{')
        self.assertEqual(['! kitco: due-file-unreadable'], self.tick(after=1800))
        self.due({'.9001': PAST})
        self.assertEqual(self.SAID, self.tick())

    def test_a_reboot_starts_the_run_again(self):
        self.held()
        self.assertEqual([], self.tick(after=1800))
        self.clocks.boot, self.clocks.mono = 'boot-b', 99999.0
        self.assertEqual([], self.tick(self.new_watch(), after=3599))
        self.assertEqual([], self.tick(after=1))
        self.assertEqual(self.SAID, self.tick())

    def test_many_items_do_not_fill_the_state(self):
        self.held()
        self.due({'item-%04d' % number: PAST for number in range(2000)})
        self.assertEqual([], self.tick(after=3600))
        self.assertEqual(self.SAID, self.tick())
        self.assertLess(len(self.disk()['report_marks']), 50)
        self.assertNotIn('item-', (self.dir / 'watch.state').read_text())

    def test_the_oldest_items_are_the_ones_that_are_timed(self):
        # The file names the newest first, and there is one more than is timed.
        self.held()
        self.since(**{'item%02d' % age: 7000 + age for age in range(coordinators.HELD_ITEMS + 1)})
        self.assertEqual([], self.tick(after=1800))
        self.since(**{'item%02d' % coordinators.HELD_ITEMS: 7000 + coordinators.HELD_ITEMS + 1800})
        self.assertEqual([], self.tick(after=1800))
        self.assertEqual(self.SAID, self.tick())

    def test_no_text_of_the_pane_is_in_it(self):
        self.pane.screen = 'tok-1 /secret/path\n' + (FIXTURES / 'S08-busy-above-empty-box.txt').read_text(encoding='utf-8')
        self.assertEqual([], self.tick(after=3600))
        self.assertEqual(['! kitco: nudge-held busy'], self.tick())
        self.assertNotIn('tok-1', (self.dir / 'watch.status').read_text() + (self.dir / 'watch.state').read_text())

    def test_no_attempt_no_message(self):
        # During the hour after a clock step nothing is tried, so nothing is held.
        self.held()
        self.clocks.wall += 7200
        self.assertEqual(['! kitco: clock-stepped'], self.tick())
        self.assertEqual([], self.tick())


class TwoCoordinatorsTests(Rig):
    LABELS = ('kitco', 'rmco')

    def test_one_a_tick_and_a_held_box_does_not_hold_up_the_other(self):
        self.enrolled()
        self.assertEqual(['- kitco: nudge submitted'], self.tick())
        self.assertEqual(['- rmco: nudge submitted'], self.tick())
        self.assertEqual([2, 2], [len(pane.keys) for pane in self.panes.values()])
        self.assertEqual([True, True], [bool(self.disk(label)['covered']) for label in self.LABELS])
        self.setUp()
        self.enrolled(box='mine')
        self.assertEqual(['! kitco: INPUT-HELD', '- rmco: nudge submitted'], self.tick())

    def test_a_refusal_for_one_does_not_hold_up_the_next_in_the_same_tick(self):
        def guard():
            self.pane.answers['type'] = 'refused'
        def second_look():
            self.pane.hooks[2] = lambda: setattr(self.pane, 'blocked', '1')
        def box():
            self.pane.hooks[2] = lambda: setattr(self.pane, 'plain', 'x')
        for refuse, outcome in ((guard, 'guard'), (second_look, 'blocked'), (box, 'box-changed')):
            with self.subTest(outcome=outcome):
                self.setUp()
                self.enrolled()
                refuse()
                self.assertEqual(['- rmco: nudge submitted'], self.tick())
                self.assertEqual(('refused-before-send', outcome), (self.attempt('phase'), self.attempt('outcome')))
                self.assertEqual([[], [TEXT, 'Enter']], [pane.keys for pane in self.panes.values()])

    def test_each_has_its_own_time(self):
        self.enrolled()
        self.pane.answers['type'] = 'refused'
        # The first one uses up all of its forty seconds and is refused.
        self.pane.hooks[1] = self.pane.hooks[2] = lambda: self.clocks.sleep(19)
        self.pane.hooks['type'] = lambda: self.clocks.sleep(5)
        self.assertEqual(['- rmco: nudge submitted'], self.tick())
        self.assertIn('type', [call[0] for call in self.pane.calls])


class LanePathTests(Wired):
    def setUp(self):
        super().setUp()
        self.assertTrue(hasattr(coordinators.Watch, 'carry_lane'), 'the lanes take no lock yet')

    def run_once(self):
        del self.lines[:]
        self.supervisor.run_once()
        self.clocks.sleep(30)
        return [json.loads(line)['message'] for line in self.lines if line.startswith('{')]

    def test_a_lane_on_a_pane_of_its_own_is_carried_under_the_lock(self):
        held = []
        self.lane.type_line = lambda text: held.append(send_lock.acquire(str(self.dir / 'watch.lock'), 'x').holder) or True
        self.run_once()
        self.assertEqual((['test:1'], [('delivered', None)]), (held, self.api.answers))
        send_lock.acquire(str(self.dir / 'watch.lock'), 'x').release()

    def test_a_lane_on_a_coordinators_pane_is_neither_typed_to_nor_restarted_nor_claimed(self):
        self.run_once()
        for message in ('resume', 'restart'):
            with self.subTest(message=message):
                self.lane.pane, self.api.items, self.api.calls = '%1', [request(message)], []
                del self.lane.typed[:]
                shown = self.run_once()
                self.assertEqual((['heartbeat', 'pending'], [], []), (self.api.calls, self.lane.typed, self.lane.started))
                self.assertEqual([], self.pane.keys)
                if message == 'resume':
                    self.assertEqual(['! %s: duplicate-pane' % LANE, '! kitco: duplicate-pane'], shown)

    def test_what_cannot_be_known_leaves_the_request_unclaimed(self):
        def held():
            self.addCleanup(send_lock.acquire(str(self.dir / 'watch.lock'), 'someone').release)
        for label, change, code in (
                ('unreadable', lambda: setattr(self.lane, 'kind', 'unchecked'), 'pane-unreadable'),
                ('another unreadable', lambda: setattr(self.pane, 'kind', 'unchecked'), 'pane-unreadable'),
                ('no state', lambda: os.unlink(str(self.dir / 'watch.state')), 'state-unreadable'),
                ('inhibited', lambda: setattr(self.supervisor.watch, 'inhibited', True), 'state-write-failed'),
                ('moved', lambda: setattr(self.lane, 'held_as', lambda look: None), 'pane-unreadable'),
                ('locked', held, 'lock-busy holder=someone')):
            with self.subTest(label=label):
                self.setUp()
                change()
                self.assertIn('! %s: %s' % (LANE, code), self.run_once())
                self.assertEqual((['heartbeat', 'pending'], []), (self.api.calls, self.lane.typed))

    def test_a_pane_that_comes_up_after_the_check_is_not_typed_to(self):
        for message in ('resume', 'restart'):
            self.setUp()
            self.lane.kind, self.api.items = 'absent', [request(message)]
            def claim(nudge_id):
                self.lane.kind, self.lane.pane = 'found', '%1'
                return {'claimed': True}
            self.api.claim = claim
            self.run_once()
            self.assertEqual(([('failed', 'no-session')], [], []), (self.api.answers, self.lane.typed, self.lane.started))

    def test_the_lane_is_carried_on_the_terminal_that_was_checked(self):
        checked = FakeLane(7)
        self.lane.held_as = lambda look: checked
        self.run_once()
        self.assertEqual(([], 1), (self.lane.typed, len(checked.typed)))

    def test_a_lane_with_no_session_is_answered_as_before(self):
        self.lane.kind = 'absent'
        self.run_once()
        self.assertEqual([('failed', 'no-session')], self.api.answers)

    def test_without_coordinators_no_lock_is_taken(self):
        self.supervisor.watch = None
        with mock.patch.object(send_lock, 'acquire', side_effect=AssertionError('a lock was taken')):
            self.supervisor.run_once()
        self.assertEqual([('delivered', None)], self.api.answers)


#: A program that draws Claude Code's box and takes keys as it does: a glyph, a no-break space, the text.
HARNESS = textwrap.dedent('''
    import os, sys, termios, tty
    tty.setraw(0)
    text, sent = '', []
    def draw():
        rows = ['\\x1b[37m\\x1b[40m\\u276f \\x1b[97m%s\\x1b[39m\\x1b[49m' % line for line in sent] + [
            '\\x1b[37m' + '\\u2500' * 100, '\\x1b[39m\\u276f\\u00a0' + text, '\\x1b[37m' + '\\u2500' * 100 + '\\x1b[39m', '  ready']
        os.write(1, ('\\x1b[2J\\x1b[H' + '\\r\\n'.join(rows)).encode())
    draw()
    while True:
        for char in os.read(0, 4096).decode():
            if char == '\\r':
                sent.append(text)
                text = ''
            else:
                text += char
        draw()
''')


#: The same program, which opens a dialog when it gets a signal, as a harness with work of its own may do at any time. The
#: file ``answered`` beside it shows that an Enter reached the dialog.
DIALOG_HARNESS = HARNESS.replace('draw()\nwhile True:', textwrap.dedent('''
    import signal
    draw_box, asking = draw, []
    def draw():
        if asking:
            os.write(1, '\\x1b[2J\\x1b[HDo you want to proceed?\\r\\n\\u276f 1. Yes\\r\\n  2. No'.encode())
        else:
            draw_box()
    def ask(number, frame):
        asking.append(1)
        draw()
    signal.signal(signal.SIGUSR1, ask)
    draw()
    while True:''').lstrip()).replace("        if char == '\\r':\n", "        if asking:\n            open(__file__ + '.answered', 'w').close()\n"
                                       "        elif char == '\\r':\n")


@unittest.skipUnless(shutil.which('tmux'), 'tmux is not installed')
class TmuxTypingTests(Clean):
    """The adapter on a private server: -L, and TMUX_TMPDIR in a directory of the test."""

    def setUp(self):
        super().setUp()
        self.assertTrue(hasattr(supervisor.TmuxTerminal, 'observe'), 'the adapter types into no bound pane yet')
        for name in ('TMUX', 'TMUX_PANE'):
            patch = mock.patch.dict(os.environ)
            patch.start()
            self.addCleanup(patch.stop)
            os.environ.pop(name, None)
        os.environ['TMUX_TMPDIR'] = str(self.dir)
        self.addCleanup(self.tmux, 'kill-server', check=False)
        self.program = str(self.dir / 'tmux')
        self.put('tmux', '#!/bin/sh\nexec tmux -L k747 -f /dev/null "$@"\n', 0o700)
        self.start('a', 'cat')

    def tmux(self, *args, check=True):
        return subprocess.run(['tmux', '-L', 'k747', '-f', '/dev/null'] + list(args), check=check,
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL).stdout.decode()

    def start(self, session, *command):
        self.tmux('new-session', '-d', '-s', session, '-x', '100', '-y', '24', *command)
        name = 'cat' if 'exec cat' in command[-1] else os.path.basename(command[0])
        self.wait(lambda: self.tmux('display-message', '-p', '-t', '=%s:' % session,
                                    '#{pane_current_command}').strip().startswith(name))

    def wait(self, ready):
        deadline = time.monotonic() + 10
        while not ready():
            self.assertLess(time.monotonic(), deadline, 'tmux was not ready')
            time.sleep(0.05)

    def terminal(self, target='=a:'):
        return supervisor.TmuxTerminal(target, tmux=self.program,
                                       socket='%s/tmux-%d/k747' % (os.path.realpath(str(self.dir)), os.getuid()))

    def shot(self, terminal, binding):
        shot = terminal.observe(binding, 5)
        self.assertIsNotNone(shot, 'tmux refused the observation')
        return shot

    def bind(self, terminal):
        look = terminal.resolve()
        self.assertEqual('found', look.kind)
        return {'server_pid': look.server_pid, 'pane_id': look.pane_id, 'pane_pid': look.pane_pid, 'harness': look.command}

    def enter(self, terminal, binding, row, seconds=5):
        self.assertIn('row', inspect.signature(terminal.press_enter).parameters, 'Enter asks for no row yet')
        return terminal.press_enter(binding, row, seconds)

    def test_what_a_target_answers(self):
        look = self.terminal().resolve()
        self.assertEqual(('found', False, 'cat'), (look.kind, look.dead, look.command))
        self.assertEqual(look, self.terminal(look.pane_id).resolve())
        self.start('longer', 'cat')
        for target in ('=long:', '=zz:', '%99'):
            self.assertEqual('absent', self.terminal(target).resolve().kind, target)
        binding = self.bind(self.terminal())
        gone = self.terminal('=longer:')
        self.assertEqual(look, gone.look(binding))
        self.assertEqual(('absent', look.server_pid), gone.look(dict(binding, pane_id='%99'))[:2])
        self.tmux('kill-server')
        self.wait(lambda: self.terminal().resolve().kind == 'no-server')
        for socket in self.dir.glob('tmux-*/k747'):
            socket.unlink()
        self.assertEqual('no-server', self.terminal().resolve().kind)
        self.assertEqual('no-server', gone.look(binding).kind)
        # Amendment K6: the same words about another socket, and any other error, prove nothing.
        gone.socket = '/tmp/another'
        self.assertEqual('unchecked', gone.look(binding).kind)
        for error, kind in (('error connecting to /x (No such file or directory)', 'no-server'),
                            ('error connecting to /x (Permission denied)', 'unchecked'),
                            ('error connecting to /x (Connection refused)', 'unchecked'),
                            ('error connecting to /y (No such file or directory)', 'unchecked'),
                            ('no server running on /x', 'no-server'), ('no server running on /y', 'unchecked'),
                            ('no server running on /x2', 'unchecked'), ('no server running on /x (really)', 'unchecked'),
                            ('warning: no server running on /x', 'unchecked'),
                            ("can't find session: a", 'absent'), ("can't find window: a", 'absent'),
                            ("can't find pane: a", 'absent'), ("can't find client: a", 'unchecked')):
            with self.subTest(error=error):
                program = self.put('says', '#!/bin/sh\ncat >&2 <<X\n%s\nX\nexit 1\n' % error, 0o700)
                self.assertEqual(kind, supervisor.TmuxTerminal('=a:', tmux=program, socket='/x').resolve().kind)

    def test_a_pane_that_went_with_its_server_is_absent_on_the_new_one(self):
        terminal = self.terminal()
        binding = self.bind(terminal)
        self.tmux('kill-server')
        self.wait(lambda: terminal.resolve().kind == 'no-server')
        self.start('new', 'cat')
        found = terminal.look(dict(binding, pane_id='%99'))
        self.assertEqual(('absent', self.bind(self.terminal('=new:'))['server_pid']), found[:2])
        self.assertNotEqual(binding['server_pid'], found.server_pid)

    def test_what_tmux_says_is_read_as_utf_8_in_any_locale(self):
        with mock.patch.dict(os.environ, {'LC_ALL': 'C'}):
            self.assertEqual(('ok', '\u276f\n'), self.terminal()._call(['display-message', '-p', '\u276f'], 5))

    def test_the_default_socket_is_the_one_tmux_uses(self):
        shown = subprocess.run(['tmux', 'list-sessions'], stdout=subprocess.PIPE, stderr=subprocess.PIPE).stderr.decode()
        self.assertEqual('error connecting to %s (No such file or directory)' % supervisor.default_socket(), shown.strip())
        self.assertEqual('no-server', supervisor.TmuxTerminal('=a:').resolve().kind)
        with mock.patch.dict(os.environ, {'TMUX': '/some/where,12,0'}):
            self.assertEqual('/some/where', supervisor.default_socket())

    def test_an_answer_that_names_another_session_or_no_pane_is_absence(self):
        for out, kind in (('', 'absent'), ('\n', 'absent'), ('\n55||||\n', 'absent'), ('b\n5|%1|6|0|cat\n', 'absent'),
                          ('a\n5|%1|6|0|cat\n', 'found'), ('a\n5|1|6|0|cat\n', 'absent')):
            with self.subTest(out=out):
                terminal = self.terminal()
                terminal._call = lambda args, seconds, out=out: ('ok', out)
                self.assertEqual(kind, terminal.resolve().kind)
        terminal._call = lambda args, seconds: ('error', '')
        self.assertEqual('unchecked', terminal.resolve().kind)
        self.assertEqual('unchecked', terminal.look({'pane_id': '%1'}).kind)

    def test_the_text_arrives_exactly_and_without_enter(self):
        # The adapter's own target names another pane: only the bound one counts.
        self.start('b', 'cat')
        terminal = self.terminal('=b:')
        # Every sign that means something to a shell, to tmux's own language, to its formats or to its search.
        binding, text = self.bind(self.terminal()), '-a  "b" $HOME; #{x} ~ \'c\' [d-f] (g|h) i*j? k+ {2,3} ^l$ #, 5% \\'
        self.assertEqual('typed', terminal.type_text(binding, text, 5))
        self.wait(lambda: text in self.tmux('capture-pane', '-p', '-t', '=a:'))
        self.assertEqual(1, self.tmux('capture-pane', '-p', '-t', '=a:').count(text))
        for other in (text[:-1], text + '.', text.replace('k', 'l'), text.replace('*', 'i'), text.replace('5%', '5')):
            self.assertEqual('refused', self.enter(terminal, binding, other), other)
        self.assertEqual('typed', self.enter(terminal, binding, text))
        self.wait(lambda: self.tmux('capture-pane', '-p', '-t', '=a:').count(text) == 2)

    def test_enter_goes_only_while_the_row_with_our_line_is_on_the_screen(self):
        row, rule = '\u276f' + NBSP + TEXT, '\u2500' * 90
        def bordered(row):
            return '\u256d' + rule + '\u256e\n\u2502 ' + row + ' ' * (89 - len(row)) + '\u2502\n\u2570' + rule + '\u256f'
        dialog = 'Do you want to proceed?\n\u276f 1. Yes\n  2. No'
        cases = (
            ('the line in the box', '\n'.join([rule, row + '   ', rule]), row, 'typed'),
            ('the line in the transcript and in the box', '\n'.join(['\u276f ' + TEXT, rule, row, rule]), row, 'typed'),
            ('a box with sides', bordered('\u276f ' + TEXT), ' \u276f ' + TEXT, 'typed'),
            ('a dialog in front', dialog, row, 'refused'),
            ('a dialog below the transcript', '\u276f ' + TEXT + '\n\n' + dialog, row, 'refused'),
            ('the line only in the transcript', '\n'.join(['\u276f ' + TEXT, rule, '\u276f' + NBSP, rule]), row, 'refused'),
            ('the words with no prompt sign', TEXT, row, 'refused'),
            ('one more letter', '\n'.join([rule, row + 'x', rule]), row, 'refused'),
            ('something before it', '\n'.join([rule, 'x' + row, rule]), row, 'refused'),
            ('a side on the right only', '\n'.join([rule, row + ' |', rule]), row, 'refused'),
            ('a side on the left only', '\n'.join([rule, '|' + row, rule]), row, 'refused'),
            ('a dot that is no dot', '\n'.join([rule, row.replace('.', '!'), rule]), row, 'refused'),
            ('only above the screen', '\n'.join([row] + [''] * 40), row, 'refused'),
            ('an empty screen', '', row, 'refused'))
        for number, (label, shown, wanted, answer) in enumerate(cases):
            with self.subTest(label=label):
                self.put('screen', shown + '\nready')
                session = 'r%d' % number
                self.start(session, 'sh', '-c', 'cat %s; exec cat' % (self.dir / 'screen'))
                self.wait(lambda: 'ready' in self.tmux('-u', 'capture-pane', '-p', '-t', '=%s:' % session))
                terminal = self.terminal('=%s:' % session)
                self.assertEqual(answer, self.enter(terminal, self.bind(terminal), wanted))

    def test_a_search_that_says_nothing_is_no_enter(self):
        # A tmux that does not know the search answers with nothing at all where a number belongs.
        terminal = self.terminal()
        binding, row = self.bind(terminal), '\u276f' + NBSP + TEXT
        self.assertEqual('typed', terminal.type_text(binding, row, 5))
        self.wait(lambda: row in self.tmux('-u', 'capture-pane', '-p', '-t', '=a:'))
        real = terminal._call
        def older(args, seconds):
            changed = [arg.replace('#{C', '#{no_such_name') for arg in args]
            self.assertNotEqual(changed, list(args), 'Enter does not ask what is on the screen')
            return real(changed, seconds)
        terminal._call = older
        self.assertEqual('refused', self.enter(terminal, binding, row))
        terminal._call = real
        self.assertEqual('typed', self.enter(terminal, binding, row))

    def test_the_guard_refuses_on_any_one_difference_for_both_keys(self):
        self.start('b', 'cat')
        terminal = self.terminal()
        good, other = self.bind(terminal), self.bind(self.terminal('=b:'))
        def on(*args):
            return lambda: self.tmux(*args)
        nothing, row = on('list-sessions'), '\u276f' + NBSP + 'line'
        for binding, session in ((good, '=a:'), (other, '=b:')):
            self.assertEqual('typed', terminal.type_text(binding, row, 5))
            self.wait(lambda: row in self.tmux('-u', 'capture-pane', '-p', '-t', session))
        cases = [('the server', {'server_pid': '1'}, nothing, nothing), ('the pane', {'pane_id': '%999'}, nothing, nothing),
                 ('the process', {'pane_pid': other['pane_pid']}, nothing, nothing),
                 ('the harness', {'harness': 'claude'}, nothing, nothing),
                 ('a harness that is syntax', {'harness': 'cat},1'}, nothing, nothing),
                 ('copy mode', {}, on('copy-mode', '-t', '=a:'), on('send-keys', '-t', '=a:', '-X', 'cancel')),
                 ('input off', {}, on('select-pane', '-d', '-t', '=a:'), on('select-pane', '-e', '-t', '=a:')),
                 ('synchronized', {}, on('set-option', '-w', '-t', '=a:', 'synchronize-panes', 'on'),
                  on('set-option', '-w', '-t', '=a:', 'synchronize-panes', 'off'))]
        for label, change, before, after in cases:
            with self.subTest(label=label):
                before()
                binding = dict(good, **change)
                self.assertEqual(['refused', 'refused'], [terminal.type_text(binding, 'zz', 5), self.enter(terminal, binding, row)])
                after()
                self.assertEqual(['typed', 'typed'], [terminal.type_text(good, '', 5), self.enter(terminal, good, row)])
        self.tmux('set-option', '-w', '-t', '=a:', 'remain-on-exit', 'on')
        os.kill(int(good['pane_pid']), signal.SIGKILL)
        self.wait(lambda: terminal.resolve().dead)
        self.assertEqual(['refused', 'refused'], [terminal.type_text(good, 'zz', 5), self.enter(terminal, good, row)])
        self.assertNotIn('zz', self.tmux('capture-pane', '-p', '-t', '=a:') + self.tmux('capture-pane', '-p', '-t', '=b:'))

    def test_the_guard_names_the_pane_itself(self):
        # On tmux 3.2a the fields of a pane that is gone are blank, so the process check refuses it too. The id is
        # compared all the same, for a tmux that would evaluate the condition in another pane.
        guard = supervisor.TmuxTerminal._bound({'server_pid': '5', 'pane_id': '%7', 'pane_pid': '6', 'harness': 'claude'})
        for check in ('#{==:#{pid},5}', '#{==:#{pane_id},%7}', '#{==:#{pane_pid},6}', '#{==:#{pane_current_command},claude}',
                      '#{==:' + supervisor.TmuxTerminal.BLOCKED_FORMAT + ',0}'):
            self.assertIn(check, guard)
        self.assertNotIn('#{!', guard)

    def test_only_the_exact_answer_proves_what_happened(self):
        terminal = self.terminal()
        binding = self.bind(terminal)
        for answer, want in ((('ok', 'orchestra-typed\n'), 'typed'), (('ok', 'orchestra-refused\n'), 'refused'),
                             (('ok', ''), 'ambiguous'), (('ok', 'orchestra-refused\norchestra-typed\n'), 'ambiguous'),
                             (('error', ''), 'ambiguous'), (('absent', ''), 'ambiguous')):
            with self.subTest(answer=answer):
                terminal._call = lambda args, seconds: answer
                self.assertEqual((want, want), (terminal.type_text(binding, 'x', 5), self.enter(terminal, binding, 'x')))
        slow = supervisor.TmuxTerminal('%1', tmux=self.put('slow', '#!/bin/sh\nexec sleep 5\n', 0o700))
        self.assertEqual('ambiguous', slow.type_text(binding, 'x', 0.2))
        odd = supervisor.TmuxTerminal('%1', tmux=self.put('odd', '#!/bin/sh\nprintf "orchestra-typed\\377"\n', 0o700))
        self.assertEqual('ambiguous', odd.type_text(binding, 'x', 5))

    def test_one_observation(self):
        self.start('c', 'sh', '-c', r"printf '\033[2mgrey\033[0m \342\235\257 %s' " + 'w' * 120 + '; exec cat')
        terminal = self.terminal('=c:')
        binding = self.bind(terminal)
        with mock.patch.dict(os.environ, {'LC_ALL': 'C'}):
            shot = self.shot(terminal, binding)
        self.assertEqual((shot.before, ''), (shot.after, shot.clients))
        self.assertIsNone(coordinators.judge_shot(shot, binding, time.time(), 64))
        self.assertIn('\x1b[2mgrey', shot.styled)
        self.assertEqual('grey \u276f ' + 'w' * 120, shot.plain.split('\n')[0].rstrip())
        gone = terminal.observe(dict(binding, pane_id='%99'), 5)
        self.assertIsNotNone(coordinators.judge_shot(gone, binding, 0, 64))
        for command in (('copy-mode', '-t', '=c:'), ('select-pane', '-d', '-t', '=c:'),
                        ('set-option', '-w', '-t', '=c:', 'synchronize-panes', 'on')):
            self.tmux(*command)
            self.assertEqual('blocked', coordinators.judge_shot(self.shot(terminal, binding), binding, time.time(), 64))
            self.tmux('kill-session', '-t', '=c')
            self.start('c', 'cat')
            binding = self.bind(terminal)

    def test_a_person_at_an_attached_client_is_seen(self):
        import pty
        master, slave = pty.openpty()
        client = subprocess.Popen(['tmux', '-L', 'k747', 'attach', '-t', '=a'], stdin=slave, stdout=slave, stderr=slave,
                                  env=dict(os.environ, TERM='xterm'), start_new_session=True)
        self.addCleanup(client.wait)
        self.addCleanup(client.kill)
        self.addCleanup(os.close, master)
        self.addCleanup(os.close, slave)
        terminal = self.terminal()
        binding = self.bind(terminal)
        self.wait(lambda: self.shot(terminal, binding).clients)
        self.assertEqual('human-active', coordinators.judge_shot(self.shot(terminal, binding), binding, time.time(), 64))
        self.assertIsNone(coordinators.judge_shot(self.shot(terminal, binding), binding, time.time() + 60, 64))

    def watching(self, program):
        """``(watch, its terminal, its lines)`` for one coordinator that runs ``program`` and has an item that is due."""
        self.put('harness.py', program)
        self.start('kitco', sys.executable, str(self.dir / 'harness.py'))
        self.wait(lambda: '\u276f' in self.tmux('-u', 'capture-pane', '-p', '-t', '=kitco:'))
        name = self.terminal('=kitco:').resolve().command
        now = datetime.now(timezone.utc)
        self.put('due', {'x': {'until': (now - timedelta(minutes=5)).isoformat()}})
        self.put('log', (now - timedelta(hours=2)).isoformat() + ' INTAKE\n')
        config = {'coordinator_files': {role: str(self.dir / role) for role in ('lock', 'state', 'status')},
                  'coordinators': {'kitco': {'kind': 'tmux', 'target': '=kitco:', 'harness': name,
                                             'due_file': str(self.dir / 'due'), 'intake_log': str(self.dir / 'log')}}}
        path = self.put('nudge.json', config)
        supervisor.load_config(path)
        lines, terminal = [], self.terminal('=kitco:')
        watch = coordinators.Watch(config, path, {'kitco': terminal}, time.time, log=lines.append)
        watch.init_state()
        return watch, terminal, lines

    def test_a_dialog_that_opens_after_the_last_look_gets_no_enter(self):
        watch, terminal, lines = self.watching(DIALOG_HARNESS)
        press = terminal.press_enter
        def late(binding, *rest):
            os.kill(int(binding['pane_pid']), signal.SIGUSR1)
            self.wait(lambda: 'proceed' in self.tmux('capture-pane', '-p', '-t', '=kitco:'))
            return press(binding, *rest)
        terminal.press_enter = late
        for _ in range(2):
            watch.tick()
        time.sleep(0.3)  # an Enter that was sent has arrived by now
        self.assertFalse((self.dir / 'harness.py.answered').exists(), 'the dialog was answered')
        self.assertEqual(['- kitco: enrolled', '! kitco: NOT-SUBMITTED enter-refused'],
                         [assert_report_line(self, line) for line in lines])

    def test_a_whole_nudge_into_a_program_that_draws_the_box(self):
        watch, _terminal, lines = self.watching(HARNESS)
        for _ in range(3):
            watch.tick()
        self.assertEqual(['- kitco: enrolled', '- kitco: nudge submitted'], [assert_report_line(self, line) for line in lines])
        self.assertEqual(1, self.tmux('-u', 'capture-pane', '-p', '-t', '=kitco:').count(TEXT))


if __name__ == '__main__':
    unittest.main()
