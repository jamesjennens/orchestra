"""kittrial-5bb.522 slice 4: the installation People tab (docs/design/PROJECT_CROSS_SECTION_DESIGN.md §3.1, §6, §7 slice 4, §8 Q2).

Runs web/js/views/people.js, admin.js, project.js, app.js and routes.js under Node
(tests/web_people_tab_522s4.mjs, with tests/web_dom_shim.mjs via tests/test_http_web.py:48 run_node_module)
against a stubbed transport that records every request and tracks in-flight concurrency.

Rules & GO conditions verified:
- R1: /people route (peopleTab, keeping 'people' for /p/{pid}/people), rail entry 'People', title 'People',
  Projects column links to #/p/{pid}/people with no inline role controls, bare usernames, no 'null' text.
- R2: non-superuser never calls GET /v1/accounts and sees no New person form; superuser joins GET /v1/accounts
  with project members (including 0-project and disabled accounts).
- R3 (Q2, GO conditions 3 & 6): union bounded to MAX_PEOPLE_PROJECTS = 50 with at most 6 reads in flight;
  truncation notice shown when cut; paged project members (next_cursor) shows a notice without following
  cursors; failed project read shows a notice while keeping rows from other projects.
- R4 (one-route rule (a), GO condition 4): "New person" moves from /admin/users to /people (admin.users keeps
  Reset, Disable, Who may create projects, and Agent credential policy, pointing its lede to #/people);
  optional add-to-project calls the exact same member-PUT path (setProjectMember -> ctx.api.setMember) as
  project.js; grantCoordinator stays one path across project.js and agents.js (.521 wizard).
- R5 (GO conditions 1 & 2): filters persist in hash query, add zero API reads, remembered project defaults
  Project filter (showing the Showing line on load), ?project=all clears it and survives reload, Active
  defaults to 'any' and acts only on known values (never hiding unknown-status rows, naming them in the count),
  and the Showing line appears exactly when a filter is set.

KITTRIAL_522S4_WEB, when set, names another tree's web/js to run against (mutants / base checks).
"""
import json
import os
import re
import shutil
import sys
import unittest
from pathlib import Path

TESTS = Path(__file__).resolve().parent
ROOT = TESTS.parent
if str(TESTS) not in sys.path:
    sys.path.insert(0, str(TESTS))

import test_http_web  # noqa: E402

WEB = Path(os.environ.get('KITTRIAL_522S4_WEB') or ROOT / 'web' / 'js')
_RESULT = None


def observations(case):
    global _RESULT
    if _RESULT is None:
        node = shutil.which('node')
        if not node:
            case.skipTest('node is not installed')
        done = test_http_web.run_node_module(
            case,
            node,
            'await import(process.argv[1])',
            (TESTS / 'web_people_tab_522s4.mjs').as_uri(),
            (TESTS / 'web_dom_shim.mjs').as_uri(),
            (WEB / 'app.js').as_uri(),
            (WEB / 'views' / 'people.js').as_uri(),
            (WEB / 'views' / 'admin.js').as_uri(),
            (WEB / 'views' / 'project.js').as_uri(),
            (WEB / 'routes.js').as_uri(),
        )
        case.assertEqual(0, done.returncode, done.stderr[-3000:])
        _RESULT = json.loads(done.stdout.strip().splitlines()[-1])
    return _RESULT


def source(name):
    path = WEB / name
    if not path.is_file():
        return ''
    return path.read_text(encoding='utf-8')


class R1PeopleTabRouteRailAndColumns(unittest.TestCase):
    def test_people_route_rail_and_title(self):
        out = observations(self)
        self.assertTrue(out.get('peopleModulePresent'), 'web/js/views/people.js is missing')
        # GO condition 5: peopleTab for /people; 'people' stays /p/{pid}/people.
        self.assertEqual({'name': 'peopleTab', 'params': {}}, out.get('routePeopleTab'))
        self.assertEqual({'name': 'people', 'params': {'pid': 'alpha'}}, out.get('routeProjectPeople'))
        self.assertEqual({'name': 'users', 'params': {}}, out.get('routeAdminUsers'))
        self.assertIn(['#/people', 'People'], out.get('nonSuRailTop') or [])
        self.assertIn(['#/people', 'People'], out.get('suRailTop') or [])
        self.assertEqual('People', out.get('nonSuAppTitle'))
        self.assertEqual('People', out.get('suAppTitle'))
        self.assertEqual('People', out.get('nonSuTitle'))
        self.assertEqual(0, out.get('nonSuAppNulls'))
        self.assertEqual(0, out.get('suAppNulls'))
        self.assertEqual(0, out.get('nonSuNulls'))

    def test_projects_column_links_to_project_people_with_no_inline_role_controls(self):
        out = observations(self)
        self.assertEqual(['Name', 'Username', 'Projects (role)', 'Active'], out.get('nonSuHeaders'))
        rows = out.get('nonSuRows') or []
        self.assertTrue(rows)
        by_id = {r['id']: r for r in rows}
        self.assertIn('usr_cora', by_id)
        # Bare username (no leading @).
        self.assertEqual('cora', by_id['usr_cora']['cells'][1])
        self.assertIn(['#/p/alpha/people', 'Alpha (coordinator)'], by_id['usr_cora']['links'])
        self.assertIn(['#/p/beta/people', 'Beta (owner)'], by_id['usr_cora']['links'])
        # Roles are NOT set on the installation People tab (rule (a)).
        for row in rows:
            self.assertEqual(0, row['selects'], row)
            self.assertEqual(0, row['buttons'], row)


class R2ViewerUniverseAndNoAccountsCall(unittest.TestCase):
    def test_non_superuser_never_calls_get_accounts(self):
        out = observations(self)
        self.assertTrue(out.get('peopleModulePresent'))
        all_calls = (out.get('nonSuAllCalls') or []) + (out.get('nonSuAppCalls') or [])
        self.assertNotIn('GET /v1/accounts', all_calls)
        # Exactly min(len(projects), 50) = 2 project member reads (GO condition 6).
        member_reads = [c for c in (out.get('nonSuInitialCalls') or []) if c.endswith('/members')]
        self.assertEqual(['GET /v1/projects/alpha/members', 'GET /v1/projects/beta/members'], sorted(member_reads))
        # Deduplicated union: Cora is in both Alpha and Beta, shown once.
        ids = [r['id'] for r in (out.get('nonSuRows') or [])]
        self.assertEqual(['usr_ben', 'usr_carl', 'usr_cora', 'usr_ed'], sorted(ids))
        self.assertEqual(0, out.get('nonSuHasNewPerson'))

    def test_superuser_joins_accounts_with_project_members(self):
        out = observations(self)
        self.assertIn('GET /v1/accounts', out.get('suInitialCalls') or [])
        by_id = {r['id']: r for r in (out.get('suRows') or [])}
        # Includes 0-project account (Dana Zero) and disabled account (Ed Disabled).
        self.assertIn('usr_dana', by_id)
        self.assertEqual('—', by_id['usr_dana']['cells'][2])
        self.assertEqual('yes', by_id['usr_dana']['cells'][3])
        self.assertIn('usr_ed', by_id)
        self.assertEqual('no', by_id['usr_ed']['cells'][3])
        self.assertTrue(out.get('suHasNewPersonPanel'))


class R3BoundedUnionAndPartialNotices(unittest.TestCase):
    def test_union_is_bounded_to_50_projects_and_says_when_cut(self):
        out = observations(self)
        b = out.get('bounded55') or {}
        # GO condition 6: min(55, 50) = 50 reads, at most 6 in flight, never GET /v1/accounts.
        self.assertEqual(50, b.get('memberReadCount'))
        self.assertEqual(0, b.get('accountReadCount'))
        self.assertGreaterEqual(b.get('maxInFlight', 0), 1)
        self.assertLessEqual(b.get('maxInFlight', 99), 6)
        self.assertIn('50', b.get('truncatedText') or '')
        self.assertIn('55', b.get('truncatedText') or '')
        self.assertEqual(50, b.get('rowCount'))
        # Under the bound (2 projects): no truncation notice.
        self.assertEqual(0, out.get('nonSuTruncated'))

    def test_paged_project_members_shows_notice_without_following_cursor(self):
        # GO condition 3: next_cursor yields a visible notice naming the project; do NOT follow cursors.
        p = observations(self).get('paged') or {}
        self.assertEqual(1, p.get('alphaReadCount'))
        self.assertFalse(p.get('cursorSent'))
        self.assertIn('Alpha', p.get('noticeText') or '')
        self.assertGreater(p.get('rowCount', 0), 0)

    def test_failed_project_read_shows_notice_and_keeps_other_projects_rows(self):
        # GO condition 3: failed read gets a visible notice; rows from projects that did read still show.
        f = observations(self).get('failed') or {}
        self.assertIn('Beta', f.get('noticeText') or '')
        self.assertEqual(['usr_carl', 'usr_cora', 'usr_ed'], sorted(f.get('rowIds') or []))


class R4NewPersonMoveAndOneRouteRule(unittest.TestCase):
    def test_admin_users_removes_new_account_and_keeps_reset_and_disable(self):
        # GO condition 4: /admin/users removes New account, points lede to #/people, keeps Reset/Disable/grants/policy.
        a = observations(self).get('adminUsers') or {}
        self.assertEqual('People & access', a.get('title'))
        self.assertFalse(a.get('hasNewAccountForm'))
        self.assertNotIn('New account', a.get('headings') or [])
        self.assertTrue(a.get('hasResetButton'))
        self.assertTrue(a.get('hasDisableButton'))
        self.assertTrue(a.get('hasGrants'))
        self.assertTrue(a.get('hasAgentPolicy'))
        self.assertTrue(a.get('linksToPeople'))

    def test_new_person_on_people_tab_and_add_to_project_matches_project_tab(self):
        out = observations(self)
        # Only unarchived usable projects appear in the optional Add to project select.
        opts = [v for v, _label in (out.get('suGrantableProjectOptions') or [])]
        self.assertEqual(['', 'alpha', 'beta'], opts)
        # Account-only creation makes POST /v1/accounts and no PUT member.
        only = out.get('createAccountOnlyCalls') or []
        self.assertEqual([['POST', '/v1/accounts', {'username': 'olivia', 'display_name': 'Olivia Only'}, '']], only)
        # Create + Add to Alpha as coordinator calls POST /v1/accounts then the SAME PUT member as project.people.
        both = out.get('createWithProjectCalls') or []
        self.assertEqual(2, len(both), both)
        self.assertEqual(['POST', '/v1/accounts'], both[0][:2])
        people_put = both[1]
        proj_puts = out.get('projectTabAddMemberPuts') or []
        self.assertEqual(1, len(proj_puts), proj_puts)
        proj_put = proj_puts[0]
        self.assertEqual('PUT', people_put[0])
        self.assertEqual(proj_put[0], people_put[0])
        self.assertEqual(proj_put[1], people_put[1])
        self.assertEqual(proj_put[2], people_put[2])
        self.assertEqual({'role': 'coordinator'}, people_put[2])
        # Superuser with 0 unarchived projects: form shows, add-to-project does not (shows only to someone who may do both).
        self.assertTrue(out.get('suZeroProjectsHasForm'))
        self.assertFalse(out.get('suZeroProjectsHasAddToProject'))

    def test_one_route_rule_for_member_put_and_coordinator_grant(self):
        # §7 one-route rule (a): one API function for member PUT (project.js + people.js)
        # and one API function for coordinator PUT (project.js + .521 wizard in agents.js).
        api = source('api.js')
        proj = source('views/project.js')
        ppl = source('views/people.js')
        ag = source('views/agents.js')
        self.assertTrue(ppl, 'web/js/views/people.js is missing')
        # Single member PUT route definition in api.js.
        self.assertEqual(1, len(re.findall(r"mutate\('PUT', `/v1/projects/\$\{pid\}/members/\$\{uid\}`", api)))
        # Shared helper setProjectMember in project.js, called by both project.js and people.js.
        self.assertIn('export function setProjectMember(ctx, pid, uid, role)', proj)
        self.assertEqual(1, proj.count('ctx.api.setMember(pid, uid, role)'))
        self.assertGreaterEqual(len(re.findall(r'\bsetProjectMember\(ctx, ', proj)), 2)
        self.assertIn("setProjectMember", ppl)
        self.assertEqual(1, len(re.findall(r'\bsetProjectMember\(ctx, ', ppl)))
        # No view constructs its own member PUT or calls ctx.api.setMember outside setProjectMember.
        self.assertNotIn('setMember', ppl)
        for name, text in (('views/people.js', ppl), ('views/project.js', proj), ('views/admin.js', source('views/admin.js'))):
            self.assertNotIn('/members/${', text, name)
        # Single coordinator grant PUT across project.js and .521 wizard (agents.js).
        self.assertEqual(1, len(re.findall(r"mutate\('PUT', `/v1/projects/\$\{pid\}/agents/\$\{aid\}/coordinator`", api)))
        self.assertIn('ctx.api.grantCoordinator(pid, a.id)', proj)
        self.assertIn('ctx.api.grantCoordinator(pid, payload.agentId)', ag)
        for name, text in (('views/agents.js', ag), ('views/project.js', proj), ('views/people.js', ppl)):
            self.assertNotIn('/coordinator`', text, name)


class R5FiltersShowingLineAndUnknownActive(unittest.TestCase):
    def test_showing_line_appears_exactly_when_a_filter_is_set(self):
        out = observations(self)
        # Default (no remembered project, no query): Active is 'any' (for both non-SU and SU), no Showing line.
        self.assertEqual('any', out.get('nonSuDefaultActiveControl'))
        self.assertEqual('any', out.get('suDefaultActiveControl'))
        self.assertIsNone(out.get('nonSuDefaultShowing'))
        self.assertIsNone(out.get('suDefaultShowing'))
        # GO condition 2: remembered project sets Project filter on load -> Showing line appears.
        self.assertEqual(['usr_carl', 'usr_cora', 'usr_ed'], sorted(out.get('rememberedIds') or []))
        self.assertEqual('Showing: Alpha · change · show all projects', out.get('rememberedShowing'))
        self.assertIn('in Alpha', out.get('rememberedCount') or '')
        # Clicking show all projects writes project=all in one write and hides the Showing line.
        self.assertEqual({'project': 'all'}, (out.get('rememberedShowAllWrite') or {}).get('params'))
        self.assertIsNone(out.get('rememberedAfterShowAllShowing'))
        self.assertEqual(['usr_ben', 'usr_carl', 'usr_cora', 'usr_ed'], sorted(out.get('rememberedAfterShowAllIds') or []))
        # Reloading with ?project=all overrides remembered project and keeps Showing line hidden.
        self.assertIsNone(out.get('projectAllOverrideShowing'))
        self.assertEqual(['usr_ben', 'usr_carl', 'usr_cora', 'usr_ed'], sorted(out.get('projectAllOverrideIds') or []))
        # Filters produce exact Showing line and filter-named counts.
        self.assertEqual('Showing: Alpha · change · show all projects', out.get('nonSuAlphaShowing'))
        self.assertIn('3 people in Alpha', out.get('nonSuAlphaCount') or '')
        self.assertEqual('Showing: Alpha · role: coordinator · change · show all projects', out.get('nonSuAlphaCoordShowing'))
        self.assertEqual(['usr_cora'], out.get('nonSuAlphaCoordIds'))
        self.assertIn('matching', out.get('nonSuSearchBenShowing') or '')
        # Show all from non-remembered view is 1 write, bare query, clears Showing line.
        self.assertEqual(1, out.get('showAllWritesDelta'))
        self.assertEqual({}, (out.get('showAllLastWrite') or {}).get('params'))
        self.assertIsNone(out.get('showingAfterShowAll'))
        self.assertEqual(['usr_ben', 'usr_carl', 'usr_cora', 'usr_ed'], sorted(out.get('idsAfterShowAll') or []))

    def test_filters_persist_in_query_and_add_no_read(self):
        out = observations(self)
        # GO condition 6 / M5b: zero HTTP requests when changing filters or clicking show all.
        self.assertEqual([], out.get('nonSuFilterCallsAdded'))
        # Reload from hash query restores rows and controls.
        self.assertEqual(['usr_carl'], out.get('reloadFilteredIds'))
        self.assertEqual({'project': 'alpha', 'role': 'contributor', 'active': 'any', 'q': 'carl'},
                         out.get('reloadControls'))
        self.assertIn('Alpha', out.get('reloadShowing') or '')
        # Filter writes carry ctx.currentView() token.
        self.assertEqual('view-1', out.get('filterWriteToken'))

    def test_unknown_active_status_is_shown_as_dash_and_not_hidden_by_active_filter(self):
        # GO condition 1: Ben (only in Beta, non-owner) has unknown status -> shown as '—',
        # NOT hidden under active=yes or active=no, and named in the count.
        out = observations(self)
        by_id = {r['id']: r for r in (out.get('nonSuRows') or [])}
        self.assertIn('usr_ben', by_id)
        self.assertEqual('unknown', by_id['usr_ben']['activeAttr'])
        self.assertEqual('—', by_id['usr_ben']['cells'][3])
        # active=yes: Cora (active), Carl (active), AND Ben (unknown); Ed (disabled) hidden.
        self.assertEqual(['usr_ben', 'usr_carl', 'usr_cora'], sorted(out.get('nonSuActiveYesIds') or []))
        self.assertIn('1 with unknown status', out.get('nonSuActiveYesCount') or '')
        # active=no: Ed (disabled) AND Ben (unknown); Cora & Carl (active) hidden.
        self.assertEqual(['usr_ben', 'usr_ed'], sorted(out.get('nonSuActiveNoIds') or []))
        self.assertIn('1 with unknown status', out.get('nonSuActiveNoCount') or '')


class R6Slice4R2ReviewFixes(unittest.TestCase):
    def test_f01_create_uses_captured_project_and_role_when_edited_during_post(self):
        # F01 MUST: changing project/role selectors during pending POST must not redirect the follow-up PUT.
        f01 = observations(self).get('r2F01') or {}
        self.assertEqual([['PUT', '/v1/projects/a/members/new', {'role': 'viewer'}]], f01.get('puts'))
        joined = ' '.join(f01.get('addedToasts') or [])
        self.assertIn('Project a', joined)
        self.assertIn('viewer', joined)
        self.assertNotIn('Project b', joined)

    def test_f02_late_account_create_continuation_does_not_call_accounts_under_next_viewer(self):
        # F02 MUST: a held POST completing after sign-out and sign-in as a regular user must drop all continuations.
        f02 = observations(self).get('r2F02') or {}
        self.assertEqual(['superuser'], f02.get('accountGets1'))
        self.assertEqual(['a'], f02.get('currentRows1'))
        self.assertEqual(['superuser'], f02.get('accountGets2'))
        self.assertEqual([], f02.get('memberPuts2'))
        self.assertEqual(['a'], f02.get('currentRows2'))

    def test_f03_membership_refusal_403_keeps_created_account_and_names_failed_project(self):
        # F03 MUST (403): retain created identity and name the failed project add on the page.
        res = (observations(self).get('r2F03') or {}).get('res403') or {}
        self.assertEqual(1, res.get('posts'))
        self.assertEqual([['PUT', '/v1/projects/a/members/u403', {'role': 'viewer'}]], res.get('puts'))
        alerts = res.get('pageAlerts') or []
        self.assertTrue(alerts, 'Expected a persistent inline alert after 403 membership refusal')
        alert_text = ' '.join(alerts)
        self.assertIn('Alice Refused', alert_text)
        self.assertIn('Project a', alert_text)
        self.assertIn('viewer', alert_text)
        self.assertNotIn('press the same button again', alert_text.lower())
        self.assertFalse(res.get('hasRetryBtn'))

    def test_f03_membership_uncertain_503_allows_retry_and_check_without_recreating_account(self):
        # F03 MUST (503): retain created account and offer checking or retrying THAT membership alone.
        f03 = observations(self).get('r2F03') or {}
        retry = f03.get('res503Retry') or {}
        alerts = retry.get('alertsBeforeRetry') or []
        self.assertTrue(alerts, 'Expected a persistent inline alert after 503 membership failure')
        alert_text = ' '.join(alerts)
        self.assertIn('Bob Uncertain', alert_text)
        self.assertIn('Project a', alert_text)
        self.assertIn('viewer', alert_text)
        self.assertNotIn('press the same button again', alert_text.lower())
        for t in (retry.get('toastsAfter503') or []):
            self.assertNotIn('press the same button again', t.lower())
        self.assertTrue(retry.get('hadRetryBtn'))
        self.assertTrue(retry.get('hadCheckBtn'))
        self.assertEqual(1, retry.get('postsAfterRetry'))
        self.assertEqual([
            ['PUT', '/v1/projects/a/members/u503', {'role': 'viewer'}],
            ['PUT', '/v1/projects/a/members/u503', {'role': 'viewer'}],
        ], retry.get('putsAfterRetry'))
        self.assertTrue(retry.get('idempotencyKeysMatch'))
        self.assertEqual([], retry.get('alertsAfterRetry'))

        chk = f03.get('res503Check') or {}
        self.assertTrue(chk.get('hadCheckBtn'))
        self.assertEqual(1, chk.get('postsAfterCheck'))
        self.assertEqual(1, chk.get('putsAfterCheck'))
        self.assertEqual([], chk.get('alertsAfterCheck'))
        self.assertIn('Project a', chk.get('outcomeText') or '')

    def test_f04a_completed_rows_show_while_peer_stalls_and_deadline_surfaces_failure(self):
        # F04(a) MUST: completed rows show while another project stalls; a deadline turns a stalled read into a notice.
        f04 = observations(self).get('r2F04') or {}
        self.assertEqual(['b'], f04.get('rowsWhilePending'))
        self.assertFalse(f04.get('loadingTextWhilePending'))
        self.assertEqual(['b'], f04.get('rowsAfterRelease'))
        self.assertEqual(['b'], f04.get('deadlineRows'))
        self.assertIn('Project a', f04.get('deadlineFailed') or '')
        self.assertEqual(0, f04.get('deadlineBusy'))

    def test_f04b_navigate_away_and_return_caps_in_flight_at_6_and_stops_superseded_work(self):
        # F04(b) MUST: leaving and returning never exceeds 6 in-flight reads page-wide and stops superseded work.
        f04 = observations(self).get('r2F04') or {}
        self.assertEqual(6, f04.get('readsBeforeLeave'))
        self.assertLessEqual(f04.get('peakOnReturn', 99), 6)
        self.assertLessEqual(f04.get('totalReadsB', 99), 16)
        visible = f04.get('visibleB') or []
        self.assertEqual(10, len(visible))
        self.assertTrue(all(x.startswith('new-') for x in visible), visible)

    def test_f04c_older_load_finishing_after_post_create_refresh_does_not_overwrite_rows(self):
        # F04(c) MUST: only the current load may publish; an older load finishing last cannot wipe newer rows.
        f04 = observations(self).get('r2F04') or {}
        self.assertEqual(['new'], f04.get('afterCreate'))
        self.assertEqual(['new'], f04.get('afterOlderRead'))

    def test_f05_f10_exact_50_has_no_cut_and_51_unread_project_is_stable_with_link(self):
        # F05 MUST + F10 exact-50 boundary (kills R_exact50_false_cut):
        # 50 projects => 50 reads, no cut notice; 51 projects => unread p51 shows 'not loaded here' + link, no count, stable across reload.
        f05 = observations(self).get('r2F05') or {}
        e50 = f05.get('exact50') or {}
        self.assertEqual(50, e50.get('reads'))
        self.assertLessEqual(e50.get('peak', 99), 6)
        self.assertFalse(e50.get('truncated'))
        self.assertEqual(50, e50.get('rows'))

        self.assertEqual(0, f05.get('addedCalls'))
        before = f05.get('beforeReload') or {}
        self.assertIsNone(before.get('count'))
        self.assertEqual([], before.get('rows'))
        self.assertIn('not loaded', (before.get('unreadText') or '').lower())
        self.assertIn('#/p/p51/people', before.get('unreadLinks') or [])

        after = f05.get('afterReload') or {}
        self.assertEqual(50, after.get('reads'))
        self.assertEqual(['p51'], after.get('omittedAfterReload'))
        self.assertIsNone(after.get('count'))
        self.assertEqual([], after.get('rows'))
        self.assertIn('not loaded', (after.get('unreadText') or '').lower())
        self.assertIn('#/p/p51/people', after.get('unreadLinks') or [])

    def test_f06_project_index_503_shows_failure_with_retry_and_no_count(self):
        # F06 MUST: GET /v1/projects 503 must not look like an empty installation; show failure + retry + no count.
        f06 = observations(self).get('r2F06') or {}
        failed = f06.get('whileFailed') or {}
        self.assertIs(False, failed.get('projectsRead'))
        self.assertIsNone(failed.get('count'))
        self.assertFalse(failed.get('hasEmptyCopy'))
        self.assertTrue(failed.get('alerts'))
        self.assertIn('project', ' '.join(failed.get('alerts') or []).lower())
        self.assertTrue(failed.get('hasRetryBtn'))

        recovered = f06.get('afterRetry') or {}
        self.assertIs(True, recovered.get('projectsRead'))
        self.assertEqual([], recovered.get('alerts'))
        self.assertEqual(['a', 'b'], sorted(recovered.get('rows') or []))

    def test_f07_paged_notice_truthfully_notes_first_page_in_both_places(self):
        # F07 SHOULD: paged notice must not promise 'to see everyone' and must truthfully state only first page is shown in both places.
        f07 = observations(self).get('r2F07') or {}
        notice = f07.get('notice') or ''
        self.assertIn('Project paged', notice)
        self.assertNotIn('to see everyone', notice.lower())
        self.assertIn('first page', notice.lower())
        self.assertEqual(1, f07.get('reads'))
        self.assertFalse(f07.get('cursorSent'))

    def test_f08a_project_id_all_is_distinct_from_all_projects_and_preserves_override(self):
        # F08(a) SHOULD: project ID 'all' must not collide with All projects; ?project=all override stays intact.
        f08 = observations(self).get('r2F08') or {}
        vals = f08.get('optionValues') or []
        self.assertEqual(3, len(vals))
        self.assertEqual(len(vals), len(set(vals)), f'Duplicate option values: {vals}')
        self.assertIsNotNone(f08.get('specificAllValue'))
        self.assertEqual(['all'], f08.get('specificRows'))
        self.assertIn('Project all', f08.get('specificShowing') or '')
        self.assertEqual(['all'], f08.get('reloadedRows'))
        self.assertIn('Project all', f08.get('reloadedShowing') or '')
        self.assertEqual(['all', 'b'], sorted(f08.get('overrideRows') or []))
        self.assertIsNone(f08.get('overrideShowing'))

    def test_f08b_unlisted_project_in_hash_shows_unavailable_state_without_count(self):
        # F08(b) SHOULD: unlisted project ID in bookmark hash must show unavailable state without false zero or dropdown mismatch.
        f08 = observations(self).get('r2F08') or {}
        before = f08.get('unlistedBefore') or {}
        self.assertEqual([], [p for p in (before.get('reads') or []) if 'unlisted' in p])
        self.assertNotEqual('all', before.get('dropdown'))
        self.assertIn('unavailable', (before.get('showing') or '').lower())
        self.assertIsNone(before.get('count'))
        self.assertTrue(before.get('unavailableText'))
        after = f08.get('unlistedAfter') or {}
        self.assertEqual(['a', 'b'], sorted(after.get('rows') or []))
        self.assertIsNone(after.get('showing'))
        self.assertEqual(0, after.get('addedCalls'))

    def test_f09_f10_change_button_focuses_selector_and_retains_focus_on_load(self):
        # F09 SHOULD + F10 focus (kills R_drop_change_focus):
        # focused Showing 'change' control survives read completion and activating it focuses the project filter.
        f09 = observations(self).get('r2F09') or {}
        self.assertTrue(f09.get('retained'))
        self.assertTrue(f09.get('activeStayedOnButton'))
        self.assertTrue(f09.get('activeMovedToProjectSelect'))


class TheHarnessRanEverySection(unittest.TestCase):
    def test_no_section_failed(self):
        self.assertEqual({}, observations(self).get('errors'))


if __name__ == '__main__':
    unittest.main()
