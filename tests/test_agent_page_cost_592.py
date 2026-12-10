"""kittrial-5bb.592 r4: the cost of GET /v1/agents on the endpoint backend (coordinator 2026-12-02 13:58Z).

The Agents page was ~30 s on the home install. Not a clock regression: the read path takes two clock moments per
request since .521. The likely cause is data size in the endpoint work reads. EndpointBackend.review_queue paged the
canonical `work` command 100 rows at a time (up to QUEUE_MAX_PAGES 10), and each page was a new endpoint process
that re-exported the project and recomputed the whole queue. 450 open rows in one project meant 5 processes for
that project on every page view.

- red pin: one `work` read per project per request, whatever the row count. At 70f07657 (.596 r1) it is 5 for a
  450-row project.
- guard pin: a superuser's agents reads take at most two clock moments (BEGIN IMMEDIATE on the record store),
  counted at the sqlite statement, not at Service._expiry_now (the .521 pin's blind spot).
"""
import sys
import unittest
from collections import Counter
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import http_auth  # noqa: E402
import test_http_review_fixes as fixes  # noqa: E402

ROWS = 450


class AgentPageEndpointCostTests(fixes.EndpointCase):
    def setUp(self):
        super().setUp()
        self.admin = self.admin_token()
        self.projects = [self.create_project(self.admin, name) for name in ('Alpha', 'Beta')]
        for i in range(30):
            made = self.request('POST', '/v1/agents', {'name': 'agent-%02d' % i, 'projects': self.projects}, token=self.admin)
            self.assertEqual(201, made.status, made.data)

    def stubbed_work(self):
        """`work` answers a 450-row queue for each project, paged by --offset and the page size the caller asked for
        (--limit N, or the whole queue up to its bound with --whole); every other endpoint call is the real one."""
        real = self.backend._run
        calls = Counter()

        def run(action, project, reader, args, *rest, **kwargs):
            if action != 'work':
                return real(action, project, reader, args, *rest, **kwargs)
            calls[project] += 1
            offset = int(args[args.index('--offset') + 1]) if '--offset' in args else 0
            size = 1000 if '--whole' in args else int(args[args.index('--limit') + 1])
            rows = [dict(task='%s-%03d' % (project, i), title='open task', status='open', review_state='none',
                         claimable=True, open_items=0) for i in range(ROWS)]
            return {'items': rows[offset:offset + size], 'total': ROWS,
                    'next_offset': offset + size if offset + size < ROWS else None}
        return calls, patch.object(self.backend, '_run', side_effect=run)

    def test_paged_agents_list_spends_one_work_read_per_project(self):
        calls, stub = self.stubbed_work()
        with stub:
            answer = self.request('GET', '/v1/agents?limit=20', token=self.admin)
        self.assertEqual(200, answer.status, answer.data)
        self.assertEqual(20, len(answer.data['items']))
        self.assertEqual({pid: 1 for pid in self.projects}, dict(calls))

    def test_the_whole_queue_still_reaches_the_page(self):
        # One read carries every row: the attention counts see all 450 open rows of each project.
        calls, stub = self.stubbed_work()
        with stub:
            answer = self.request('GET', '/v1/agents?limit=20', token=self.admin)
        self.assertEqual(200, answer.status, answer.data)
        counts = answer.data['items'][0]['attention'].get('counts') or {}
        self.assertEqual(2 * ROWS, counts.get('claimable'), answer.data['items'][0]['attention'])

    def test_superuser_agent_reads_take_one_clock_moment(self):
        begins = []
        real = http_auth.RecordStore._connection

        @contextmanager
        def traced(store):
            with real(store) as connection:
                connection.set_trace_callback(lambda sql: begins.append(sql) if sql.strip().upper().startswith('BEGIN IMMEDIATE') else None)
                try:
                    yield connection
                finally:
                    connection.set_trace_callback(None)
        moments = []
        mono = http_auth.RecordStore.monotonic_now

        def counted(store, now=None):
            moments.append(now)
            return mono(store, now)
        with patch.object(http_auth.RecordStore, '_connection', traced), \
                patch.object(http_auth.RecordStore, 'monotonic_now', counted):
            for path in ('/v1/agents', '/v1/agents?limit=20'):
                with self.subTest(path=path):
                    del begins[:], moments[:]
                    answer = self.request('GET', path, token=self.admin)
                    self.assertEqual(200, answer.status, answer.data)
                    self.assertLessEqual(len(begins), 2, begins)
                    self.assertLessEqual(len(moments), 2, moments)


if __name__ == '__main__':
    unittest.main()
