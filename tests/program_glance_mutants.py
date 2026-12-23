"""Run the glance view's written mutation checks against a disposable checkout (kittrial-5bb.650.5).

In the form of tests/context_find_mutants.py: each mutant is a name, the file, the exact text replaced, the
replacement and the test(s) that must fail. A clean control run of the same test ids comes first, so an import
error is never counted as a kill, and a mutant is killed only when every test named for it fails and the run is
complete. Example from the kit checkout (the output directory must be new)::

    python3 tests/program_glance_mutants.py ~/work/glance-mutants --work-dir ~/work

The checks need no tracker: the endpoint's program read runs over injected export rows.
"""
import argparse
import ast
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

PV = 'program_view.py'
EP = 'endpoint.py'
HS = 'http_service.py'
RW = 'review_workflow.py'
PURE = 'test_program_glance.'
IN = 'test_program_glance_http.InProcessGlanceTests.'
EN = 'test_program_glance_http.EndpointGlanceTests.'
LANES = 'test_program_lanes.'
REL = 'test_program_glance_releases.'
MIL = 'test_program_glance_milestones.MilestoneTests.'
OT = 'owner_todos.py'
IN4 = 'test_program_glance_http.InProcessGlanceTodoTests.'
EN4 = 'test_program_glance_http.EndpointGlanceTodoTests.'
HOST = 'test_program_glance_http.HostScopeTests.'
IGT = 'test_program_glance_http.InterfaceGuardTests.'
PVN = 'test_program_view.NativeProgramTests.'
REL7 = 'test_program_glance_http.GlanceReleaseTests.'


def both4(name):
    return (IN4 + name, EN4 + name)


def both(name):
    return (IN + name, EN + name)


MUTANTS = {
    # PLAN-6505 section 9.2, the authorization mutants of slice S1
    'G1-readable-set-ignored': (
        EP, "        if area_path is not None and readable is not None and area not in readable:\n",
        "        if area_path is not None and view!='glance' and readable is not None and area not in readable:\n",
        (EN + 'test_a2_the_backend_itself_builds_no_block_outside_the_readable_set',)),
    'G2-program-gate-dropped': (
        HS, "        try:\n            self._project(ctx, CAP_READ)\n        except HttpError as error:\n"
            "            if error.status == 401:\n                raise\n            raise absent from None\n"
            "        reader = getattr(self.backend, 'program', None)",
        "        try:\n            if ctx.query.get('view') != 'glance':\n                self._project(ctx, CAP_READ)\n"
        "        except HttpError as error:\n"
        "            if error.status == 401:\n                raise\n            raise absent from None\n"
        "        reader = getattr(self.backend, 'program', None)",
        both('test_a1_a_non_reader_of_the_program_gets_the_one_404')),
    'G3-hidden-row-keeps-block': (
        HS, "                    hidden = program_view.area_row(row['area'], row['state'])\n"
            "                    row.clear()\n                    row.update(hidden)",
        "                    row.pop('coordinators', None)\n                    row['visible'] = False",
        both('test_a7_on_the_last_read_allowed_the_hidden_row_has_no_block')),
    'G4-everyone-reads-all': (
        PV, "    scope, elevated, actor = given[area]\n    if scope == 'own' and elevated and link == 'linked':",
        "    scope, elevated, actor = given[area]\n    scope = 'all'\n    if scope == 'own' and elevated and link == 'linked':",
        both('test_a5_a_contributor_sees_only_their_own_lanes_waits_and_stalls')),
    'G5-widening-without-a-link': (
        PV, "    if scope == 'own' and elevated and link == 'linked':",
        "    if scope == 'own' and elevated:",
        both('test_a6_a_program_coordinator_reads_a_linked_areas_waits_and_stalls_whole_and_no_other')),
    'G6-waits-ignore-scope': (
        EP, "                       scope=scope,project=area,authority_state=state,identity_names=names)",
        "                       scope='all',project=area,authority_state=state,identity_names=names)",
        (EN + 'test_a5_a_contributor_sees_only_their_own_lanes_waits_and_stalls',)),
    'G6b-waits-ignore-scope-in-process': (
        HS, "                              journal=pdir, scope=scope, project=area, authority_state=self.service.state)",
        "                              journal=pdir, scope='all', project=area, authority_state=self.service.state)",
        (IN + 'test_a5_a_contributor_sees_only_their_own_lanes_waits_and_stalls',)),
    'G7-totals-count-hidden-areas': (
        PV, "    rows_read = sum(row.get('rows_read') or 0 for row in areas if row.get('visible'))\n"
            "    linked = [row for row in areas if row['state'] == 'linked']\n"
            "    readable_linked = sum(1 for row in linked if row['visible'])",
        "    rows_read = sum(row.get('rows_read') or 0 for row in areas if row.get('visible'))\n"
        "    linked = [row for row in areas if row['state'] == 'linked']\n"
        "    readable_linked = len(linked)",
        both('test_a4_counts_and_coverage_cover_readable_areas_only')),
    # The grant list is held at two points, the readable set (list_projects) and the authority decision; a mutant
    # at one point survives because the other holds, so G12 removes both.
    'G12-grant-list-ignored': (
        [('http_authority.py', "            if project_id not in (agent.get('projects') or []):\n"
                               "                raise deny(404, 'not_found', 'Project not found')\n        elif credential",
          "            if False:\n                raise deny(404, 'not_found', 'Project not found')\n        elif credential"),
         ('http_auth.py', "                    for pid in (agent.get('projects') if agent else []) or []:",
          "                    for pid in self.state['projects']:")],
        None, None,
        both('test_a8_an_agent_credential_reads_only_its_grant_list')),
    'G13-scope-taken-from-the-caller': (
        EP, "    args,lanes_given=program_view.split_lanes_as(args)\n"
            "    if lanes_given is not None and not by_service:raise ValueError(trace_read.READABLE_REFUSED)",
        "    args,lanes_given=program_view.split_lanes_as(args)",
        ('test_program_glance_http.EndpointRefusalTests.'
         'test_a9_only_the_service_may_name_a_readable_set_or_a_scope_with_the_glance_view',)),
    'G14-cursor-not-bound-to-view': (
        # r2 (agy F3, AM7): view stripped from both the cursor read and the cursor mint
        [(HS, "        limit, state = self._page(ctx, ctx.query)\n        if limit > program_view.AREAS_MAX:",
          "        limit, state = self._page(ctx, {k: v for k, v in ctx.query.items() if k != 'view'})\n"
          "        if limit > program_view.AREAS_MAX:"),
         (HS, "        result['areas']['next_cursor'] = (make_cursor(ctx.principal, pid, ctx.query, following,",
          "        result['areas']['next_cursor'] = (make_cursor(ctx.principal, pid, {k: v for k, v in ctx.query.items() "
          "if k != 'view'}, following,")],
        None, None,
        both('test_a11_a_cursor_of_one_view_is_refused_for_the_other')),
    'G15-backend-disagreement': (
        HS, "            if not exists or area not in set(readable or ()):\n"
            "                areas.append(program_view.area_row(area, state))",
        "            if not exists or (view != 'glance' and area not in set(readable or ())):\n"
        "                areas.append(program_view.area_row(area, state))",
        (IN + 'test_a2_the_backend_itself_builds_no_block_outside_the_readable_set',)),
    'G18-widening-removed': (
        PV, "    if scope == 'own' and elevated and link == 'linked':\n        return 'all', actor",
        "    if False:\n        return 'all', actor",
        both('test_a6_a_program_coordinator_reads_a_linked_areas_waits_and_stalls_whole_and_no_other')),
    # one per ruling change (START item 4)
    'R1-stall-label-on-a-third-kind': (
        PV, "        items.append({'kind': 'stale-wait', 'lane': wait.get('lane'), 'actor': wait.get('actor'),",
        "        items.append({'kind': 'stale-wait', 'label': STALL, 'lane': wait.get('lane'), "
        "'actor': wait.get('actor'),",
        (PURE + 'StallTests.test_exactly_two_kinds_carry_the_stall_label',)),
    'R1b-stale-overdue-dropped': (
        PV, "    overdue_waits = int(waiting.get('overdue_count') or 0) + sum(1 for w in stale if w.get('overdue'))",
        "    overdue_waits = int(waiting.get('overdue_count') or 0)",
        (PURE + 'StallTests.test_each_count_equals_its_source',
         PURE + 'StallTests.test_an_overdue_wait_older_than_fourteen_days_is_still_a_stall')),
    'R3-not-linked-ignores-one-sided': (
        PV, "            if states[area] not in ('linked', 'not-checked'):",
        "            if states[area] not in ('linked', 'not-checked', 'one-sided'):",
        (PURE + 'ExpectedAreaTests.test_not_linked_names_each_expected_area_with_no_accepted_link',)
        + both('test_not_linked_names_an_expected_area_with_no_accepted_link')),
    'R3b-not-linked-from-a-draft': (
        PV, "    accepted = [entry for entry in found if entry.get('state') == 'accepted' "
            "and isinstance(entry.get('record'), dict)]",
        "    accepted = [dict(entry, record=entry.get('record') or entry.get('proposed')) for entry in found\n"
        "                if isinstance(entry.get('record') or entry.get('proposed'), dict)]",
        (PURE + 'ExpectedAreaTests.test_the_expected_areas_line_is_read_from_the_accepted_entry_only',)),
    'R4-q13-widening-after-the-link-ends': (
        PV, "    if scope == 'own' and elevated and link == 'linked':",
        "    if scope == 'own' and elevated and link in ('linked', 'one-sided'):",
        both('test_a6_a_program_coordinator_reads_a_linked_areas_waits_and_stalls_whole_and_no_other')),
    # slice S2 (ruling B4): the release window and the cap of 10
    'R2-release-cap-five': (
        PV, "            'window_days': days, 'total': len(items), 'older': older, 'items': items[:RELEASE_ROWS_MAX]}",
        "            'window_days': days, 'total': len(items), 'older': older, 'items': items[:GLANCE_ROWS_MAX]}",
        (REL + 'ReleaseTests.test_at_most_ten_rows_and_the_total_is_whole',)),
    'R2b-release-window-ignored': (
        PV, "    floor = (now - timedelta(days=days)).astimezone(now.tzinfo)",
        "    floor = (now - timedelta(days=36500)).astimezone(now.tzinfo)",
        (REL + 'ReleaseTests.test_releases_outside_the_window_are_counted_not_listed',)),
    # slice S3 (ruling B2): a target line is never guessed
    'M1-target-guessed': (
        PV, "    if problem:\n        return 'unreadable', None",
        "    if problem and found is None:\n        return 'unreadable', None",
        (MIL + 'test_a_target_line_that_does_not_read_is_flagged_never_guessed',)),
    # slice S4: owner to-dos keep their own audience (PLAN-6505 section 9.2, G8-G11, G16, G17, G19; ruling Q5)
    'G8-todos-by-project-read': (
        OT, "                    audience = ('t.project=? AND (t.subject=? OR todo_steward(t.subject)=1'",
        "                    audience = ('t.project=? AND (1 OR t.subject=? OR todo_steward(t.subject)=1'",
        both4('test_t4_a_program_coordinator_who_is_no_party_sees_no_todo_and_no_count')),
    'G9-subject-by-account-alone': (
        OT, "                    own = principal.user_id if principal.via == 'session' else ''",
        "                    own = principal.user_id",
        both4('test_t5_the_subjects_own_agent_sees_none')),
    'G10-steward-anywhere': (
        OT, "WHERE project=? AND steward=?'\n"
            "                                         ' ORDER BY subject', (project, own))",
        "WHERE steward=?'\n"
        "                                         ' ORDER BY subject', (own,))",
        both4('test_t2_a_steward_session_sees_the_subjects_todos_only_where_granted')),
    'G11-todos-before-the-recheck': (
        # r2 (agy F2, AM5): the to-dos attached right after each read, BEFORE the recheck, and not after it
        [(HS, "                                 interfaces_offset=offsets['interfaces_offset'], lanes_as=lanes_as, "
              "**viewed))\n            lost = []",
          "                                 interfaces_offset=offsets['interfaces_offset'], lanes_as=lanes_as, "
          "**viewed))\n            if view == 'glance':\n"
          "                for row in (result.get('areas') or {}).get('items') or []:\n"
          "                    if isinstance(row, dict) and row.get('visible') and isinstance(row.get('glance'), dict):\n"
          "                        row['glance']['owner_todos'] = self._glance_owner_todos(ctx.principal, row['area'])\n"
          "            lost = []"),
         (HS, "                if isinstance(row, dict) and row.get('visible') and isinstance(row.get('glance'), dict):\n"
              "                    row['glance']['owner_todos'] = self._glance_owner_todos(ctx.principal, row['area'])\n"
              "        # kittrial-5bb.650.5 r2 (review A-03)",
          "                pass\n        # kittrial-5bb.650.5 r2 (review A-03)")],
        None, None,
        both4('test_a10_owner_todos_are_attached_only_after_the_last_check')),
    'G16-subject-loses-own-todos': (
        OT, "                    args = (project, own, int(coordinated), *party(principal))",
        "                    args = (project, own if coordinated else '', int(coordinated), *party(principal))",
        both4('test_t1_the_person_a_todo_is_for_sees_it_under_its_area')),
    'G17-raiser-dropped': (
        OT, "                                ' OR (? AND t.raiser_kind=? AND t.raiser_id=?))')",
        "                                ' OR (0 AND ? AND t.raiser_kind=? AND t.raiser_id=?))')",
        both4('test_t3_the_raiser_alone_sees_a_todo_it_is_no_steward_of')),
    'G19-todo-refusal-fails-the-page': (
        HS, "        except HttpError as error:\n            if error.status == 401:\n                raise\n"
            "            return program_view.glance_owner_todos(None, unavailable=error.status == 503)",
        "        except HttpError as error:\n            if error.status != 503:\n                raise\n"
        "            return program_view.glance_owner_todos(None, unavailable=error.status == 503)",
        both4('test_t6_a_refused_or_failed_todo_read_leaves_the_block_empty_and_the_page_whole')),
    # cost (C1, C4): a second endpoint call, a ledger read per to-do
    'K1-second-endpoint-call': (
        HS, "        reply = self._endpoint('program', project_id, self.actor_namespace + '/read', args)",
        "        self._endpoint('program', project_id, self.actor_namespace + '/read', args)\n"
        "        reply = self._endpoint('program', project_id, self.actor_namespace + '/read', args)",
        ('test_program_glance_cost.EndpointCallCountTests.test_c1_one_program_call_a_page_for_two_areas',)),
    'K5-ledger-read-per-todo': (
        HS, "        return program_view.glance_owner_todos(page)",
        "        for _ in page.get('items') or []:\n"
        "            owner_todos.OwnerTodos(self.service).list_todos(\n"
        "                principal, project_id, {'status': 'open', 'limit': str(program_view.TODO_READ_LIMIT)})\n"
        "        return program_view.glance_owner_todos(page)",
        both4('test_c4_one_ledger_read_per_readable_area_and_none_without_a_ledger')),
    # cost (C3): a trace snapshot in the glance view
    'K2-trace-snapshot-in-glance': (
        EP, "        if view=='glance':\n            # kittrial-5bb.650.5: the glance block, built inside",
        "        if view=='glance':\n            trace_read.Snapshot(area_rows,area,now=when,operators=operators,"
        "verifiers=configured_verifiers(root),governance=area_governance)\n"
        "            # kittrial-5bb.650.5: the glance block, built inside",
        ('test_program_glance_cost.NativeGlanceCostTests.test_c3_native_the_glance_view_builds_no_trace_snapshot',)),
    # unit A r2 (review rc-6505A): one mutant per item
    'A01-host-scope-all': (
        PV, "        from review_workflow import lanes_scope_for\n"
            "        return lanes_scope_for(program_actor, operators, key_principal, owners, key_projects=key_projects,\n"
            "                               bound_owner=True), program_actor",
        "        return 'all', program_actor",
        ('test_program_glance_http.HostScopeTests.test_a01_a_project_only_key_reads_its_own_lane_in_both_views',
         'test_program_glance_http.HostScopeTests.test_a01_a_key_bound_to_a_non_operator_reads_its_own_lane_in_both_views')),
    'A01b-key-principal-not-passed': (
        EP, "                              by_service=authority_config is not None,project_path=lambda other:project_dir(root,other),\n"
            "                              key_principal=key_principal)",
        "                              by_service=authority_config is not None,project_path=lambda other:project_dir(root,other))",
        ('test_program_glance_http.HostScopeTests.test_a01_a_key_bound_to_a_non_operator_reads_its_own_lane_in_both_views',)),
    'A02-scope-recheck-skipped': (
        HS, "                    if (lanes_as.get(row['area']) or ['own'])[0] == 'all' \\\n",
        "                    if False and (lanes_as.get(row['area']) or ['own'])[0] == 'all' \\\n",
        both('test_a12_a_coordinator_demoted_during_the_read_keeps_no_area_wide_row')),
    'A03-program-recheck-dropped': (
        HS, "        try:\n            self._project(ctx, CAP_READ)\n        except HttpError as error:\n"
            "            if error.status == 401:\n                raise\n            raise absent from None\n"
            "        result['coverage']",
        "        result['coverage']",
        both('test_a13_program_membership_lost_after_the_read_is_the_one_404')),
    'A03b-area-401-is-a-lost-area': (
        HS, "                    if error.status == 401:\n"
            "                        raise                   # r2 (review A-03): a lost session is the page's 401, not a lost area\n",
        "",
        both('test_a13_a_401_from_an_area_recheck_is_the_pages_401')),
    'A05-decode-failure-fails-the-page': (
        HS, "        except (LookupError, ValueError, TypeError):\n",
        "        except (KeyboardInterrupt,):\n",
        both4('test_t7_a_todo_row_that_does_not_decode_gives_the_unavailable_block_and_the_page_whole')),
    'AM10-401-swallowed-in-glance-todos': (
        HS, "        except HttpError as error:\n            if error.status == 401:\n                raise\n"
            "            return program_view.glance_owner_todos(None, unavailable=error.status == 503)",
        "        except HttpError as error:\n"
        "            return program_view.glance_owner_todos(None, unavailable=error.status == 503)",
        both4('test_t8_a_401_from_the_todo_read_is_the_pages_401')),
    'A04-release-counts-internal-rows': (
        PV, "        if entry['id'] in internal:\n            continue",
        "        if False:\n            continue",
        (REL + 'ReleaseTests.test_an_internal_row_counts_toward_no_release',)),
    'A04b-milestone-counts-internal-rows': (
        PV, "            and ordinary_task(row)]",
        "            ]",
        (MIL + 'test_an_internal_row_is_no_milestone_and_no_child',)),
    'A06-inert-revision-unseats-the-live-record': (
        PV, "    accepted = [entry for entry in found if entry.get('state') == 'accepted' "
            "and isinstance(entry.get('record'), dict)]",
        "    accepted = [entry for entry in found if entry.get('state') == 'accepted' "
        "and isinstance(entry.get('record'), dict)\n                and not entry.get('acceptance_inert')]",
        (PURE + 'ExpectedAreaTests.test_the_live_accepted_revision_counts_under_a_newer_draft_or_inert_acceptance',)),
    # unit A r3 (rc-6505A-r2): one mutant per item, and agy's R4 mutants that fit the new checks
    # r4: the identity is checked twice over the one snapshot (the gate before the area's records, and the scope
    # rule's own comparison), so "unchecked" turns both off; R4-01b turns off the gate alone.
    'R3-01-area-identity-unchecked': (
        [(EP, "    if key_principal is not None and (not isinstance(actor,str) or owners.get(actor)!=key_principal):\n",
          "    if False:\n"),
         (RW, "        if (not isinstance(key_principal, str) or not key_principal or not isinstance(owners, dict)\n"
             "                or owners.get(actor) != key_principal):\n",
          "        if (not isinstance(key_principal, str) or not key_principal or not isinstance(owners, dict)):\n")],
        None, None,
        (HOST + 'test_r3_01_an_actor_another_principal_owns_in_the_area_reads_nothing_of_it',
         HOST + 'test_r3_01_an_actor_with_no_binding_in_the_area_reads_nothing_of_it')),
    'AM-A01-program-owners-for-the-area': (
        EP, "                                                                key_projects,operators,owners)\n",
        "                                                                key_projects,operators,"
        "__import__('sessions').owners(path))\n",
        (HOST + 'test_r3_01_an_actor_with_no_binding_in_the_area_reads_nothing_of_it',)),
    'R3-02-recheck-not-fresh': (
        HS, "                                                  fresh=bases.get(row['area']) == 'operator',\n",
        "                                                  fresh=False,\n",
        both('test_r3_02_a_host_operator_withdrawn_during_the_read_keeps_no_area_wide_row')),
    'AM-A02-agent-grant-not-rechecked': (
        HS, "                    if (lanes_as.get(row['area']) or ['own'])[0] == 'all' \\\n"
            "                            and self._lanes_scope(ctx.principal, row['area'],\n",
        "                    if ctx.principal.via == 'session' and (lanes_as.get(row['area']) or ['own'])[0] == 'all' \\\n"
        "                            and self._lanes_scope(ctx.principal, row['area'],\n",
        both('test_r3_02_a_host_operator_withdrawn_during_the_read_keeps_no_area_wide_row')),
    'R3-03-service-scope-swallows-401': (
        HS, "        except HttpError as error:\n            if raise_401 and error.status == 401:\n                raise\n"
            "            return 'own', 'own', None",
        "        except HttpError as error:\n            return 'own', 'own', None",
        both('test_r3_03_a_401_from_the_area_scope_check_is_the_pages_401')),
    'R3-03b-host-read-swallows-401': (
        HS, "            except HttpError as error:\n                if raise_401 and error.status == 401:\n"
            "                    raise\n                document = {}",
        "            except HttpError as error:\n                document = {}",
        both('test_r3_03_a_401_from_the_host_operator_read_is_the_pages_401')),
    'R3-03c-admin-probe-swallows-401': (
        'http_auth.py', "            except HttpError as error:\n                if error.status == 401:\n"
                        "                    raise               # a lost session is the caller's 401, never \"not an admin\"",
        "            except HttpError as error:\n                if False:\n"
        "                    raise               # a lost session is the caller's 401, never \"not an admin\"",
        both('test_r3_03_a_401_from_the_admin_probe_is_the_pages_401')),
    'AM-A03-second-loop-and-final-401-swallowed': (
        [(HS, "                    if error.status == 401:\n                        raise                   # r2 (review A-03)\n",
         ""),
        (HS, "        try:\n            self._project(ctx, CAP_READ)\n        except HttpError as error:\n"
             "            if error.status == 401:\n                raise\n            raise absent from None\n"
             "        result['coverage']",
         "        try:\n            self._project(ctx, CAP_READ)\n        except HttpError as error:\n"
         "            raise absent from None\n"
         "        result['coverage']")],
        None, None,
        both('test_r3_03_a_401_from_the_area_scope_check_is_the_pages_401')
        + both('test_r3_03_a_401_from_the_admin_probe_is_the_pages_401')),
    'R3-04-scope-rule-from-endpoint': (
        PV, "        from review_workflow import lanes_scope_for\n",
        "        from endpoint import lanes_scope_for\n",
        ('test_program_glance_http.PortableScopeTests.test_r3_04_the_scope_rule_answers_with_endpoint_and_fcntl_unavailable',)),
    # unit A r4 (rc-6505A-r3 and its addendum 1): the reverse mutant of each item, and agy's R3-N1/R3-N2 at r4's code
    'R4-01-gate-after-the-read': (
        EP, "            held=_area_registry(area_path,actor,key_principal)\n            if held is None:\n",
        "            area_rows=cached_export_rows(root,area_path,runner(area_path,area),area)\n"
        "            area_governance=trace_read.read_governance(area_rows,area_path,area)\n"
        "            held=_area_registry(area_path,actor,key_principal)\n            if held is None:\n",
        (HOST + 'test_r4_01_a_refused_area_is_not_read_before_its_gate',)),
    'R4-01b-gate-dropped': (
        EP, "    if key_principal is not None and (not isinstance(actor,str) or owners.get(actor)!=key_principal):\n",
        "    if False:\n",
        (HOST + 'test_r4_01_a_refused_area_is_not_read_before_its_gate',)),
    'R4-02-second-lazy-loader': (
        EP, "                                                                key_projects,operators,owners)\n",
        "                                                                key_projects,operators,"
        "lambda:__import__('sessions').owners(area_path))\n",
        (HOST + 'test_r4_02_a_registry_changed_after_the_identity_read_gives_no_area_wide_row',
         HOST + 'test_r4_02_a_registry_unreadable_after_its_one_read_never_falls_back')),
    'R4-02b-second-registry-read': (
        EP, "                                                                key_projects,operators,owners)\n",
        "                                                                key_projects,operators,"
        "__import__('sessions').owners(area_path))\n",
        (HOST + 'test_r4_02_a_registry_changed_after_the_identity_read_gives_no_area_wide_row',
         HOST + 'test_r4_02_a_registry_unreadable_after_its_one_read_never_falls_back')),
    'R4-02c-scope-rule-skips-owner-comparison': (
        RW, "        if (not isinstance(key_principal, str) or not key_principal or not isinstance(owners, dict)\n"
            "                or owners.get(actor) != key_principal):\n",
        "        if (not isinstance(key_principal, str) or not key_principal or not isinstance(owners, dict)):\n",
        ('test_program_glance_http.PortableScopeTests.'
         'test_r4_02_the_scope_rule_compares_the_snapshot_owner_with_the_key_principal',)),
    'R4-04-damaged-registry-aborts-the-page': (
        EP, "        owners=dict(owner_map(registry))\n    except Exception:\n        return None\n",
        "        owners=dict(owner_map(registry))\n    except KeyboardInterrupt:\n        return None\n",
        (HOST + 'test_r4_04_a_damaged_area_registry_hides_that_area_and_not_the_page',)),
    # r5: an area the page loop decided is answered from that decision (r5-02), so "unchecked" also skips it.
    'AM-R4-05-interface-rows-unchecked': (
        [(EP, "        if other in decided_areas:\n", "        if False:\n"),
         (EP, "        snapshot,_=read_area(other,area_path,link_fact=False)\n"
              "        decided_areas[other]=snapshot\n"
              "        return None if snapshot is None else snapshot[2]\n",
          "        with held_coordination_lock(area_path,shared=True):\n"
          "            return cached_export_rows(root,area_path,runner(area_path,other),other)\n")],
        None, None,
        ('test_program_glance_http.InterfaceGuardTests.test_r4_05_an_interface_naming_a_refused_area_shows_nothing_of_it',)),
    'AM-R4-06-first-read-scope-swallows-401': (
        HS, "            scope, basis, _role = self._lanes_scope(principal, area, raise_401=True)\n",
        "            scope, basis, _role = self._lanes_scope(principal, area)\n",
        both('test_r4_06_a_401_from_the_first_scope_read_is_the_pages_401')),
    # unit A r5 (rc-6505A-r4): the reverse mutant of each item, and agy's MM1, MM3 and MM5 and Codex R4-C03
    'R5-01-outside-readable-export-restored': (
        EP, "            return _area_member_item(root,area_path,area,actor,operators)\n",
        "            area_rows=cached_export_rows(root,area_path,runner(area_path,area),area)\n"
        "        return next((item for item in reference_records.links(area_rows,operators).get('items') or []\n"
        "                     if isinstance(item,dict) and item.get('key')==program_links.MEMBER_OF),None)\n",
        (HOST + 'test_r5_01_an_area_outside_the_readable_set_is_not_read',)),
    'R5-01b-outside-readable-read-as-readable': (
        EP, "            member=outside_member(area,area_path)\n",
        "            snapshot,member=read_area(area,area_path)\n",
        (HOST + 'test_r5_01_an_area_outside_the_readable_set_is_not_read',)),
    # ANSWER-k6505Ar5 Q3: an area outside the readable set whose member-of key cannot be read is exactly one-sided,
    # never exported; the export mutant and a mutant that answers "linked" both fail the new exact test.
    'R5-Q3a-outside-area-exported': (
        EP, "            return _area_member_item(root,area_path,area,actor,operators)\n",
        "            area_rows=cached_export_rows(root,area_path,runner(area_path,area),area)\n"
        "        return next((item for item in reference_records.links(area_rows,operators).get('items') or []\n"
        "                     if isinstance(item,dict) and item.get('key')==program_links.MEMBER_OF),None)\n",
        (PVN + 'test_native_an_area_outside_the_readable_set_whose_member_of_key_cannot_be_read_is_one_sided',)),
    'R5-Q3b-failed-member-lookup-answers-linked': (
        EP, "        link=program_view.link_state(name,area,own_item,member,memberships,users)\n",
        "        link=(program_view.link_state(name,area,own_item,member,memberships,users)\n"
        "              if snapshot is not None or member is not None else 'linked')\n",
        (PVN + 'test_native_an_area_outside_the_readable_set_whose_member_of_key_cannot_be_read_is_one_sided',)),
    'R5-02-refusal-not-kept': (
        EP, "        if other in decided_areas:\n",
        "        if decided_areas.get(other) is not None:\n",
        (IGT + 'test_r5_02_one_decision_per_area_the_interfaces_never_decide_again',)),
    'R5-02b-page-decision-not-recorded': (
        EP, "            decided_areas[area]=snapshot if view!='glance' else (None if snapshot is None else True)\n",
        "            pass\n",
        (IGT + 'test_r5_02_one_decision_per_area_the_interfaces_never_decide_again',)),
    'MM1-comment-authority-drops-owners-snapshot': (
        [(EP, '                    comment_authority=comment_contact_authority(root,area_path,operators,authority_config,\n                                                                owners=owners))\n', '                    comment_authority=comment_contact_authority(root,area_path,operators,authority_config,))\n'), (EP, '                        comment_authority=comment_contact_authority(root,area_path,operators,authority_config,\n                                                                    owners=owners))\n', '                        comment_authority=comment_contact_authority(root,area_path,operators,authority_config,))\n')],
        None, None,
        (HOST + 'test_r5_03_the_comment_authority_reuses_the_areas_one_registry_read',)),
    'MM1a-glance-comment-authority-drops-owners': (
        EP, '                    comment_authority=comment_contact_authority(root,area_path,operators,authority_config,\n                                                                owners=owners))\n', '                    comment_authority=comment_contact_authority(root,area_path,operators,authority_config,))\n',
        (HOST + 'test_r5_03_the_comment_authority_reuses_the_areas_one_registry_read',)),
    'MM1b-full-comment-authority-drops-owners': (
        EP, '                        comment_authority=comment_contact_authority(root,area_path,operators,authority_config,\n                                                                    owners=owners))\n', '                        comment_authority=comment_contact_authority(root,area_path,operators,authority_config,))\n',
        (HOST + 'test_r5_03_the_comment_authority_reuses_the_areas_one_registry_read',)),
    'MM3-interface-rows-reads-member-item-on-refused': (
        EP, "        snapshot,_=read_area(other,area_path,link_fact=False)\n",
        "        snapshot,_=read_area(other,area_path,link_fact=True)\n",
        (IGT + 'test_r5_04b_a_refused_area_off_the_page_runs_no_native_command_for_the_interfaces',)),
    'R5-04a-draft-discards-accepted-member': (
        EP, "    return next((item for item in items if isinstance(item,dict) and item.get('key')==program_links.MEMBER_OF),None)\n",
        "    return next((item for item in items if isinstance(item,dict) and item.get('key')==program_links.MEMBER_OF\n"
        "                 and not item.get('proposed_revision')),None)\n",
        (IGT + 'test_r5_04a_a_later_draft_of_the_member_of_key_keeps_the_accepted_link',)),
    'R5-04a-b-links-drops-record-under-a-draft': (
        'reference_records.py', "        proposed = entry.get('proposed') or None\n",
        "        proposed = entry.get('proposed') or None\n        record = None if proposed is not None else record\n",
        (IGT + 'test_r5_04a_a_later_draft_of_the_member_of_key_keeps_the_accepted_link',)),
    'MM5-except-valueerror-removed-around-scope': (
        EP, "        try:\n            scope,lanes_actor=program_view.lanes_scope_for_area(lanes_given,area,link,actor,by_service,key_principal,\n"
            "                                                                key_projects,operators,owners)\n"
            "        except ValueError:\n"
            "            # r6 (r6-03): a snapshot the scope rule refuses is the area's decision, refused, for the whole request.\n"
            "            decided_areas[area]=None\n"
            "            areas.append(program_view.area_row(area,link))\n"
            "            # r7 (r7-01): the refused area's snapshot and every alias of it are released with its row.\n"
            "            snapshot=registry=owners=area_rows=area_governance=member=None\n            continue\n",
        "        scope,lanes_actor=program_view.lanes_scope_for_area(lanes_given,area,link,actor,by_service,key_principal,\n"
        "                                                            key_projects,operators,owners)\n",
        (HOST + 'test_r5_05_a_scope_the_rule_refuses_after_the_gate_hides_the_area',)),
    'R5-05-empty-principal-accepted': (
        [(EP, "    if key_principal is not None and (not isinstance(key_principal,str) or not key_principal):\n        return None\n", ""),
         (RW, "        if (not isinstance(key_principal, str) or not key_principal or not isinstance(owners, dict)\n",
          "        if (not isinstance(owners, dict)\n")],
        None, None,
        (HOST + 'test_r5_05_an_empty_key_principal_is_refused_in_the_area',
         'test_program_glance_http.PortableScopeTests.'
         'test_r4_02_the_scope_rule_compares_the_snapshot_owner_with_the_key_principal')),
    'R5-05a-gate-accepts-empty-principal': (
        EP, "    if key_principal is not None and (not isinstance(key_principal,str) or not key_principal):\n        return None\n", "",
        (HOST + 'test_r5_05_an_empty_key_principal_is_refused_in_the_area',)),
    'R5-05b-scope-rule-accepts-empty-principal': (
        RW, "        if (not isinstance(key_principal, str) or not key_principal or not isinstance(owners, dict)\n",
        "        if (not isinstance(owners, dict)\n",
        ('test_program_glance_http.PortableScopeTests.'
         'test_r4_02_the_scope_rule_compares_the_snapshot_owner_with_the_key_principal',)),
    # unit A r6 (rc-6505A-r5; ANSWER-k6505Ar6-1): the reverse mutant of each item.
    'R6-01-glance-keeps-the-full-snapshot': (
        EP, "            decided_areas[area]=snapshot if view!='glance' else (None if snapshot is None else True)\n",
        "            decided_areas[area]=snapshot\n",
        ('test_program_glance_http.GlanceWorkingSetTests.test_r6_01_the_glance_view_keeps_no_earlier_areas_rows',)),
    'R6-02a-gate-guard-after-the-read': (
        [(EP, "    if key_principal is not None and (not isinstance(key_principal,str) or not key_principal):\n        return None\n", ""),
         (EP, "        owners=dict(owner_map(registry))\n    except Exception:\n        return None\n",
          "        owners=dict(owner_map(registry))\n    except Exception:\n        return None\n"
          "    if key_principal is not None and (not isinstance(key_principal,str) or not key_principal):\n        return None\n")],
        None, None, ('test_program_glance_http.HostScopeTests.test_r6_02_a_malformed_principal_reads_no_registry_and_no_owner_in_the_area_gate',)),
    'R6-02b-scope-rule-looks-up-before-the-guard': (
        RW, "        if (not isinstance(key_principal, str) or not key_principal or not isinstance(owners, dict)\n"
            "                or owners.get(actor) != key_principal):\n",
        "        if ((isinstance(owners, dict) and owners.get(actor) != key_principal) or not isinstance(key_principal, str)\n"
        "                or not key_principal or not isinstance(owners, dict)):\n",
        ('test_program_glance_http.PortableScopeTests.test_r6_02_a_malformed_principal_looks_up_no_owner_in_the_bound_owner_rule',)),
    'R6-02c-none-reads-the-registry-twice': (
        EP, "        registry=read_registry(area_path)\n",
        "        registry=read_registry(area_path)\n        if key_principal is None:registry=read_registry(area_path)\n",
        ('test_program_glance_http.HostScopeTests.test_r6_02_a_malformed_principal_reads_no_registry_and_no_owner_in_the_area_gate',)),
    'R6-02d-none-looks-up-an-owner-in-the-gate': (
        EP, "    if key_principal is not None and (not isinstance(actor,str) or owners.get(actor)!=key_principal):\n",
        "    if owners.get(actor,'')!=key_principal and key_principal is not None and (not isinstance(actor,str) or owners.get(actor)!=key_principal):\n",
        ('test_program_glance_http.HostScopeTests.test_r6_02_a_malformed_principal_reads_no_registry_and_no_owner_in_the_area_gate',)),
    'R6-02e-none-looks-up-an-owner-in-the-scope-rule': (
        RW, "    if key_principal is None:\n        return 'own' if key_projects is not None else 'all'\n",
        "    if key_principal is None:\n        owners.get(actor) if isinstance(owners, dict) else None\n"
        "        return 'own' if key_projects is not None else 'all'\n",
        ('test_program_glance_http.PortableScopeTests.test_r6_02_a_malformed_principal_looks_up_no_owner_in_the_bound_owner_rule',)),
    'R6-03-scope-refusal-not-recorded': (
        EP, "            # r6 (r6-03): a snapshot the scope rule refuses is the area's decision, refused, for the whole request.\n"
            "            decided_areas[area]=None\n",
        "",
        ('test_program_glance_http.InterfaceGuardTests.'
         'test_r6_03_an_area_the_scope_rule_refuses_stays_refused_for_the_interfaces',)),
    # unit A r7 (rc-6505A-r6, r7-01): the reverse mutants of the glance release.
    'R7-01a-no-release-after-the-glance-block': (
        EP, '            # answer is built (PLAN-6505 sections 4.2 and 7.3).\n            snapshot=registry=owners=area_rows=area_governance=member=None\n            continue\n',
        "            # answer is built (PLAN-6505 sections 4.2 and 7.3).\n            continue\n",
        (REL7 + 'test_r7_01_a_no_earlier_areas_export_is_alive_at_the_next_export',
         REL7 + 'test_r7_01_b_no_areas_export_is_alive_while_the_answer_is_built')),
    'R7-01b-no-release-for-the-last-area': (
        EP, '            # answer is built (PLAN-6505 sections 4.2 and 7.3).\n            snapshot=registry=owners=area_rows=area_governance=member=None\n            continue\n',
        "            # answer is built (PLAN-6505 sections 4.2 and 7.3).\n"
        "            if area!=page[-1][0]:snapshot=registry=owners=area_rows=area_governance=member=None\n"
        "            continue\n",
        (REL7 + 'test_r7_01_b_no_areas_export_is_alive_while_the_answer_is_built',)),
    'R7-01c-no-release-on-the-scope-refusal': (
        EP, "            # r7 (r7-01): the refused area's snapshot and every alias of it are released with its row.\n            snapshot=registry=owners=area_rows=area_governance=member=None\n            continue\n",
        "            # r7 (r7-01): the refused area's snapshot and every alias of it are released with its row.\n"
        "            continue\n",
        (REL7 + 'test_r7_01_a_no_earlier_areas_export_is_alive_at_the_next_export',)),
}


def test_cases(cases):
    return (cases,) if isinstance(cases, str) else tuple(cases)


def git(repo, *args):
    return subprocess.check_output(['git', *args], cwd=repo, text=True).strip()


def run(repo, output, options, name, cases):
    native = any('Native' in case for case in cases)
    with tempfile.TemporaryDirectory(dir=options.work_dir, prefix='glance-mutant-') as temp:
        root = Path(temp)
        home, tmp = root / 'home', root / 'tmp'
        home.mkdir()
        tmp.mkdir()
        env = dict(os.environ, HOME=str(home), TMPDIR=str(tmp), ORCHESTRA_TEST_TMP=str(tmp),
                   PYTHONDONTWRITEBYTECODE='1', PYTHONPATH=os.pathsep.join((str(repo / 'tests'), str(repo))),
                   ORCHESTRA_BD_BIN=str(options.bd) if (native and options.bd) else '',
                   OMP_NUM_THREADS='1', OPENBLAS_NUM_THREADS='1', MKL_NUM_THREADS='1', NUMEXPR_NUM_THREADS='1')
        result = subprocess.run(
            ['nice', '-n', '10', sys.executable, '-X', 'utf8', '-m', 'unittest', '-v', *cases],
            cwd=str(repo / 'tests'), env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            timeout=max(900 if native else 600, 30 * len(cases)))     # r2: the control run names 60+ tests
    log = result.stdout.decode('utf-8', errors='replace')
    (output / (name + '.log')).write_bytes(result.stdout)
    summary = re.findall(r'^(?:Ran .*|OK.*|FAILED.*)$', log, re.M)
    failures = set(re.findall(r'^FAIL: (test_\w+) \(([\w.]+)\)', log, re.M))
    errors = set(re.findall(r'^ERROR: (test_\w+) \(([\w.]+)\)', log, re.M))
    failed = {'%s.%s' % (where, test) for test, where in failures}
    errored = {'%s.%s' % (where, test) for test, where in errors}
    expected = set(cases)
    ran = re.search(r'^Ran (\d+) tests? in ', log, re.M)
    complete = ran is not None and int(ran[1]) == len(cases)
    # r2: killed only when every named test FAILS by assertion; an ERROR (an import, a KeyError) is no kill
    killed = result.returncode == 1 and complete and failed == expected and not errored
    print(name, result.returncode, ' / '.join(summary), 'KILLED' if killed else 'SURVIVED/INCOMPLETE', flush=True)
    return dict(returncode=result.returncode, summary=summary, cases=list(cases), failures=sorted(failed),
                errors=sorted(errored),
                complete=complete, killed=killed, sha256=hashlib.sha256(result.stdout).hexdigest())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('output', type=Path)
    parser.add_argument('--work-dir', type=Path, default=Path.home() / 'work')
    parser.add_argument('--bd', type=Path, default=None, help='the pinned bd, for the native cost mutant (K2)')
    parser.add_argument('--only', action='append', default=None, help='run only these mutants')
    options = parser.parse_args()
    source_repo = Path(__file__).resolve().parents[1]
    if git(source_repo, 'status', '--porcelain'):
        parser.error('The kit checkout must be clean')
    commit = git(source_repo, 'rev-parse', 'HEAD')
    output = options.output.resolve()
    output.mkdir(parents=True)
    chosen = {name: spec for name, spec in MUTANTS.items() if not options.only or name in options.only}
    if options.bd is None:
        chosen = {name: spec for name, spec in chosen.items()
                  if not any('Native' in case for case in test_cases(spec[3]))}
    cases = sorted({case for spec in chosen.values() for case in test_cases(spec[3])})
    report = {'commit': commit, 'mutants': {}}
    with tempfile.TemporaryDirectory(dir=options.work_dir, prefix='glance-mutants-tree-') as temp:
        repo = Path(temp) / 'kit'
        git(source_repo, 'worktree', 'add', '--detach', str(repo), commit)
        try:
            report['control'] = run(repo, output, options, 'mutant-control', cases)
            if report['control']['returncode'] or not report['control']['complete']:
                return 1
            for name, (file, before, after, wanted) in chosen.items():
                edits = file if isinstance(file, list) else [(file, before, after)]
                pristine = {}
                try:
                    for one, old_text, new_text in edits:
                        path = repo / one
                        pristine.setdefault(path, path.read_bytes())
                        source = path.read_bytes().decode('utf-8')
                        if source.count(old_text) != 1:
                            raise ValueError('Mutation must have one source match: ' + name)
                        updated = source.replace(old_text, new_text)
                        ast.parse(updated, filename=one)
                        path.write_bytes(updated.encode('utf-8'))
                    patch = subprocess.check_output(['git', 'diff', '--', *sorted({one for one, _, _ in edits})],
                                                    cwd=repo)
                    (output / (name + '.patch')).write_bytes(patch)
                    report['mutants'][name] = run(repo, output, options, 'mutant-' + name, test_cases(wanted))
                finally:
                    for path, data in pristine.items():
                        path.write_bytes(data)
            if git(repo, 'status', '--porcelain'):
                raise ValueError('The mutation checkout did not return to its original state')
        finally:
            git(source_repo, 'worktree', 'remove', '--force', str(repo))
            (output / 'mutants.json').write_text(json.dumps(report, indent=2) + '\n')
    return int(not all(row['killed'] for row in report['mutants'].values()))


if __name__ == '__main__':
    raise SystemExit(main())
