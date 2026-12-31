"""kittrial-5bb.592 r10: GLM 5.4's REQUEST CHANGES on r9 (2026-12-05 11:34Z), the pure parts.

fallback-from-fresh-export (MUST): the fallback answers from the HEAD-keyed export cache, so when the tracker's working
  set has UNCOMMITTED changes the rows it read are older than the guard the batch read. Every batch therefore reads,
  per project, how many of the exported tables are uncommitted ('<p>/dirty'), and a project whose working set is dirty
  (or whose answer is missing or malformed) is NOT prepared for an index rebuild: its index keeps the old guard and the
  page keeps saying complete:false until a commit lets the cache catch up.
fix-and-pin-content (SHOULDs): each comment carries an 'author' key (null allowed, absent refused); the dependents
  count refuses True, '3' and 1.5.
"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import agent_page_direct as direct  # noqa: E402

ROW = {'id': 'alpha-1', 'title': 't', 'status': 'closed', 'priority': 2, 'issue_type': 'task',
       'created_at': '2026-12-04 10:00:00.000000', 'updated_at': '2026-12-04 10:00:00.000000',
       '_labels': None, '_deps': None, '_comments': None, '_blocking_dependents': 0}
COMMENT = {'id': 'c-1', 'issue_id': 'alpha-1', 'author': 'a', 'text': 't', 'created_at': '2026-12-04 10:00:00.000000'}


def rows(row):
    return direct.export_rows({'alpha/rows': [row]}, 'alpha')


class WorkingSet(unittest.TestCase):
    def test_every_batch_reads_each_projects_uncommitted_tables(self):
        index = {'alpha': {'t': '2026-12-04 10:00:00', 'closed_open': []}}
        for sql in (direct.build_batch([('alpha', 'alpha')], index, guard_only=[('beta', 'beta')]),
                    direct.build_guard_batch([('alpha', 'alpha'), ('beta', 'beta')])):
            for pid in ('alpha', 'beta'):
                with self.subTest(pid=pid):
                    self.assertIn("'%s/dirty'" % pid, sql)
                    self.assertIn('`%s`.`dolt_status`' % pid, sql)
            self.assertTrue(sql.startswith('START TRANSACTION READ ONLY;\n'))
            for table in direct.EXPORTED_TABLES:
                self.assertIn("'%s'" % table, sql)
        self.assertEqual(('issues', 'comments', 'labels', 'dependencies'), direct.EXPORTED_TABLES)

    def test_only_a_clean_answer_is_clean(self):
        self.assertTrue(direct.working_set_clean({'alpha/dirty': [{'n': 0}]}, 'alpha'))
        for answer in ({'alpha/dirty': [{'n': 1}]}, {'alpha/dirty': [{'n': 3}]}, {}, {'alpha/dirty': None},
                       {'alpha/dirty': []}, {'alpha/dirty': [{}]}, {'alpha/dirty': [{'n': '0'}]},
                       {'alpha/dirty': [{'n': False}]}, {'alpha/dirty': [{'n': 0}, {'n': 0}]}, {'beta/dirty': [{'n': 0}]}):
            with self.subTest(answer=answer):
                self.assertFalse(direct.working_set_clean(answer, 'alpha'))


class Shoulds(unittest.TestCase):
    def test_a_comment_must_carry_its_author_key(self):
        self.assertEqual(1, len(rows(dict(ROW, _comments=[dict(COMMENT, author=None)]))[0]['comments']))
        with self.assertRaises(ValueError):
            rows(dict(ROW, _comments=[{k: v for k, v in COMMENT.items() if k != 'author'}]))

    def test_the_dependents_count_is_an_integer(self):
        result = rows(dict(ROW, _blocking_dependents=3))
        self.assertEqual(['alpha-1'], [r['id'] for r in result])
        self.assertEqual(3, result[0]['dependent_count'])
        for bad in (None, -1, True, False, '3', 1.5, []):
            with self.subTest(dependents=bad), self.assertRaises(ValueError):
                rows(dict(ROW, _blocking_dependents=bad))


if __name__ == '__main__':
    unittest.main()
