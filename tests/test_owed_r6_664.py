"""kittrial-5bb.664 (B) r6: fail-first tests for the r5 review RC items (rc-664r5.json).

Pins every item of ``rc-664r5.json`` with a healthy sibling project in every HTTP case:
- R5-1 (664r5-r1-null-zero-drift): compare validated raw count values directly for drift so
  None <-> 0 changes on ``total`` or ``stale_count`` mark the project truncated and incomplete,
  while unchanged-count controls stay complete.
- R5-2 (664r5-r2-first-failure-kept): keep the first detected malformed waiting page failure
  (``unexpected_shape``) through to the existing locked re-check even if the named read would
  raise ``HttpError(503, 'uncertain')``, while healthy siblings still publish.
- R5-3 (664r5-r3-drift-test-sensitivity): assert ``count_drift`` directly on shrink cases and
  use full page sizes (100 + 2) for stale-count growth so Codex's growth-only drift mutant dies
  by assertion FAIL.

Every test method in this module fails on a7279657 by assertion FAIL (zero errors). Fixtures only.
"""
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'tests'))

import http_service
import waits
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


def _wait_batch(prefix, count, actor, *, start_idx=0, base=NOW - 10 * H):
    return [
        _wait_item(
            '%s%03d' % (prefix, start_idx + idx),
            actor,
            started=base + timedelta(seconds=start_idx + idx),
            episode='ep-%s%03d' % (prefix, start_idx + idx),
        )
        for idx in range(count)
    ]


class _SiblingOwedR6Harness(TeamHarness):
    """Two-project harness: alpha (under test) and beta (healthy sibling with task beta-ok)."""

    def setUp(self):
        super().setUp()
        self.clock = [NOW.timestamp()]
        self.service._now = lambda: self.clock[0]
        self.beta = self.create_project(self.olive, 'BetaHealthyR6')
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

    def _collect_owed_pages(self, token, *, on_first_done=None):
        first = self.request('GET', '/v1/me/owed', token=token)
        self.assertEqual(200, first.status, first.data)
        if on_first_done is not None:
            on_first_done()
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


def _is_first_wait_page(args):
    return args == ['--on-me', '--limit', '100', '--offset', '0', '--stale-offset', '0']


class R6NullZeroCountDriftTests(_SiblingOwedR6Harness):
    """R5-1 (664r5-r1-null-zero-drift): None <-> 0 count changes trigger drift; unchanged controls stay complete."""

    def _run_two_page_http(self, p1, p2):
        first_pages = []
        recording = {'active': True}
        observed = {}
        orig_merge = work.merge_owed_project

        def fake_wait(project_id, principal, args, actor, scope):
            if project_id != self.project:
                return self.real_wait(project_id, principal, args, actor, scope)
            if recording['active']:
                first_pages.append(list(args))
            return p1 if _is_first_wait_page(list(args)) else p2

        def spy_merge(pid, now, wread, named, *, actor=None):
            if pid == self.project and 'wread' not in observed:
                observed['wread'] = dict(wread)
            return orig_merge(pid, now, wread, named, actor=actor)

        with mock.patch.object(self.backend, 'waiting_read', side_effect=fake_wait), \
                mock.patch.object(work, 'merge_owed_project', side_effect=spy_merge):
            first, tasks = self._collect_owed_pages(
                self.vera, on_first_done=lambda: recording.__setitem__('active', False))
        return first, tasks, first_pages, observed.get('wread')

    def test_R6_R5_1_null_zero_count_drift_marks_truncated_with_control(self):
        # This case deliberately has a live inbox binding, so a display scan
        # and a separate canonical reconciliation scan are both required.
        made = self.request('POST', '/v1/agents', {'name': 'R6WakeCarrier',
                            'working_directory': '/tmp/r6-wake', 'projects': [self.project],
                            'scopes': ['nudges']}, token=self.vera)
        self.assertEqual(201, made.status, made.data)
        carrier = made.data['agent']['id']
        enrolled = self.request('PUT', '/v1/projects/%s/wake-requests/enrollment' % self.project,
                                {'recipient': self.ids['vera'], 'carrier': carrier,
                                 'kind': 'inbox', 'unix_uid': 1234}, token=self.vera)
        self.assertEqual(200, enrolled.status, enrolled.data)

        def assert_snapshot_pages(pages, first_page):
            first_args = ['--on-me', '--limit', '100', '--offset', '0', '--stale-offset', '0']
            second_args = ['--on-me', '--limit', '100', '--offset',
                           str(first_page.get('next_offset') or 0), '--stale-offset',
                           str(first_page.get('stale_next_offset') or 0)]
            expected = [first_args, second_args]
            self.assertEqual(expected, pages[:2], pages)
            self.assertEqual(expected, pages[2:], pages)

        # Stable 101-record batches (100 on page 1 + 1 on page 2) in the OTHER group so length
        # checks never trigger truncation; only raw count drift decides truncated/complete.
        stale_p1 = _wait_batch('alpha-s', 100, self.ids['carl'], start_idx=0, base=NOW - 400 * H)
        stale_p2 = _wait_batch('alpha-s', 1, self.ids['carl'], start_idx=100, base=NOW - 400 * H)
        fresh_p1 = _wait_batch('alpha-f', 100, self.ids['carl'], start_idx=0, base=NOW - 10 * H)
        fresh_p2 = _wait_batch('alpha-f', 1, self.ids['carl'], start_idx=100, base=NOW - 10 * H)

        drift_cases = [
            ('total-null-to-zero',
             _valid_wait_page(items=[], total=None, next_offset=None,
                              stale=stale_p1, stale_count=101, stale_next_offset=100),
             _valid_wait_page(items=[], total=0, next_offset=None,
                              stale=stale_p2, stale_count=101, stale_next_offset=None)),
            ('total-zero-to-null',
             _valid_wait_page(items=[], total=0, next_offset=None,
                              stale=stale_p1, stale_count=101, stale_next_offset=100),
             _valid_wait_page(items=[], total=None, next_offset=None,
                              stale=stale_p2, stale_count=101, stale_next_offset=None)),
            ('stale_count-null-to-zero',
             _valid_wait_page(items=fresh_p1, total=101, next_offset=100,
                              stale=[], stale_count=None, stale_next_offset=None),
             _valid_wait_page(items=fresh_p2, total=101, next_offset=None,
                              stale=[], stale_count=0, stale_next_offset=None)),
            ('stale_count-zero-to-null',
             _valid_wait_page(items=fresh_p1, total=101, next_offset=100,
                              stale=[], stale_count=0, stale_next_offset=None),
             _valid_wait_page(items=fresh_p2, total=101, next_offset=None,
                              stale=[], stale_count=None, stale_next_offset=None)),
        ]
        for label, p1, p2 in drift_cases:
            with self.subTest(case=label):
                first, tasks, pages, wread = self._run_two_page_http(p1, p2)
                assert_snapshot_pages(pages, p1)
                self.assertIn('beta-ok', tasks)
                self.assertEqual([], first['unavailable'], first)
                self.assertTrue(first['truncated'], first)
                self.assertFalse(first['complete'], first)
                self.assertTrue(wread.get('count_drift'), wread)

        control_cases = [
            ('control-total-null-to-null',
             _valid_wait_page(items=[], total=None, next_offset=None,
                              stale=stale_p1, stale_count=101, stale_next_offset=100),
             _valid_wait_page(items=[], total=None, next_offset=None,
                              stale=stale_p2, stale_count=101, stale_next_offset=None)),
            ('control-total-zero-to-zero',
             _valid_wait_page(items=[], total=0, next_offset=None,
                              stale=stale_p1, stale_count=101, stale_next_offset=100),
             _valid_wait_page(items=[], total=0, next_offset=None,
                              stale=stale_p2, stale_count=101, stale_next_offset=None)),
            ('control-stale_count-null-to-null',
             _valid_wait_page(items=fresh_p1, total=101, next_offset=100,
                              stale=[], stale_count=None, stale_next_offset=None),
             _valid_wait_page(items=fresh_p2, total=101, next_offset=None,
                              stale=[], stale_count=None, stale_next_offset=None)),
            ('control-stale_count-zero-to-zero',
             _valid_wait_page(items=fresh_p1, total=101, next_offset=100,
                              stale=[], stale_count=0, stale_next_offset=None),
             _valid_wait_page(items=fresh_p2, total=101, next_offset=None,
                              stale=[], stale_count=0, stale_next_offset=None)),
        ]
        for label, p1, p2 in control_cases:
            with self.subTest(case=label):
                first, tasks, pages, wread = self._run_two_page_http(p1, p2)
                assert_snapshot_pages(pages, p1)
                self.assertIn('beta-ok', tasks)
                self.assertEqual([], first['unavailable'], first)
                self.assertFalse(first['truncated'], first)
                self.assertTrue(first['complete'], first)
                self.assertFalse(bool(wread.get('count_drift')), wread)

        # The display is stable, but the second snapshot's raw counts drift.
        # It must not change the display or retire/re-raise an existing crossing.
        import copy
        import overdue_inbox
        stable1, stable2 = control_cases[0][1:]
        drift1, drift2 = drift_cases[0][1:]
        calls = []
        drift_reconciliation = [False]
        def scoped_wait(project_id, principal, args, actor, scope):
            if project_id != self.project:
                return self.real_wait(project_id, principal, args, actor, scope)
            calls.append((scope, list(args)))
            first_page = _is_first_wait_page(list(args))
            if scope == 'all' and drift_reconciliation[0]:
                return drift1 if first_page else drift2
            return stable1 if first_page else stable2
        with mock.patch.object(self.backend, 'waiting_read', side_effect=scoped_wait):
            control = self.request('GET', '/v1/me/owed', token=self.vera)
            self.assertEqual(200, control.status, control.data)
            item = {'task': self.project + '-existing', 'source': 'episode',
                    'since': iso(NOW - 2 * H), 'age_seconds': 7200}
            crossings = self.service.state.setdefault('wake_owed_crossings', {})
            overdue_inbox.crossings(crossings, self.project, self.ids['vera'], [item], 45,
                                     complete=True, now=self.clock[0])
            prior = copy.deepcopy(crossings)
            calls.clear()
            drift_reconciliation[0] = True
            answer = self.request('GET', '/v1/me/owed', token=self.vera)
        self.assertEqual(200, answer.status, answer.data)
        for field in ('items', 'unavailable', 'truncated', 'complete'):
            self.assertEqual(control.data[field], answer.data[field], field)
        self.assertTrue(answer.data.get('wake_error'), answer.data)
        self.assertEqual(prior, self.service.state['wake_owed_crossings'])
        self.assertEqual(['own', 'own', 'all', 'all'], [scope for scope, _ in calls])
        assert_snapshot_pages([args for _, args in calls], stable1)


class R6FirstFailureKeptTests(_SiblingOwedR6Harness):
    """R5-2 (664r5-r2-first-failure-kept): keep unexpected_shape over a subsequent named-read HttpError."""

    def test_R6_R5_2_first_page_failure_kept_over_named_http_error(self):
        # Case 1: alpha page 1 returns items=5 AND alpha's named read would raise HttpError(503, 'uncertain').
        with self.subTest(case='page1-items-5-plus-named-503'):
            wait_calls = []
            named_calls = []

            def fake_wait(project_id, principal, args, actor, scope):
                if project_id != self.project:
                    return self.real_wait(project_id, principal, args, actor, scope)
                wait_calls.append(list(args))
                return _valid_wait_page(items=5)

            def fake_named(project_id, now, principal, actor):
                if project_id != self.project:
                    return self.real_named(project_id, now, principal, actor)
                named_calls.append(project_id)
                raise http_service.HttpError(503, 'uncertain', 'Named snapshot uncertain')

            with mock.patch.object(self.backend, 'waiting_read', side_effect=fake_wait), \
                    mock.patch.object(self.backend, 'owed_snapshot', side_effect=fake_named):
                answer = self.request('GET', '/v1/me/owed', token=self.vera)
            self.assertEqual(200, answer.status, answer.data)
            self.assertEqual(['beta-ok'], [r['task'] for r in answer.data['items']], answer.data)
            self.assertEqual([{'project': self.project, 'reason': 'unexpected_shape'}],
                             answer.data['unavailable'], answer.data)
            self.assertFalse(answer.data['complete'])
            self.assertEqual(1, len(wait_calls), wait_calls)
            self.assertEqual(0, len(named_calls), named_calls)

        # Case 2: alpha page 1 is valid, page 2 returns items=5, AND alpha's named read raises 503.
        with self.subTest(case='page2-items-5-plus-named-503'):
            wait_calls = []
            named_calls = []
            p1 = _valid_wait_page(
                items=[_wait_item('alpha-p1', self.ids['carl'])],
                total=101,
                next_offset=100,
            )

            def fake_wait_p2(project_id, principal, args, actor, scope):
                if project_id != self.project:
                    return self.real_wait(project_id, principal, args, actor, scope)
                wait_calls.append(list(args))
                return p1 if len(wait_calls) == 1 else _valid_wait_page(items=5)

            def fake_named_p2(project_id, now, principal, actor):
                if project_id != self.project:
                    return self.real_named(project_id, now, principal, actor)
                named_calls.append(project_id)
                raise http_service.HttpError(503, 'uncertain', 'Named snapshot uncertain')

            with mock.patch.object(self.backend, 'waiting_read', side_effect=fake_wait_p2), \
                    mock.patch.object(self.backend, 'owed_snapshot', side_effect=fake_named_p2):
                answer = self.request('GET', '/v1/me/owed', token=self.vera)
            self.assertEqual(200, answer.status, answer.data)
            self.assertEqual(['beta-ok'], [r['task'] for r in answer.data['items']], answer.data)
            self.assertEqual([{'project': self.project, 'reason': 'unexpected_shape'}],
                             answer.data['unavailable'], answer.data)
            self.assertFalse(answer.data['complete'])
            self.assertEqual(2, len(wait_calls), wait_calls)
            self.assertEqual(0, len(named_calls), named_calls)

        # Case 3: CLI work.owed also skips the redundant named snapshot when wread is already malformed.
        with self.subTest(case='cli-owed-page1-items-5-skips-named'):
            named_calls = []

            def bad_waits_read(*_args, **_kwargs):
                return _valid_wait_page(items=5)

            def spy_named_rows(*_args, **_kwargs):
                named_calls.append(True)
                return {'items': [], 'named_due': {}, 'lane_by_task': {}, 'unreadable': [], 'unreadable_tasks': []}

            with mock.patch.object(waits, 'read', side_effect=bad_waits_read), \
                    mock.patch.object(work, 'owed_snapshot_rows', side_effect=spy_named_rows):
                cli_out = work.owed([], self.ids['vera'], {}, ['--json'], project='alpha', now=NOW)
            self.assertEqual([], cli_out['items'], cli_out)
            self.assertEqual([{'project': 'alpha', 'reason': 'unexpected_shape'}],
                             cli_out['unavailable'], cli_out)
            self.assertFalse(cli_out['complete'])
            self.assertEqual(0, len(named_calls), named_calls)

        # Case 4: C3 locked re-check still suppresses alpha when demoted during malformed page 1 + named 503.
        with self.subTest(case='page1-items-5-plus-named-503-with-demotion'):
            wait_calls = []
            named_calls = []

            def fake_wait_demote(project_id, principal, args, actor, scope):
                if project_id != self.project:
                    return self.real_wait(project_id, principal, args, actor, scope)
                wait_calls.append(list(args))
                self.service.state['memberships'][self.project].pop(self.ids['vera'], None)
                return _valid_wait_page(items=5)

            def fake_named_demote(project_id, now, principal, actor):
                if project_id != self.project:
                    return self.real_named(project_id, now, principal, actor)
                named_calls.append(project_id)
                raise http_service.HttpError(503, 'uncertain', 'Named snapshot uncertain')

            with mock.patch.object(self.backend, 'waiting_read', side_effect=fake_wait_demote), \
                    mock.patch.object(self.backend, 'owed_snapshot', side_effect=fake_named_demote):
                answer = self.request('GET', '/v1/me/owed', token=self.vera)
            self.assertEqual(200, answer.status, answer.data)
            self.assertEqual(['beta-ok'], [r['task'] for r in answer.data['items']], answer.data)
            self.assertEqual([], answer.data['unavailable'], answer.data)
            self.assertTrue(answer.data['complete'])
            self.assertEqual(1, len(wait_calls), wait_calls)
            self.assertEqual(0, len(named_calls), named_calls)


class R6DriftSensitivityTests(_SiblingOwedR6Harness):
    """R5-3 (664r5-r3-drift-test-sensitivity): shrink asserts count_drift itself; stale growth uses full pages."""

    def _run_pager_and_http(self, p1, p2):
        pages_direct = [p1, p2]
        direct_idx = {'i': 0}

        def direct_read(_args):
            out = pages_direct[direct_idx['i']]
            direct_idx['i'] += 1
            return out

        merged = work.owed_wait_pages(direct_read, page=100, max_pages=3)

        first_calls = []
        recording = {'active': True}
        observed = {}
        orig_merge = work.merge_owed_project

        def fake_wait(project_id, principal, args, actor, scope):
            if project_id != self.project:
                return self.real_wait(project_id, principal, args, actor, scope)
            if recording['active']:
                first_calls.append(list(args))
            return p1 if _is_first_wait_page(list(args)) else p2

        def spy_merge(pid, now, wread, named, *, actor=None):
            if pid == self.project and 'wread' not in observed:
                observed['wread'] = dict(wread)
            return orig_merge(pid, now, wread, named, actor=actor)

        with mock.patch.object(self.backend, 'waiting_read', side_effect=fake_wait), \
                mock.patch.object(work, 'merge_owed_project', side_effect=spy_merge):
            first, tasks = self._collect_owed_pages(
                self.vera, on_first_done=lambda: recording.__setitem__('active', False))
        return merged, first, tasks, first_calls, observed.get('wread')

    def test_R6_R5_3_shrink_asserts_drift_and_stale_growth_uses_full_pages(self):
        def assert_snapshot_pages(calls, first_page):
            first_args = ['--on-me', '--limit', '100', '--offset', '0', '--stale-offset', '0']
            second_args = ['--on-me', '--limit', '100', '--offset',
                           str(first_page.get('next_offset') or 0), '--stale-offset',
                           str(first_page.get('stale_next_offset') or 0)]
            expected = [first_args, second_args]
            self.assertEqual(expected, calls[:2], calls)
            self.assertEqual(expected, calls[2:], calls)

        # 1. Fresh-total shrink (101 -> 100) with a full 100-item page 1 and empty page 2:
        #    asserts the detected count_drift flag itself (independent of total > len(items)).
        with self.subTest(case='total-shrink-101-to-100-asserts-drift'):
            p1 = _valid_wait_page(
                items=_wait_batch('alpha-fs', 100, self.ids['carl'], start_idx=0, base=NOW - 10 * H),
                total=101,
                next_offset=100,
            )
            p2 = _valid_wait_page(items=[], total=100, next_offset=None)
            merged, first, tasks, calls, wread = self._run_pager_and_http(p1, p2)
            self.assertTrue(merged.get('count_drift'), merged)
            assert_snapshot_pages(calls, p1)
            self.assertIn('beta-ok', tasks)
            self.assertTrue(first['truncated'], first)
            self.assertFalse(first['complete'], first)
            self.assertTrue(wread.get('count_drift'), wread)

        # 2. Stale-count growth (101 -> 102) with FULL page sizes (100 stale on page 1 + 2 stale on page 2):
        #    len(stale) == 102 >= stale_count (101) and stale_next_offset is None, so public HTTP
        #    truncated/complete depends strictly on count_drift detection.
        with self.subTest(case='stale-growth-101-to-102-full-pages'):
            p1 = _valid_wait_page(
                stale=_wait_batch('alpha-sg', 100, self.ids['carl'], start_idx=0, base=NOW - 400 * H),
                stale_count=101,
                stale_next_offset=100,
            )
            p2 = _valid_wait_page(
                stale=_wait_batch('alpha-sg', 2, self.ids['carl'], start_idx=100, base=NOW - 400 * H),
                stale_count=102,
                stale_next_offset=None,
            )
            merged, first, tasks, calls, wread = self._run_pager_and_http(p1, p2)
            self.assertEqual(102, len(merged['stale']))
            self.assertIsNone(merged['stale_next_offset'])
            self.assertTrue(merged.get('count_drift'), merged)
            assert_snapshot_pages(calls, p1)
            self.assertIn('beta-ok', tasks)
            self.assertEqual(102, len(wread['stale']))
            self.assertTrue(first['truncated'], first)
            self.assertFalse(first['complete'], first)
            self.assertTrue(wread.get('count_drift'), wread)

        # 3. Stale-count shrink (101 -> 100) asserting count_drift itself.
        with self.subTest(case='stale-shrink-101-to-100-asserts-drift'):
            p1 = _valid_wait_page(
                stale=_wait_batch('alpha-ss', 100, self.ids['carl'], start_idx=0, base=NOW - 400 * H),
                stale_count=101,
                stale_next_offset=100,
            )
            p2 = _valid_wait_page(stale=[], stale_count=100, stale_next_offset=None)
            merged, first, tasks, calls, wread = self._run_pager_and_http(p1, p2)
            self.assertTrue(merged.get('count_drift'), merged)
            assert_snapshot_pages(calls, p1)
            self.assertIn('beta-ok', tasks)
            self.assertTrue(first['truncated'], first)
            self.assertFalse(first['complete'], first)
            self.assertTrue(wread.get('count_drift'), wread)

        # 4. Stale-count null -> 0 with full fresh pages (100 + 1 = 101): asserts count_drift itself
        #    and public HTTP truncated/complete (also ensures this method fails first on a7279657).
        with self.subTest(case='stale-null-to-zero-full-pages'):
            p1 = _valid_wait_page(
                items=_wait_batch('alpha-sn', 100, self.ids['carl'], start_idx=0, base=NOW - 10 * H),
                total=101,
                next_offset=100,
                stale=[],
                stale_count=None,
                stale_next_offset=None,
            )
            p2 = _valid_wait_page(
                items=_wait_batch('alpha-sn', 1, self.ids['carl'], start_idx=100, base=NOW - 10 * H),
                total=101,
                next_offset=None,
                stale=[],
                stale_count=0,
                stale_next_offset=None,
            )
            merged, first, tasks, calls, wread = self._run_pager_and_http(p1, p2)
            self.assertTrue(merged.get('count_drift'), merged)
            assert_snapshot_pages(calls, p1)
            self.assertIn('beta-ok', tasks)
            self.assertTrue(first['truncated'], first)
            self.assertFalse(first['complete'], first)
            self.assertTrue(wread.get('count_drift'), wread)


if __name__ == '__main__':
    unittest.main()
