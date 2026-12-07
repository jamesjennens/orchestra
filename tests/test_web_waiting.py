"""HTTP routes and web UI tests for Slice 2 (kittrial-5bb.598, §§2.2, 2.3, 6, Matrix #16).

Covers:
* ``GET /v1/projects/{pid}/waiting`` (CAP_READ, scoping, filters, pagination, zero metrics)
* ``POST /v1/projects/{pid}/waiting/snooze`` (CAP_COORDINATE, 422/409/404/403, anti-self-suppression, expiry)
* ``GET /v1/projects/{pid}/waiting/metrics`` (CAP_READ, zero task text, resolved_members, days validation)
* ``GET /v1/projects/{pid}`` (``overdue_escalations`` summary)
* ``GET /v1/me/work`` (``waiting_on_you`` across memberships)
* ``tests/web_waiting_page.mjs`` under Node (when node is installed)
"""
from datetime import datetime, timedelta, timezone
import json
import shutil
import subprocess
import sys
import unittest
from pathlib import Path

KIT = Path(__file__).resolve().parents[1]
if str(KIT) not in sys.path:
    sys.path.insert(0, str(KIT))
if str(KIT / 'tests') not in sys.path:
    sys.path.insert(0, str(KIT / 'tests'))

import lane_state
from requirements import canonical_bytes
from test_http_service import ServerHarness


def _iso(dt):
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace('+00:00', 'Z')


class _WaitingHttpBase(ServerHarness):
    """Shared HTTP waiting fixture (owner olive, coordinator cora, contributor rory/carl, outsider otto)."""

    SECRET_TITLE = 'TOP-SECRET-PROJECT-ALPHA-TITLE-99182'

    def setUp(self):
        super().setUp()
        self.admin = self.admin_token()
        self.ids = {}
        for name in ('olive', 'cora', 'rory', 'carl', 'otto'):
            self.ids[name] = self.create_account(self.admin, name, name + '-password-1')
        for name in ('olive', 'cora', 'rory', 'carl', 'otto'):
            setattr(self, name, self.login(name, name + '-password-1')[0])
        self.project = self.create_project(self.olive, 'Alpha')
        self.other = self.create_project(self.otto, 'Elsewhere')
        for name, role in (('cora', 'coordinator'), ('rory', 'contributor'), ('carl', 'contributor')):
            res = self.request('PUT', f'/v1/projects/{self.project}/members/{self.ids[name]}',
                               {'role': role}, token=self.olive)
            self.assertEqual(200, res.status, res.data)

        self.task_coord = self.create_task(self.olive, self.project, self.SECRET_TITLE).data['id']
        self.task_rev = self.create_task(self.olive, self.project, 'Reviewer task secret-rev-441').data['id']
        self.task_silent = self.create_task(self.olive, self.project, 'Silent task secret-sil-772').data['id']
        for tid in (self.task_coord, self.task_rev, self.task_silent):
            cl = self.request('POST', f'/v1/projects/{self.project}/tasks/{tid}/claim', {}, token=self.carl)
            self.assertEqual(200, cl.status, cl.data)

    def _now_dt(self):
        return datetime.fromtimestamp(self.service._now(), tz=timezone.utc)

    def _plant_wait(self, task_id, actor, *, waiting_on='coordinator', state='waiting-on-coordinator',
                    hours_ago=8, expect_hours=2, answered_by=None):
        now = self._now_dt()
        started = now - timedelta(hours=hours_ago)
        expect = started + timedelta(hours=expect_hours)
        cp_id = f'cp-{task_id}'
        cp_payload = {
            'schema_version': 1, 'task': task_id, 'intent': 'work',
            'summary': 'waiting on ' + waiting_on, 'next_action': 'wait',
            'acceptance': 'done', 'open_items': [], 'previous': None,
        }
        ls_payload = {
            'schema_version': 1, 'task': task_id, 'checkpoint': cp_id,
            'state': state, 'waiting_on': waiting_on, 'expect_by': _iso(expect),
        }
        comments = self.backend.state['tasks'][task_id].setdefault('comments', [])
        comments.append({
            'id': cp_id, 'issue_id': task_id, 'author': actor, 'created_at': _iso(started),
            'text': 'Kind: task-checkpoint-v1\n' + canonical_bytes(cp_payload).decode(),
        })
        comments.append({
            'id': f'ls-{task_id}', 'issue_id': task_id, 'author': actor,
            'created_at': _iso(started + timedelta(seconds=1)),
            'text': lane_state.PREFIX + canonical_bytes(ls_payload).decode(),
        })
        if answered_by is not None:
            comments.append({
                'id': f'ans-{task_id}', 'issue_id': task_id, 'author': answered_by,
                'created_at': _iso(started + timedelta(hours=1)),
                'text': 'VERIFIED: looks good.',
            })

    def _age_task_silent(self, task_id, hours_ago=10):
        now = self._now_dt()
        old = _iso(now - timedelta(hours=hours_ago))
        row = self.backend.state['tasks'][task_id]
        row['created_at'] = old
        row['updated_at'] = old
        row['comments'] = []


class WaitingHttpRouteTests(_WaitingHttpBase):
    """HTTP route tests with owner (olive), coordinator (cora), reviewer (rory), contributor (carl), outsider (otto)."""

    def test_non_member_refused_with_no_task_text(self):
        """Matrix #16: outsider gets 403/404 across all 3 /waiting* routes with zero task text."""
        self._plant_wait(self.task_coord, self.ids['carl'], waiting_on='coordinator')
        until = _iso(self._now_dt() + timedelta(hours=6))

        for method, path, body in (
            ('GET', f'/v1/projects/{self.project}/waiting', None),
            ('GET', f'/v1/projects/{self.project}/waiting/metrics', None),
            ('POST', f'/v1/projects/{self.project}/waiting/snooze',
             {'task': self.task_coord, 'episode_id': 'a' * 32, 'reason': 'nope', 'until': until}),
        ):
            res = self.request(method, path, body, token=self.otto)
            self.assertIn(res.status, (403, 404), f'{method} {path}: {res.status} {res.data}')
            raw = json.dumps(res.data)
            self.assertNotIn(self.SECRET_TITLE, raw)
            self.assertNotIn(self.task_coord, raw)

    def test_waiting_read_scope_filters_pagination_and_display_names(self):
        self._plant_wait(self.task_coord, self.ids['carl'], waiting_on='coordinator', hours_ago=10)
        self._plant_wait(self.task_rev, self.ids['carl'], waiting_on=self.ids['rory'],
                         state='waiting-on-review', hours_ago=6)
        self._age_task_silent(self.task_silent, hours_ago=10)

        # Coordinator sees all waits + silent lane, can_snooze=True, oldest-first.
        res = self.request('GET', f'/v1/projects/{self.project}/waiting', token=self.cora)
        self.assertEqual(200, res.status, res.data)
        body = res.data
        self.assertEqual('all', body['scope'])
        self.assertTrue(body['can_snooze'])
        self.assertEqual(2, body['total'])
        self.assertEqual(2, body['overdue_count'])
        self.assertEqual(1, body['silent_count'])
        self.assertEqual([self.task_coord, self.task_rev], [i['task'] for i in body['items']])
        self.assertEqual('carl', body['items'][0]['display_name'])
        self.assertEqual('coordinator', body['items'][0]['waiting_on_name'])
        self.assertEqual('rory', body['items'][1]['waiting_on_name'])
        self.assertNotIn('by_target', body)

        # filter=on-me for coordinator shows coordinator wait + silent lane, not rory's named wait.
        on_me = self.request('GET', f'/v1/projects/{self.project}/waiting?filter=on-me', token=self.cora)
        self.assertEqual(200, on_me.status, on_me.data)
        self.assertEqual([self.task_coord], [i['task'] for i in on_me.data['items']])
        self.assertEqual(1, on_me.data['silent_count'])

        # Reviewer (non-coordinator) sees waits addressed to rory with scope=own and can_snooze=False.
        rev_on_me = self.request('GET', f'/v1/projects/{self.project}/waiting?filter=on-me', token=self.rory)
        self.assertEqual(200, rev_on_me.status, rev_on_me.data)
        self.assertEqual('own', rev_on_me.data['scope'])
        self.assertFalse(rev_on_me.data['can_snooze'])
        self.assertEqual([self.task_rev], [i['task'] for i in rev_on_me.data['items']])

        # Pagination via limit=1 + next_cursor.
        p1 = self.request('GET', f'/v1/projects/{self.project}/waiting?limit=1', token=self.cora)
        self.assertEqual(200, p1.status)
        self.assertEqual([self.task_coord], [i['task'] for i in p1.data['items']])
        self.assertIsNotNone(p1.data['next_cursor'])
        p2 = self.request('GET', f"/v1/projects/{self.project}/waiting?limit=1&cursor={p1.data['next_cursor']}",
                          token=self.cora)
        self.assertEqual(200, p2.status)
        self.assertEqual([self.task_rev], [i['task'] for i in p2.data['items']])
        self.assertIsNone(p2.data['next_cursor'])

        # Invalid query parameters refused 400.
        for bad_q in ('?filter=bogus', '?filter=on-me&role=coordinator', '?silent_hours=0', '?silent_hours=999'):
            bad = self.request('GET', f'/v1/projects/{self.project}/waiting{bad_q}', token=self.cora)
            self.assertEqual(400, bad.status, f'{bad_q}: {bad.data}')

    def test_snooze_http_route_validation_authority_renewal_and_expiry(self):
        self._plant_wait(self.task_coord, self.ids['carl'], waiting_on='coordinator', hours_ago=8)
        self._plant_wait(self.task_rev, self.ids['carl'], waiting_on=self.ids['rory'],
                         state='waiting-on-review', hours_ago=6)
        listing = self.request('GET', f'/v1/projects/{self.project}/waiting', token=self.cora).data
        ep_coord = next(i['episode_id'] for i in listing['items'] if i['task'] == self.task_coord)
        ep_rev = next(i['episode_id'] for i in listing['items'] if i['task'] == self.task_rev)
        now = self._now_dt()

        # Contributor refused 403.
        forb = self.request('POST', f'/v1/projects/{self.project}/waiting/snooze', {
            'task': self.task_coord, 'episode_id': ep_coord,
            'reason': 'not allowed', 'until': _iso(now + timedelta(hours=4)),
        }, token=self.carl)
        self.assertEqual(403, forb.status, forb.data)

        # Missing `until` refused 422 (#13).
        no_until = self.request('POST', f'/v1/projects/{self.project}/waiting/snooze', {
            'task': self.task_coord, 'episode_id': ep_coord, 'reason': 'no end time',
        }, token=self.cora)
        self.assertEqual(422, no_until.status, no_until.data)

        # Unknown episode refused 404.
        missing = self.request('POST', f'/v1/projects/{self.project}/waiting/snooze', {
            'task': self.task_coord, 'episode_id': 'deadbeef12345678',
            'reason': 'nope', 'until': _iso(now + timedelta(hours=4)),
        }, token=self.cora)
        self.assertEqual(404, missing.status, missing.data)

        # Coordinator snoozes coordinator wait -> waited_on_party=True, suppresses_owner_notice=False.
        before_marker = self.backend._wait_activity_marker(self.backend.state['tasks'][self.task_coord])
        s1 = self.request('POST', f'/v1/projects/{self.project}/waiting/snooze', {
            'task': self.task_coord, 'episode_id': ep_coord,
            'reason': 'Waiting on CI batch', 'until': _iso(now + timedelta(hours=4)),
        }, token=self.cora)
        self.assertEqual(201, s1.status, s1.data)
        self.assertTrue(s1.data['waited_on_party'])
        self.assertFalse(s1.data['suppresses_owner_notice'])
        self.assertEqual(1, s1.data['snooze_count'])
        # Wake marker unchanged after snooze (#31).
        after_marker = self.backend._wait_activity_marker(self.backend.state['tasks'][self.task_coord])
        self.assertEqual(before_marker, after_marker)

        # 2nd snooze succeeds; 3rd snooze returns 409 (#29).
        s2 = self.request('POST', f'/v1/projects/{self.project}/waiting/snooze', {
            'task': self.task_coord, 'episode_id': ep_coord,
            'reason': 'Second renewal', 'until': _iso(now + timedelta(hours=8)),
        }, token=self.cora)
        self.assertEqual(201, s2.status, s2.data)
        self.assertEqual(2, s2.data['snooze_count'])
        s3 = self.request('POST', f'/v1/projects/{self.project}/waiting/snooze', {
            'task': self.task_coord, 'episode_id': ep_coord,
            'reason': 'Third renewal', 'until': _iso(now + timedelta(hours=12)),
        }, token=self.cora)
        self.assertEqual(409, s3.status, s3.data)

        # Non-waited-on human owner (olive) snoozing rory's wait -> suppresses_owner_notice=True and may do 3rd.
        for idx in (1, 2, 3):
            r = self.request('POST', f'/v1/projects/{self.project}/waiting/snooze', {
                'task': self.task_rev, 'episode_id': ep_rev,
                'reason': f'Owner snooze {idx}', 'until': _iso(now + timedelta(hours=idx * 3)),
            }, token=self.olive)
            self.assertEqual(201, r.status, f'try {idx}: {r.data}')
            self.assertFalse(r.data['waited_on_party'])
            self.assertTrue(r.data['suppresses_owner_notice'])

        # Wait stays visible while snoozed, and auto-expires once clock advances past `until`.
        mid = self.request('GET', f'/v1/projects/{self.project}/waiting', token=self.cora).data
        self.assertEqual(2, mid['total'])
        self.assertEqual(2, mid['snoozed_count'])
        future_epoch = (now + timedelta(hours=20)).timestamp()
        orig_now = self.service._now
        try:
            self.service._now = lambda: future_epoch
            later = self.request('GET', f'/v1/projects/{self.project}/waiting', token=self.cora).data
        finally:
            self.service._now = orig_now
        self.assertEqual(2, later['total'])
        self.assertEqual(0, later['snoozed_count'])
        self.assertTrue(all(not i['snoozed'] for i in later['items']))

    def test_metrics_route_contains_no_task_text_and_includes_resolved_members(self):
        self._plant_wait(self.task_coord, self.ids['carl'], waiting_on='coordinator', hours_ago=8)
        self._plant_wait(self.task_rev, self.ids['carl'], waiting_on='coordinator', hours_ago=5,
                         answered_by=self.ids['cora'])

        # Readable by any CAP_READ member (contributor carl included).
        res = self.request('GET', f'/v1/projects/{self.project}/waiting/metrics?days=14', token=self.carl)
        self.assertEqual(200, res.status, res.data)
        raw = json.dumps(res.data)
        self.assertNotIn(self.SECRET_TITLE, raw)
        self.assertNotIn('Reviewer task secret-rev-441', raw)
        self.assertNotIn(self.task_coord, raw)
        self.assertEqual(14, res.data['days'])
        coord_rows = [r for r in res.data['by_target'] if r['waiting_on'] == 'coordinator']
        self.assertTrue(coord_rows)
        self.assertTrue(any(r.get('resolved_members') for r in coord_rows))
        self.assertTrue(any(r['actor'] == self.ids['cora'] and r['actor_name'] == 'cora'
                            for r in res.data['by_actor']))

        # Invalid days -> 400.
        self.assertEqual(400, self.request('GET', f'/v1/projects/{self.project}/waiting/metrics?days=0',
                                           token=self.carl).status)
        self.assertEqual(400, self.request('GET', f'/v1/projects/{self.project}/waiting/metrics?days=91',
                                           token=self.carl).status)

    def test_project_get_overdue_escalations_and_me_work_waiting_on_you(self):
        self._plant_wait(self.task_coord, self.ids['carl'], waiting_on='coordinator', hours_ago=8)
        self._age_task_silent(self.task_silent, hours_ago=10)

        proj = self.request('GET', f'/v1/projects/{self.project}', token=self.cora)
        self.assertEqual(200, proj.status, proj.data)
        oe = proj.data.get('overdue_escalations')
        self.assertIsInstance(oe, dict)
        self.assertEqual(1, oe['total'])
        self.assertEqual(1, oe['overdue_count'])
        self.assertEqual(1, oe['silent_count'])

        # My work for coordinator includes waiting_on_you with the coordinator wait + silent lane.
        work_cora = self.request('GET', '/v1/me/work', token=self.cora)
        self.assertEqual(200, work_cora.status, work_cora.data)
        woy = work_cora.data.get('waiting_on_you')
        self.assertIsInstance(woy, dict)
        self.assertEqual(1, woy['total'])
        self.assertEqual(1, woy['overdue_count'])
        self.assertEqual(1, woy['silent_lanes_count'])
        self.assertEqual([self.task_coord], [i['task'] for i in woy['items']])
        self.assertEqual([self.task_silent], [s['task'] for s in woy['silent']])

        # My work for outsider (not in Alpha) contains zero items from Alpha.
        work_otto = self.request('GET', '/v1/me/work', token=self.otto)
        self.assertEqual(200, work_otto.status, work_otto.data)
        self.assertEqual(0, work_otto.data['waiting_on_you']['total'])
        self.assertNotIn(self.SECRET_TITLE, json.dumps(work_otto.data))


class WaitingWebPageNodeTests(unittest.TestCase):
    """Runs tests/web_waiting_page.mjs under Node against web/js/views/waiting.js, work.js, project.js."""

    def test_waiting_web_ui_under_node(self):
        node = shutil.which('node')
        if not node:
            self.skipTest('node is not installed on this host')
        cmd = [
            node,
            str(KIT / 'tests' / 'web_waiting_page.mjs'),
            (KIT / 'tests' / 'web_dom_shim.mjs').as_uri(),
            (KIT / 'web' / 'js' / 'api.js').as_uri(),
            (KIT / 'web' / 'js' / 'routes.js').as_uri(),
            (KIT / 'web' / 'js' / 'views' / 'waiting.js').as_uri(),
            (KIT / 'web' / 'js' / 'views' / 'work.js').as_uri(),
            (KIT / 'web' / 'js' / 'views' / 'project.js').as_uri(),
        ]
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=60, check=False)
        self.assertEqual(0, proc.returncode, f'node failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}')
        obs = json.loads(proc.stdout)

        # Routes & switcher
        self.assertEqual({'name': 'waiting', 'params': {'pid': 'alpha'}}, obs['matched'])
        self.assertEqual('Waiting', obs['sectionLabel'])
        self.assertEqual('/p/beta/waiting', obs['switched']['path'])
        self.assertFalse(obs['switched']['fellBack'])

        # SHOULD-9: default Open waits load NEVER calls /waiting/metrics
        self.assertFalse(obs['metricsCalledOnDefaultLoad'])

        # Oldest-first rows + silent section + explicit stage chips + XSS safety
        self.assertEqual(['alpha-1', 'alpha-2', 'alpha-3', 'alpha-4'], obs['waitRowOrder'])
        self.assertEqual(['wait', 'wait', 'wait', 'silent-lane'], obs['waitRowKinds'])
        stages = {c['stage']: c['text'] for c in obs['stageChipValues']}
        self.assertEqual('+24h Project-wide', stages['project-visible'])
        self.assertEqual('+4h Owner NOT reached', stages['owner-not-reached'])
        self.assertEqual('+4h Owner told', stages['owner-notified'])
        self.assertEqual('Overdue', stages['overdue'])
        self.assertEqual(1, obs['antiSuppressCount'])
        self.assertEqual(0, obs['scriptTagCount'])

        # Filter + snooze form 422 / 409 / 503-retry / 201
        self.assertTrue(obs['onMeCalled'])
        self.assertIn('until', obs['err422'].lower())
        self.assertIn('2 times', obs['err409'])
        self.assertIn('c-sn-503', obs['err503'])
        self.assertTrue(obs['ridBeforeRetry'])
        self.assertEqual(obs['ridBeforeRetry'], obs['ridAfterRetry'])
        self.assertEqual('', obs['errAfterOk'])
        self.assertEqual(4, len(obs['snoozePayloads']))

        # Metrics tab lazily loads /waiting/metrics?days=14
        self.assertTrue(obs['metricsCalledOnTab'])
        self.assertTrue(any('Coord Sam' in t for t in obs['targetTableText']))
        self.assertTrue(any('Coord Sam' in t for t in obs['actorTableText']))

        # My work Waiting on you panel & project overview lazy Wait times panel + banner
        self.assertTrue(obs['myWorkHasWaitingPanel'])
        self.assertIn('Waiting on you', obs['myWorkWaitingText'])
        self.assertIn('alpha-2', obs['myWorkWaitingText'])
        self.assertIn('alpha-4', obs['myWorkWaitingText'])
        self.assertIn('2waitonyou', obs['myWorkKeyText'].replace(' ', ''))
        self.assertIn('Wait times (14 days)', obs['overviewWaitTimesText'])
        self.assertIn('3 answered', obs['overviewWaitTimesText'])
        self.assertIn('2 overdue wait(s)', obs['overviewBannerText'])
        self.assertIn('1 owner NOT reached', obs['overviewBannerText'])

        # r9 MUST 3, 4, 5 UI checks: unavailable project banner, unavailable My work panel/key,
        # damaged snooze journal banner on Waiting page, and silent-lane pager.
        self.assertEqual('true', obs['overviewUnavailAttr'])
        self.assertIn('unavailable', obs['overviewUnavailBannerText'].lower())
        self.assertTrue(obs['homeUnavailHasPanel'])
        self.assertIn('alpha', obs['homeUnavailBannerText'])
        self.assertNotIn('0waitonyou', obs['homeUnavailText'].replace(' ', ''))
        self.assertIn('unreadable or damaged', obs['journalWarnText'].lower())
        self.assertTrue(obs['hasSilentPager'])
        self.assertIn('1 of 3', obs['silentPagerText'])

        # r10 MUST 2 & MUST 3 DOM checks:
        # (a) 1 good project + 1 skipped project -> panel shows Unavailable chip + banner (no exact count chip)
        self.assertTrue(obs['homeMixedUnavailHasPanel'])
        self.assertTrue(obs['homeMixedUnavailHasPartialChip'])
        self.assertEqual(0, obs['homeMixedUnavailNavCountLen'])
        self.assertIn('beta', obs['homeMixedUnavailBannerText'])
        # (b) 101 distinct waits clipped to 100 -> headline omits clipped '100 wait on you', shows truncation banner, panel shows 101
        self.assertFalse(obs['home101HasKey'])
        self.assertFalse(obs['home101HasClippedHeadline'])
        self.assertTrue(obs['home101HasTruncBanner'])
        self.assertIn('101', obs['home101PanelText'])

        # r12 MUST 2 DOM checks: unreadable task + 0 known waits vs clean 0-wait project
        self.assertNotIn('No open waits', obs['unreadableOnlyText'])
        self.assertIn('Wait coverage incomplete', obs['unreadableOnlyText'])
        self.assertIn('1 unreadable', obs['unreadableOnlyText'])
        self.assertIn('Counts partial', obs['unreadableOnlyText'])
        self.assertIn('could not be read', obs['unreadableTaskBannerText'])
        self.assertNotIn('Snooze history', obs['unreadableTaskBannerText'])
        self.assertEqual(0, obs['unreadableJournalBannerCount'])
        self.assertEqual(1, obs['unreadableSectionCount'])
        self.assertIn('No open waits', obs['cleanEmptyText'])
        self.assertEqual(0, obs['cleanEmptyUnreadableBannerCount'])
        # r13 REQUIRED (no-literal-null / .630 J5): zero literal 'null'/'undefined' text nodes on clean, unreadable, and default Waiting panels
        self.assertEqual(0, obs['cleanEmptyNullNodes'])
        self.assertEqual(0, obs['unreadableOnlyNullNodes'])
        self.assertEqual(0, obs['defaultPageNullNodes'])
        self.assertNotIn('null', obs['cleanEmptyText'].lower())
        self.assertNotIn('undefined', obs['cleanEmptyText'].lower())
        self.assertNotIn('null', obs['unreadableOnlyText'].lower())
        self.assertEqual('true', obs['overviewUnreadablePartialAttr'])
        self.assertIn('1 unreadable task(s)', obs['overviewUnreadableBannerText'])
        self.assertNotIn('Snooze history', obs['overviewUnreadableBannerText'])
        self.assertTrue(obs['homeUnreadableHasPanel'])
        self.assertFalse(obs['homeUnreadableHasKey'])
        self.assertIn('1 unreadable', obs['homeUnreadablePanelText'])
        self.assertIn('Partial', obs['homeUnreadablePanelText'])
        self.assertNotIn('Snooze history', obs['homeUnreadablePanelText'])

        # kittrial-5bb.644 DOM checks (block 10): stale group + pager, flagged-task advisory, damage chips,
        # no-wait ids, age-bound banner; My work lists the stale wait with stale and flagged chips.
        self.assertEqual(1, obs['staleSectionCount'])
        self.assertEqual('2 stale', obs['staleChipText'])
        self.assertEqual(['alpha-9'], obs['staleRowTasks'])
        self.assertIn('1 of 2', obs['stalePagerText'])
        self.assertEqual(1, obs['staleCursorSent'])
        self.assertEqual(['alpha-1', 'alpha-2'], obs['flaggedPageOpenRowTasks'])
        self.assertIn('does not parse', obs['unreadableHistoryBannerText'])
        self.assertIn('no verdict was scanned', obs['unreadableHistoryBannerText'])
        self.assertEqual(1, obs['unreadableHistorySectionCount'])
        self.assertEqual(['alpha-1'], obs['unreadableHistoryTaskIds'])
        self.assertEqual(['#/p/alpha/t/alpha-1'], obs['unreadableHistoryLinks'])
        self.assertIn('Lane A', obs['unreadableHistoryText'])
        self.assertIn('created_at is not ISO-8601', obs['unreadableHistoryText'])
        self.assertEqual(1, obs['flaggedChipCount'])
        self.assertEqual(1, obs['damagedChipCount'])
        self.assertEqual('alpha-1 comment c-1: created_at is not ISO-8601', obs['reasonNodeText'])
        self.assertEqual('1 flagged', obs['unreadableTasksChipText'])
        self.assertEqual(1, obs['noWaitSectionCount'])
        self.assertEqual(2, obs['noWaitChipCount'])  # the summary chip and the fold's count
        self.assertEqual(['alpha-n1', 'alpha-n2'], obs['noWaitLinks'])
        self.assertIn('older than 2400 h', obs['maxAgeBannerText'])
        self.assertIn('3 wait(s)', obs['maxAgeBannerText'])
        self.assertTrue(obs['homeStaleHasPanel'])
        self.assertEqual('1 stale', obs['homeStaleChipText'])
        self.assertEqual('1 flagged', obs['homeFlaggedChipText'])
        self.assertEqual(['alpha-9'], obs['homeStaleRowTasks'])
        self.assertIn('no verdict was scanned', obs['homeStaleText'])


class Slice2R8HttpCounterexampleTests(_WaitingHttpBase):
    """Counterexamples for items 1 (fail-visible summaries), 2 (one-lock authorize+write),
    and 5 (/me/work cache role promotion & demotion)."""

    def _seed_coord_wait(self):
        self._plant_wait(self.task_coord, self.ids['carl'], waiting_on='coordinator', hours_ago=6, expect_hours=2)
        listed = self.request('GET', f'/v1/projects/{self.project}/waiting', token=self.cora)
        self.assertEqual(200, listed.status, listed.data)
        return listed.data['items'][0]['episode_id']

    def test_item1_summaries_report_unavailable_when_waiting_read_fails(self):
        """Item 1: overdue_escalations and /me/work waiting_on_you must surface unavailable
        rather than reporting silent zeros when waiting_read raises HttpError."""
        from unittest import mock
        import http_service
        self._seed_coord_wait()
        with mock.patch.object(self.backend, 'waiting_read',
                               side_effect=http_service.HttpError(403, 'forbidden', 'blocked')):
            proj = self.request('GET', f'/v1/projects/{self.project}', token=self.cora)
            self.assertEqual(200, proj.status, proj.data)
            self.assertTrue(proj.data['overdue_escalations'].get('unavailable'), proj.data['overdue_escalations'])
            me = self.request('GET', '/v1/me/work', token=self.cora)
            self.assertEqual(200, me.status, me.data)
            woy = me.data['waiting_on_you']
            self.assertTrue(woy.get('unavailable'), woy)

    def test_item2_in_process_snooze_holds_one_lock_across_authorize_and_write(self):
        """Item 2 (one-lock): live coordinate authorization and in-process snooze write must
        occur within one continuous store.lock acquisition (zero release between them)."""
        ep = self._seed_coord_wait()
        real_lock = self.service.store.lock
        orig_write = self.backend.waiting_snooze

        class TrackingLock:
            def __init__(self, inner):
                self._inner = inner
                self.depth = 0
            def __enter__(self):
                self._inner.__enter__()
                self.depth += 1
                return self
            def __exit__(self, *args):
                self.depth -= 1
                return self._inner.__exit__(*args)

        tracker = TrackingLock(real_lock)
        depth_at_write = []

        def wrapped_write(*args, **kwargs):
            depth_at_write.append(tracker.depth)
            return orig_write(*args, **kwargs)

        self.service.store.lock = tracker
        try:
            self.backend.waiting_snooze = wrapped_write
            until = _iso(self._now_dt() + timedelta(hours=6))
            res = self.request(
                'POST', f'/v1/projects/{self.project}/waiting/snooze',
                {'task': self.task_coord, 'episode_id': ep, 'reason': 'One lock', 'until': until},
                token=self.cora, key='one-lock-key-1',
            )
        finally:
            self.backend.waiting_snooze = orig_write
            self.service.store.lock = real_lock
        self.assertEqual(201, res.status, res.data)
        self.assertEqual(depth_at_write, [1], f'waiting_snooze ran outside _mutate lock: {depth_at_write}')

    def test_item5_my_work_waiting_reflects_promotion_and_demotion_immediately(self):
        """Item 5 (cache-scope): promoting a contributor to coordinator and demoting back
        must immediately update /v1/me/work waiting_on_you (never serve stale cached scope)."""
        self._seed_coord_wait()
        rory_uid = self.ids['rory']
        prev_ttl = getattr(self.backend, 'READ_CACHE_SECONDS', 0)
        self.backend.READ_CACHE_SECONDS = 20
        try:
            before = self.request('GET', '/v1/me/work', token=self.rory)
            self.assertEqual(200, before.status, before.data)
            self.assertEqual(0, before.data['waiting_on_you']['total'])

            prom = self.request('PUT', f'/v1/projects/{self.project}/members/{rory_uid}',
                                {'role': 'coordinator'}, token=self.olive)
            self.assertEqual(200, prom.status, prom.data)
            after_prom = self.request('GET', '/v1/me/work', token=self.rory)
            self.assertEqual(200, after_prom.status, after_prom.data)
            self.assertEqual(1, after_prom.data['waiting_on_you']['total'],
                             'promoted coordinator received stale cached 0 count')

            dem = self.request('PUT', f'/v1/projects/{self.project}/members/{rory_uid}',
                               {'role': 'contributor'}, token=self.olive)
            self.assertEqual(200, dem.status, dem.data)
            after_dem = self.request('GET', '/v1/me/work', token=self.rory)
            self.assertEqual(200, after_dem.status, after_dem.data)
            self.assertEqual(0, after_dem.data['waiting_on_you']['total'],
                             'demoted contributor received stale cached coordinator rows')
            self.assertEqual([], after_dem.data['waiting_on_you']['items'])
        finally:
            self.backend.READ_CACHE_SECONDS = prev_ttl


class Slice2R9HttpCounterexampleTests(_WaitingHttpBase):
    """Fail-on-r8 HTTP counterexamples for r9 MUST 2, 4, 5, SHOULD O8, and NOTE non-string episode_id."""

    def _seed_coord_wait(self):
        self._plant_wait(self.task_coord, self.ids['carl'], waiting_on='coordinator', hours_ago=6, expect_hours=2)
        listed = self.request('GET', f'/v1/projects/{self.project}/waiting', token=self.cora)
        self.assertEqual(200, listed.status, listed.data)
        return listed.data['items'][0]['episode_id']

    def test_r9_item2_http_503_keeps_comment_id_and_retry_reconciles_without_double_cap(self):
        """MUST 2 (http-retry-audit, MemoryBackend): 503 includes comment_id; retrying with the
        same Idempotency-Key (and no body request_id) reconciles without writing a 2nd audit
        comment, keeping snooze_count=1 and allowing a genuine 2nd renewal."""
        import tempfile
        from unittest import mock
        ep = self._seed_coord_wait()
        until1 = _iso(self._now_dt() + timedelta(hours=6))
        until2 = _iso(self._now_dt() + timedelta(hours=12))
        until3 = _iso(self._now_dt() + timedelta(hours=18))
        with tempfile.TemporaryDirectory() as tmp:
            pdir = Path(tmp) / 'projects' / self.project
            pdir.mkdir(parents=True)
            prev_root = getattr(self.backend, 'root', None)
            self.backend.root = Path(tmp)
            try:
                import wait_snooze
                with mock.patch.object(
                    wait_snooze, 'write_journal_entry',
                    side_effect=OSError('simulated disk full'),
                ):
                    r503 = self.request(
                        'POST', f'/v1/projects/{self.project}/waiting/snooze',
                        {'task': self.task_coord, 'episode_id': ep, 'reason': 'Transient hold', 'until': until1},
                        token=self.cora, key='http-idem-503-retry-1',
                    )
                self.assertEqual(503, r503.status, r503.data)
                err = r503.data.get('error') or {}
                detail = err.get('detail') or {}
                cid = detail.get('comment_id')
                self.assertTrue(cid, f'503 response dropped comment_id: {r503.data}')
                task_row = self.backend.state['tasks'][self.task_coord]
                snooze_comments_after_503 = [
                    c for c in task_row.get('comments') or []
                    if isinstance(c.get('text'), str) and c['text'].startswith('Kind: wait-snooze-v1\n')
                ]
                self.assertEqual(1, len(snooze_comments_after_503))

                # Retry with the EXACT SAME Idempotency-Key (still no body request_id) -> 201 reconciled!
                r_ok = self.request(
                    'POST', f'/v1/projects/{self.project}/waiting/snooze',
                    {'task': self.task_coord, 'episode_id': ep, 'reason': 'Transient hold', 'until': until1},
                    token=self.cora, key='http-idem-503-retry-1',
                )
                self.assertEqual(201, r_ok.status, r_ok.data)
                self.assertTrue(r_ok.data.get('reconciled'), r_ok.data)
                self.assertEqual(cid, r_ok.data.get('comment_id'))
                self.assertEqual(1, r_ok.data.get('snooze_count'))
                snooze_comments_after_retry = [
                    c for c in task_row.get('comments') or []
                    if isinstance(c.get('text'), str) and c['text'].startswith('Kind: wait-snooze-v1\n')
                ]
                self.assertEqual(1, len(snooze_comments_after_retry),
                                 'retry appended a duplicate audit comment')

                # Read agrees: snooze_count == 1
                listed = self.request('GET', f'/v1/projects/{self.project}/waiting', token=self.cora)
                self.assertEqual(200, listed.status, listed.data)
                self.assertEqual(1, listed.data['items'][0]['snooze_count'])

                # Genuine 2nd renewal succeeds (cap not burned by the 503!)
                r2 = self.request(
                    'POST', f'/v1/projects/{self.project}/waiting/snooze',
                    {'task': self.task_coord, 'episode_id': ep, 'reason': 'Second hold', 'until': until2},
                    token=self.cora, key='http-idem-503-retry-2',
                )
                self.assertEqual(201, r2.status, r2.data)
                self.assertEqual(2, r2.data.get('snooze_count'))

                # 3rd renewal refused 409
                r3 = self.request(
                    'POST', f'/v1/projects/{self.project}/waiting/snooze',
                    {'task': self.task_coord, 'episode_id': ep, 'reason': 'Third hold', 'until': until3},
                    token=self.cora, key='http-idem-503-retry-3',
                )
                self.assertEqual(409, r3.status, r3.data)
            finally:
                if prev_root is None:
                    if hasattr(self.backend, 'root'):
                        delattr(self.backend, 'root')
                else:
                    self.backend.root = prev_root

    def test_r9_item4_disk_backed_memory_and_waits_read_match_on_damaged_journal_and_summaries(self):
        """MUST 4 (journal-integrity): disk-backed MemoryBackend and shared waits.read report
        matching damage on one directory, redact filenames for own scope, and propagate partial
        integrity status into project overdue_escalations and /me/work waiting_on_you."""
        import tempfile
        import wait_snooze
        import waits as waits_mod
        self._seed_coord_wait()
        with tempfile.TemporaryDirectory() as tmp:
            pdir = Path(tmp) / 'projects' / self.project
            jdir = pdir / wait_snooze.JOURNAL_DIR
            jdir.mkdir(parents=True)
            (jdir / 'damaged-secret-01.json').write_text('{bad json', encoding='utf-8')
            prev_root = getattr(self.backend, 'root', None)
            self.backend.root = Path(tmp)
            try:
                rows, reg, ops, _ = self.backend._memory_wait_inputs(self.project)
                shared = waits_mod.read(
                    rows, self.ids['cora'], reg, ['--all'], now=self._now_dt(),
                    operators=ops, journal=pdir, scope='all', project=self.project,
                    authority_state=self.service.state,
                )
                http_all = self.request('GET', f'/v1/projects/{self.project}/waiting', token=self.cora)
                self.assertEqual(200, http_all.status, http_all.data)
                self.assertEqual(shared.get('snooze_journal_damaged'), http_all.data.get('snooze_journal_damaged'))
                self.assertEqual(shared.get('snooze_journal_damaged_count'), http_all.data.get('snooze_journal_damaged_count'))
                self.assertEqual(shared.get('snooze_journal_warnings'), http_all.data.get('snooze_journal_warnings'))

                # Restricted contributor (scope='own') sees damage count/warning without filenames
                http_own = self.request('GET', f'/v1/projects/{self.project}/waiting', token=self.rory)
                self.assertEqual(200, http_own.status, http_own.data)
                self.assertEqual('own', http_own.data['scope'])
                self.assertNotIn('snooze_journal_damaged', http_own.data)
                self.assertEqual(1, http_own.data.get('snooze_journal_damaged_count'))
                for wmsg in http_own.data.get('snooze_journal_warnings') or []:
                    self.assertNotIn('damaged-secret-01.json', wmsg)

                # Project summary and /me/work propagate partial + warnings
                proj = self.request('GET', f'/v1/projects/{self.project}', token=self.cora)
                self.assertEqual(200, proj.status, proj.data)
                oe = proj.data['overdue_escalations']
                self.assertTrue(oe.get('partial'), oe)
                self.assertEqual(1, oe.get('snooze_journal_damaged_count'))
                self.assertTrue(oe.get('snooze_journal_warnings'))

                me = self.request('GET', '/v1/me/work', token=self.cora)
                self.assertEqual(200, me.status, me.data)
                woy = me.data['waiting_on_you']
                self.assertTrue(woy.get('partial'), woy)
                self.assertEqual(1, woy.get('snooze_journal_damaged_count'))
                self.assertTrue(woy.get('snooze_journal_warnings'))
            finally:
                if prev_root is None:
                    if hasattr(self.backend, 'root'):
                        delattr(self.backend, 'root')
                else:
                    self.backend.root = prev_root

    def test_r9_item5_http_silent_only_project_pages_with_limit_1_and_silent_next_cursor(self):
        """MUST 5 (silent-lane-paging): a silent-only project returns 1 silent lane per page on
        limit=1 with honest silent_count and walks all pages via silent_next_cursor."""
        old_ts = _iso(self._now_dt() - timedelta(hours=12))
        for tid, row in self.backend.state['tasks'].items():
            if row.get('project_id') == self.project:
                row['status'] = 'closed'
        for idx in range(3):
            tid = f'{self.project}-silent-{idx + 1}'
            self.backend.state['tasks'][tid] = {
                'id': tid, 'project_id': self.project, 'title': f'Silent task {idx + 1}',
                'status': 'in_progress', 'assignee': f'lane-s{idx + 1}',
                'created_at': _iso(self._now_dt() - timedelta(hours=12 - idx)),
                'updated_at': _iso(self._now_dt() - timedelta(hours=12 - idx)),
                'comments': [], 'version': 1,
            }
        seen = []
        cursor = None
        for _ in range(5):
            path = f'/v1/projects/{self.project}/waiting?limit=1'
            if cursor:
                path += f'&silent_cursor={cursor}'
            resp = self.request('GET', path, token=self.cora)
            self.assertEqual(200, resp.status, resp.data)
            self.assertEqual(0, resp.data['total'])
            self.assertEqual([], resp.data['items'])
            self.assertEqual(3, resp.data['silent_count'])
            self.assertEqual(1, len(resp.data['silent']), f'expected 1 silent lane on limit=1: {resp.data["silent"]}')
            seen.append(resp.data['silent'][0]['task'])
            cursor = resp.data.get('silent_next_cursor')
            if cursor is None:
                break
        self.assertEqual(3, len(seen))
        self.assertEqual(3, len(set(seen)))

    def test_r9_item7_o8_hidden_rows_excluded_from_me_work_waiting_on_you(self):
        """SHOULD O8: hidden rows (merge slots, record anchors, event/gate) are excluded from
        both /waiting and /me/work waiting_on_you counts."""
        import reserved_comments
        for tid, row in self.backend.state['tasks'].items():
            if row.get('project_id') == self.project:
                row['status'] = 'closed'
        hidden_specs = [
            ('alpha-merge-slot', {'labels': ['gt:slot']}, []),
            (f'{self.project}-hidden-anchor', {'labels': ['capability']}, [{
                'id': 'c-cap-anc', 'author': self.ids['cora'],
                'created_at': _iso(self._now_dt() - timedelta(hours=9)),
                'text': reserved_comments.CAPABILITY_ENTRY_PREFIX + '{"key":"k1"}',
            }]),
            (f'{self.project}-hidden-event', {'issue_type': 'event'}, []),
        ]
        for tid, extra, extra_comments in hidden_specs:
            self.backend.state['tasks'][tid] = dict({
                'id': tid, 'project_id': self.project, 'title': f'Hidden {tid}',
                'status': 'in_progress', 'assignee': self.ids['carl'],
                'created_at': _iso(self._now_dt() - timedelta(hours=10)),
                'updated_at': _iso(self._now_dt() - timedelta(hours=10)),
                'comments': list(extra_comments), 'version': 1,
            }, **extra)
            self._plant_wait(tid, self.ids['carl'], waiting_on='coordinator', hours_ago=6, expect_hours=2)
        me = self.request('GET', '/v1/me/work', token=self.cora)
        self.assertEqual(200, me.status, me.data)
        self.assertEqual(0, me.data['waiting_on_you']['total'], me.data['waiting_on_you'])
        self.assertEqual([], me.data['waiting_on_you']['items'])

    def test_r9_item8_non_string_episode_id_returns_422_not_500(self):
        """NOTE (Opus): non-string episode_id (e.g. list) on MemoryBackend returns 422, not 500."""
        until = _iso(self._now_dt() + timedelta(hours=6))
        resp = self.request(
            'POST', f'/v1/projects/{self.project}/waiting/snooze',
            {'task': self.task_coord, 'episode_id': ['not-a-string'], 'reason': 'Bad ep', 'until': until},
            token=self.cora, key='bad-ep-list-1',
        )
        self.assertIn(resp.status, (400, 422), resp.data)


class Slice2R10HttpCounterexampleTests(_WaitingHttpBase):
    """Fail-on-r9 HTTP counterexamples for codexrev MUST 1 (null-request-id),
    MUST 2 (skipped-project-coverage), and MUST 3 (headline-first-page)."""

    def _seed_coord_wait(self):
        self._plant_wait(self.task_coord, self.ids['carl'], waiting_on='coordinator', hours_ago=6, expect_hours=2)
        listed = self.request('GET', f'/v1/projects/{self.project}/waiting', token=self.cora)
        self.assertEqual(200, listed.status, listed.data)
        return listed.data['items'][0]['episode_id']

    def test_r10_must1_null_request_id_derives_idempotency_key_and_allows_second_renewal(self):
        """codexrev MUST 1 (null-request-id): body with request_id=null must derive retry identity
        from Idempotency-Key so 503->201 retry reconciles with 1 audit comment and allows a 2nd renewal."""
        import tempfile
        from unittest import mock
        import wait_snooze

        ep = self._seed_coord_wait()
        until1 = _iso(self._now_dt() + timedelta(hours=6))
        until2 = _iso(self._now_dt() + timedelta(hours=12))
        with tempfile.TemporaryDirectory() as tmp:
            pdir = Path(tmp) / 'projects' / self.project
            pdir.mkdir(parents=True)
            prev_root = getattr(self.backend, 'root', None)
            self.backend.root = Path(tmp)
            try:
                body1 = {
                    'task': self.task_coord, 'episode_id': ep,
                    'reason': 'Null request_id first snooze', 'until': until1,
                    'request_id': None,
                }
                with mock.patch.object(wait_snooze, 'write_journal_entry', side_effect=OSError('disk full')):
                    r503 = self.request(
                        'POST', f'/v1/projects/{self.project}/waiting/snooze',
                        body1, token=self.cora, key='null-rid-key-1',
                    )
                self.assertEqual(503, r503.status, r503.data)

                r201 = self.request(
                    'POST', f'/v1/projects/{self.project}/waiting/snooze',
                    body1, token=self.cora, key='null-rid-key-1',
                )
                self.assertEqual(201, r201.status, r201.data)
                self.assertTrue(r201.data.get('reconciled'), r201.data)
                snooze_comments = [
                    c for c in self.backend.state['tasks'][self.task_coord]['comments']
                    if (c.get('text') or '').startswith(wait_snooze.PREFIX)
                ]
                self.assertEqual(1, len(snooze_comments), f'expected 1 audit comment after retry, got {len(snooze_comments)}')

                body2 = {
                    'task': self.task_coord, 'episode_id': ep,
                    'reason': 'Genuine second renewal', 'until': until2,
                    'request_id': None,
                }
                r2 = self.request(
                    'POST', f'/v1/projects/{self.project}/waiting/snooze',
                    body2, token=self.cora, key='null-rid-key-2',
                )
                self.assertEqual(201, r2.status, r2.data)
                self.assertEqual(2, r2.data.get('snooze_count'))
                snooze_comments2 = [
                    c for c in self.backend.state['tasks'][self.task_coord]['comments']
                    if (c.get('text') or '').startswith(wait_snooze.PREFIX)
                ]
                self.assertEqual(2, len(snooze_comments2))
            finally:
                if prev_root is None:
                    if hasattr(self.backend, 'root'):
                        delattr(self.backend, 'root')
                else:
                    self.backend.root = prev_root

    def test_r10_must2_skipped_project_records_waiting_unavailable_with_and_without_good_project(self):
        """codexrev MUST 2 (skipped-project-coverage): when _review_queue raises HttpError for a
        project, waiting_on_you MUST record it in unavailable and set partial=True in both the
        0-good-project case and the 1-good + 1-failed-project case."""
        from unittest import mock
        import http_service

        self._seed_coord_wait()
        # Case A: 0 good projects (only project fails queue read)
        with mock.patch.object(http_service.ApiHandler, '_review_queue',
                               side_effect=http_service.HttpError(503, 'unavailable', 'tracker busy')):
            me0 = self.request('GET', '/v1/me/work', token=self.cora)
        self.assertEqual(200, me0.status, me0.data)
        woy0 = me0.data['waiting_on_you']
        self.assertTrue(woy0.get('partial'), woy0)
        self.assertEqual([{'project': self.project, 'reason': 'unavailable'}], woy0.get('unavailable'))

        # Case B: 1 good project + 1 failed queue-read project with a planted wait
        other_pid = 'beta'
        self.service.state['projects'][other_pid] = {'id': other_pid, 'name': 'Beta', 'archived': False}
        self.service.state['memberships'][other_pid] = {
            self.ids['olive']: 'owner', self.ids['cora']: 'coordinator', self.ids['carl']: 'contributor',
        }
        other_tid = f'{other_pid}-w1'
        self.backend.state['tasks'][other_tid] = {
            'id': other_tid, 'project_id': other_pid, 'title': 'Beta wait',
            'status': 'in_progress', 'assignee': self.ids['carl'],
            'created_at': _iso(self._now_dt() - timedelta(hours=8)),
            'updated_at': _iso(self._now_dt() - timedelta(hours=8)),
            'comments': [], 'version': 1,
        }
        self._plant_wait(other_tid, self.ids['carl'], waiting_on='coordinator', hours_ago=6, expect_hours=2)

        real_rq = http_service.ApiHandler._review_queue
        def flaky_rq(handler_self, pid, *args, **kwargs):
            if pid == other_pid:
                raise http_service.HttpError(503, 'unavailable', 'beta tracker down')
            return real_rq(handler_self, pid, *args, **kwargs)

        with mock.patch.object(http_service.ApiHandler, '_review_queue', flaky_rq):
            me1 = self.request('GET', '/v1/me/work', token=self.cora)
        self.assertEqual(200, me1.status, me1.data)
        woy1 = me1.data['waiting_on_you']
        self.assertTrue(woy1.get('partial'), woy1)
        self.assertEqual([{'project': other_pid, 'reason': 'unavailable'}], woy1.get('unavailable'))
        self.assertEqual(1, woy1.get('total'))

    def test_r10_must3_101_waits_sets_truncated_flag_on_me_work_and_waiting_on_you(self):
        """codexrev MUST 3 (headline-first-page): with 101 distinct waits, /v1/me/work returns
        100 items, total=101, and sets both top-level truncated=True and waiting_on_you.truncated=True."""
        for tid, row in self.backend.state['tasks'].items():
            if row.get('project_id') == self.project:
                row['status'] = 'closed'
        for idx in range(101):
            tid = f'{self.project}-w{idx + 1:03d}'
            self.backend.state['tasks'][tid] = {
                'id': tid, 'project_id': self.project, 'title': f'Wait {idx + 1}',
                'status': 'in_progress', 'assignee': f'lane-w{idx + 1:03d}',
                'created_at': _iso(self._now_dt() - timedelta(hours=8)),
                'updated_at': _iso(self._now_dt() - timedelta(hours=8)),
                'comments': [], 'version': 1,
            }
            self._plant_wait(tid, f'lane-w{idx + 1:03d}', waiting_on='coordinator', hours_ago=4, expect_hours=1)
        me = self.request('GET', '/v1/me/work', token=self.cora)
        self.assertEqual(200, me.status, me.data)
        self.assertTrue(me.data.get('truncated'), 'top-level truncated must be True when waiting_items > 100')
        woy = me.data['waiting_on_you']
        self.assertEqual(101, woy['total'])
        self.assertEqual(100, len(woy['items']))
        self.assertTrue(woy.get('truncated'), woy)

    def _seed_only_unreadable_task(self):
        for tid, row in self.backend.state['tasks'].items():
            if row.get('project_id') == self.project:
                row['status'] = 'closed'
        bad_tid = f'{self.project}-bad-r12'
        self.backend.state['tasks'][bad_tid] = {
            'id': bad_tid, 'project_id': self.project,
            'title': 'SECRET_UNREADABLE_TITLE_598R12',
            'status': 'in_progress', 'assignee': self.ids['carl'],
            'created_at': _iso(self._now_dt() - timedelta(hours=8)),
            'updated_at': _iso(self._now_dt() - timedelta(hours=8)),
            'comments': [],
            'version': 1,
        }
        self._plant_wait(bad_tid, self.ids['carl'], state='waiting-on-coordinator', waiting_on='coordinator', hours_ago=5, expect_hours=2)
        self.backend.state['tasks'][bad_tid]['comments'][0]['created_at'] = 'yesterday'
        return bad_tid

    def test_r12_must1_http_metrics_drops_per_task_unreadable_records_and_keeps_count(self):
        """codexrev r11 MUST 1 (http-metrics-schema): GET /waiting/metrics projects an explicit
        aggregate schema carrying unreadable_count and zero per-task unreadable details.

        kittrial-5bb.644 H2a: a task whose history does not parse strictly is no longer dropped;
        it is read tolerantly and counted in ``unreadable_tasks_count`` (``unreadable_count``
        stays the count of rows dropped even tolerantly, here 0). The metrics carry neither
        per-task list."""
        bad_tid = self._seed_only_unreadable_task()
        met = self.request('GET', f'/v1/projects/{self.project}/waiting/metrics?days=14', token=self.carl)
        self.assertEqual(200, met.status, met.data)
        self.assertEqual(0, met.data.get('unreadable_count'), met.data)
        self.assertEqual(1, met.data.get('unreadable_tasks_count'), met.data)
        self.assertNotIn('unreadable', met.data, 'HTTP metrics must not expose per-task unreadable records')
        self.assertNotIn('unreadable_tasks', met.data, 'HTTP metrics must not expose per-task tolerantly-read records')
        self.assertEqual(
            {'schema_version', 'scope', 'days', 'computed_at', 'by_target', 'by_actor',
             'by_target_omitted', 'by_actor_omitted', 'truncated', 'unreadable_count',
             'unreadable_tasks_count'},
            set(met.data.keys()),
        )
        blob = json.dumps(met.data)
        for forbidden in (bad_tid, 'SECRET_UNREADABLE_TITLE_598R12', 'waits_unreadable_reason', 'created_at is not ISO-8601'):
            self.assertNotIn(forbidden, blob)

        # Scoped waiting list still surfaces the damaged task to authorized callers: LISTED
        # (its start does not parse, so in the stale group) and flagged, with the read-level
        # advisory naming it; nothing is dropped.
        lst = self.request('GET', f'/v1/projects/{self.project}/waiting', token=self.cora)
        self.assertEqual(200, lst.status, lst.data)
        self.assertEqual((lst.data.get('unreadable_count'), lst.data.get('unreadable_tasks_count')), (0, 1))
        self.assertEqual([], lst.data.get('unreadable', []))
        self.assertEqual([bad_tid], [u['task'] for u in lst.data.get('unreadable_tasks', [])])
        self.assertEqual([bad_tid], [w['task'] for w in lst.data.get('stale', [])])
        self.assertEqual(['waits-unreadable'], lst.data['stale'][0].get('warnings'))

    def test_r12_must2_project_and_me_work_summaries_carry_unreadable_count_and_partial(self):
        """codexrev r11 MUST 2 (partial-coverage-in-ui): project overdue_escalations and /me/work
        waiting_on_you carry unreadable_count and mark partial=True when tasks are unreadable,
        while keeping partial=False and unreadable_count=0 on a fully readable 0-wait project."""
        # Case A: fully readable 0-wait project -> exact zero state with partial=False
        for tid, row in self.backend.state['tasks'].items():
            if row.get('project_id') == self.project:
                row['status'] = 'closed'
        proj_clean = self.request('GET', f'/v1/projects/{self.project}', token=self.cora)
        self.assertEqual(200, proj_clean.status, proj_clean.data)
        oe_clean = proj_clean.data['overdue_escalations']
        self.assertEqual(0, oe_clean['total'])
        self.assertEqual(0, oe_clean['unreadable_count'])
        self.assertFalse(oe_clean['partial'])
        me_clean = self.request('GET', '/v1/me/work', token=self.cora)
        self.assertEqual(200, me_clean.status, me_clean.data)
        woy_clean = me_clean.data['waiting_on_you']
        self.assertEqual(0, woy_clean['total'])
        self.assertEqual(0, woy_clean['unreadable_count'])
        self.assertFalse(woy_clean['partial'])

        # Case B (kittrial-5bb.644 H2a): 1 damaged task and 0 known waits -> the task is read
        # tolerantly and LISTED (unreadable_count=0, unreadable_tasks_count=1, its wait in the
        # stale group because the start does not parse), partial=True, no snooze journal error.
        self._seed_only_unreadable_task()
        proj_bad = self.request('GET', f'/v1/projects/{self.project}', token=self.cora)
        self.assertEqual(200, proj_bad.status, proj_bad.data)
        oe_bad = proj_bad.data['overdue_escalations']
        self.assertEqual(0, oe_bad['total'])
        self.assertEqual((oe_bad['unreadable_count'], oe_bad['unreadable_tasks_count']), (0, 1))
        self.assertEqual(1, oe_bad['stale_count'])
        self.assertTrue(oe_bad['partial'])
        self.assertNotIn('snooze_journal_incomplete', oe_bad)
        self.assertNotIn('snooze_journal_damaged_count', oe_bad)

        me_bad = self.request('GET', '/v1/me/work', token=self.cora)
        self.assertEqual(200, me_bad.status, me_bad.data)
        woy_bad = me_bad.data['waiting_on_you']
        self.assertEqual(0, woy_bad['total'])
        self.assertEqual((woy_bad['unreadable_count'], woy_bad['unreadable_tasks_count']), (0, 1))
        self.assertEqual(1, woy_bad['stale_waits_count'])
        self.assertEqual([f'{self.project}-bad-r12'], [w['task'] for w in woy_bad['stale']])
        self.assertTrue(woy_bad['partial'])
        self.assertNotIn('snooze_journal_incomplete', woy_bad)
        self.assertNotIn('snooze_journal_damaged_count', woy_bad)


class MeWorkCrossProjectOrderTests(_WaitingHttpBase):
    """kittrial-5bb.644 r2 (review MUST-1): the three waiting lists of ``/v1/me/work`` are oldest
    first across the caller's projects, and each page is cut after that sort (the panel's own
    words, waiting.js: "Oldest first across your projects").

    ``me_work`` reads the projects in the order the service lists them (the order they were
    created) and concatenates each list in that order. A page cut before the cross-project sort
    would hold the first project's rows, newest ones included, and drop an older row of a project
    listed later. Both pins put the OLDER rows in the project listed later."""

    def _second_project(self):
        """A project created after Alpha, which cora coordinates: listed after it by me_work."""
        pid = 'beta'
        self.service.state['projects'][pid] = {'id': pid, 'name': 'Beta', 'archived': False}
        self.service.state['memberships'][pid] = {
            self.ids['olive']: 'owner', self.ids['cora']: 'coordinator', self.ids['carl']: 'contributor',
        }
        return pid

    def _held_task(self, pid, key, hours_ago, *, wait=True):
        """A task carl holds in ``pid``, last touched ``hours_ago`` ago.

        With ``wait``: an open wait on the coordinator that started then (over 14 days ago it is
        served under ``stale``, else under ``items``). Without: no comments at all, so its
        holder's last activity is its creation, and it is a silent lane once that is 4 h ago.
        """
        tid = f'{pid}-{key}'
        self.backend.state['tasks'][tid] = {
            'id': tid, 'project_id': pid, 'title': f'{pid} {key}', 'status': 'in_progress',
            'assignee': self.ids['carl'],
            'created_at': _iso(self._now_dt() - timedelta(hours=hours_ago)),
            'updated_at': _iso(self._now_dt() - timedelta(hours=hours_ago)),
            'comments': [], 'version': 1,
        }
        if wait:
            self._plant_wait(tid, self.ids['carl'], hours_ago=hours_ago, expect_hours=2)
        return tid

    def _close_fixture_tasks(self):
        for tid, row in self.backend.state['tasks'].items():
            if row.get('project_id') == self.project:
                row['status'] = 'closed'

    def _assert_oldest_first(self, rows, label):
        starts = [row.get('started_at') or '' for row in rows]
        self.assertEqual(sorted(starts), starts, f'{label}: not oldest first across projects')

    def test_r2_must1_waiting_lists_are_oldest_first_across_two_projects(self):
        """Two projects, ages interleaved: the older rows are in the project listed later."""
        self._close_fixture_tasks()
        beta = self._second_project()
        # Open waits under 14 days.
        self._held_task(self.project, 'w1', 8)
        self._held_task(beta, 'w1', 20)
        self._held_task(self.project, 'w2', 2)
        self._held_task(beta, 'w2', 5)
        # Silent lanes.
        self._held_task(self.project, 's1', 10, wait=False)
        self._held_task(beta, 's1', 30, wait=False)
        # Waits over 14 days: the stale group.
        self._held_task(self.project, 't1', 720)
        self._held_task(beta, 't1', 600)
        self._held_task(self.project, 't2', 400)
        self._held_task(beta, 't2', 350)

        me = self.request('GET', '/v1/me/work', token=self.cora)
        self.assertEqual(200, me.status, me.data)
        woy = me.data['waiting_on_you']
        self.assertEqual((4, 2, 4, 0, 0), (    # 4 open waits in all: 2 in each project
            woy['total'], woy['silent_lanes_count'], woy['stale_waits_count'],
            woy['unreadable_count'], len(woy.get('unavailable') or []),
        ), woy)
        alpha = self.project
        self.assertEqual([f'beta-w1', f'{alpha}-w1', f'beta-w2', f'{alpha}-w2'],
                         [w['task'] for w in woy['items']])
        self.assertEqual(['beta-s1', f'{alpha}-s1'], [s['task'] for s in woy['silent']])
        self.assertEqual([f'{alpha}-t1', 'beta-t1', f'{alpha}-t2', 'beta-t2'],
                         [t['task'] for t in woy['stale']])
        for label, rows in (('items', woy['items']), ('silent', woy['silent']), ('stale', woy['stale'])):
            self._assert_oldest_first(rows, label)
        self.assertFalse(woy.get('truncated'), woy)

    def test_r2_must1_pages_are_cut_after_the_cross_project_sort(self):
        """Over the page: 120 rows per list, the 60 older ones in the project listed later. The
        page of 100 holds the 100 oldest rows, so the 20 newest (all of the first project) are
        the ones left out."""
        self._close_fixture_tasks()
        beta = self._second_project()
        alpha = self.project
        # One minute apart, so no two rows share a start and the order is exact.
        for i in range(60):
            self._held_task(alpha, 'w%02d' % i, 10 + i / 60)
            self._held_task(beta, 'w%02d' % i, 20 + i / 60)
            self._held_task(alpha, 's%02d' % i, 10 + i / 60, wait=False)
            self._held_task(beta, 's%02d' % i, 30 + i / 60, wait=False)
            self._held_task(alpha, 't%02d' % i, 350 + i / 60)
            self._held_task(beta, 't%02d' % i, 400 + i / 60)

        def page(prefix):
            # Oldest first: the later project's 60 (the larger i, the older), then the first
            # project's 40 oldest.
            return [f'beta-{prefix}%02d' % i for i in range(59, -1, -1)] + \
                   [f'{alpha}-{prefix}%02d' % i for i in range(59, 19, -1)]

        me = self.request('GET', '/v1/me/work', token=self.cora)
        self.assertEqual(200, me.status, me.data)
        self.assertTrue(me.data.get('truncated'), 'over the page: the read is truncated')
        woy = me.data['waiting_on_you']
        self.assertEqual((120, 120, 120), (
            woy['total'], woy['silent_lanes_count'], woy['stale_waits_count']), woy)
        self.assertTrue(woy.get('truncated'), woy)
        for label, prefix in (('items', 'w'), ('silent', 's'), ('stale', 't')):
            rows = woy[label]
            self.assertEqual(100, len(rows), label)
            self.assertEqual(page(prefix), [row['task'] for row in rows], label)
            self._assert_oldest_first(rows, label)


if __name__ == '__main__':
    unittest.main()
