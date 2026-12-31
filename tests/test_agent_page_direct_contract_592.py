"""kittrial-5bb.592 r5: the schema contract (PM c), pinned to the bd and dolt versions, on a REAL bd in server mode.

The direct read reads bd's tables itself and assembles rows in `bd export --all`'s shape. That holds for the versions
measured, and only for them:
- bd 1.2.2 and dolt 2.2.0 (the kit's pinned build). Another version fails HERE first: re-measure, then move the pin.
- Every column the read names exists; every `issues` column is either read or deliberately left out (a column bd adds
  fails here until it is judged).
- Every row the read assembles equals that row in `bd export --all`, field for field (labels, a dependency on a CLOSED
  blocker, comments, a closed row, the integer flags bd leaves out at 0), but for one deliberate addition: each
  dependency's `depends_on_status`, which must be the other row's exported status.
"""
import json
import subprocess
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import tests.test_coordinator_rules_endpoint as rules  # noqa: E402
import agent_page_direct as direct  # noqa: E402

BD_VERSION = 'bd version 1.2.2 '
DOLT_VERSION = 'dolt version 2.2.0'
#: `issues` columns the read leaves out on purpose: bd export does not write them.
ISSUES_LEFT_OUT = {'content_hash', 'is_blocked'}


def comparable(row):
    """The row as JSON, its dependencies in one order (as tests/test_export_contract.py compares them)."""
    if 'dependencies' in row:
        row = dict(row, dependencies=sorted(row['dependencies'], key=lambda d: json.dumps(d, sort_keys=True)))
    return json.dumps(row, sort_keys=True)


@unittest.skipIf(rules.fixture.endpoint is None, 'endpoint imports fcntl (POSIX-only)')
@unittest.skipIf(rules.fixture.BD is None, 'no real bd binary (set ORCHESTRA_BD_BIN or put bd on PATH)')
class Contract(rules.RulesHelpers, unittest.TestCase):
    def database(self):
        import admin
        return admin.project_metadata_document(self.root, 'pp')['dolt_database']

    def test_the_versions_are_the_measured_ones(self):
        bd = subprocess.run([str(rules.fixture.BD), 'version'], capture_output=True, text=True, timeout=60)
        dolt = subprocess.run([str(self.root / 'bin' / 'dolt'), 'version'], capture_output=True, text=True, timeout=60)
        self.assertTrue(bd.stdout.startswith(BD_VERSION), 'bd is not the measured version: re-measure the contract, '
                                                          'then move the pin: %r' % bd.stdout[:80])
        self.assertTrue(dolt.stdout.startswith(DOLT_VERSION), 'dolt is not the measured version: re-measure the '
                                                              'contract, then move the pin: %r' % dolt.stdout[:80])

    def test_every_column_read_exists_and_every_issues_column_is_judged(self):
        db = self.database()
        answer = direct.run_batch(self.root, (
            "START TRANSACTION READ ONLY;\n"
            "SELECT 'x/cols' AS q, JSON_ARRAYAGG(JSON_OBJECT('t', `table_name`, 'c', `column_name`)) AS j "
            "FROM information_schema.`columns` WHERE `table_schema` = '%s';\nCOMMIT;\n") % db)
        columns = {}
        for row in answer['x/cols']:
            columns.setdefault(row['t'], set()).add(row['c'])
        for table, read in (('issues', direct.ISSUE_COLUMNS), ('comments', direct.COMMENT_COLUMNS),
                            ('dependencies', direct.DEPENDENCY_COLUMNS), ('labels', direct.LABEL_COLUMNS)):
            with self.subTest(table=table):
                self.assertEqual(set(), set(read) - columns.get(table, set()))
        self.assertEqual(set(), columns['issues'] - set(direct.ISSUE_COLUMNS) - ISSUES_LEFT_OUT,
                         'bd has issues columns this read does not judge')

    def test_every_assembled_row_equals_bd_export(self):
        self.deployment(review_workflow_writes=True)
        first = self.task('Contract open, labelled')
        self.assertEqual(0, self.r.bd('label', 'add', first, 'contract-label').returncode)
        blocker = self.task('Contract blocker')
        blocked = self.task('Contract blocked on a closed blocker', assignee='worker')
        self.assertEqual(0, self.r.bd('dep', 'add', blocked, blocker).returncode)
        self.assertEqual(0, self.r.bd('close', blocker).returncode)
        # A-KS34-01: two more blockers, so the order of the dependencies is something a list comparison could see.
        for title in ('Contract second blocker', 'Contract third blocker'):
            self.assertEqual(0, self.r.bd('dep', 'add', blocked, self.task(title)).returncode)
        self.assertEqual(0, self.r.bd('comments', 'add', blocked, 'A plain comment').returncode)
        self.contribute(blocked, 'worker')                    # a kit record comment, and its event row if any
        db = self.database()
        # T at the epoch: every closed row is re-judged, so the read holds every row and the comparison is total.
        answer = direct.run_batch(self.root, direct.build_batch([('pp', db)], {'pp': {'t': '1970-01-01 00:00:00',
                                                                                     'closed_open': []}}))
        assembled = {r['id']: r for r in direct.export_rows(answer, 'pp')}
        exported = {r['id']: r for r in self.rows() if r.get('_type', 'issue') == 'issue'}
        self.assertEqual(sorted(exported), sorted(assembled))
        # The ONE deliberate addition: each dependency carries its other end's status (`depends_on_status`, which
        # work.dependency_ref already reads, .293 rev4b), because a closed blocker is not among the rows read. It must
        # be that row's status as exported; without it, the row is bd export's.
        carried = 0
        for row in assembled.values():
            for dep in row.get('dependencies') or []:
                status = dep.pop('depends_on_status', None)
                other = exported.get(dep.get('depends_on_id'))
                self.assertEqual(other.get('status') if other else None, status, dep)
                carried += status is not None
        self.assertGreaterEqual(carried, 1)
        self.assertEqual(3, len(assembled[blocked]['dependencies']))
        # Rule 23: the order of `dependencies` is not promised, so it is taken out before the rows are compared.
        for iid in sorted(exported):
            with self.subTest(row=iid):
                self.assertEqual(comparable(exported[iid]), comparable(assembled[iid]))
        self.assertIn('contract-label', assembled[first].get('labels') or [])
        self.assertTrue(assembled[blocked].get('comments'))


if __name__ == '__main__':
    unittest.main()
