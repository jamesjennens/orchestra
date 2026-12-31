"""kittrial-c3rh step 2: closing a task, or a comment on a closed one, costs the Agents page an ordinary view.

The guard over the closed tasks' comments and labels compared everything, so each of those changes sent the project the
slow way for one view. The read looks again anyway at what changed since the index's T; so the comparison leaves out what
came after the index's `until`, the moment up to which its rows were judged. The rule these tests hold:

- whatever is not read again was judged with exactly what the guard covers; what the whole guard noticed and is not read
  again is still noticed. Every view here has the same rows as a cold read (no index) and the same page as the work path.
- an index the work path built has its T and guard from before that read and its `until` from after it, both on the
  database's clock; the first direct read replaces it.
"""
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

KIT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(KIT), str(KIT / 'tests')]
import agent_page_direct as direct  # noqa: E402
import test_agent_page_direct_service_592 as svc  # noqa: E402
import test_bd_label_aliases as rb  # noqa: E402

GUARD = {'cn': 2, 'cx': 7, 'ln': 1, 'lx': 9}
PRINTS = {'operators': 'o' * 64, 'standards': 's' * 64}
CLOCK = '2026-12-04 10:00:00.400000'


def record(operation, task, number, previous=None, **more):
    """A made-up review record, as the kit writes one in a comment."""
    return 'Kind: contribution-review-v1\n' + json.dumps(dict(
        {'schema_version': 1, 'operation': operation, 'operation_id': 'made-up-%s-%d' % (operation, number), 'task': task,
         'previous': previous}, **more))


class TheIndex(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.project = Path(tmp.name)

    def read(self, **over):
        entry = dict(direct.new_index('alpha', CLOCK, [], GUARD, PRINTS), **over)
        (self.project / direct.INDEX_NAME).write_text(json.dumps({k: v for k, v in entry.items() if v != 'left out'}))
        return direct.read_index(self.project)

    def test_until_is_the_databases_moment_and_the_time_since_rounded_up(self):
        entry = direct.new_index('alpha', CLOCK, [], GUARD, PRINTS)
        self.assertEqual(('2026-12-04 09:59:59', '2026-12-04 10:00:01', True), (entry['t'], entry['until'], entry['one_read']))
        entry = direct.new_index('alpha', CLOCK, [], GUARD, PRINTS, later=4.2)
        self.assertEqual(('2026-12-04 09:59:59', '2026-12-04 10:00:06', False), (entry['t'], entry['until'], entry['one_read']))

    def test_until_and_one_read_are_checked_when_the_index_is_read(self):
        self.assertIsNotNone(self.read())
        self.assertIsNotNone(self.read(until='2026-12-04 09:59:59'))                    # T itself is not before T
        for name, over in (('before T', {'until': '2026-12-04 09:59:58'}), ('no until', {'until': 'left out'}),
                           ('null', {'until': None}), ('SQL', {'until': "2026-12-04 10:00:01' OR '1"}),
                           ('a fraction', {'until': '2026-12-04 10:00:01.5'}), ('no one_read', {'one_read': 'left out'}),
                           ('one_read a number', {'one_read': 1}), ('the old form', {'schema': 3})):
            with self.subTest(name):
                self.assertIsNone(self.read(**over))

    def test_a_hostile_until_never_reaches_the_query(self):
        for value in ("a'b", 'a\\b', 'a;b', 'a\nb', '', None, '2026-12-04 10:00:0٣', '2026-12-04 10:00:01.5'):
            entry = {'t': '2026-12-04 10:00:00', 'until': value, 'closed_open': []}
            with self.subTest(value=value), self.assertRaises(ValueError):
                direct.build_batch([('alpha', 'alpha')], {'alpha': entry})
            if value is not None:                       # None asks for the whole guard alone
                with self.subTest(guard=value), self.assertRaises(ValueError):
                    direct._guard_query('alpha', 'alpha', value)

    def test_the_comparison_is_whole_or_without_what_came_after_until(self):
        entry = direct.new_index('alpha', CLOCK, [], GUARD, PRINTS)
        other = {f: 1 + v for f, v in GUARD.items()}

        def row(whole, was):
            return [dict({f: str(v) for f, v in whole.items()}, **{'was_' + f: v for f, v in was.items()})]
        self.assertTrue(direct.guard_matches(entry, row(GUARD, GUARD)))
        self.assertTrue(direct.guard_matches(entry, row(other, GUARD)))
        self.assertTrue(direct.guard_matches(entry, row(GUARD, other)))      # nothing changed; an item dated ahead stands
        self.assertFalse(direct.guard_matches(entry, row(other, other)))
        self.assertFalse(direct.guard_matches(entry, row(other, {})))
        self.assertFalse(direct.guard_matches(entry, row(other, GUARD), clean=False))
        self.assertTrue(direct.guard_matches(entry, row(GUARD, GUARD), clean=False))
        for field in GUARD:                                                  # never half of the one and half of the other
            with self.subTest(field=field):
                self.assertFalse(direct.guard_matches(entry, row(dict(other, **{field: GUARD[field]}),
                                                                 dict(GUARD, **{field: 0}))))

    def test_the_comments_are_scanned_once(self):
        sql = direct._guard_query('alpha', 'alpha', '2026-12-04 10:00:01')
        self.assertEqual((1, 1), (sql.count('.`comments`'), sql.count('.`labels`')))

    def test_an_index_of_the_work_path_is_replaced_by_the_first_direct_read(self):
        for later, wanted in ((None, False), (0.5, True)):
            with self.subTest(later=later):
                entry = direct.new_index('alpha', CLOCK, [], GUARD, PRINTS, later=later)
                self.assertIs(wanted, direct.index_needs_write(entry, [], CLOCK))

    def test_the_work_paths_until_is_on_the_databases_clock(self):
        # The database's date is years from the service's here; only the time that passed is the service's.
        import http_service
        prepared = (self.project, 'alpha', PRINTS, CLOCK, [GUARD], time.monotonic() - 30)
        http_service.EndpointBackend.agent_page_record(SimpleNamespace(), prepared, {'complete': True, 'items': []})
        entry = direct.read_index(self.project)
        self.assertEqual('2026-12-04 09:59:59', entry['t'])
        self.assertGreaterEqual(entry['until'], '2026-12-04 10:00:31')
        self.assertLess(entry['until'], '2026-12-04 10:01:31')


@unittest.skipIf(rb.BD is None, 'no real bd binary (set ORCHESTRA_BD_BIN or put bd on PATH)')
@unittest.skipUnless(sys.platform.startswith('linux'), 'the direct read is Linux-only')
class OnRealBd(svc.DirectPage):
    def setUp(self):
        super().setUp()
        self.db = self.backend._project_database('pp')
        real = self.backend.agent_page_direct

        def spy(*args, **kwargs):
            got = real(*args, **kwargs)
            self.seen = got.get('pp')
            return got
        self.backend.agent_page_direct = spy

    # -- helpers ---------------------------------------------------------------------------------------------------
    def clock(self):
        return direct.batch_clock(direct.run_batch(self.root, direct.build_guard_batch([('pp', self.db)])))

    def settled(self):
        """An index, and the database's clock past its `until`: what happens now came after it."""
        self.page()
        self.assertIs(True, self.page()[0]['complete'])
        entry = direct.read_index(self.project)
        deadline = time.monotonic() + 30
        while self.clock()[:19] <= entry.get('until', entry['t']):
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.2)

    def cold(self):
        """The rows of a read with no index; the index is put back."""
        path = self.project / direct.INDEX_NAME
        kept = path.read_bytes()
        path.unlink()
        try:
            return self.backend.agent_page_direct(['pp'])['pp']
        finally:
            path.write_bytes(kept)

    def view(self, ordinary):
        """One view of the page: ordinary (True), the slow way (False) or either (None); always the rows of a cold read."""
        self.commit_exported()
        data, counts = self.page()
        seen = self.seen
        if ordinary is not None:
            self.assertEqual((ordinary, ordinary), (data['complete'], counts.get('work', 0) == 0), counts)
        self.assertEqual(1, counts.get('dolt', 0), counts)
        self.assertEqual(self.attention(self.full_page()), self.attention(data))
        if seen is None:                                     # the slow way built the index anew; the next view reads by it
            again, counts = self.page()
            self.assertEqual((True, 0), (again['complete'], counts.get('work', 0)), counts)
            seen = self.seen
        self.assertEqual(self.cold(), seen)
        return [item['id'] for item in seen['items']]

    def ran(self, *args, **who):
        done = self.bd(*args, **who)
        self.assertEqual(0, done.returncode, done.stderr)

    def comment(self, task, text, actor='op'):
        self.ran('comments', 'add', task, text, actor=actor)

    def comment_ids(self, task):
        answer = direct.run_batch(self.root, "SELECT 'ids' AS q, JSON_ARRAYAGG(c.`id`) AS j FROM `%s`.`comments` c "
                                             "WHERE c.`issue_id` = '%s';" % (self.db, task))
        return answer['ids']

    def approved(self):
        """A closed task whose approved delivery keeps it OFF the page; without the first record it is an error, ON it."""
        task = self.new('made up, delivered and approved')
        self.comment(task, record('contribute', task, 1, repository='ssh://git/example', commit='d' * 40,
                                  base_commit='e' * 40, summary='made up', supersedes=None,
                                  delivery={'kind': 'bundle', 'path': 'made:/up.bundle', 'sha256': 'f' * 64}), 'maker')
        first, = self.comment_ids(task)
        self.comment(task, record('approve', task, 2, first, contribution=first, summary='made up'), 'reader')
        self.ran('close', task)
        self.commit_exported()
        return task, first

    # -- 1: an ordinary view ---------------------------------------------------------------------------------------
    def test_a_comment_on_a_closed_task(self):
        self.settled()
        self.comment(self.closed, 'a late word')
        self.assertNotIn(self.closed, self.view(True))
        self.comment(self.closed, 'Kind: contribution-review-v1\n{not a record')
        self.assertIn(self.closed, self.view(True))

    def test_a_task_closed_with_and_without_a_comment_or_a_label(self):
        plain, spoken, labelled = self.new('no comment'), self.new('a comment'), self.new('a label')
        self.comment(spoken, 'one word')
        self.ran('label', 'add', labelled, 'made-up')
        self.commit_exported()
        self.settled()
        for task in (plain, spoken, labelled):
            with self.subTest(task=task):
                self.ran('close', task)
                self.assertNotIn(task, self.view(True))

    def test_a_label_just_before_the_closing(self):
        task = self.new('labelled, then closed')
        self.settled()
        self.ran('label', 'add', task, 'made-up')
        self.ran('close', task)
        self.assertNotIn(task, self.view(True))

    def test_closed_reopened_and_closed_again(self):
        task = self.new('closed twice')
        self.comment(task, 'one word')
        self.comment(self.closed, 'closed before the index')
        self.commit_exported()
        self.settled()
        self.ran('close', task)
        self.ran('reopen', task)
        self.ran('close', task)
        self.assertNotIn(task, self.view(True))
        self.ran('reopen', self.closed)
        self.assertIn(self.closed, self.view(None))
        self.ran('close', self.closed)
        self.assertNotIn(self.closed, self.view(None))

    def test_changes_that_follow_each_other_each_cost_an_ordinary_view(self):
        self.settled()
        for n in range(3):
            self.comment(self.closed, 'word %d' % n)
            self.commit_exported()
            data, counts = self.page()
            self.assertEqual((True, 0), (data['complete'], counts.get('work', 0)), counts)

    # -- 2: what is not read again is still noticed ------------------------------------------------------------------
    def test_what_reaches_back_before_the_index_is_noticed(self):
        task, first = self.approved()
        other = self.new('another closed task')
        self.ran('close', other)
        self.commit_exported()
        old = ("INSERT INTO `comments` (`id`, `issue_id`, `author`, `text`, `created_at`) VALUES ('made-up-old', '%s', 'x', "
               "'Kind: contribution-review-v1\n{not a record', '2001-01-01 00:00:00')" % other)
        for name, change, on in (
                ('an old-dated comment appears', old, [other]),
                ('it moves to another closed task', "UPDATE `comments` SET `issue_id` = '%s' WHERE `id` = 'made-up-old'"
                 % self.closed, [self.closed]),
                ('it is edited', "UPDATE `comments` SET `text` = 'a word' WHERE `id` = 'made-up-old'", []),
                ('an old one is removed', "DELETE FROM `comments` WHERE `id` = '%s'" % first, [task]),
                ('a label', "INSERT INTO `labels` (`issue_id`, `label`) VALUES ('%s', 'late')" % self.closed, [task])):
            with self.subTest(name):
                self.settled()
                self.sql(change)
                shown = self.view(False)
                self.assertEqual(sorted(on), sorted({task, other, self.closed} & set(shown)))
        self.settled()
        self.sql("UPDATE `issues` SET `status` = 'open' WHERE `id` = '%s'" % self.closed)
        self.assertIn(self.closed, self.view(None))

    def test_a_label_on_an_old_closed_task_by_bd(self):
        self.settled()
        self.ran('label', 'add', self.closed, 'late')
        self.view(False)

    def test_a_comment_of_the_indexs_own_seconds_is_noticed_when_it_goes(self):
        # Dated at or after T and judged by the index: "before T" alone would miss it.
        other = self.new('another closed task')
        self.ran('close', other)
        for name, change in (('removed', "DELETE FROM `comments` WHERE `id` = '%s'"),
                             ('moved', "UPDATE `comments` SET `issue_id` = '" + other + "' WHERE `id` = '%s'")):
            with self.subTest(name):
                task, first = self.approved()
                deadline = time.monotonic() + 60
                while True:
                    self.sql("UPDATE `comments` SET `created_at` = UTC_TIMESTAMP() WHERE `id` = '%s'" % first)
                    # A second try can fall into the same second: then there is nothing new to commit.
                    self.sql("CALL DOLT_COMMIT('--allow-empty', '-Am', 'the comment at this second')")
                    (self.project / direct.INDEX_NAME).unlink(missing_ok=True)
                    self.assertIs(True, self.page()[0]['complete'])
                    entry = direct.read_index(self.project)
                    rows = direct.run_batch(self.root, "SELECT 'at' AS q, JSON_ARRAYAGG(CAST(c.`created_at` AS CHAR)) AS j "
                                                       "FROM `%s`.`comments` c WHERE c.`id` = '%s';" % (self.db, first))
                    if rows['at'][0][:19] >= entry['t']:
                        break
                    self.assertLess(time.monotonic(), deadline)
                # and far enough on that the task's own closing is no longer read again
                self.sql("UPDATE `issues` SET `updated_at` = '2026-01-02 00:00:00', `closed_at` = '2026-01-02 00:00:00' "
                         "WHERE `id` = '%s'" % task)
                self.sql(change % first)
                self.assertIn(task, self.view(False))

    def test_a_task_closed_in_the_indexs_own_seconds_then_its_comment_removed(self):
        self.settled()
        task, first = self.approved()
        (self.project / direct.INDEX_NAME).unlink()
        self.assertIs(True, self.page()[0]['complete'])
        self.sql("DELETE FROM `comments` WHERE `id` = '%s'" % first)
        self.assertIn(task, self.view(None))

    def test_a_task_only_its_closing_date_ahead_is_still_compared(self):
        # Left out is what was closed AND updated after `until`: by its closing date alone it would not be read again.
        self.sql("UPDATE `issues` SET `closed_at` = '2099-01-01 00:00:00', `updated_at` = '2026-01-02 00:00:00' "
                 "WHERE `id` = '%s'" % self.closed)
        self.commit()
        self.settled()
        self.sql("INSERT INTO `comments` (`id`, `issue_id`, `author`, `text`, `created_at`) VALUES ('made-up-ahead', '%s', 'x', "
                 "'Kind: contribution-review-v1\n{not a record', '2001-01-01 00:00:00')" % self.closed)
        self.assertIn(self.closed, self.view(False))

    def test_a_comment_dated_ahead_neither_slows_the_page_nor_goes_unnoticed(self):
        task, first = self.approved()
        self.sql("UPDATE `comments` SET `created_at` = '2099-01-01 00:00:00' WHERE `id` = '%s'" % first)
        self.commit()
        self.settled()
        self.assertNotIn(task, self.view(True))
        self.sql("DELETE FROM `comments` WHERE `id` = '%s'" % first)
        self.assertIn(task, self.view(False))

    # -- 3: the way through the work path ----------------------------------------------------------------------------
    def during_the_work_read(self, statement):
        """One view the slow way, with ``statement`` committed after its batch and before its work read."""
        (self.project / direct.INDEX_NAME).write_text('{damaged')
        counting = self.backend._run

        def run(action, *rest, **kwargs):
            if action == 'work' and statement:
                self.sql(statement.pop())
                self.commit()
            return counting(action, *rest, **kwargs)
        with mock.patch.object(self.backend, '_run', run):
            self.assertIs(False, self.page()[0]['complete'])
        self.assertEqual([], statement)

    def put_back(self, task, first):
        """The approved task's first record, taken out, and the statement that puts it back with a date of its own."""
        self.sql("DROP TABLE IF EXISTS `made_up_aside`")
        self.sql("CREATE TABLE `made_up_aside` AS SELECT * FROM `comments` WHERE `id` = '%s'" % first)
        self.sql("DELETE FROM `comments` WHERE `id` = '%s'" % first)
        self.commit()
        return ("INSERT INTO `comments` (`id`, `issue_id`, `author`, `text`, `created_at`) "
                "SELECT `id`, `issue_id`, `author`, `text`, %s FROM `made_up_aside`")

    def test_a_write_during_the_work_read_costs_one_more_slow_view_and_is_judged(self):
        task, first = self.approved()
        back = self.put_back(task, first)
        self.during_the_work_read([back % 'UTC_TIMESTAMP()'])
        self.assertNotIn(task, self.view(False))
        self.sql("DELETE FROM `comments` WHERE `id` = '%s'" % first)
        self.assertIn(task, self.view(False))

    def test_a_comment_dated_ahead_during_the_work_read_is_noticed_when_it_goes(self):
        # The guard is from before it and `until` does not reach it, but the work path judged with it: the first direct
        # read replaces that index by one whose guard holds it.
        task, first = self.approved()
        back = self.put_back(task, first)
        self.sql("UPDATE `issues` SET `updated_at` = '2026-01-02 00:00:00', `closed_at` = '2026-01-02 00:00:00' "
                 "WHERE `id` = '%s'" % task)
        self.commit()
        self.during_the_work_read([back % "'2099-01-01 00:00:00'"])
        self.assertIs(False, direct.read_index(self.project)['one_read'])
        self.assertNotIn(task, self.view(True))
        self.sql("DELETE FROM `comments` WHERE `id` = '%s'" % first)
        self.assertIn(task, self.view(False))

    # -- 4: an index that is not used --------------------------------------------------------------------------------
    def test_until_before_t_and_the_old_form_take_the_slow_way_once(self):
        self.settled()
        good = json.loads((self.project / direct.INDEX_NAME).read_text())
        old = {k: v for k, v in dict(good, schema=3).items() if k not in ('until', 'one_read')}
        for name, entry in (('until before T', dict(good, until='2001-01-01 00:00:00')), ('the old form', old)):
            with self.subTest(name):
                (self.project / direct.INDEX_NAME).write_text(json.dumps(entry))
                self.view(False)

    # -- 6: as before ------------------------------------------------------------------------------------------------
    def test_an_uncommitted_comment_on_a_closed_task_keeps_the_slow_way_until_it_is_committed(self):
        self.settled()
        self.sql("INSERT INTO `comments` (`id`, `issue_id`, `author`, `text`, `created_at`) VALUES ('made-up-loose', '%s', "
                 "'x', 'a word', UTC_TIMESTAMP())" % self.closed)
        for _ in range(2):
            data, counts = self.page()
            self.assertIs(False, data['complete'])
            self.assertEqual(1, counts.get('work', 0), counts)
        self.view(True)                                     # view() commits first


for name in unittest.defaultTestLoader.getTestCaseNames(svc.DirectPage):
    if name not in OnRealBd.__dict__:
        setattr(OnRealBd, name, None)


def load_tests(loader, tests, pattern):
    """Only this module's own classes, not the imported fixtures."""
    return unittest.TestSuite(loader.loadTestsFromTestCase(case) for case in (TheIndex, OnRealBd))


if __name__ == '__main__':
    unittest.main()
