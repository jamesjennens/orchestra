"""The generation-keyed export cache on a real tracker (kittrial-5bb.339).

A real bd in server mode: the work read populates the cache, the second read is
served from it, a native write moves the generation and the next read sees the
write (the correctness the task demands), and the cache files are mode 0600.
"""
import json
import os
import stat
import sys
import time
import unittest
from pathlib import Path

KIT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(KIT), str(KIT / 'tests')]
import test_bd_label_aliases as fixture


@unittest.skipIf(fixture.endpoint is None, 'POSIX endpoint imports unavailable')
@unittest.skipIf(fixture.BD is None, 'no real bd binary (set ORCHESTRA_BD_BIN or put bd on PATH)')
class ReadCacheRealBdTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.runtime = type('ReadCacheRuntime', (fixture.RealBdLabelAliasTests,), {})
        cls.runtime.setUpClass()

    @classmethod
    def tearDownClass(cls):
        cls.runtime.tearDownClass()

    def setUp(self):
        self.fixture = self.runtime(methodName='runTest')
        self.root = self.fixture.root
        self.project = self.fixture.project

    def work_read(self):
        """One endpoint work read, with the EXPORT RUNS counted.

        The export is counted where it happens - the ``run`` callable the read
        hands the cache is wrapped, and only an ``export`` argv counts. (The raw
        form of kittrial-5bb.346 r2 also feeds ``loads_rows`` on a SERVED read -
        the cached payload is parsed with it - so counting parser calls stopped
        distinguishing a miss from a hit.)
        """
        import endpoint
        import read_cache
        from unittest import mock
        real_cache = read_cache.cached_export_rows
        counts = {'exports': 0}

        def counting_cache(root, path, run, name=None):
            def counting_run(argv):
                if argv[:1] == ['export']:
                    counts['exports'] += 1
                return run(argv)
            return real_cache(root, path, counting_run, name)

        with mock.patch.object(read_cache, 'cached_export_rows', counting_cache):
            answer = endpoint.execute(self.root, {'project': 'pp', 'actor': 'op',
                                                  'action': 'work',
                                                  'args': ['--limit', '20', '--json']})
        return answer, counts

    def stored_header(self):
        import read_cache
        stored = self.project / read_cache.CACHE_DIR / read_cache.FILE_NAME
        header, _, _ = stored.read_bytes().partition(b'\n')
        return json.loads(header)

    def test_the_second_read_is_served_and_a_write_is_visible(self):
        import read_cache
        made = self.fixture.bd('create', 'cache probe task', '--json')
        task = json.loads(made.stdout)['id']
        cache = self.project / read_cache.CACHE_DIR

        # First read: exports and populates the cache.
        answer, exports = self.work_read()
        self.assertEqual(answer['returncode'], 0, answer)
        self.assertEqual(exports['exports'], 1)
        stored_file = cache / read_cache.FILE_NAME
        self.assertTrue(stored_file.is_file())
        if os.name != 'nt':                               # review B3: POSIX file modes
            self.assertEqual(stat.S_IMODE(stored_file.stat().st_mode), 0o600)
        header = self.stored_header()
        self.assertEqual(header['format'], read_cache.FORMAT)
        key_after_first = header['key']

        # Second read with no write between: served from the cache, no export.
        answer, exports = self.work_read()
        self.assertEqual(exports['exports'], 0)
        page = json.loads(answer['stdout'])
        self.assertIn(task, [item['task'] for item in page['items']])
        self.assertEqual(self.stored_header()['key'], key_after_first)

        # A native write that the WORK ANSWER itself shows: the task's title changes,
        # so a stale cache would answer with the old one (review S4: assert on the
        # answer, not on a side export).
        written = self.fixture.bd('update', task, '--title=Write probe kittrial-5bb.339',
                                  '--json')
        self.assertEqual(written.returncode, 0, written.stderr)
        answer, exports = self.work_read()
        self.assertEqual(exports['exports'], 1)            # the cache missed
        page = json.loads(answer['stdout'])
        item = next(entry for entry in page['items'] if entry['task'] == task)
        self.assertEqual(item['title'], 'Write probe kittrial-5bb.339')
        key_after_write = self.stored_header()['key']
        self.assertNotEqual(key_after_write, key_after_first)
        # And the read after THAT is cached again, still answering the new title.
        answer, exports = self.work_read()
        self.assertEqual(exports['exports'], 0)
        page = json.loads(answer['stdout'])
        item = next(entry for entry in page['items'] if entry['task'] == task)
        self.assertEqual(item['title'], 'Write probe kittrial-5bb.339')

    def test_dirty_working_set_export_cached_under_head_persists_after_undo_until_commit(self):
        """kittrial-5bb.667 item 4 (.592 GLM SHOULD): pin the documented HEAD-only cache limit.

        read_cache.py keys only on SELECT HASHOF('HEAD') while `bd export` reads the working set.
        When a cache miss happens while an uncommitted SQL edit is in the working set, that dirty
        export is cached under HEAD's key. Undoing the uncommitted edit without a commit (e.g.
        DOLT_RESET('--hard')) leaves HEAD unchanged, so read_cache STILL serves the cached dirty
        export until a subsequent commit moves HEAD. Avoiding this requires a product fix in
        read_cache.py (checking dolt_status before reading/writing the HEAD-keyed cache).
        """
        import read_cache
        made = self.fixture.bd('create', 'Clean committed title kittrial-5bb.667', '--json')
        self.assertEqual(made.returncode, 0, made.stderr)
        task = json.loads(made.stdout)['id']
        stored_file = self.project / read_cache.CACHE_DIR / read_cache.FILE_NAME
        stored_file.unlink(missing_ok=True)
        head_before = read_cache.project_generation(self.root, 'pp')
        self.assertIsNotNone(head_before)

        # Uncommitted direct SQL edit on the exported `issues` table (no DOLT_COMMIT).
        dirty_title = 'Uncommitted dirty title kittrial-5bb.667'
        dirty = self.fixture.bd('sql', "UPDATE `issues` SET `title` = '%s' WHERE `id` = '%s'"
                                % (dirty_title, task))
        self.assertEqual(dirty.returncode, 0, dirty.stderr)
        self.assertEqual(head_before, read_cache.project_generation(self.root, 'pp'))
        status_dirty = self.fixture.bd('sql', 'SELECT `table_name` FROM `dolt_status`')
        self.assertIn('issues', status_dirty.stdout.split())

        # Cache miss while dirty populates .read-cache/export.json with the dirty working set under HEAD.
        answer, exports = self.work_read()
        self.assertEqual(answer['returncode'], 0, answer)
        self.assertEqual(exports['exports'], 1)
        self.assertEqual(self.stored_header()['key'], head_before)
        page = json.loads(answer['stdout'])
        item = next(entry for entry in page['items'] if entry['task'] == task)
        self.assertEqual(item['title'], dirty_title)

        # Undo the uncommitted edit on `issues` WITHOUT a commit (preserving bd's uncommitted `config`
        # table): working set is clean for exported tables, HEAD is unchanged.
        undone = self.fixture.bd('sql', "CALL DOLT_CHECKOUT('issues')")
        self.assertEqual(undone.returncode, 0, undone.stderr)
        self.assertEqual(head_before, read_cache.project_generation(self.root, 'pp'))
        status_clean = self.fixture.bd('sql', 'SELECT `table_name` FROM `dolt_status`')
        self.assertNotIn('issues', status_clean.stdout.split())
        fresh = self.fixture.bd('export', '--all')
        self.assertEqual(fresh.returncode, 0, fresh.stderr)
        self.assertIn('Clean committed title kittrial-5bb.667', fresh.stdout)
        self.assertNotIn(dirty_title, fresh.stdout)

        # Documented limit today (read_cache.py:39-45): HEAD did not move, so read_cache serves the
        # dirty export cached under HEAD without running `bd export` (needs a product fix in read_cache.py).
        after_undo, exports = self.work_read()
        self.assertEqual(after_undo['returncode'], 0, after_undo)
        self.assertEqual(exports['exports'], 0)
        page = json.loads(after_undo['stdout'])
        item = next(entry for entry in page['items'] if entry['task'] == task)
        self.assertEqual(item['title'], dirty_title)

        # Once a real commit moves HEAD, the cache misses and serves the clean committed title again.
        other = self.fixture.bd('create', 'Commit trigger kittrial-5bb.667', '--json')
        self.assertEqual(other.returncode, 0, other.stderr)
        self.assertNotEqual(head_before, read_cache.project_generation(self.root, 'pp'))
        after_commit, exports = self.work_read()
        self.assertEqual(after_commit['returncode'], 0, after_commit)
        self.assertEqual(exports['exports'], 1)
        page = json.loads(after_commit['stdout'])
        item = next(entry for entry in page['items'] if entry['task'] == task)
        self.assertEqual(item['title'], 'Clean committed title kittrial-5bb.667')


if __name__ == '__main__':
    unittest.main()
