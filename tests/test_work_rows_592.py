"""kittrial-5bb.592 r5: `work` over rows the caller already holds (the direct read's), by the SAME code.

`work.execute(..., rows=ROWS)` skips only the export read: classify, host_snapshot and queue run as they do over
`bd export --all`. Given the same rows it answers exactly what the export path answers, it asks `run` for no export,
and it never touches the export cache (so a partial set can never be cached as the project's export).
"""
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import work  # noqa: E402


def task(n, status='open', assignee=None, labels=None, extra=None):
    row = {'_type': 'issue', 'id': 'alpha-s%05d' % n, 'title': 'task %d' % n, 'status': status, 'priority': 2,
           'issue_type': 'task', 'created_at': '2026-10-01T10:00:00Z', 'created_by': 'seed',
           'updated_at': '2026-10-01T10:00:00Z', 'dependency_count': 0, 'dependent_count': 0, 'comment_count': 0}
    if assignee:
        row['assignee'] = assignee
    if labels:
        row['labels'] = labels
    row.update(extra or {})
    return row


ROWS = [task(1), task(2, 'in_progress', 'session-a'), task(3, 'blocked'), task(4, 'closed'),
        task(5, extra={'dependencies': [{'issue_id': 'alpha-s00005', 'depends_on_id': 'alpha-s00004', 'type': 'blocks',
                                         'created_at': '2026-10-01T10:00:00Z', 'created_by': 'seed', 'metadata': '{}'}],
                       'dependency_count': 1})]


class RowsGiven(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.project = Path(self.tmp.name) / 'projects' / 'alpha'
        self.project.mkdir(parents=True)
        self.asked = []

    def run_export(self, argv):
        self.asked.append(list(argv))
        if argv[:2] == ['export', '--all']:
            return '\n'.join(json.dumps(r) for r in ROWS) + '\n'
        raise AssertionError('unexpected native call %r' % (argv,))

    def refuse(self, argv):
        self.asked.append(list(argv))
        raise AssertionError('no native call is expected when rows are given: %r' % (argv,))

    def test_the_same_rows_give_the_same_answer_with_no_export_read(self):
        args = ['--limit', '100', '--offset', '0', '--json']
        exported = work.execute(self.project, 'http/read', 'work', list(args), {}, self.run_export)
        self.assertEqual([['export', '--all']], self.asked)
        self.asked.clear()
        given = work.execute(self.project, 'http/read', 'work', list(args), {}, self.refuse,
                             rows=[dict(r) for r in ROWS])
        self.assertEqual([], self.asked)
        self.assertEqual(json.dumps(exported, sort_keys=True), json.dumps(given, sort_keys=True))

    def test_rows_given_never_reach_the_export_cache(self):
        import read_cache
        calls = []
        real = read_cache.cached_export_rows
        read_cache.cached_export_rows = lambda *a, **k: calls.append(a) or real(*a, **k)
        try:
            work.execute(self.project, 'http/read', 'work', ['--limit', '100', '--offset', '0', '--json'], {}, self.refuse,
                         rows=[dict(r) for r in ROWS])
        finally:
            read_cache.cached_export_rows = real
        self.assertEqual([], calls)


if __name__ == '__main__':
    unittest.main()
