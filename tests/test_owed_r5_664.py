"""kittrial-5bb.664 (B) r5: fail-first tests for the r4 review RC items (rc-664r4.json).

Pins every item of ``rc-664r4.json`` with a healthy sibling project in every case:
- R4-1 (664r4-r1-malformed-500): type-check every raw page (collections, elements, total,
  stale_count, next_offset, stale_next_offset as None or non-bool int) BEFORE iterating or
  advancing; a bad page stops paging and stages unexpected_shape under the existing locked
  re-check while healthy siblings still publish.
- R4-2 (664r4-r2-invalid-page-complete): validate EVERY page (not only page 1), reject
  wrong-typed falsy values ({}, '', 0, False where a list or dict is required), and never
  overwrite a malformed continuation value with a later page.
- R4-3 (664r4-r3-count-drift): mark the project truncated (never complete) when a later
  page's total or stale_count differs from page 1's, and keep the last page's next_offset /
  stale_next_offset when max_pages is hit.
- R4-4 (664r4-r4-lock-pin): assert store.lock is owned when rows AND advisories are
  published, not only at the _agent_may_read re-check.

Every test in this module fails on df9a196a by assertion FAIL (zero errors). Fixtures only.
"""
import sys
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'tests'))

import http_service
import work
from test_http_web import TeamHarness
from test_owed_r2_664 import append_wait, iso, make_open_task

NOW = datetime(2026, 12, 15, 14, 3, 1, tzinfo=timezone.utc)
H = timedelta(hours=1)


def _valid_wait_page(**overrides):
    page = {
        'items': [],
        'total': 0,
        'next_offset': None,
        'stale': [],
        'stale_count': 0,
        'stale_next_offset': None,
        'aged_out_count': 0,
        'unreadable': [],
        'unreadable_tasks': [],
    }
    page.update(overrides)
    return page


def _valid_named(**overrides):
    named = {
        'items': [],
        'named_due': {},
        'lane_by_task': {},
        'unreadable': [],
        'unreadable_tasks': [],
    }
    named.update(overrides)
    return named


def _wait_item(task, actor, started=NOW - H, episode='ep-1'):
    return {
        'task': task,
        'episode_id': episode,
        'source': 'lane-state-v1',
        'actor': actor,
        'waiting_on': 'coordinator',
        'started_at': iso(started),
        'expect_by': iso(started + 4 * H),
        'age_seconds': int((NOW - started).total_seconds()),
        'overdue': False,
    }


class _SiblingOwedHarness(TeamHarness):
    """Two-project harness: alpha (under test) and beta (healthy sibling with task beta-ok)."""

    def setUp(self):
        super().setUp()
        self.clock = [NOW.timestamp()]
        self.service._now = lambda: self.clock[0]
        self.beta = self.create_project(self.olive, 'BetaHealthyR5')
        self.assertEqual(200, self.request(
            'PUT', '/v1/projects/%s/members/%s' % (self.beta, self.ids['vera']),
            {'role': 'viewer'}, token=self.olive).status)
        sibling = make_open_task('beta-ok', self.ids['carl'], NOW - 3 * H)
        append_wait(sibling, self.ids['carl'], self.ids['vera'], NOW - 2 * H)
        self.plant(self.beta, sibling)
        self.real_wait = self.backend.waiting_read
        self.real_named = self.backend.owed_snapshot

    def plant(self, project_id, row):
        row['project_id'] = project_id
        self.backend.state['tasks'][row['id']] = row

    def assert_alpha_staged_and_beta_published(self, answer, pages, expected_pages):
        self.assertEqual(200, answer.status, answer.data)
        self.assertEqual(['beta-ok'], [r['task'] for r in answer.data['items']], answer.data)
        self.assertEqual([{'project': self.project, 'reason': 'unexpected_shape'}],
                         answer.data['unavailable'], answer.data)
        self.assertFalse(answer.data['complete'])
        self.assertEqual(expected_pages, len(pages), pages)


class R5MalformedCollectionTests(_SiblingOwedHarness):
    """R4-1 (664r4-r1-malformed-500): raw page/named type-checks before iterating or advancing."""

    def test_R5_R4_1_non_list_waiting_collections_stage_and_keep_sibling(self):
        cases = [
            ('items-int-3', _valid_wait_page(items=3)),
            ('items-int-5', _valid_wait_page(items=5)),
            ('stale-int-5', _valid_wait_page(stale=5)),
            ('items-non-dict-element', _valid_wait_page(items=[None], total=1)),
            ('stale-non-dict-element', _valid_wait_page(stale=['not-a-dict'], stale_count=1)),
        ]
        for label, bad_page in cases:
            with self.subTest(case=label):
                pages = []

                def fake_wait(project_id, principal, args, actor, scope):
                    if project_id != self.project:
                        return self.real_wait(project_id, principal, args, actor, scope)
                    pages.append(list(args))
                    return bad_page

                with mock.patch.object(self.backend, 'waiting_read', side_effect=fake_wait):
                    answer = self.request('GET', '/v1/me/owed', token=self.vera)
                self.assert_alpha_staged_and_beta_published(answer, pages, 1)

    def test_R5_R4_1_non_dict_named_elements_stage_and_keep_sibling(self):
        cases = [
            ('named-items-null-element', _valid_named(items=[None])),
            ('named-items-str-element', _valid_named(items=['x'])),
            ('named-items-int', _valid_named(items=5)),
        ]
        for label, bad_named in cases:
            with self.subTest(case=label):
                def fake_named(project_id, now, principal, actor):
                    if project_id != self.project:
                        return self.real_named(project_id, now, principal, actor)
                    return bad_named

                with mock.patch.object(self.backend, 'owed_snapshot', side_effect=fake_named):
                    answer = self.request('GET', '/v1/me/owed', token=self.vera)
                self.assertEqual(200, answer.status, answer.data)
                self.assertEqual(['beta-ok'], [r['task'] for r in answer.data['items']], answer.data)
                self.assertEqual([{'project': self.project, 'reason': 'unexpected_shape'}],
                                 answer.data['unavailable'], answer.data)
                self.assertFalse(answer.data['complete'])

    def test_R5_R4_1_malformed_pagination_tokens_stop_before_page_2_and_respect_demotion(self):
        cases = [
            ('next_offset-bool-true', _valid_wait_page(next_offset=True)),
            ('stale_next_offset-bool-false', _valid_wait_page(stale_next_offset=False)),
            ('stale_count-str-with-next-offset', _valid_wait_page(next_offset=100, stale_count='invalid')),
            ('next_offset-negative', _valid_wait_page(next_offset=-1)),
        ]
        for label, bad_page in cases:
            with self.subTest(case=label):
                pages = []

                def fake_wait(project_id, principal, args, actor, scope):
                    if project_id != self.project:
                        return self.real_wait(project_id, principal, args, actor, scope)
                    pages.append(list(args))
                    if len(pages) == 1:
                        return bad_page
                    return self.real_wait(project_id, principal, args, actor, scope)

                with mock.patch.object(self.backend, 'waiting_read', side_effect=fake_wait):
                    answer = self.request('GET', '/v1/me/owed', token=self.vera)
                self.assert_alpha_staged_and_beta_published(answer, pages, 1)

        # C3 locked re-check: demotion during a malformed-collection read drops Alpha cleanly
        # instead of crashing with HTTP 500 or publishing unexpected_shape.
        pages = []

        def fake_wait_demote(project_id, principal, args, actor, scope):
            if project_id != self.project:
                return self.real_wait(project_id, principal, args, actor, scope)
            pages.append(list(args))
            self.service.state['memberships'][self.project].pop(self.ids['vera'], None)
            return _valid_wait_page(items=5)

        with mock.patch.object(self.backend, 'waiting_read', side_effect=fake_wait_demote):
            answer = self.request('GET', '/v1/me/owed', token=self.vera)
        self.assertEqual(200, answer.status, answer.data)
        self.assertEqual(['beta-ok'], [r['task'] for r in answer.data['items']], answer.data)
        self.assertEqual([], answer.data['unavailable'], answer.data)
        self.assertTrue(answer.data['complete'])
        self.assertEqual(1, len(pages), pages)


class R5EveryPageAndFalsyValidationTests(_SiblingOwedHarness):
    """R4-2 (664r4-r2-invalid-page-complete): validate every page, reject falsy wrong types, preserve bad tokens."""

    def test_R5_R4_2_wrong_typed_falsy_containers_are_malformed_and_keep_sibling(self):
        wait_cases = []
        for field in ('items', 'stale', 'unreadable', 'unreadable_tasks'):
            for bad in ({}, '', 0, False):
                wait_cases.append(('wread.%s=%r' % (field, bad), _valid_wait_page(**{field: bad})))
        for label, bad_page in wait_cases:
            with self.subTest(case=label):
                pages = []

                def fake_wait(project_id, principal, args, actor, scope):
                    if project_id != self.project:
                        return self.real_wait(project_id, principal, args, actor, scope)
                    pages.append(list(args))
                    return bad_page

                with mock.patch.object(self.backend, 'waiting_read', side_effect=fake_wait):
                    answer = self.request('GET', '/v1/me/owed', token=self.vera)
                self.assert_alpha_staged_and_beta_published(answer, pages, 1)

        named_cases = []
        for field in ('items', 'unreadable', 'unreadable_tasks'):
            for bad in ({}, '', 0, False):
                named_cases.append(('named.%s=%r' % (field, bad), _valid_named(**{field: bad})))
        for field in ('named_due', 'lane_by_task'):
            for bad in ('', 0, False, []):
                named_cases.append(('named.%s=%r' % (field, bad), _valid_named(**{field: bad})))
        for label, bad_named in named_cases:
            with self.subTest(case=label):
                def fake_named(project_id, now, principal, actor):
                    if project_id != self.project:
                        return self.real_named(project_id, now, principal, actor)
                    return bad_named

                with mock.patch.object(self.backend, 'owed_snapshot', side_effect=fake_named):
                    answer = self.request('GET', '/v1/me/owed', token=self.vera)
                self.assertEqual(200, answer.status, answer.data)
                self.assertEqual(['beta-ok'], [r['task'] for r in answer.data['items']], answer.data)
                self.assertEqual([{'project': self.project, 'reason': 'unexpected_shape'}],
                                 answer.data['unavailable'], answer.data)
                self.assertFalse(answer.data['complete'])

    def test_R5_R4_2_page_2_malformed_fields_stage_and_drop_project_rows(self):
        p1 = _valid_wait_page(
            items=[_wait_item('alpha-p1', self.ids['carl'])],
            total=101,
            next_offset=100,
        )
        p2_cases = [
            ('p2-total-invalid', _valid_wait_page(
                items=[_wait_item('alpha-p2', self.ids['carl'], episode='ep-2')], total='invalid')),
            ('p2-stale_count-invalid', _valid_wait_page(stale_count='invalid')),
            ('p2-items-empty-dict', _valid_wait_page(items={}, total=101)),
            ('p2-items-int', _valid_wait_page(items=5, total=101)),
            ('p2-items-non-dict-element', _valid_wait_page(items=[None], total=101)),
            ('p2-next_offset-str', _valid_wait_page(total=101, next_offset='bad')),
            ('p2-next_offset-bool', _valid_wait_page(total=101, next_offset=True)),
        ]
        for label, bad_p2 in p2_cases:
            with self.subTest(case=label):
                pages = []

                def fake_wait(project_id, principal, args, actor, scope):
                    if project_id != self.project:
                        return self.real_wait(project_id, principal, args, actor, scope)
                    pages.append(list(args))
                    if len(pages) == 1:
                        return p1
                    if len(pages) == 2:
                        return bad_p2
                    return _valid_wait_page(total=101)

                with mock.patch.object(self.backend, 'waiting_read', side_effect=fake_wait):
                    answer = self.request('GET', '/v1/me/owed', token=self.vera)
                self.assert_alpha_staged_and_beta_published(answer, pages, 2)

    def test_R5_R4_2_malformed_page_1_continuation_not_erased_by_page_2(self):
        cases = [
            ('next_offset-bad', _valid_wait_page(
                items=[_wait_item('alpha-p1', self.ids['carl'])], total=1, next_offset='bad')),
            ('stale_next_offset-bad', _valid_wait_page(
                items=[_wait_item('alpha-p1', self.ids['carl'])], total=1, stale_next_offset='bad')),
        ]
        for label, bad_p1 in cases:
            with self.subTest(case=label):
                pages = []

                def fake_wait(project_id, principal, args, actor, scope):
                    if project_id != self.project:
                        return self.real_wait(project_id, principal, args, actor, scope)
                    pages.append(list(args))
                    if len(pages) == 1:
                        return bad_p1
                    # A later clean end page must NEVER be fetched or erase page 1's bad token.
                    return _valid_wait_page(total=1)

                with mock.patch.object(self.backend, 'waiting_read', side_effect=fake_wait):
                    answer = self.request('GET', '/v1/me/owed', token=self.vera)
                self.assert_alpha_staged_and_beta_published(answer, pages, 1)


class R5CountDriftAndMaxPagesTests(_SiblingOwedHarness):
    """R4-3 (664r4-r3-count-drift): count drift marks truncated/incomplete; max_pages keeps last offsets."""

    def _collect_owed_pages(self, token):
        first = self.request('GET', '/v1/me/owed', token=token)
        self.assertEqual(200, first.status, first.data)
        tasks = [i['task'] for i in first.data['items']]
        cursor = first.data.get('next_cursor')
        hops = 1
        while cursor and hops < 10:
            nxt = self.request('GET', '/v1/me/owed?cursor=%s' % cursor, token=token)
            self.assertEqual(200, nxt.status, nxt.data)
            tasks.extend(i['task'] for i in nxt.data['items'])
            cursor = nxt.data.get('next_cursor')
            hops += 1
        return first.data, tasks

    def test_R5_R4_3_total_count_drift_between_pages_marks_truncated_not_complete(self):
        # Plant 101 real fresh waits in alpha so page 1 returns 100 (total=101, next_offset=100).
        base = NOW - 10 * H
        for idx in range(101):
            started = base + timedelta(seconds=idx)
            row = make_open_task('alpha-f%03d' % idx, self.ids['carl'], started - H)
            append_wait(row, self.ids['carl'], self.ids['vera'], started)
            self.plant(self.project, row)

        inserted = {'done': False}

        def drift_wait(project_id, principal, args, actor, scope):
            result = self.real_wait(project_id, principal, args, actor, scope)
            if project_id == self.project and not inserted['done']:
                # Insert an earlier wait between page 1 and page 2: page 1 total=101 -> page 2 total=102.
                inserted['done'] = True
                early = make_open_task('alpha-early-insert', self.ids['carl'], NOW - 21 * H)
                append_wait(early, self.ids['carl'], self.ids['vera'], NOW - 20 * H)
                self.plant(self.project, early)
            return result

        with mock.patch.object(self.backend, 'waiting_read', side_effect=drift_wait):
            first, tasks = self._collect_owed_pages(self.vera)
        self.assertIn('beta-ok', tasks)
        self.assertTrue(first['truncated'], first)
        self.assertFalse(first['complete'], first)

        # Also verify shrink drift (total 101 -> 100) and stale_count drift (101 -> 102) with healthy sibling.
        drift_cases = [
            ('total-shrink',
             _valid_wait_page(items=[_wait_item('a-1', self.ids['carl'])], total=101, next_offset=100),
             _valid_wait_page(items=[], total=100, next_offset=None)),
            ('stale-count-growth',
             _valid_wait_page(stale=[_wait_item('a-s1', self.ids['carl'])], stale_count=101, stale_next_offset=100),
             _valid_wait_page(stale=[_wait_item('a-s2', self.ids['carl'], episode='ep-2')],
                              stale_count=102, stale_next_offset=None)),
        ]
        for label, p1, p2 in drift_cases:
            with self.subTest(case=label):
                calls = {'n': 0}

                def fake_drift(project_id, principal, args, actor, scope):
                    if project_id != self.project:
                        return self.real_wait(project_id, principal, args, actor, scope)
                    calls['n'] += 1
                    return p1 if calls['n'] == 1 else p2

                with mock.patch.object(self.backend, 'waiting_read', side_effect=fake_drift):
                    answer = self.request('GET', '/v1/me/owed', token=self.vera)
                self.assertEqual(200, answer.status, answer.data)
                self.assertIn('beta-ok', [i['task'] for i in answer.data['items']])
                self.assertTrue(answer.data['truncated'], answer.data)
                self.assertFalse(answer.data['complete'], answer.data)

    def test_R5_R4_3_max_pages_merged_offsets_are_last_pages(self):
        # 150 fresh + 350 stale across 3 pages: fresh ends on page 2 (None), stale reaches 300 on page 3.
        pages = [
            _valid_wait_page(items=[_wait_item('f1', self.ids['carl'], episode='f1')], total=150, next_offset=100,
                             stale=[_wait_item('s1', self.ids['carl'], episode='s1')], stale_count=350,
                             stale_next_offset=100),
            _valid_wait_page(items=[_wait_item('f2', self.ids['carl'], episode='f2')], total=150, next_offset=None,
                             stale=[_wait_item('s2', self.ids['carl'], episode='s2')], stale_count=350,
                             stale_next_offset=200),
            _valid_wait_page(items=[], total=150, next_offset=None,
                             stale=[_wait_item('s3', self.ids['carl'], episode='s3')], stale_count=350,
                             stale_next_offset=300),
        ]
        idx = {'i': 0}

        def read_page(_args):
            out = pages[idx['i']]
            idx['i'] += 1
            return out

        merged = work.owed_wait_pages(read_page, page=100, max_pages=3)
        self.assertIsNone(merged['next_offset'])
        self.assertEqual(300, merged['stale_next_offset'])

        # Through HTTP with healthy sibling beta-ok: truncated=True, complete=False, beta-ok still published.
        idx['i'] = 0

        def fake_wait(project_id, principal, args, actor, scope):
            if project_id != self.project:
                return self.real_wait(project_id, principal, args, actor, scope)
            return read_page(args)

        with mock.patch.object(self.backend, 'waiting_read', side_effect=fake_wait):
            answer = self.request('GET', '/v1/me/owed', token=self.vera)
        self.assertEqual(200, answer.status, answer.data)
        self.assertIn('beta-ok', [i['task'] for i in answer.data['items']])
        self.assertTrue(answer.data['truncated'])
        self.assertFalse(answer.data['complete'])


class R5LockHeldAtPublicationTests(_SiblingOwedHarness):
    """R4-4 (664r4-r4-lock-pin): store.lock is owned when rows and advisories are PUBLISHED."""

    def test_R5_R4_4_lock_owned_when_rows_and_advisories_are_published(self):
        # Add a tolerated unknown-start task on healthy sibling beta so beta publishes BOTH
        # rows (found.extend) and an unreadable_tasks advisory (unavailable.append), while
        # alpha returns a malformed collection (R4-1) so alpha publishes an unexpected_shape
        # advisory (unavailable.append).
        rec = make_open_task('beta-rec', self.ids['carl'], NOW - 4 * H)
        append_wait(rec, self.ids['carl'], self.ids['vera'], NOW - 3 * H)
        for comment in rec['comments']:
            comment['created_at'] = 'not-a-time'
        self.plant(self.beta, rec)

        service = self.service
        lock = service.store.lock
        orig_me_owed = http_service.ApiHandler.me_owed
        orig_merge = work.merge_owed_project
        pub_rows_owned = []
        pub_advisories_owned = []
        entries_iter_owned = []
        demote_landed_during_publish = []
        demote_committed = threading.Event()
        beta_id = self.beta
        vera_id = self.ids['vera']

        def demote_beta():
            with lock:
                service.state['memberships'][beta_id].pop(vera_id, None)
            demote_committed.set()

        class _TrackedEntries:
            def __init__(self, items):
                self._items = items

            def __iter__(self):
                entries_iter_owned.append(bool(getattr(lock, '_is_owned', lambda: False)()))
                threading.Thread(target=demote_beta, daemon=True).start()
                demote_landed_during_publish.append(demote_committed.wait(0.2))
                return iter(self._items)

        def wrapped_merge(pid, now, wread, named, *, actor=None):
            entries, unr, trunc = orig_merge(pid, now, wread, named, actor=actor)
            if pid == beta_id:
                return _TrackedEntries(entries), unr, trunc
            return entries, unr, trunc

        def traced_me_owed(handler, ctx):
            old_trace = sys.gettrace()

            def tracer(frame, event, arg):
                if event == 'call' and frame.f_code is orig_me_owed.__code__:
                    prev = {'found': 0, 'unavailable': 0, 'owned': None}

                    def local_trace(f, ev, a):
                        if ev in ('line', 'return'):
                            f_len = len(f.f_locals.get('found', ()))
                            u_len = len(f.f_locals.get('unavailable', ()))
                            if f_len > prev['found']:
                                pub_rows_owned.append(prev['owned'])
                                prev['found'] = f_len
                            if u_len > prev['unavailable']:
                                pub_advisories_owned.append(prev['owned'])
                                prev['unavailable'] = u_len
                            if ev == 'line':
                                prev['owned'] = bool(getattr(lock, '_is_owned', lambda: False)())
                        return local_trace
                    return local_trace
                return None

            sys.settrace(tracer)
            try:
                return orig_me_owed(handler, ctx)
            finally:
                sys.settrace(old_trace)

        def fake_wait(project_id, principal, args, actor, scope):
            if project_id == self.project:
                return _valid_wait_page(items=5)
            return self.real_wait(project_id, principal, args, actor, scope)

        with mock.patch.object(self.backend, 'waiting_read', side_effect=fake_wait), \
                mock.patch.object(work, 'merge_owed_project', side_effect=wrapped_merge), \
                mock.patch.object(http_service.ApiHandler, 'me_owed', traced_me_owed):
            answer = self.request('GET', '/v1/me/owed', token=self.vera)

        self.assertEqual(200, answer.status, answer.data)
        self.assertEqual({'beta-ok', 'beta-rec'}, {r['task'] for r in answer.data['items']}, answer.data)
        reasons = {(e['project'], e['reason']) for e in answer.data['unavailable']}
        self.assertEqual({(self.project, 'unexpected_shape'), (self.beta, 'unreadable_tasks')}, reasons)
        # Lock MUST be owned when rows (found.extend) and BOTH advisories (unexpected_shape + unreadable_tasks)
        # are published, and a concurrent demotion must stay blocked until publication finishes.
        self.assertEqual([True], pub_rows_owned, 'store.lock was not owned during row publication')
        self.assertEqual([True, True], pub_advisories_owned,
                         'store.lock was not owned during advisory publication')
        self.assertEqual([True], entries_iter_owned,
                         'store.lock was not owned while found.extend iterated published entries')
        self.assertEqual([False], demote_landed_during_publish,
                         'concurrent demotion acquired store.lock before row publication completed')
        self.assertTrue(demote_committed.wait(5.0))
        self.assertNotIn(vera_id, service.state['memberships'][beta_id])


if __name__ == '__main__':
    unittest.main()
