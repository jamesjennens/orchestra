"""kittrial-c3rh: the agents page's one read gets the other side's status of each dependency without a join.

As a LEFT JOIN inside the correlated subquery the status made dolt read `issues` again for every row, so the read of a
large project never ended within its limit and every view of the page took the slow path, unseen.

- On a REAL bd: both forms give the same rows on a made-up project with epics, links of each kind, closed tasks and
  targets that are no issue here. It is large enough to show the cost, and small enough that the old form still ends.
- The old form is kept here as text, for that comparison only.
- A read that fails says so in one line of the service's log, with no project and no database text in it.
"""
import contextlib
import io
import json
import re
import sys
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import agent_page_direct as direct  # noqa: E402
import tests.test_coordinator_rules_endpoint as rules  # noqa: E402

NEW_STATUS = "(SELECT o.`status` FROM `{db}`.`issues` o WHERE o.`id` = x.`depends_on_issue_id`)"
NEW_FROM = "FROM `{db}`.`dependencies` x WHERE x.`issue_id` = i.`id`)"
OLD_FROM = ("FROM `{db}`.`dependencies` x LEFT JOIN `{db}`.`issues` o ON o.`id` = x.`depends_on_issue_id` "
            "WHERE x.`issue_id` = i.`id`)")
COLD = {'t': '1970-01-01 00:00:00', 'closed_open': []}


def with_the_join(batch, db):
    """The batch as it was before kittrial-c3rh."""
    for new, old in ((NEW_STATUS, 'o.`status`'), (NEW_FROM, OLD_FROM)):
        new, old = new.format(db=db), old.format(db=db)
        assert batch.count(new) == 1, (batch.count(new), new)
        batch = batch.replace(new, old)
    return batch


class TheText(unittest.TestCase):
    def test_the_dependencies_of_a_row_are_read_without_a_join(self):
        rows = direct._project_queries('alpha', 'alpha_db', COLD)[0]
        dependencies = re.search(r"'_deps', (.*?), '_comments', ", rows).group(1)
        self.assertIn('depends_on_status', dependencies)
        self.assertNotIn('JOIN', dependencies)
        self.assertEqual(rows.count('('), rows.count(')'))


@unittest.skipIf(rules.fixture.endpoint is None, 'endpoint imports fcntl (POSIX-only)')
@unittest.skipIf(rules.fixture.BD is None, 'no real bd binary (set ORCHESTRA_BD_BIN or put bd on PATH)')
class SameAnswer(rules.RulesHelpers, unittest.TestCase):
    TASKS = 1500

    def setUp(self):
        super().setUp()
        import admin
        self.db = admin.project_metadata_document(self.root, 'pp')['dolt_database']
        self.made_up_project()

    def sql(self, text):
        import admin
        return admin.sql(self.root, 'USE `%s`; %s' % (self.db, text), timeout=120)

    def insert(self, table, columns, values):
        for at in range(0, len(values), 500):
            self.sql('INSERT INTO `%s` (%s) VALUES %s;' % (
                table, ', '.join('`%s`' % c for c in columns), ', '.join('(%s)' % v for v in values[at:at + 500])))

    def made_up_project(self):
        """Every 50th is an epic, two of three are closed; the links go to open, closed and to no issue of this project."""
        name = 'pp-c3rh{:05d}'.format
        issues, links = [], []
        for n in range(self.TASKS):
            closed = n % 3 != 0
            issues.append("'%s', 'made up %d', '', '', '', '', '%s', 2, '%s', '2026-12-01 10:00:00', '2026-12-02 10:00:00', %s" % (
                name(n), n, 'closed' if closed else ('blocked' if n % 7 == 0 else 'open'), 'epic' if n % 50 == 0 else 'task',
                "'2026-12-02 10:00:00'" if closed else 'NULL'))
            targets = []
            if n % 50:
                targets.append(('parent-child', 'issue', name(n - n % 50)))
            if n % 4 == 0 and n + 1 < self.TASKS:
                targets.append(('blocks', 'issue', name(n + 1)))
            if n % 10 == 3 and n + 9 < self.TASKS:
                targets.append(('related', 'issue', name(n + 9)))
            if n % 25 == 7:
                targets.append(('blocks', 'external', 'external:other:part-%d' % n))
            if n % 40 == 11:
                targets.append(('discovered-from', 'wisp', 'pp-wisp-%d' % n))
            for kind, side, target in targets:
                links.append("'%s', '%s', '%s', '2026-12-01 10:00:00', 'maker', %s" % (
                    '00000000-0000-4000-8000-%012d' % len(links), name(n), kind,
                    ', '.join("'%s'" % target if side == s else 'NULL' for s in ('issue', 'wisp', 'external'))))
        self.insert('issues', ('id', 'title', 'description', 'design', 'acceptance_criteria', 'notes', 'status', 'priority',
                               'issue_type', 'created_at', 'updated_at', 'closed_at'), issues)
        self.insert('dependencies', ('id', 'issue_id', 'type', 'created_at', 'created_by', 'depends_on_issue_id',
                                     'depends_on_wisp_id', 'depends_on_external'), links)

    def read(self, sql):
        started = time.monotonic()
        answer = direct.run_batch(self.root, sql, timeout=300)
        spent = time.monotonic() - started
        rows = {}
        for row in answer['pp/rows']:
            for key in ('_labels', '_deps', '_comments'):       # an aggregate has no order of its own
                row[key] = sorted(row[key] or [], key=lambda v: json.dumps(v, sort_keys=True))
            rows[row['id']] = row
        self.assertEqual(len(answer['pp/rows']), len(rows))
        return rows, spent, answer['pp/guard']

    def test_both_forms_give_the_same_rows_and_only_the_join_is_slow(self):
        for name, entry in (('all rows', COLD), ('open rows', {'t': '2027-01-01 00:00:00', 'closed_open': []})):
            with self.subTest(name):
                now = direct.build_batch([('pp', self.db)], {'pp': entry})
                rows, spent, guard = self.read(now)
                old_rows, old_spent, old_guard = self.read(with_the_join(now, self.db))
                self.assertEqual(old_rows, rows)
                self.assertEqual(old_guard, guard)
                if entry is COLD:
                    self.assertGreaterEqual(len(rows), self.TASKS)
                    seen = {(d['type'], d.get('depends_on_status')) for r in rows.values() for d in r['_deps']}
                    for pair in (('parent-child', 'open'), ('parent-child', 'closed'), ('blocks', 'closed'), ('blocks', 'open'),
                                 ('related', 'open'), ('blocks', None), ('discovered-from', None)):
                        self.assertIn(pair, seen)
                    # Not a time limit: the two are measured one after the other on the same machine.
                    self.assertLess(spent * 2, old_spent, 'the read costs as much as with the join again')


@unittest.skipUnless(sys.platform.startswith('linux'), 'the direct read is Linux-only')
class TheLogLine(unittest.TestCase):
    def said(self, call, failure):
        import http_service
        backend = SimpleNamespace(root='/nowhere-c3rh', _direct_candidates=lambda ids: {
            'secretproject': (Path('/nowhere-c3rh/projects/secretproject'), 'secret_db', {'operators': 'a', 'standards': 'b'})},
            _direct_read_failed=getattr(http_service.EndpointBackend, '_direct_read_failed', None))
        log = io.StringIO()
        with patch.object(direct, 'run_batch', **failure), patch.object(direct, 'enabled', return_value=True), \
                contextlib.redirect_stderr(log):
            got = getattr(http_service.EndpointBackend, call)(backend, ['secretproject'])
        return got, log.getvalue()

    def test_a_failed_read_says_one_line_without_names(self):
        for call, answer in (('agent_page_direct', {'secretproject': None}), ('agent_page_prepare', {})):
            for failure in ({'side_effect': direct.DirectReadFailed()}, {'return_value': {}}):
                with self.subTest(call=call, failure=failure):
                    got, log = self.said(call, failure)
                    self.assertEqual(answer, got)
                    self.assertRegex(log, r'\Aagents page: the direct read failed after \d+\.\d s \(limit \d+ s\); '
                                          r'every project takes the slower path\n\Z')
                    self.assertNotIn('secret', log)

    def test_a_read_that_answers_says_nothing(self):
        clock = {'_/clock': [{'t': '2026-12-04 17:00:00.000000'}]}
        for call in ('agent_page_direct', 'agent_page_prepare'):
            with self.subTest(call=call):
                self.assertEqual('', self.said(call, {'return_value': clock})[1])


if __name__ == '__main__':
    unittest.main()
