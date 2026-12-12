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


class TheHarnessRanEverySection(unittest.TestCase):
    def test_no_section_failed(self):
        self.assertEqual({}, observations(self).get('errors'))


if __name__ == '__main__':
    unittest.main()
