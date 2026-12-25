"""kittrial-5bb.592 r5: the Agents page over the direct read, through the real service, endpoint and bd (server mode).

- The first read of a project has no index: it takes the work path, says complete:false, and builds the index.
- The next read is direct: no `work` endpoint call and ONE dolt process for the request (the budget), complete:true,
  and the same agents and attention as the work path gave.
- A guard that no longer matches (a label changed on a closed row: R3; a comment on a closed row dated before T: R4),
  or a damaged index, sends the project back to the work path for that read, VISIBLY (complete:false, PM e), and the
  index is rebuilt.
- PM a: a write inside the batch's READ ONLY transaction is refused and writes nothing.
"""
import json
import sys
import unittest
import unittest.mock
from collections import Counter
from pathlib import Path

KIT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(KIT), str(KIT / 'tests')]
import agent_page_direct as direct  # noqa: E402
import test_claim_held as held  # noqa: E402
import test_http_review_fixes as fixes  # noqa: E402
import test_bd_label_aliases as rb  # noqa: E402


@unittest.skipIf(rb.BD is None, 'no real bd binary (set ORCHESTRA_BD_BIN or put bd on PATH)')
class DirectPage(held.Members, fixes.Harness, rb.RealBdLabelAliasTests):
    def make_backend(self):
        return held.http_service.EndpointBackend(
            sys.executable, str(KIT / 'endpoint.py'), str(self.root), service=self.service)

    def setUp(self):
        fixes.Harness.setUp(self)
        admin = self.admin_token()
        made = self.request('POST', '/v1/projects', {'project_id': 'pp', 'name': 'PP'}, token=admin)
        self.assertIn(made.status, (200, 201, 409), made.data)
        self.members('pp')
        self.project = self.root / 'projects' / 'pp'
        (self.project / direct.INDEX_NAME).unlink(missing_ok=True)
        for n in range(3):
            agent = self.request('POST', '/v1/agents', {'name': 'parity-%d' % n, 'projects': ['pp']},
                                 token=self.tokens['alex'])
            self.assertEqual(201, agent.status, agent.data)
        self.new('open work for the page')
        closed = self.new('closed work for the page')
        self.assertEqual(0, self.bd('close', closed).returncode)
        self.closed = closed
        self.commit_exported()          # r10: no test inherits another's uncommitted tracker write
        self.counts = Counter()
        real_run, real_batch = self.backend._run, direct.run_batch

        def run(action, *rest, **kwargs):
            self.counts['work' if action == 'work' else 'other'] += 1
            return real_run(action, *rest, **kwargs)

        def batch(*args, **kwargs):
            self.counts['dolt'] += 1
            return real_batch(*args, **kwargs)
        self.backend._run = run
        direct.run_batch = batch
        self.addCleanup(setattr, direct, 'run_batch', real_batch)

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        try:
            rb.admin.provision_merge_slot(cls.root, 'pp')
        except BaseException:
            cls.tearDownClass()
            raise

    @classmethod
    def tearDownClass(cls):
        rb.RealBdLabelAliasTests.__dict__['_stop_server'].__func__(cls)
        rb.remove_scratch(cls._tmp)

    def page(self):
        self.counts.clear()
        got = self.request('GET', '/v1/agents?limit=20&unconfirmed=false', token=self.tokens['alex'])
        self.assertEqual(200, got.status, got.data)
        return got.data, dict(self.counts)

    @staticmethod
    def attention(data):
        # computed_at is the service clock at the read (http_service: now_iso(self.service._now())), not data.
        return {a['id']: {k: v for k, v in (a.get('attention') or {}).items() if k != 'computed_at'} for a in data['items']}

    def test_the_first_read_falls_back_and_builds_the_index_the_second_is_direct(self):
        # kittrial-5bb.596 r3 F2: an ABSENT index on a clean project is read in the first direct batch
        # (one dolt process, zero work processes, complete:true) and its index is built from that batch.
        first, first_counts = self.page()
        self.assertIs(True, first['complete'])
        self.assertEqual(0, first_counts.get('work', 0), first_counts)
        self.assertEqual(1, first_counts.get('dolt', 0), first_counts)
        self.assertIsNotNone(direct.read_index(self.project))
        second, second_counts = self.page()
        self.assertIs(True, second['complete'])
        self.assertEqual(0, second_counts.get('work', 0), second_counts)
        self.assertEqual(1, second_counts.get('dolt', 0), second_counts)
        self.assertEqual(self.attention(first), self.attention(second))

    def test_a_changed_label_on_a_closed_row_falls_back_visibly_then_reads_direct_again(self):
        self.page()
        self.assertIs(True, self.page()[0]['complete'])
        self.assertEqual(0, self.bd('label', 'add', self.closed, 'r5-guard').returncode)
        changed, counts = self.page()
        self.assertIs(False, changed['complete'])
        self.assertGreaterEqual(counts.get('work', 0), 1)
        again, counts = self.page()
        self.assertIs(True, again['complete'])
        self.assertEqual(0, counts.get('work', 0), counts)

    def test_a_damaged_index_falls_back_visibly(self):
        self.page()
        (self.project / direct.INDEX_NAME).write_text('{damaged')
        damaged, counts = self.page()
        self.assertIs(False, damaged['complete'])
        self.assertGreaterEqual(counts.get('work', 0), 1)
        self.assertIs(True, self.page()[0]['complete'])

    def test_a_direct_read_parses_the_authority_document_once(self):
        # The display names and the comment-contact check each read the live authority document (3 MB at the real
        # shape, 0.03 s a parse; 18 parses for ten projects). A direct read parses it once and hands that one state to
        # the light projection (kittrial-5bb.596 r3 F2: the spy is on the projection's call site, work.attention_queue).
        import endpoint
        import http_authority
        import work
        self.page()
        real_read, real_queue, real_execute = http_authority.read_state, work.attention_queue, endpoint.execute
        calls, given, executed = [], [], []

        def queue_spy(*args, **kwargs):
            given.append(kwargs.get('authority_state'))
            return real_queue(*args, **kwargs)

        def execute_spy(*args, **kwargs):
            executed.append(args)
            return real_execute(*args, **kwargs)
        with unittest.mock.patch.object(http_authority, 'read_state',
                                        side_effect=lambda *a, **k: calls.append(a) or real_read(*a, **k)), \
                unittest.mock.patch.object(work, 'attention_queue', side_effect=queue_spy), \
                unittest.mock.patch.object(endpoint, 'execute', side_effect=execute_spy):
            data, counts = self.page()
        self.assertIs(True, data['complete'])
        self.assertEqual(0, counts.get('work', 0), counts)
        self.assertLessEqual(len(calls), 1, calls)
        self.assertTrue(given)
        self.assertTrue(all(isinstance(state, dict) for state in given), given)
        self.assertEqual(1, len({id(state) for state in given}))
        self.assertEqual(1, len(executed), 'no second parse through endpoint.execute')

    def test_an_old_comment_edited_in_place_moves_the_guard(self):
        # r7 (codexrev 4): the comment guard counted ids only, so an in-place edit of an old comment on a closed task
        # left it unchanged and the warm queue could omit a task the full queue includes. The guard covers content now.
        noted = self.bd('comments', 'add', self.closed, 'An old comment on a closed task')
        self.assertEqual(0, noted.returncode, noted.stderr)
        self.page()
        self.assertIs(True, self.page()[0]['complete'])
        self.sql("UPDATE `comments` SET `text` = 'Kind: contribution-review-v1\n{edited in place' "
                 "WHERE `issue_id` = '%s'" % self.closed)
        self.commit()                   # r10: a committed change (the uncommitted case has its own test)
        edited, counts = self.page()
        self.assertIs(False, edited['complete'])
        self.assertGreaterEqual(counts.get('work', 0), 1)
        self.assertIs(True, self.page()[0]['complete'])

    def test_a_comment_moved_between_two_closed_issues_moves_the_guard(self):
        # r8 (codexrev 3): the comment guard covered content but not the issue a comment is on; moving the same
        # comment between two closed issues left it unchanged, and the warm page kept the first issue while a full
        # read had the second. The guard covers issue_id now; the page falls back visibly and rebuilds.
        other = self.new('another closed task')
        self.assertEqual(0, self.bd('close', other).returncode)
        noted = self.bd('comments', 'add', self.closed, 'Kind: contribution-review-v1\n{a record to move')
        self.assertEqual(0, noted.returncode, noted.stderr)
        self.page()
        self.assertIs(True, self.page()[0]['complete'])
        self.sql("UPDATE `comments` SET `issue_id` = '%s' WHERE `issue_id` = '%s'" % (other, self.closed))
        self.commit()                   # r10: a committed change (the uncommitted case has its own test)
        moved, counts = self.page()
        self.assertIs(False, moved['complete'])
        self.assertGreaterEqual(counts.get('work', 0), 1)
        self.assertIs(True, self.page()[0]['complete'])

    def sql(self, statement):
        done = self.bd('sql', statement)
        self.assertEqual(0, done.returncode, done.stderr)
        return done.stdout

    def test_a_write_inside_the_direct_reads_transaction_is_refused(self):
        # PM a: admin.sql connects as dolt root, so the READ ONLY transaction is the only write guard. A batch that
        # writes inside it fails as a whole (the fixed DirectReadFailed) and writes nothing.
        database = self.backend._project_database('pp')
        sql = ("START TRANSACTION READ ONLY;\n"
               "INSERT INTO `%s`.`labels` (`issue_id`, `label`) VALUES ('%s', 'r5-write');\nCOMMIT;\n" % (database, self.closed))
        with self.assertRaises(direct.DirectReadFailed):
            direct.run_batch(self.root, sql)
        self.assertNotIn('r5-write', self.sql("SELECT `label` FROM `labels` WHERE `label` = 'r5-write'"))
        # and every batch the page builds opens that transaction first
        built = direct.build_batch([('pp', database)], {'pp': {'t': '2026-01-01 00:00:00', 'closed_open': []}})
        self.assertTrue(built.startswith('START TRANSACTION READ ONLY;\n'), built[:80])

    def test_a_comment_on_a_closed_row_dated_before_t_is_caught_by_the_guard(self):
        # R4: R1 finds a comment on a closed row by created_at >= T. A comment whose created_at is earlier than T
        # (a writer's clock behind the database's, or a row written directly) is not found that way; the guard over the
        # closed rows' comments (count and BIT_XOR(CRC32(id))) must catch it, and the page falls back visibly.
        self.page()
        self.assertIs(True, self.page()[0]['complete'])
        self.sql("INSERT INTO `comments` (`id`, `issue_id`, `author`, `text`, `created_at`) VALUES "
                 "('r5-backdated', '%s', 'seed', 'Kind: contribution-review-v1\n{not a record', '2001-01-01 00:00:00')"
                 % self.closed)
        self.commit()                   # r10: a committed change (the uncommitted case has its own test)
        changed, counts = self.page()
        self.assertIs(False, changed['complete'])
        self.assertGreaterEqual(counts.get('work', 0), 1)
        self.assertIs(True, self.page()[0]['complete'])


    # -- kittrial-5bb.592 r10 (GLM 5.4 on r9, fallback-from-fresh-export) ------------------------------------------
    def full_page(self):
        """The full (work path) page (kittrial-5bb.596 r3 F2: force the work path; the index is not removed)."""
        with unittest.mock.patch.object(self.backend, 'agent_page_direct', create=True, return_value={}):
            data, counts = self.page()
        self.assertGreaterEqual(counts.get('work', 0), 1, counts)
        return data

    def commit(self):
        self.sql("CALL DOLT_COMMIT('-Am', 'r10: commit the working set')")

    def commit_exported(self):
        dirty = self.sql("SELECT `table_name` FROM `dolt_status`").split()
        if any(table in dirty for table in direct.EXPORTED_TABLES):
            self.commit()

    def uncommitted_change_then_commit(self, change):
        self.page()
        self.assertIs(True, self.page()[0]['complete'])
        change()                                        # bd sql: in the working set, NOT committed
        tripped, counts = self.page()
        self.assertIs(False, tripped['complete'])
        self.assertGreaterEqual(counts.get('work', 0), 1, counts)
        # The fallback read the HEAD-keyed export (the old rows); its index must not certify them against the live
        # guard: the next page falls back again, visibly, instead of saying complete:true.
        again, counts = self.page()
        self.assertIs(False, again['complete'])
        self.assertGreaterEqual(counts.get('work', 0), 1, counts)
        self.commit()
        self.page()                                     # the export catches up; the index is rebuilt from it
        warm, counts = self.page()
        self.assertIs(True, warm['complete'])
        self.assertEqual(0, counts.get('work', 0), counts)
        full = self.full_page()
        self.assertEqual(self.attention(full), self.attention(warm))
        return warm

    def test_an_uncommitted_comment_move_is_not_certified_from_the_cached_export(self):
        # GLM's repro: a malformed review record (which keeps a closed row, as 'error') moved by an uncommitted write
        # from one closed task to another; both are this agent's. Content is pinned, not only complete.
        agent = sorted(item['id'] for item in self.page()[0]['items'])[0]
        other = self.new('the moved-to closed task')
        for task in (self.closed, other):
            self.assertEqual(0, self.bd('update', task, '--assignee', agent).returncode)
        self.assertEqual(0, self.bd('close', other).returncode)
        self.commit_exported()
        noted = self.bd('comments', 'add', self.closed, 'Kind: contribution-review-v1\n{a record to move')
        self.assertEqual(0, noted.returncode, noted.stderr)
        warm = self.uncommitted_change_then_commit(lambda: self.sql(
            "UPDATE `comments` SET `issue_id` = '%s' WHERE `issue_id` = '%s'" % (other, self.closed)))
        self.assertIn(other, self.sql("SELECT `issue_id` FROM `comments` WHERE `text` LIKE '%a record to move%'"))
        card = self.attention(warm)[agent]
        self.assertEqual(('error', 1, 1), (card['state'], card['counts']['claimed'], card['counts']['review_errors']), card)

    def test_an_uncommitted_backdated_comment_is_not_certified_from_the_cached_export(self):
        self.uncommitted_change_then_commit(lambda: self.sql(
            "INSERT INTO `comments` (`id`, `issue_id`, `author`, `text`, `created_at`) VALUES "
            "('r10-backdated', '%s', 'seed', 'Kind: contribution-review-v1\n{not a record', '2001-01-01 00:00:00')"
            % self.closed))

    def test_a_clean_working_set_still_reads_direct(self):
        # The working-set check must not cost the warm path: after a committed change the page is direct again.
        self.page()
        warm, counts = self.page()
        self.assertIs(True, warm['complete'])
        self.assertEqual(1, counts.get('dolt', 0), counts)
        # bd commits its tracker writes; its own `config` table may stay uncommitted, and is not exported.
        dirty = self.sql("SELECT `table_name` FROM `dolt_status`")
        for table in direct.EXPORTED_TABLES:
            self.assertNotIn(table, dirty.split())


for name in unittest.defaultTestLoader.getTestCaseNames(rb.RealBdLabelAliasTests):
    if name not in DirectPage.__dict__:
        setattr(DirectPage, name, None)


if __name__ == '__main__':
    unittest.main()
