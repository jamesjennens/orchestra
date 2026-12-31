"""Real bd evidence for the field-change read (kittrial-5bb.354, kittrial-jze1).

Opt in with ``ORCHESTRA_BD_BIN`` (and a sibling ``dolt``), as ``tests/test_bd_label_aliases.py`` does: a scratch
Dolt server under its own temporary HOME and a fresh tracker; nothing here touches a live runtime.

Which of title, description and acceptance changed since a checkpoint comes from two points of the task's own row
(the newest commit at or before the checkpoint, and the working set); when and how often from bd's table
``events``. Each case is compared with the old way, ``bd history`` (the newest commit at or before the checkpoint
against the current row): the same fields and the same previous values. The server runs once in UTC and once in
America/New_York, and the answer is the same.
"""
import json
import os
import subprocess
import sys
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import tests.test_coordinator_rules_endpoint as rules  # noqa: E402
import agent_page_direct as direct  # noqa: E402
import field_history  # noqa: E402
from activity import parse_moment, utc_text  # noqa: E402
from briefing import clip, plain_text  # noqa: E402

FIELDS = field_history.FIELDS
FLAGS = {'title': '--title', 'description': '--description', 'acceptance_criteria': '--acceptance'}
EDGE = 'Quote " and \' and \\ back, a line\nbreak, 零 and 😀, a tab\tand \x07 \u202e controls'


def second(moment):
    return utc_text(moment.replace(microsecond=0))


def commit_moment(text):
    """bd prints a commit's time with one to nine fraction digits."""
    whole, _, fraction = text.rstrip('Z').partition('.')
    return parse_moment(whole + 'Z') + timedelta(microseconds=int((fraction or '0')[:6].ljust(6, '0')))


def old_way(history, row, stamp):
    """What the base read: the newest commit at or before the checkpoint, against the current row."""
    at = parse_moment(stamp)
    before = [(commit_moment(c['CommitDate']), c['Issue']) for c in json.loads(history)]
    before = [c for c in before if c[0] <= at]
    if not before:
        return None
    issue = max(before, key=lambda c: c[0])[1]
    return [(f, clip(plain_text(issue.get(f) or ''), field_history.VALUE_CHARS))
            for f in FIELDS if str(row.get(f) or '') != (issue.get(f) or '')]


@unittest.skipIf(rules.fixture.endpoint is None, 'endpoint imports fcntl (POSIX-only)')
@unittest.skipIf(rules.fixture.BD is None, 'no real bd binary (set ORCHESTRA_BD_BIN or put bd on PATH)')
class FieldChanges(rules.RulesHelpers, unittest.TestCase):
    ZONE = 'UTC'
    ZONE_NAMES = ('UTC',)

    @classmethod
    def setUpClass(cls):
        cls._zone = mock.patch.dict(os.environ, {'TZ': cls.ZONE})
        cls._zone.start()
        try:
            super().setUpClass()
        except BaseException:
            cls._zone.stop()
            raise

    @classmethod
    def tearDownClass(cls):
        try:
            super().tearDownClass()
        finally:
            cls._zone.stop()

    # -- helpers ---------------------------------------------------------------
    def sql(self, statement):
        import admin
        done = subprocess.run(direct.dolt_argv(self.root), input=statement, env=admin.environment(self.root),
                              cwd=str(self.root), capture_output=True, text=True, timeout=120)
        self.assertEqual(0, done.returncode, done.stderr)
        return [json.loads(part)['rows'] for part in done.stdout.split('\n') if part.startswith('{"rows"')]

    def bd_ok(self, *args):
        done = self.r.bd(*args)
        self.assertEqual(0, done.returncode, done.stderr)
        return done.stdout

    def new_task(self, title='Field task', description='First intent', acceptance='First acceptance'):
        task = json.loads(self.bd_ok('create', title, '-d', description, '--acceptance', acceptance, '--json'))['id']
        time.sleep(1.2)
        stamp = second(datetime.now(timezone.utc))      # a whole second between the creation and the edits
        time.sleep(1.2)
        return task, stamp

    def row(self, task):
        return {r['id']: r for r in self.rows()}[task]

    def reader(self, calls=None):
        def read(task, moment):
            if calls is not None:
                calls.append(task)
            return field_history.read(self.root, 'pp', task, moment)
        return read

    def new_way(self, task, stamp, **kwargs):
        return field_history.changes(self.reader(**kwargs), task, self.row(task), stamp)

    def assert_as_before(self, task, stamp, fields):
        """The same fields and old values as the old way on the base; the current values from the row."""
        row = self.row(task)
        expected = old_way(self.bd_ok('history', task, '--json'), row, stamp)
        self.assertEqual(expected, [(f['field'], f['previous']) for f in fields])
        for f in fields:
            self.assertEqual(clip(plain_text(row.get(f['field']) or ''), field_history.VALUE_CHARS), f['current'])
            self.assertEqual((None, True, field_history.WHO_NOTE), (f['author'], f['previous_recorded'], f['note']))

    def edit(self, task, **values):
        args = []
        for name, value in values.items():
            args += [FLAGS[name], value]
        before = datetime.now(timezone.utc)
        self.bd_ok('update', task, *args)
        return before, datetime.now(timezone.utc)

    def assert_when(self, field, window, edits=1):
        moment = parse_moment(field['changed_at'])
        self.assertLessEqual(window[0] - timedelta(milliseconds=5), moment)
        self.assertLessEqual(moment, window[1] + timedelta(milliseconds=5))
        self.assertEqual(edits, field['edits'])

    # -- the cases ---------------------------------------------------------------
    def test_the_server_runs_in_the_zone_named(self):
        [[row]] = self.sql('SELECT @@system_time_zone AS z;')
        self.assertIn(row['z'], self.ZONE_NAMES)

    def test_each_field_alone_and_all_together(self):
        for name in FIELDS:
            with self.subTest(field=name):
                task, stamp = self.new_task()
                window = self.edit(task, **{name: 'Second ' + name})
                fields, note = self.new_way(task, stamp)
                self.assertIsNone(note)
                self.assertEqual([name], [f['field'] for f in fields])
                self.assert_when(fields[0], window)
                self.assert_as_before(task, stamp, fields)
        task, stamp = self.new_task()
        window = self.edit(task, title='T2', description='D2', acceptance_criteria='A2')
        later = self.edit(task, description='D3')
        fields, note = self.new_way(task, stamp)
        self.assertIsNone(note)
        self.assertEqual(list(FIELDS), [f['field'] for f in fields])
        self.assert_when(fields[0], window)
        self.assert_when(fields[1], later, edits=2)
        self.assertEqual('First intent', fields[1]['previous']['text'])
        self.assert_as_before(task, stamp, fields)

    def test_changed_and_changed_back_shows_nothing(self):
        task, stamp = self.new_task()
        self.edit(task, title='Elsewhere', description='Other')
        self.edit(task, title='Field task', description='First intent')
        self.assertEqual(([], None), self.new_way(task, stamp))
        self.assert_as_before(task, stamp, [])

    def test_a_status_change_alone_shows_nothing(self):
        task, stamp = self.new_task()
        self.bd_ok('update', task, '--status', 'in_progress')
        self.bd_ok('update', task, '--assignee', 'worker')
        self.assertEqual(([], None), self.new_way(task, stamp))
        self.assert_as_before(task, stamp, [])

    def test_a_value_of_60_kb_and_fifty_changes_are_no_special_case(self):
        big = ('Sixty kilobytes of intent, 零. ' * 2200)[:60000]
        task, stamp = self.new_task(description=big)
        self.edit(task, description=big + ' and more')
        fields, note = self.new_way(task, stamp)
        self.assertIsNone(note)
        [field] = fields
        self.assertEqual((big[:300], len(big) - 300), (field['previous']['text'], field['previous']['omitted_chars']))
        self.assert_as_before(task, stamp, fields)
        task, stamp = self.new_task(acceptance=big)
        first = self.edit(task, acceptance_criteria=big + ' 0')
        for n in range(1, 49):
            self.edit(task, acceptance_criteria=big + ' %d' % n)
        last = self.edit(task, acceptance_criteria=big + ' last')
        calls = []
        fields, note = self.new_way(task, stamp, calls=calls)
        self.assertIsNone(note)
        [field] = fields
        self.assertEqual(('acceptance_criteria', big[:300]), (field['field'], field['previous']['text']))
        self.assert_when(field, (first[0], last[1]), edits=50)
        self.assertEqual([task], calls)                  # one read, however long the past

    def test_quotes_line_breaks_controls_and_characters_outside_ascii(self):
        task, stamp = self.new_task(title=EDGE, description=EDGE * 30, acceptance=EDGE)
        self.edit(task, title='Plain', description='Plain', acceptance_criteria=EDGE + '!')
        fields, note = self.new_way(task, stamp)
        self.assertIsNone(note)
        self.assertEqual(list(FIELDS), [f['field'] for f in fields])
        self.assertNotIn('\x07', fields[0]['previous']['text'])
        self.assertIn('\\u202e', fields[0]['previous']['text'])
        self.assertGreater(fields[1]['previous']['omitted_chars'], 0)
        self.assert_as_before(task, stamp, fields)

    def test_a_change_by_plain_sql_is_shown_without_a_time(self):
        task, stamp = self.new_task()
        self.sql("USE `pp`;\nUPDATE `issues` SET `title` = 'Set by SQL' WHERE `id` = '%s';\n"
                 "CALL DOLT_COMMIT('-Am', 'plain sql');\n" % task)
        self.sql("USE `pp`;\nUPDATE `issues` SET `description` = 'Working set only' WHERE `id` = '%s';\n" % task)
        fields, note = self.new_way(task, stamp)
        self.assertIsNone(note)
        self.assertEqual([('title', None, None), ('description', None, None)],
                         [(f['field'], f['changed_at'], f['edits']) for f in fields])
        self.assert_as_before(task, stamp, fields)
        self.sql("USE `pp`;\nCALL DOLT_COMMIT('-Am', 'commit the working set');\n")

    def test_an_entry_whose_id_is_not_version_7_gives_no_time(self):
        task, stamp = self.new_task()
        self.edit(task, title='Second title', description='Second intent')
        self.sql("USE `pp`;\nINSERT INTO `events` (`id`, `issue_id`, `event_type`, `actor`, `old_value`, `new_value`) "
                 "VALUES ('4f1b2c3d-0000-4000-8000-000000000001', '%s', 'updated', 'someone', '', "
                 "'{\"title\": \"Second title\"}');\nCALL DOLT_COMMIT('-Am', 'an entry of version 4');\n" % task)
        fields, note = self.new_way(task, stamp)
        self.assertIsNone(note)
        title, description = fields
        self.assertEqual(('title', None, None), (title['field'], title['changed_at'], title['edits']))
        self.assertEqual(('description', 1), (description['field'], description['edits']))
        self.assert_as_before(task, stamp, fields)

    def test_an_older_entry_of_another_version_costs_no_time(self):
        task, stamp = self.new_task()
        self.edit(task, title='Second title')
        entry = ("INSERT INTO `events` (`id`, `issue_id`, `event_type`, `actor`, `old_value`, `new_value`, `created_at`) "
                 "VALUES ('4f1b2c3d-0000-4000-8000-0000000001%02d', '" + task + "', 'updated', 'someone', '', "
                 "'{\"title\": \"An older title\"}', '%s');\n")
        moment = parse_moment(stamp, 'the checkpoint')
        for number, back, edits in ((1, timedelta(days=1, seconds=5), 1), (2, timedelta(hours=23), None)):
            with self.subTest(back=back):
                self.sql('USE `pp`;\n' + entry % (number, (moment - back).strftime('%Y-%m-%d %H:%M:%S'))
                         + "CALL DOLT_COMMIT('-Am', 'an entry of version 4');\n")
                [title], note = self.new_way(task, stamp)
                self.assertIsNone(note)
                self.assertEqual(('title', edits), (title['field'], title['edits']))
                self.assertEqual(edits is None, title['changed_at'] is None)

    def test_an_entry_of_another_version_with_the_zero_date_gives_no_time(self):
        """A-SL2-01: the zero date is no date. It must not count as older than the checkpoint."""
        task, stamp = self.new_task()
        self.edit(task, title='Second title', description='Second intent')
        self.sql("USE `pp`;\nINSERT INTO `events` (`id`, `issue_id`, `event_type`, `actor`, `old_value`, `new_value`, "
                 "`created_at`) VALUES ('4f1b2c3d-0000-4000-8000-000000000201', '%s', 'updated', 'someone', '', "
                 "'{\"title\": \"A title without a date\"}', '0000-00-00 00:00:00');\n"
                 "CALL DOLT_COMMIT('-Am', 'an entry with the zero date');\n" % task)
        [[stored]] = self.sql("SELECT `created_at` < '1000-01-01 00:00:00' AS zero FROM `pp`.`events` "
                              "WHERE `issue_id` = '%s' AND `id` LIKE '4f1b2c3d-%%';" % task)
        self.assertIn(stored['zero'], (1, True, '1'))        # the database kept the zero date as it was given
        fields, note = self.new_way(task, stamp)
        self.assertIsNone(note)
        title, description = fields
        self.assertEqual(('title', None, None), (title['field'], title['changed_at'], title['edits']))
        self.assertEqual(('description', 1), (description['field'], description['edits']))
        self.assertIsNotNone(description['changed_at'])
        self.assert_as_before(task, stamp, fields)

    def test_no_commit_old_enough(self):
        task, _ = self.new_task()
        self.edit(task, title='Second title')
        for stamp in ('2000-01-01T00:00:00Z', second(datetime.now(timezone.utc) - timedelta(days=3650))):
            with self.subTest(stamp=stamp):
                fields, note = self.new_way(task, stamp)
                self.assertEqual([], fields)
                self.assertEqual(field_history.UNKNOWN_NOTE % 'the tracker history does not reach back to the '
                                 'checkpoint', note)
                self.assertIsNone(old_way(self.bd_ok('history', task, '--json'), self.row(task), stamp))
        # The task is younger than the checkpoint's commit: its row is added after it.
        _, stamp = self.new_task()
        task, _ = self.new_task('Younger')
        self.assertEqual(field_history.UNKNOWN_NOTE % 'the tracker history does not reach back to the checkpoint',
                         self.new_way(task, stamp)[1])

    def test_the_database_down(self):
        task, stamp = self.new_task()
        self.edit(task, title='Second title')
        row = self.row(task)
        argv = direct.dolt_argv(self.root)
        argv[argv.index('--port') + 1] = str(rules.fixture.RealBdLabelAliasTests._free_port())
        with mock.patch.object(direct, 'dolt_argv', return_value=argv):
            self.assertEqual(([], field_history.UNKNOWN_NOTE % 'the tracker history could not be read'),
                             field_history.changes(self.reader(), task, row, stamp))

    def test_one_read_only_client_and_no_bd(self):
        task, stamp = self.new_task()
        self.edit(task, title='Second title')
        row = self.row(task)
        real = subprocess.run
        with mock.patch.object(subprocess, 'run', wraps=real) as run, \
                mock.patch.object(subprocess, 'Popen', wraps=subprocess.Popen) as popen:
            fields, note = field_history.changes(self.reader(), task, row, stamp)
        self.assertEqual(['title'], [f['field'] for f in fields])
        [call] = run.call_args_list
        self.assertEqual(direct.dolt_argv(self.root), call.args[0])
        self.assertTrue(call.kwargs['input'].startswith('START TRANSACTION READ ONLY;\n'))
        self.assertEqual(1, popen.call_count)

    def test_an_edit_in_the_same_second_as_the_checkpoint(self):
        """A commit at or before the checkpoint's time counts as before it (the old way's rule, kept)."""
        task, _ = self.new_task()
        while not 0.2 <= time.time() % 1 <= 0.5:     # the edit's entry and commit then stand in one second
            time.sleep(0.02)
        window = self.edit(task, title='Same second')
        [[commit]] = self.sql("SELECT `date` FROM `pp`.`dolt_log` ORDER BY `date` DESC LIMIT 1;")
        when = datetime.fromisoformat(commit['date'] + '000' if '.' in commit['date'] else commit['date'])
        when = when.replace(tzinfo=timezone.utc)
        down, up = second(when), second(when + timedelta(seconds=1))
        fields, note = self.new_way(task, down)          # the second the edit was made in: the edit is after it
        self.assertEqual(['title'], [f['field'] for f in fields])
        self.assert_when(fields[0], window)
        self.assert_as_before(task, down, fields)
        self.assertEqual(([], None), self.new_way(task, up))   # rounded up past the edit: before it, not shown
        self.assert_as_before(task, up, [])


@unittest.skipIf(rules.fixture.endpoint is None, 'endpoint imports fcntl (POSIX-only)')
@unittest.skipIf(rules.fixture.BD is None, 'no real bd binary (set ORCHESTRA_BD_BIN or put bd on PATH)')
class TheCostDoesNotGrowWithThePast(unittest.TestCase):
    """Two made-up projects, alike but for the number of commits: a few, and 5,000 more empty ones made in
    one client. The read asks the same once and reads the same bytes in both. What the server walks is not
    visible from the client, so its seconds are only held to the read's own limit."""

    EMPTY_COMMITS = 5000

    def project(self, empty):
        runtime = type('CostRuntime', (rules.fixture.RealBdLabelAliasTests,), {})
        runtime.setUpClass()
        try:
            r = runtime(methodName='runTest')
            import admin

            def bd(*args):
                done = r.bd(*args)
                self.assertEqual(0, done.returncode, done.stderr)
                return done.stdout
            task = json.loads(bd('create', 'Cost task', '-d', 'First intent', '--json'))['id']
            if empty:
                admin.sql(r.root, 'USE `pp`;\n' + "CALL DOLT_COMMIT('--allow-empty', '-m', 'empty');\n" * empty,
                          timeout=1800)
            [[count]] = [json.loads(line)['rows'] for line in subprocess.run(
                direct.dolt_argv(r.root), input='SELECT COUNT(*) AS n FROM `pp`.`dolt_log`;', capture_output=True,
                text=True, env=admin.environment(r.root), cwd=str(r.root), timeout=120).stdout.splitlines()
                if line.startswith('{"rows"')]
            time.sleep(1.2)
            stamp = second(datetime.now(timezone.utc))
            time.sleep(1.2)
            bd('update', task, '--description', 'Second intent', '--title', 'Cost task, renamed')
            row = {x['id']: x for x in r.export_rows()}[task]
            real = subprocess.run
            seen = []

            def run(*args, **kwargs):
                done = real(*args, **kwargs)
                seen.append((len(kwargs['input']), len(done.stdout)))
                return done
            with mock.patch.object(subprocess, 'run', side_effect=run):
                start = time.monotonic()
                fields, note = field_history.changes(
                    lambda t, m: field_history.read(r.root, 'pp', t, m), task, row, stamp)
                took = time.monotonic() - start
            return dict(commits=int(count['n']), seen=seen, took=took, note=note,
                        fields=[(f['field'], f['previous'], f['edits']) for f in fields])
        finally:
            runtime.tearDownClass()

    def test_a_long_past_is_read_as_a_short_one(self):
        few = self.project(0)
        many = self.project(self.EMPTY_COMMITS)
        print('\ncost: %d commits %.3f s, %d commits %.3f s, client %r and %r' % (
            few['commits'], few['took'], many['commits'], many['took'], few['seen'], many['seen']), file=sys.stderr)
        self.assertGreaterEqual(many['commits'] - few['commits'], self.EMPTY_COMMITS)
        self.assertLess(few['commits'], 20)
        self.assertIsNone(many['note'])
        self.assertEqual(few['fields'], many['fields'])
        self.assertEqual(2, len(many['fields']))
        self.assertEqual(1, len(many['seen']))                  # one client, asked once
        self.assertEqual(few['seen'], many['seen'])             # the same bytes sent and read
        self.assertLess(many['took'], field_history_limit())


def field_history_limit():
    import briefing
    return briefing.DIRECT_TASK_READ_SECONDS


class FieldChangesInNewYork(FieldChanges):
    ZONE = 'America/New_York'
    ZONE_NAMES = ('EST', 'EDT')


if __name__ == '__main__':
    unittest.main()
