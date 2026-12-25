"""kittrial-5bb.522 slice 3: My agents becomes the Agents tab (docs/design/PROJECT_CROSS_SECTION_DESIGN.md §3.2, §7 item 3).

web/js/views/agents.js, project.js, app.js and routes.js run under Node (tests/web_agents_tab_522s3.mjs, with
tests/web_dom_shim.mjs) against a stubbed transport that records every request. One run gives all observations;
each rule has its own named test.

The rules (the slice 3 plan as VERIFIED with conditions, 2026-11-25):
- R1: the rail and the head read "Agents"; /agents still opens the list.
- R2: Project, Owner, Role here and Online filters, read from and written to the query (ctx.setQuery), never
  carried by a project switch; the Project filter starts on the remembered project when the viewer holds it.
- R3: "Showing: ... · change · show all" appears exactly when a filter narrows the list; show all is one write.
- R4: for a project the server says the viewer owns, other people's agents in it, read-only, from GET
  /v1/projects/{pid}/agents; no other read lists another person's agent.
- R5: "include my agents not in <project>" lists only the viewer's own agents, each with "Add to <project>";
  another person's agent says whom to ask, by the server's display name.
- R6: one route each: adding to a project is PATCH /v1/agents/{aid} (ctx.api.updateAgent), from the button and
  from the projects form; a coordinator grant is ctx.api.grantCoordinator from the project tab and the wizard.
- R7: the claiming Save and the Settings lede ask one condition, canSetClaiming.
- R8: the design note's line on what Settings keeps.
Conditions 2, 3 and 6: filters are view filters only and add no read; ONLINE_MINUTES = 15 is one named constant.

KITTRIAL_522S3_WEB, when set, names another tree's web/js to run against (failing first on the base, mutants).
"""
import json
import os
import re
import shutil
import subprocess
import unittest
from pathlib import Path

TESTS = Path(__file__).resolve().parent
ROOT = TESTS.parent
WEB = Path(os.environ.get('KITTRIAL_522S3_WEB') or ROOT / 'web' / 'js')
_RESULT = None


def observations(case):
    global _RESULT
    if _RESULT is None:
        node = shutil.which('node')
        if not node:
            case.skipTest('node is not installed')
        done = subprocess.run(
            [node, str(TESTS / 'web_agents_tab_522s3.mjs'), (TESTS / 'web_dom_shim.mjs').as_uri(),
             (WEB / 'app.js').as_uri(), (WEB / 'views' / 'agents.js').as_uri(), (WEB / 'views' / 'project.js').as_uri(),
             (WEB / 'routes.js').as_uri()],
            capture_output=True, text=True, timeout=300)
        case.assertEqual(0, done.returncode, done.stderr[-3000:])
        _RESULT = json.loads(done.stdout.strip().splitlines()[-1])
    return _RESULT


#: kittrial-5bb.650.4 slice 2: after the cards are drawn, the page makes ONE lazy read of the viewer's
#: cross-project scores for the owner's badge (agents.js `readScores`). It is not a filter's read and it
#: never repeats; the assertions below hold it to exactly once and compare the rest as before.
SCORES_READ = 'GET /v1/scores'


def own_reads(reads):
    reads = list(reads or [])
    if reads.count(SCORES_READ) != 1:
        raise AssertionError('expected exactly one lazy %s read, got %r' % (SCORES_READ, reads))
    return [read for read in reads if read != SCORES_READ]


def source(name):
    return (WEB / name).read_text(encoding='utf-8')


class R1TheTabIsCalledAgents(unittest.TestCase):
    def test_the_rail_and_the_head_read_agents(self):
        out = observations(self)
        self.assertEqual([['#/agents', 'Agents']], out.get('rail'))
        self.assertEqual('Agents', out.get('appTitle'))
        self.assertEqual('Agents', out.get('title'))

    def test_the_old_name_stays_findable_for_the_servers_sentences(self):
        # Condition 4: server text still says "My agents" (claim_limit.py, agent_prompts.py, handover_steps.py,
        # http_auth.py, http_service.py, invites.py); the page says it was called that.
        self.assertIn('This page was called My agents.', observations(self).get('lede') or '')

    def test_the_page_prints_no_null(self):
        # The base page printed "null" where the Mine/All choice and the audit note were absent (replaceChildren
        # inserts a null argument as text); seen in the slice 3 browser shots.
        self.assertEqual([0, 0, 0], observations(self).get('nullTexts'))

    def test_the_agents_route_still_opens_the_list(self):
        out = observations(self)
        self.assertEqual('agents', out.get('routeName'))
        # kittrial-5bb.630: names come back sorted by name (the table's default order is expiry then name); order is not what is pinned.
        self.assertEqual(['Egret', 'Heron', 'Lark'], out.get('defaultNames'))


class R2FiltersInTheQuery(unittest.TestCase):
    def test_each_filter_narrows_the_rows(self):
        f = observations(self).get('filters') or {}
        self.assertEqual(['Egret', 'Heron'], (f.get('project=beta') or {}).get('names'))
        self.assertEqual(['Heron'], (f.get('online=online') or {}).get('names'))
        # Egret was seen an hour ago; Lark never: both are "not seen recently".
        self.assertEqual(['Egret', 'Lark'], (f.get('online=quiet') or {}).get('names'))
        self.assertEqual(['Heron'], (f.get('role=coordinator') or {}).get('names'))
        self.assertEqual([], (f.get('role=member') or {}).get('names'))

    def test_each_filter_is_written_to_the_query_and_read_back(self):
        f = observations(self).get('filters') or {}
        for key, value in (('project', 'beta'), ('online', 'online'), ('online', 'quiet')):
            seen = f.get('%s=%s' % (key, value)) or {}
            with self.subTest(key=key, value=value):
                self.assertEqual(value, ((seen.get('written') or {}).get('params') or {}).get(key))
                # Written with the render's own token (ctx.currentView()), so a page already left writes nothing.
                self.assertEqual('view-1', seen.get('token'))
                self.assertEqual(seen.get('names'), seen.get('reloadNames'))
                self.assertEqual(value, seen.get('reloadControl'))
        self.assertEqual({'project': 'alpha', 'role': 'coordinator'}, ((f.get('role=coordinator') or {}).get('written') or {}).get('params'))

    def test_role_here_applies_only_with_a_project(self):
        out = observations(self)
        self.assertTrue(out.get('roleShownWithProject'))
        self.assertFalse(out.get('roleShownWithoutProject'))
        self.assertEqual(['In Alpha: coordinator (grant)'], out.get('inLines'))

    def test_the_remembered_project_is_the_default_when_the_viewer_holds_it(self):
        out = observations(self)
        self.assertEqual(['Egret', 'Heron'], out.get('rememberedNames'))
        self.assertEqual('Showing: in Beta · change · show all', out.get('rememberedShowing'))
        self.assertEqual(['Egret', 'Heron', 'Lark'], out.get('rememberedOverriddenNames'))
        self.assertEqual(['Egret', 'Heron', 'Lark'], out.get('rememberedNotHeldNames'))

    def test_a_project_switch_carries_no_agents_filter(self):
        out = observations(self)
        self.assertEqual('', out.get('switchQuery'))
        self.assertEqual('/p/alpha', out.get('switchFromAgents'))
        self.assertFalse(set(out.get('filterKeys') or ['missing']) & set(out.get('switchKeys') or []))

    def test_the_app_writes_the_filter_into_the_hash(self):
        self.assertEqual('#/agents?online=online', observations(self).get('appHash'))


class R3TheShowingLine(unittest.TestCase):
    def test_the_line_appears_exactly_when_a_filter_narrows_the_list(self):
        out = observations(self)
        self.assertIsNone(out.get('defaultShowing'))
        self.assertIsNone(out.get('showingBefore'))
        self.assertEqual('Showing: seen in the last 15 minutes · change · show all', out.get('showingAfterOnline'))
        self.assertEqual('Showing: in Beta · seen in the last 15 minutes · change · show all', out.get('showingAfterTwo'))
        self.assertEqual(1, out.get('changeLinks'))

    def test_show_all_is_one_write_and_clears_every_filter(self):
        out = observations(self)
        self.assertEqual(1, out.get('showAllWrites'))
        # kittrial-5bb.636: Owner defaults to All, so show all writes the bare query (it wrote owner=all while Mine
        # was the default).
        self.assertEqual({}, (out.get('showAllWritten') or {}).get('params'))
        self.assertIsNone(out.get('showingAfterShowAll'))
        self.assertEqual(['Egret', 'Heron', 'Lark'], out.get('namesAfterShowAll'))


class R4OwnerRows(unittest.TestCase):
    def test_an_owner_sees_other_peoples_agents_in_the_project_read_only(self):
        out = observations(self)
        self.assertEqual(['agt_kite', 'agt_finch'], out.get('ownerPanelRows'))
        self.assertEqual(0, out.get('ownerPanelButtons'))
        self.assertIn('Cora Lee', out.get('ownerPanelText') or '')
        self.assertEqual(['GET /v1/agents', 'GET /v1/projects/alpha/agents'], own_reads(out.get('ownerReads')))

    def test_a_non_owner_makes_no_project_agents_read(self):
        out = observations(self)
        self.assertEqual(['GET /v1/agents'], own_reads(out.get('nonOwnerReads')))
        self.assertEqual(0, out.get('nonOwnerPanel'))

    def test_a_superuser_who_is_not_a_member_is_read_as_the_route_admits(self):
        # Condition 2: the server's role word for that viewer is `superuser`, which holds project.admin; no
        # client-side guess. GET /v1/accounts is the create form's superuser read, made before this slice.
        self.assertIn('GET /v1/projects/alpha/agents', observations(self).get('superuserReads') or [])

    def test_role_here_narrows_the_owner_rows(self):
        self.assertEqual(['agt_finch'], observations(self).get('ownerRowsMember'))


class ViewFiltersAddNoRead(unittest.TestCase):
    """Conditions 2 and 6: no filter, toggle or Showing line widens a read or adds one."""

    def test_no_filter_toggle_or_show_all_makes_a_request(self):
        self.assertEqual([], observations(self).get('filterRequests'))

    def test_the_unfiltered_page_reads_the_agents_list_and_the_one_lazy_score_read(self):
        self.assertEqual(['GET /v1/agents'], own_reads(observations(self).get('defaultReads')))


class OnlineIsOneNamedConstant(unittest.TestCase):
    def test_fifteen_minutes_is_named_once_and_said_on_the_page(self):
        text = source('views/agents.js')
        self.assertEqual(1, len(re.findall(r'export const ONLINE_MINUTES = 15;', text)))
        self.assertNotRegex(text, r'15 \* 60|900000|\b900\b')
        self.assertIn('Seen in the last ${ONLINE_MINUTES} minutes', text)

    def test_online_is_seen_within_fifteen_minutes_and_no_stamp_is_not_online(self):
        out = observations(self)
        self.assertEqual(15, out.get('onlineMinutes'))
        self.assertEqual([True, False, False, False], out.get('onlineEdges'))


class R5NotInProject(unittest.TestCase):
    def test_the_toggle_lists_only_my_agents_each_with_add(self):
        out = observations(self)
        self.assertTrue(out.get('toggleShown'))
        self.assertEqual(['agt_egret', 'agt_lark'], out.get('notInRows'))
        self.assertEqual(['Add to Alpha', 'Add to Alpha'], out.get('notInButtons'))

    def test_add_patches_the_agents_projects(self):
        self.assertEqual([['PATCH', '/v1/agents/agt_egret', {'projects': ['beta', 'alpha']}]], observations(self).get('addRequests'))

    def test_another_persons_agent_says_whom_to_ask_by_display_name_with_no_button(self):
        out = observations(self)
        self.assertEqual([], out.get('suNotInRows'))
        self.assertIn(['agt_plover', 'Ask Cora Lee to add Plover to this project from Agents.', 0], out.get('suAsk') or [])
        for _aid, text, buttons in out.get('suAsk') or []:
            self.assertEqual(0, buttons)
            self.assertNotIn('usr_', text)

    def test_no_toggle_on_an_archived_project(self):
        self.assertFalse(observations(self).get('toggleOnArchived'))


class R6OneRoute(unittest.TestCase):
    def test_add_and_the_projects_form_send_the_same_route(self):
        out = observations(self)
        add = (out.get('addRequests') or [[None, None, None]])[0]
        form = (out.get('projectsFormRequests') or [[None, None, None]])[0]
        self.assertEqual(('PATCH', ['projects']), (add[0], sorted((add[2] or {}).keys())))
        self.assertEqual(('PATCH', ['projects']), (form[0], sorted((form[2] or {}).keys())))
        self.assertRegex(add[1] or '', r'^/v1/agents/agt_[a-z]+$')
        self.assertRegex(form[1] or '', r'^/v1/agents/agt_[a-z]+$')
        text = source('views/agents.js')
        # Both callers go through the one function, and nothing else in the page sends an agent's projects.
        self.assertEqual(1, text.count('ctx.api.updateAgent(agentId, { projects })'))
        # The definition, addToProject (the button) and the projects form.
        self.assertEqual(3, len(re.findall(r'\bsaveAgentProjects\(ctx, ', text)))
        self.assertNotRegex(text, r"updateAgent\([^)]*\{ projects: ")

    def test_the_coordinator_grant_has_one_api_function_for_the_tab_and_the_wizard(self):
        api = source('api.js')
        self.assertEqual(1, len(re.findall(r"mutate\('PUT', `/v1/projects/\$\{pid\}/agents/\$\{aid\}/coordinator`", api)))
        self.assertIn('ctx.api.grantCoordinator(pid, a.id)', source('views/project.js'))
        self.assertIn('ctx.api.grantCoordinator(pid, payload.agentId)', source('views/agents.js'))
        for name in ('views/agents.js', 'views/project.js', 'app.js'):
            self.assertNotIn('/coordinator`', source(name), name)


class R7OneClaimingCondition(unittest.TestCase):
    def test_the_lede_and_the_save_agree_on_archived_and_unusable_projects(self):
        out = observations(self)
        self.assertEqual({'iota': 'Only project owners can change these.', 'gamma': 'Only project owners can change these.',
                          'delta': 'You can change how work is handed out; only project owners can change the rest.'}, out.get('ledes'))
        self.assertEqual({'iota': 0, 'gamma': 0, 'delta': 1}, out.get('claimingSaves'))
        text = source('views/project.js')
        # The definition, the claiming panel and the lede: nothing else decides who may save claiming.
        self.assertEqual(3, len(re.findall(r'\bcanSetClaiming\(project\)', text)))
        self.assertNotIn('Boolean(project.can_coordinate) && !project.archived', text)


class R8SettingsLine(unittest.TestCase):
    def test_the_design_note_says_what_settings_keeps(self):
        text = (WEB.parent.parent / 'docs' / 'design' / 'PROJECT_CROSS_SECTION_DESIGN.md').read_text(encoding='utf-8')
        self.assertIn('**Settings** keeps claiming, agent approval, automatic nudges, installation switches, delegations, '
                      'credentials, audit and archiving, and the links to the hand-over walkthrough and notes', text)
        self.assertIn("Guidance is in the Tasks page's Coordinator tools fold, not Settings.", text)


class TheHarnessRanEverySection(unittest.TestCase):
    def test_no_section_failed(self):
        self.assertEqual({}, observations(self).get('errors'))


if __name__ == '__main__':
    unittest.main()
