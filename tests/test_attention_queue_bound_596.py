"""kittrial-5bb.596 r4 M1 / r5 M4: the light queue never drops rows past its bound or reports them complete.

An over-bound project must keep the queue's real total, next_offset and top rows, report
complete:false through _whole_queue, and never write a truncated index on the cold direct path.
The direct read must pass attention_bound=1000 so the light projection (attention_queue) runs once,
not the full queue projection (r5 M4 gate).
"""
import copy
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

KIT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(KIT), str(KIT / 'tests')]
import agent_page_direct as direct  # noqa: E402
import http_service  # noqa: E402
import work  # noqa: E402
from test_work_queue import reviewed_rows  # noqa: E402
import test_bd_label_aliases as realbd  # noqa: E402


def filler(index):
    return {'id': 'p-%04d' % index, 'title': 'filler %d' % index, 'issue_type': 'task',
            'status': 'open', 'assignee': None, 'description': '', 'acceptance_criteria': '',
            'labels': [], 'comments': [], 'dependencies': [], 'created_at': '2026-11-01T00:00:00Z'}


def rows_with_urgent_after_the_bound(fillers=1000):
    urgent = copy.deepcopy(reviewed_rows()[0])      # changes-requested, placed after the fillers
    return [filler(index) for index in range(fillers)] + [urgent]


class AttentionQueueBoundTests(unittest.TestCase):
    ACTOR = 'alice/session'
    ARGS = ['--whole', '--offset', '0', '--json']

    def queue(self, rows, **kwargs):
        return work.queue(rows, self.ACTOR, list(self.ARGS), **kwargs)

    def test_over_bound_keeps_total_next_offset_and_top_rows_as_work_queue(self):
        rows = rows_with_urgent_after_the_bound()
        full = self.queue(rows)
        light = self.queue(rows, attention_bound=1000)
        self.assertEqual(1001, full['total'])
        self.assertEqual(full['total'], light['total'])
        self.assertEqual(1000, full['next_offset'])
        self.assertEqual(full['next_offset'], light['next_offset'])
        self.assertEqual([item['task'] for item in full['items']],
                         [item['task'] for item in light['items']])
        self.assertEqual('trial-task', light['items'][0]['task'])
        self.assertEqual('changes-requested', light['items'][0]['review_state'])
        self.assertEqual(full['items'][0]['whose_move'], light['items'][0]['whose_move'])

    @unittest.skipIf(realbd.BD is None or realbd.endpoint is None or not sys.platform.startswith('linux'),
                     'requires a real bd binary and the POSIX endpoint on Linux')
    def test_complete_is_honest_and_no_partial_index_is_written(self):
        rows = rows_with_urgent_after_the_bound()
        light_over = self.queue(rows, attention_bound=1000)
        light_under = self.queue(rows[:1000], attention_bound=1000)
        backend = object.__new__(http_service.EndpointBackend)
        backend.QUEUE_MAX_PAGES = 10
        _, complete_over = backend._whole_queue('pp', read=lambda args: light_over)
        _, complete_under = backend._whole_queue('pp', read=lambda args: light_under)
        self.assertIs(False, complete_over)
        self.assertIs(True, complete_under)

        # The cold direct path over the real rows: over-bound is incomplete and writes NO index;
        # at or below the bound it is complete and writes one.
        backend.authority_lock = threading.Lock()
        backend.actor_namespace = 'http'
        for count, expect_complete, expect_writes in ((1001, False, False), (1000, True, True)):
            with self.subTest(rows=count), tempfile.TemporaryDirectory() as td:
                root = Path(td)
                project = root / 'projects' / 'pp'
                beads = project / '.beads'
                beads.mkdir(parents=True)
                (beads / 'metadata.json').write_text('{}', encoding='utf-8')
                (root / 'deployment.private.json').write_text('{"password": "x"}', encoding='utf-8')
                backend.root = td
                backend.authority_store = str(root / 'state.json')
                fingerprint = {'operators': 'o', 'standards': 's'}
                answer = {'_/clock': [{'t': '2026-12-04 17:00:00.000000'}],
                          'pp/guard': [{'cn': 0, 'cx': 0, 'ln': 0, 'lx': 0}],
                          'pp/dirty': [{'n': 0}]}
                test_rows = rows if count == 1001 else rows[:1000]
                writes = []
                with patch.object(direct, 'enabled', return_value=True), \
                        patch.object(direct, 'direct_candidates',
                                     return_value={'pp': (project, 'pp_db', fingerprint)}), \
                        patch.object(direct, 'read_index', return_value=None), \
                        patch.object(direct, 'index_absent', return_value=True), \
                        patch.object(direct, 'working_set_clean', return_value=True), \
                        patch.object(direct, 'run_batch', return_value=answer), \
                        patch.object(direct, 'guard_matches', return_value=True), \
                        patch.object(direct, 'export_rows', return_value=test_rows), \
                        patch.object(direct, 'new_index',
                                     side_effect=lambda *a, **k: writes.append(('new', a)) or {}), \
                        patch.object(direct, 'write_index',
                                     side_effect=lambda *a, **k: writes.append(('write', a))):
                    got = backend.agent_page_direct(['pp'])
                self.assertIs(expect_complete, got['pp'].get('complete'))
                self.assertEqual(expect_writes, bool(writes), writes)
                if expect_writes:
                    self.assertEqual(['new', 'write'], [name for name, _ in writes])

    @unittest.skipIf(realbd.BD is None or realbd.endpoint is None or not sys.platform.startswith('linux'),
                     'requires a real bd binary and the POSIX endpoint on Linux')
    def test_direct_read_runs_attention_queue_once_with_the_bound_and_never_the_full_queue(self):
        # r5 M4 gate: removing attention_bound= from _direct_snapshot makes work.queue run without
        # the light dispatch, so attention_queue is never called. The direct read must call
        # attention_queue exactly once with bound=1000, and the queue() wrapper exactly once with
        # attention_bound=1000 (the full projection body after the dispatch never runs).
        rows = rows_with_urgent_after_the_bound()
        backend = object.__new__(http_service.EndpointBackend)
        backend.QUEUE_MAX_PAGES = 10
        backend.authority_lock = threading.Lock()
        backend.actor_namespace = 'http'
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            project = root / 'projects' / 'pp'
            beads = project / '.beads'
            beads.mkdir(parents=True)
            (beads / 'metadata.json').write_text('{}', encoding='utf-8')
            (root / 'deployment.private.json').write_text('{"password": "x"}', encoding='utf-8')
            backend.root = td
            backend.authority_store = str(root / 'state.json')
            fingerprint = {'operators': 'o', 'standards': 's'}
            answer = {'_/clock': [{'t': '2026-12-04 17:00:00.000000'}],
                      'pp/guard': [{'cn': 0, 'cx': 0, 'ln': 0, 'lx': 0}],
                      'pp/dirty': [{'n': 0}]}
            real_attention, real_queue = work.attention_queue, work.queue
            attention_calls, queue_bounds = [], []

            def attention_spy(*args, **kwargs):
                attention_calls.append(kwargs.get('bound'))
                return real_attention(*args, **kwargs)

            def queue_spy(*args, **kwargs):
                queue_bounds.append(kwargs.get('attention_bound'))
                return real_queue(*args, **kwargs)
            with patch.object(work, 'attention_queue', side_effect=attention_spy), \
                    patch.object(work, 'queue', side_effect=queue_spy), \
                    patch.object(direct, 'enabled', return_value=True), \
                    patch.object(direct, 'direct_candidates',
                                 return_value={'pp': (project, 'pp_db', fingerprint)}), \
                    patch.object(direct, 'read_index', return_value=None), \
                    patch.object(direct, 'index_absent', return_value=True), \
                    patch.object(direct, 'working_set_clean', return_value=True), \
                    patch.object(direct, 'run_batch', return_value=answer), \
                    patch.object(direct, 'guard_matches', return_value=True), \
                    patch.object(direct, 'export_rows', return_value=rows), \
                    patch.object(direct, 'new_index', return_value={}), \
                    patch.object(direct, 'write_index'):
                got = backend.agent_page_direct(['pp'])
        self.assertIs(False, got['pp'].get('complete'))
        self.assertEqual([1000], attention_calls)
        self.assertEqual([1000], queue_bounds)


if __name__ == '__main__':
    unittest.main()
