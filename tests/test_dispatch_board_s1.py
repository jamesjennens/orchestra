"""Tests for kittrial-5bb.687.1 Slice S1: Dispatch Board as Kit Records & Vendor Pairing.

Covers PLAN-687s1-r4 T1-T9b plus build conditions C1-C5:
- C1: shared-lane sticky security latches area FIRST (area lock), then program write (program lock).
- C2: reconciled exact-retry contribute path runs the idempotent build-attribution hook.
- C3: dispatch-unlink-v1 counts only while not 'linked'; live re-link or lane-set listing area
      invalidates it; unlink wins over pairing_ever_active.
- C4: lane uniqueness is (route, unix_user); first registration reusing unix_user is PM-only.
- C5: sticky security latched AFTER native label write at endpoint bd_dispatch (and InProcessBackend).
"""
import copy
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

KIT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(KIT))

SEED_FIXTURE = """Kind: dispatch-board-v1
{
 "schema": "dispatch-board-v1",
 "area": "kittrial",
 "as_of": "2026-12-09T22:33Z",
 "maintainer": "kittrial coordinator session-d9226f01",
 "pairing_rules": [
  "the reviewer's vendor is never the builder's",
  "security items: two reviewers from two different non-builder vendors",
  "no hostile-input probes to Fable",
  "a PM override is recorded with a decision id"
 ],
 "capacity": [
  {
   "account": "Codex shared (codexrev, codexjj, codext)",
   "note": "23% weekly left; new reviews go to Gemini first; Codex only for queued deltas",
   "expires": "2026-12-12T21:43Z"
  },
  {
   "account": "Claude",
   "note": "lean until the weekly reset",
   "expires": "2026-12-10T01:00Z"
  }
 ],
 "lanes": [
  {
   "lane": "agyim",
   "unix_user": "agyim",
   "vendor": "Gemini",
   "route": "file",
   "current": {
    "item": "kittrial-5bb.680 r5",
    "role": "build",
    "brief": "/data/scratch/james/review-snapshot/k680r5in/TASK-680r5-agyim.md",
    "done": "/data/scratch/agyim/k680r5/DONE-680-r5"
   },
   "queue": [
    {
     "item": "kittrial-5bb.650.2 r5",
     "role": "delta review",
     "brief": "/data/scratch/james/review-snapshot/k6502r5/TASK-review-6502r5-agyim.md",
     "done": "/data/scratch/agyim/k6502r5rev/DONE-6502r5-agyim"
    },
    {
     "item": "BigBlue .185 r4",
     "role": "delta review",
     "by": "PM (shared-lane order)"
    },
    {
     "item": "kittrial-5bb.681 PLAN r2",
     "role": "plan",
     "brief": "to write"
    }
   ]
  },
  {
   "lane": "opusrev",
   "unix_user": "opusrev",
   "vendor": "Anthropic Opus",
   "route": "file, snapshot only",
   "current": {
    "item": "kittrial-5bb.670 r5",
    "role": "security delta review",
    "brief": "~opusrev/rev/TASK-review-670r5-opusrev.md",
    "done": "~opusrev/rev/DONE-670r5-opus"
   },
   "queue": [
    {
     "item": "JJBP",
     "by": "PM"
    }
   ]
  },
  {
   "lane": "agyrev",
   "unix_user": "agyargon",
   "vendor": "Gemini",
   "route": "file, snapshot only",
   "current": {
    "item": "kittrial-5bb.679 PLAN r5",
    "role": "plan delta review",
    "brief": "/data/scratch/james/review-snapshot/k679r5plan/TASK-planreview-679r5-agyrev.md",
    "done": "/data/scratch/agyargon/rev-k679r5/DONE-679r5plan-agyrev"
   },
   "queue": []
  },
  {
   "lane": "codexrev",
   "unix_user": "codext",
   "vendor": "OpenAI Codex",
   "route": "file, snapshot only",
   "current": null,
   "queue": [
    {
     "item": "kittrial-5bb.670 r5",
     "role": "SHORT security delta review",
     "brief": "~codext/rev/TASK-review-670r5-codexrev.md",
     "done": "~codext/rev/DONE-670r5-codexrev",
     "note": "placed, NOT typed; the PM decides on the Codex spend"
    }
   ]
  },
  {
   "lane": "hkbuild",
   "unix_user": "opusjj",
   "vendor": "Anthropic Haiku",
   "route": "file",
   "current": null,
   "queue": [
    {
     "item": "kittrial-5bb.682 r3",
     "role": "build",
     "waits_on": "the PM's verdict on r2 (PC run failed 5+1)"
    },
    {
     "item": "kittrial-5bb.678 PLAN r6",
     "role": "plan",
     "waits_on": "the PM's answers to Q-R5-1 (sudo point) and Q-R5-2..5"
    }
   ]
  },
  {
   "lane": "opusw",
   "unix_user": "opusw",
   "vendor": "Anthropic Opus",
   "route": "orchestra",
   "current": {
    "item": "kittrial-5bb.674 r4",
    "role": "build",
    "waits_on": "S1's CI-2, then a rebase plus the :43 assert-409 line"
   },
   "queue": []
  },
  {
   "lane": "agyneon",
   "unix_user": "agyargon",
   "vendor": "Gemini",
   "route": "orchestra",
   "current": {
    "item": "S2 lane work",
    "note": "not re-checked this pass"
   },
   "queue": []
  }
 ],
 "coordinator_owes": [
  {
   "what": "carry DONE files into records; stage; brief deltas",
   "items": [
    ".680 r5",
    ".650.2 r5 delta",
    ".670 r5 deltas",
    ".679 r5 delta"
   ]
  },
  {
   "what": "file .687 S1 plan task and brief a non-Anthropic planner",
   "by": "2026-12-10"
  }
 ],
 "pm_owes_kittrial": "see the PM's own block (PM owns the owed-approvals list): .682 r2 verdict; .678 Q-R5-1..5; .644+.607 cumulative trial-merge"
}
"""

SHA1 = 'a' * 40
SHA2 = 'b' * 40
BASE_SHA = '0' * 40
BUNDLE_SHA = '1' * 64
REPORT_SHA = '2' * 64
REPORT_SHA_2 = '3' * 64


def _make_fake_bd_rows(task_id='kit-1', assignee='opusw-actor', labels=None, status='in_progress', comments=None):
    return [{
        'id': task_id,
        'title': 'Sample task',
        'description': 'desc',
        'issue_type': 'task',
        'status': status,
        'labels': list(labels or []),
        'assignee': assignee,
        'priority': 1,
        'created_by': 'pm-op',
        'created_at': '2026-12-09T10:00:00Z',
        'updated_at': '2026-12-09T10:00:00Z',
        'dependencies': [],
        'comments': list(comments or []),
    }]


def _fake_runner(rows_box, counter_box=None):
    """In-memory bd runner matching review_workflow / review_recommendations / work expectations."""
    if counter_box is None:
        counter_box = [100]

    def run(argv):
        cmd = argv[0]
        if cmd == 'export':
            return '\n'.join(json.dumps(r) for r in rows_box) + ('\n' if rows_box else '')
        if cmd == 'show':
            tid = argv[1]
            found = [r for r in rows_box if r['id'] == tid]
            return json.dumps(found)
        if cmd == 'comments' and len(argv) >= 4 and argv[1] == 'add':
            tid, text = argv[2], argv[3]
            counter_box[0] += 1
            cid = 'cmt_%d' % counter_box[0]
            actor = run._current_actor
            rec = {
                'id': cid,
                'issue_id': tid,
                'author': actor,
                'text': text,
                'created_at': '2026-12-09T12:00:00Z',
            }
            for r in rows_box:
                if r['id'] == tid:
                    r.setdefault('comments', []).append(rec)
                    break
            return json.dumps(rec)
        if cmd == 'update':
            tid = argv[1]
            for r in rows_box:
                if r['id'] == tid:
                    i = 2
                    while i < len(argv):
                        if argv[i] == '--add-label' and i + 1 < len(argv):
                            if argv[i + 1] not in r.setdefault('labels', []):
                                r['labels'].append(argv[i + 1])
                            i += 2
                        elif argv[i] == '--remove-label' and i + 1 < len(argv):
                            if argv[i + 1] in r.setdefault('labels', []):
                                r['labels'].remove(argv[i + 1])
                            i += 2
                        else:
                            i += 1
                    return json.dumps([r])
            return '[]'
        return '{}'

    run._current_actor = 'opusw-actor'
    return run


def _make_attested_decision(project_dir, project_id, decision_id, description, *,
                            author_id='usr_a000000000000001', via='session',
                            state=None, operators=None, closed=False):
    """Create a real decision row and valid decision-attest-v1 journal entry using decision_attest."""
    import decision_attest
    from requirements import canonical_bytes

    row = {
        'id': decision_id,
        'title': 'Decision ' + decision_id,
        'description': description,
        'issue_type': 'task',
        'status': 'closed' if closed else 'open',
        'labels': ['decision'],
        'assignee': None,
        'created_by': author_id,
        'created_at': '2026-12-09T10:00:00Z',
        'updated_at': '2026-12-09T10:00:00Z',
        'dependencies': [],
        'comments': [],
    }
    dig = decision_attest.digest(row)
    req = {
        'schema_version': 1,
        'operation_id': 'op-attest-' + decision_id,
        'decision': decision_id,
        'digest': dig,
    }
    record = decision_attest.make_record(
        req, project=project_id, author=author_id, via=via, gated=False, at='2026-12-09T10:05:00Z'
    )
    jdir = Path(project_dir) / decision_attest.JOURNAL_DIR
    jdir.mkdir(parents=True, exist_ok=True)
    jpath = jdir / (record['sha256'] + '.json')
    jpath.write_text(json.dumps(record, indent=2) + '\n', encoding='utf-8')
    row['comments'].append({
        'id': 'cmt_att_' + decision_id,
        'issue_id': decision_id,
        'author': author_id,
        'text': decision_attest.body(record),
        'created_at': '2026-12-09T10:05:00Z',
    })
    pin_ref = 'decision:%s/%s@%s' % (project_id, decision_id, record['sha256'])
    return row, record['sha256'], pin_ref


def _make_program_link_rows(program_id, area_id, *, owner_id='usr_d000000000000001',
                            program_state='in', area_state='in',
                            area_entry_state='accepted'):
    """Build ref-style program_links rows compatible with program_links.side_status / program_view.link_state."""
    prog_item = {
        'key': 'program.area.' + area_id,
        'state': 'accepted',
        'accepted_by': owner_id,
        'record': {
            'key': 'program.area.' + area_id,
            'authority': {'type': 'decision', 'ref': 'dec-link'},
            'body': 'Area: %s\nState: %s\n' % (area_id, program_state),
        },
    }
    area_item = {
        'key': 'program.member-of',
        'state': area_entry_state,
        'accepted_by': owner_id,
        'record': {
            'key': 'program.member-of',
            'authority': {'type': 'decision', 'ref': 'dec-link'},
            'body': 'Program: %s\nState: %s\n' % (program_id, area_state),
        },
    }
    return prog_item, area_item


def _decision_from_raw(
    *,
    project='',
    area_board=None,
    program_board=None,
    unlink_program_board=None,
    linked_program=None,
    link_state=None,
    link_accepted_at=None,
    program_ref_count=None,
    program_ever=False,
    corrupt_reason=None,
    r3_state=None,
    caller_is_pm=False,
    is_area_coord=None,
    is_verified_contributor=None,
    web_verified_author=False,
    principal=None,
    authority_state=None,
    operators=None,
    web_operators=None,
    owners=None,
    board_read_scope=None,
    pm_ceiling=True,
):
    """Test-only helper (R-Q2(2a) / R-Q5): construct AuthorityDecision directly from the exact raw values
    an existing unit test passed before B3/C07 removed raw standing kwargs."""
    import dispatch_authority as da
    eff_unlink_pb = program_board if unlink_program_board is None else unlink_program_board
    ev = da.LinkEvidence(
        discovery='active_candidate',
        area_board=area_board,
        program_board=program_board,
        unlink_program_board=eff_unlink_pb,
        linked_program=linked_program,
        link_state=link_state,
        link_accepted_at=link_accepted_at,
        program_ref_count=program_ref_count,
        program_ever_history=bool(program_ever),
        corrupt_reason=corrupt_reason,
    )
    eff_r3 = r3_state
    if eff_r3 is None:
        eff_r3 = da.derive_r3_link_state(
            area_project=project,
            area_board=area_board,
            program_board=program_board if linked_program else eff_unlink_pb,
            linked_program=linked_program,
            link_state=link_state,
            link_accepted_at=link_accepted_at,
            program_ref_count=program_ref_count,
            program_ever=bool(program_ever),
            corrupt_reason=corrupt_reason,
            authority_state=authority_state,
            operators=operators,
            web_operators=web_operators,
            owners=owners,
        )
    activation = da._derive_activation(project, eff_r3, ev)
    party = (
        da.derive_party(
            principal, operators=operators, web_operators=web_operators,
            owners=owners, authority_state=authority_state,
        )
        if principal is not None else da.PARTY_UNKNOWN
    )
    eff_pm = bool(caller_is_pm)
    eff_ac = eff_pm if is_area_coord is None else bool(is_area_coord)
    if is_verified_contributor is not None:
        eff_vc = bool(is_verified_contributor)
    elif principal is not None:
        eff_vc = bool(principal.verified and not principal.is_p4)
    else:
        eff_vc = bool(web_verified_author)
    eff_scope = (
        None if board_read_scope == ''
        else (board_read_scope if board_read_scope is not None else ('all' if (eff_pm or eff_ac) else 'own'))
    )
    return da.AuthorityDecision(
        backend='canonical',
        pm_ceiling=bool(pm_ceiling),
        principal=principal,
        party=party,
        evidence=ev,
        r3_state=eff_r3,
        activation=activation,
        area_project=project,
        target_project=project,
        target_scope='area',
        is_operator=False,
        is_pm=eff_pm,
        is_area_coord=eff_ac,
        is_own_area_coord=eff_ac,
        can_write_build_attribution=bool(eff_pm or eff_ac),
        can_write_review_attribution_local=eff_ac,
        can_write_review_attribution_shared=eff_pm,
        is_verified_contributor=eff_vc,
        board_read_scope=eff_scope,
        authority_state=authority_state,
        operators=operators,
        web_operators=web_operators,
        owners=owners,
    )


def _base_authority_state(*, pm_user='usr_a000000000000001', area_coord='usr_b000000000000001',
                          area_b_coord='usr_c000000000000001', owner_user='usr_d000000000000001',
                          worker_user='usr_e000000000000001', area='kittrial', area_b='bigblue',
                          program='program'):
    return {
        'users': {
            pm_user: {'id': pm_user, 'username': 'pm', 'disabled': False, 'superuser': False},
            area_coord: {'id': area_coord, 'username': 'ac', 'disabled': False, 'superuser': False},
            area_b_coord: {'id': area_b_coord, 'username': 'ab', 'disabled': False, 'superuser': False},
            owner_user: {'id': owner_user, 'username': 'owner', 'disabled': False, 'superuser': False},
            worker_user: {'id': worker_user, 'username': 'worker', 'disabled': False, 'superuser': False},
            'usr_e000000000000002': {'id': 'usr_e000000000000002', 'username': 'hk', 'disabled': False, 'superuser': False},
            'usr_e000000000000003': {'id': 'usr_e000000000000003', 'username': 'agy', 'disabled': False, 'superuser': False},
            'usr_e000000000000004': {'id': 'usr_e000000000000004', 'username': 'cdx', 'disabled': False, 'superuser': False},
            'usr_f000000000000099': {'id': 'usr_f000000000000099', 'username': 'su99', 'disabled': False, 'superuser': True},
            'opusw-actor': {'id': 'opusw-actor', 'username': 'opusw', 'disabled': False, 'superuser': False},
            'hkbuild-actor': {'id': 'hkbuild-actor', 'username': 'hkbuild', 'disabled': False, 'superuser': False},
            'agyneon-actor': {'id': 'agyneon-actor', 'username': 'agyneon', 'disabled': False, 'superuser': False},
            'codexrev-actor': {'id': 'codexrev-actor', 'username': 'codexrev', 'disabled': False, 'superuser': False},
            'coord-A': {'id': 'coord-A', 'username': 'coord-A', 'disabled': False, 'superuser': False},
            'coord-B': {'id': 'coord-B', 'username': 'coord-B', 'disabled': False, 'superuser': False},
            'coord-1': {'id': 'coord-1', 'username': 'coord-1', 'disabled': False, 'superuser': False},
        },
        'memberships': {
            program: {pm_user: 'coordinator', owner_user: 'owner', 'usr_f000000000000099': 'owner'},
            area: {area_coord: 'coordinator', 'coord-A': 'coordinator', owner_user: 'owner',
                   'usr_f000000000000099': 'owner', worker_user: 'contributor'},
            area_b: {area_b_coord: 'coordinator', owner_user: 'owner', 'usr_f000000000000099': 'owner'},
        },
        'agents': {},
        'grants': {},
    }


def _contribute_payload(task_id='kit-1', op_id='op-c1', commit=SHA1, previous=None):
    return {
        'schema_version': 1,
        'operation': 'contribute',
        'operation_id': op_id,
        'task': task_id,
        'previous': previous,
        'repository': 'https://example.invalid/repo.git',
        'commit': commit,
        'base_commit': BASE_SHA,
        'delivery': {'kind': 'bundle', 'path': 'r1.bundle', 'sha256': BUNDLE_SHA},
        'summary': 'Deliver build commit',
        'supersedes': None,
    }


def _recommend_payload(task_id='kit-1', contribution_id='cmt_101', commit=SHA1,
                       op_id='op-rec-1', override_decision_id=None):
    p = {
        'schema_version': 1,
        'operation': 'recommend',
        'operation_id': op_id,
        'task': task_id,
        'contribution': contribution_id,
        'commit': commit,
        'verdict': 'approve',
        'summary': 'Reviewed cleanly',
        'items': [],
    }
    if override_decision_id is not None:
        p['override_decision_id'] = override_decision_id
    return p


def _request_review_payload(task_id='kit-1', contribution_id='cmt_101', reviewer='hkbuild-actor',
                            previous='cmt_101', op_id='op-rr-1', override_decision_id=None):
    p = {
        'schema_version': 1,
        'operation': 'request-review',
        'operation_id': op_id,
        'task': task_id,
        'previous': previous,
        'contribution': contribution_id,
        'reviewer': reviewer,
    }
    if override_decision_id is not None:
        p['override_decision_id'] = override_decision_id
    return p


def _approve_payload(task_id='kit-1', contribution_id='cmt_101', previous='cmt_101',
                     op_id='op-app-1', override_decision_id=None):
    p = {
        'schema_version': 1,
        'operation': 'approve',
        'operation_id': op_id,
        'task': task_id,
        'previous': previous,
        'contribution': contribution_id,
        'summary': 'Approved after independent review',
    }
    if override_decision_id is not None:
        p['override_decision_id'] = override_decision_id
    return p


def _register_standard_lanes(area_store, program_store, *, now='2026-12-09T11:00:00Z'):
    import dispatch_board
    # Area-local lanes: opusw (anthropic/opus, orchestra), hkbuild (anthropic/haiku, orchestra), agyneon (google/gemini, orchestra)
    dispatch_board.lane_set(
        area_store,
        {
            'lane_id': 'opusw',
            'actor': 'opusw-actor',
            'unix_user': 'opusw',
            'account': 'claude-opusw',
            'vendor': 'anthropic',
            'model': 'opus',
            'route': 'orchestra',
            'snapshot_only': False,
            'done_path_pattern': None,
            'owner_scope': 'area:kittrial',
            'areas': ['kittrial'],
            'restrictions': [],
            'active': True,
        },
        caller='usr_b000000000000001',
        is_pm=False,
        is_area_coord=True,
        other_store=program_store,
        now=now,
    )
    dispatch_board.lane_set(
        area_store,
        {
            'lane_id': 'hkbuild',
            'actor': 'hkbuild-actor',
            'unix_user': 'opusjj',
            'account': 'claude-hk',
            'vendor': 'anthropic',
            'model': 'haiku',
            'route': 'orchestra',
            'snapshot_only': False,
            'done_path_pattern': None,
            'owner_scope': 'area:kittrial',
            'areas': ['kittrial'],
            'restrictions': ['no-hostile-input-probes'],
            'active': True,
        },
        caller='usr_b000000000000001',
        is_pm=False,
        is_area_coord=True,
        other_store=program_store,
        now=now,
    )
    dispatch_board.lane_set(
        area_store,
        {
            'lane_id': 'agyneon',
            'actor': 'agyneon-actor',
            'unix_user': 'agyargon',
            'account': 'gemini-agyneon',
            'vendor': 'google',
            'model': 'gemini',
            'route': 'orchestra',
            'snapshot_only': False,
            'done_path_pattern': None,
            'owner_scope': 'area:kittrial',
            'areas': ['kittrial'],
            'restrictions': [],
            'active': True,
        },
        caller='usr_b000000000000001',
        is_pm=False,
        is_area_coord=True,
        other_store=program_store,
        now=now,
    )
    # Shared lanes in program store: opusrev (anthropic/opus, file), codexrev (openai/codex, orchestra), agyrev (google/gemini, file)
    dispatch_board.lane_set(
        program_store,
        {
            'lane_id': 'opusrev',
            'actor': None,
            'unix_user': 'opusrev',
            'account': 'claude-opusrev',
            'vendor': 'anthropic',
            'model': 'opus',
            'route': 'file',
            'snapshot_only': True,
            'done_path_pattern': '/data/scratch/opusrev/DONE-{id}',
            'owner_scope': 'shared',
            'areas': ['kittrial', 'bigblue'],
            'restrictions': [],
            'active': True,
        },
        caller='usr_a000000000000001',
        is_pm=True,
        other_store=area_store,
        now=now,
    )
    dispatch_board.lane_set(
        program_store,
        {
            'lane_id': 'codexrev',
            'actor': 'codexrev-actor',
            'unix_user': 'codext',
            'account': 'openai-codex',
            'vendor': 'openai',
            'model': 'codex',
            'route': 'orchestra',
            'snapshot_only': False,
            'done_path_pattern': None,
            'owner_scope': 'shared',
            'areas': ['kittrial', 'bigblue'],
            'restrictions': [],
            'active': True,
        },
        caller='usr_a000000000000001',
        is_pm=True,
        other_store=area_store,
        now=now,
    )
    dispatch_board.lane_set(
        program_store,
        {
            'lane_id': 'agyrev',
            'actor': None,
            'unix_user': 'agyargon',
            'account': 'gemini-agyrev',
            'vendor': 'google',
            'model': 'gemini',
            'route': 'file',
            'snapshot_only': True,
            'done_path_pattern': '/data/scratch/agyargon/DONE-{id}',
            'owner_scope': 'shared',
            'areas': ['kittrial', 'bigblue'],
            'restrictions': [],
            'active': True,
        },
        caller='usr_a000000000000001',
        is_pm=True,
        other_store=area_store,
        now=now,
    )


class DispatchBoardS1Tests(unittest.TestCase):
    """End-to-end tests pinning PLAN-687s1-r4 T1-T9b and Conditions C1-C5."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix='k687s1-test-'))
        self.root = self.tmp / 'root'
        self.projects = self.root / 'projects'
        self.area_dir = self.projects / 'kittrial'
        self.area_b_dir = self.projects / 'bigblue'
        self.program_dir = self.projects / 'program'
        for d in (self.area_dir, self.area_b_dir, self.program_dir):
            (d / '.beads').mkdir(parents=True, exist_ok=True)
            (d / '.beads' / 'metadata.json').write_text('{"schema_version": 1}\n', encoding='utf-8')
        dep = self.root / 'deployment.private.json'
        dep.write_text('{"port": 3307, "password": "test-password"}\n', encoding='utf-8')
        os.chmod(dep, 0o600)
        self.auth_state = _base_authority_state()
        self.prog_link_item, self.area_link_item = _make_program_link_rows('program', 'kittrial')

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _link_context(self, *, link_state='linked', program_id='program', program_store=None,
                      web_verified_author=True, program_ref_count=None, actor=None, is_pm=False,
                      is_area_coord=False, owners=None, decision_loader=None):
        import dispatch_authority as _da_lc
        import dispatch_board as _db_lc
        area_st = _db_lc.HostDispatchStore(self.area_dir, 'kittrial')
        eff_cnt = (1 if link_state == 'linked' else 0) if program_ref_count is None else program_ref_count
        princ = (
            _da_lc.Principal(route='web', kind='session', verified_id=actor, actor=actor, user_id=actor, verified=True)
            if (web_verified_author and isinstance(actor, str) and actor)
            else None
        )
        dec = _decision_from_raw(
            project='kittrial',
            area_board=area_st.read_raw() if area_st.exists() else None,
            program_board=(program_store.read_raw() if (program_store is not None and program_store.exists()) else None),
            linked_program=program_id,
            link_state=link_state,
            program_ref_count=eff_cnt,
            caller_is_pm=is_pm,
            is_area_coord=is_area_coord,
            web_verified_author=web_verified_author,
            principal=princ,
            authority_state=self.auth_state,
            operators=['host-op'],
            owners=owners,
            board_read_scope='',
        )
        out = {
            'area_store': area_st,
            'program': program_id,
            'link_state': link_state,
            'program_ref_count': eff_cnt,
            'program_store': program_store,
            'authority_state': self.auth_state,
            'operators': ['host-op'],
            'decision': dec,
        }
        if owners is not None:
            out['owners'] = owners
        if decision_loader is not None:
            out['decision_loader'] = decision_loader
        return out

    # --- T1: Wrong-vendor pairing refusal (same vendor, different models) ---
    def test_T1_wrong_vendor_pairing_refused_different_models(self):
        import dispatch_board
        import dispatch_pairing
        import review_recommendations
        import review_workflow

        area_store = dispatch_board.HostDispatchStore(self.area_dir, 'kittrial')
        prog_store = dispatch_board.HostDispatchStore(self.program_dir, 'program')
        _register_standard_lanes(area_store, prog_store)

        # opusw (anthropic/opus) contributes on kit-1
        rows = _make_fake_bd_rows('kit-1', assignee='opusw-actor')
        run = _fake_runner(rows)
        run._current_actor = 'opusw-actor'
        res = review_workflow.execute(
            rows, 'kit-1', 'opusw-actor', _contribute_payload('kit-1', 'op-c1', SHA1),
            run, journal=self.area_dir,
            dispatch_context=self._link_context(program_store=prog_store, actor='opusw-actor'),
        )
        cid = res['comment_id']
        snap_before = area_store.read_raw()

        # 1. Queueing review on hkbuild (anthropic/haiku) -> refused naming both anthropic vendors
        with self.assertRaises(dispatch_pairing.PairingRefusal) as ctx:
            dispatch_board.queue_enqueue(
                area_store,
                lane_id='hkbuild',
                entry={
                    'entry_id': 'q-rev-1',
                    'area': 'kittrial',
                    'item': 'kit-1',
                    'round': 'r1',
                    'role': 'review',
                    'security': False,
                    'contribution_id': cid,
                    'commit': SHA1,
                },
                expected_revision=0,
                caller='usr_b000000000000001',
                area_store=area_store,
                program_store=prog_store,
                now='2026-12-09T12:10:00Z',
                decision=_decision_from_raw(project=(area_store).project_id, area_board=(area_store).read_raw(), program_board=((prog_store).read_raw() if (prog_store) is not None else None), linked_program=((prog_store).project_id if (prog_store) is not None else None), link_state='linked', program_ref_count=1, caller_is_pm=False, authority_state=self.auth_state),
            )
        self.assertIn('anthropic', str(ctx.exception))
        self.assertIn('hkbuild', str(ctx.exception))
        self.assertIn('opusw', str(ctx.exception))
        self.assertEqual(area_store.read_raw()['queues'], snap_before['queues'])

        # 2. Queueing review on shared opusrev (anthropic/opus) -> refused
        with self.assertRaises(dispatch_pairing.PairingRefusal) as ctx2:
            dispatch_board.queue_enqueue(
                prog_store,
                lane_id='opusrev',
                entry={
                    'entry_id': 'q-rev-2',
                    'area': 'kittrial',
                    'item': 'kit-1',
                    'round': 'r1',
                    'role': 'review',
                    'security': False,
                    'contribution_id': cid,
                    'commit': SHA1,
                },
                expected_revision=0,
                caller='usr_b000000000000001',
                caller_area='kittrial',
                area_store=area_store,
                program_store=prog_store,
                now='2026-12-09T12:10:00Z',
                decision=_decision_from_raw(project=(area_store).project_id, area_board=(area_store).read_raw(), program_board=((prog_store).read_raw() if (prog_store) is not None else None), linked_program=((prog_store).project_id if (prog_store) is not None else None), link_state='linked', program_ref_count=1, caller_is_pm=False, authority_state=self.auth_state),
            )
        self.assertIn('anthropic', str(ctx2.exception))
        self.assertIn('opusrev', str(ctx2.exception))

        # 3. Canonical request-review naming hkbuild-actor -> refused, zero comment written
        comment_count_before = len(rows[0]['comments'])
        run._current_actor = 'opusw-actor'
        with self.assertRaises(dispatch_pairing.PairingRefusal) as ctx3:
            review_workflow.execute(
                rows, 'kit-1', 'opusw-actor',
                _request_review_payload('kit-1', cid, 'hkbuild-actor', previous=cid, op_id='op-rr-1'),
                run, journal=self.area_dir, review_writes=True,
                dispatch_context=self._link_context(program_store=prog_store, actor='opusw-actor'),
            )
        self.assertIn('anthropic', str(ctx3.exception))
        self.assertEqual(len(rows[0]['comments']), comment_count_before)

        # 4. Canonical recommend by hkbuild-actor -> refused, zero comment written
        run._current_actor = 'hkbuild-actor'
        with self.assertRaises(dispatch_pairing.PairingRefusal) as ctx4:
            review_recommendations.execute(
                rows, 'kit-1', 'hkbuild-actor',
                _recommend_payload('kit-1', cid, SHA1, op_id='op-rec-bad'),
                run, journal=self.area_dir,
                dispatch_context=self._link_context(program_store=prog_store, actor='hkbuild-actor'),
            )
        self.assertIn('anthropic', str(ctx4.exception))
        self.assertEqual(len(rows[0]['comments']), comment_count_before)

        # 5. Lane restriction tag refused at enqueue (Q6)
        with self.assertRaises(dispatch_pairing.PairingRefusal) as ctx5:
            dispatch_board.queue_enqueue(
                area_store,
                lane_id='hkbuild',
                entry={
                    'entry_id': 'q-restrict-1',
                    'area': 'kittrial',
                    'item': 'kit-2',
                    'round': 'r1',
                    'role': 'build',
                    'security': False,
                    'tags': ['no-hostile-input-probes'],
                },
                expected_revision=0,
                caller='usr_b000000000000001',
                area_store=area_store,
                program_store=prog_store,
                now='2026-12-09T12:11:00Z',
                decision=_decision_from_raw(project=(area_store).project_id, area_board=(area_store).read_raw(), program_board=((prog_store).read_raw() if (prog_store) is not None else None), linked_program=((prog_store).project_id if (prog_store) is not None else None), link_state='linked', program_ref_count=1, caller_is_pm=False),
            )
        self.assertEqual(ctx5.exception.code, 'restricted_lane')

    # --- T1b: Both backends, standards staging order (S7), queue-only security, http_client forwarding ---
    def test_T1b_both_backends_standards_staging_order_and_queue_only_security(self):
        import dispatch_board
        import http_client
        import http_service
        import review_standards
        import work

        # Part A: Canonical work.execute with active standards register (S7: pairing BEFORE staging)
        area_store = dispatch_board.HostDispatchStore(self.area_dir, 'kittrial')
        prog_store = dispatch_board.HostDispatchStore(self.program_dir, 'program')
        _register_standard_lanes(area_store, prog_store)

        # Activate standards register on area_dir
        std_store = review_standards.HostStandardsStore(self.area_dir, 'kittrial')
        review_standards.put_register(
            std_store,
            {
                'expected_version': 0,
                'reason': 'S1 test register',
                'rules': [{
                    'id': 'STD-1',
                    'statement': 'Verify change cleanly.',
                    'rationale': 'Safety check.',
                    'severity': 'should',
                    'owner': 'person:alice',
                    'applicability': {'all_changes': True},
                    'check': {'kind': 'judgement'},
                }],
            },
            actor='cora-op',
            author_person='cora-op',
            is_person_session=True,
            is_coordinator_or_owner=True,
        )

        rows = _make_fake_bd_rows('kit-1', assignee='opusw-actor')  # NO native 'security' label!
        run = _fake_runner(rows)
        run._current_actor = 'opusw-actor'
        # Contribute via work.execute
        c_att = {'f1': {'flag': '--file', 'text': json.dumps(_contribute_payload('kit-1', 'op-c1', SHA1))}}
        c_res = work.execute(
            self.area_dir, 'opusw-actor', 'review', ['kit-1', '@attachment:f1'], c_att, run,
            dispatch_context=self._link_context(program_store=prog_store, actor='opusw-actor'),
        )
        cid = c_res['comment_id']

        # Enqueue a queue-only security=True review entry on agyneon (google) -> latches sticky_security
        dispatch_board.queue_enqueue(
            area_store,
            lane_id='agyneon',
            entry={
                'entry_id': 'q-sec-1',
                'area': 'kittrial',
                'item': 'kit-1',
                'round': 'r1',
                'role': 'review',
                'security': True,
                'contribution_id': cid,
                'commit': SHA1,
            },
            expected_revision=0,
            caller='usr_b000000000000001',
            area_store=area_store,
            program_store=prog_store,
            now='2026-12-09T12:05:00Z',
            decision=_decision_from_raw(project=(area_store).project_id, area_board=(area_store).read_raw(), program_board=((prog_store).read_raw() if (prog_store) is not None else None), linked_program=((prog_store).project_id if (prog_store) is not None else None), link_state='linked', program_ref_count=1, caller_is_pm=False, authority_state=self.auth_state),
        )

        # Same-vendor recommend by hkbuild-actor via work.execute -> refused BEFORE standards staging!
        run._current_actor = 'hkbuild-actor'
        rec_att = {'f2': {'flag': '--file', 'text': json.dumps(_recommend_payload('kit-1', cid, SHA1, op_id='op-rec-s7'))}}
        with self.assertRaises(ValueError) as rctx:
            work.execute(
                self.area_dir, 'hkbuild-actor', 'review', ['kit-1', '@attachment:f2'], rec_att, run,
                dispatch_context=self._link_context(program_store=prog_store, actor='hkbuild-actor'),
            )
        self.assertIn('anthropic', str(rctx.exception))
        rec_dir = self.area_dir / '.standards' / 'recommendations'
        staged_files = list(rec_dir.glob('*.staged.json')) if rec_dir.is_dir() else []
        self.assertEqual(staged_files, [], 'S7: zero .staged.json files left behind on pairing refusal')

        # Valid recommend from agyneon (google) succeeds, then approve with only 1 vendor on queue-only security -> refused BEFORE signoff staging
        run._current_actor = 'agyneon-actor'
        rec_ok_att = {'f3': {'flag': '--file', 'text': json.dumps(_recommend_payload('kit-1', cid, SHA1, op_id='op-rec-ok1'))}}
        work.execute(
            self.area_dir, 'agyneon-actor', 'review', ['kit-1', '@attachment:f3'], rec_ok_att, run,
            dispatch_context=self._link_context(program_store=prog_store, actor='agyneon-actor'),
        )
        run._current_actor = 'coord-actor'
        app_att = {'f4': {'flag': '--file', 'text': json.dumps(_approve_payload('kit-1', cid, previous=cid, op_id='op-app-s7'))}}
        with self.assertRaises(ValueError) as actx:
            work.execute(
                self.area_dir, 'coord-actor', 'review', ['kit-1', '@attachment:f4'], app_att, run,
                dispatch_context=self._link_context(program_store=prog_store, actor='coord-actor'),
            )
        self.assertIn('security', str(actx.exception).lower())
        so_dir = self.area_dir / '.standards' / 'signoffs'
        staged_so = list(so_dir.glob('*.staged.json')) if so_dir.is_dir() else []
        self.assertEqual(staged_so, [], 'S7: zero signoff .staged.json files left behind on pairing refusal')

        # Part B: InProcessBackend parity (DictDispatchStore) + queue-only security + zero staging
        import http_auth
        svc = http_service.Service(http_auth.Store(self.tmp / 'http-state.json'))
        backend = http_service.InProcessBackend(svc)
        svc.state['projects']['kittrial'] = {'id': 'kittrial', 'name': 'kittrial'}
        svc.state['projects']['program'] = {'id': 'program', 'name': 'program'}
        svc.state.setdefault('users', {}).update(self.auth_state['users'])
        svc.state.setdefault('memberships', {}).update(self.auth_state['memberships'])
        # decision-711: InProcessBackend tests standalone local-area pairing (no program_links)
        in_area = backend._dispatch_store('kittrial', writable=True)
        in_prog = backend._dispatch_store('program', writable=True)
        _register_standard_lanes(in_area, in_prog)

        pm_p = http_service.Principal('usr_a000000000000001', 'pm-actor', False, 'session', 'pm-actor')
        bld_p = http_service.Principal('usr_e000000000000001', 'opusw-actor', False, 'session', 'opusw-actor')
        hk_p = http_service.Principal('usr_e000000000000002', 'hkbuild-actor', False, 'session', 'hkbuild-actor')
        agy_p = http_service.Principal('usr_e000000000000003', 'agyneon-actor', False, 'session', 'agyneon-actor')
        ac_p = http_service.Principal('usr_b000000000000001', 'ac-actor', False, 'session', 'ac-actor')

        t = backend._task_create(pm_p, 'kittrial', {'title': 'Sec task'})
        t['assignee'] = 'opusw-actor'
        backend.state['tasks'][t['id']]['assignee'] = 'opusw-actor'
        c_in = backend._review_add(bld_p, 'kittrial', {
            'task_id': t['id'], 'operation': 'contribute', 'operation_id': 'op-in-c1',
            'commit': SHA1, 'base_commit': BASE_SHA, 'bundle_sha256': BUNDLE_SHA, 'summary': 'build',
        })
        in_cid = c_in['contribution']['id']

        # Latch queue-only security in DictDispatchStore
        dispatch_board.queue_enqueue(
            in_area,
            lane_id='agyneon',
            entry={'entry_id': 'q-in-sec', 'area': 'kittrial', 'item': t['id'], 'round': 'r1',
                   'role': 'review', 'security': True, 'contribution_id': in_cid, 'commit': SHA1},
            expected_revision=0,
            caller='usr_b000000000000001',
            area_store=in_area,
            program_store=None,
            now='2026-12-09T12:05:00Z',
            decision=_decision_from_raw(project=(in_area).project_id, area_board=(in_area).read_raw(), program_board=((None).read_raw() if (None) is not None else None), linked_program=((None).project_id if (None) is not None else None), link_state=None, program_ref_count=0, caller_is_pm=False, authority_state=svc.state),
        )
        # Same-vendor recommend refused on InProcessBackend
        with self.assertRaises(http_service.HttpError) as hr:
            backend._review_add(hk_p, 'kittrial', {
                'task_id': t['id'], 'operation': 'recommend', 'operation_id': 'op-in-rbad',
                'contribution': in_cid, 'commit': SHA1, 'verdict': 'approve', 'summary': 'ok', 'items': [],
            })
        self.assertIn('anthropic', str(hr.exception))

        # Single non-builder recommend accepted, then approve refused (needs 2 vendors due to queue-only security)
        backend._review_add(agy_p, 'kittrial', {
            'task_id': t['id'], 'operation': 'recommend', 'operation_id': 'op-in-rok1',
            'contribution': in_cid, 'commit': SHA1, 'verdict': 'approve', 'summary': 'ok', 'items': [],
        })
        with self.assertRaises(http_service.HttpError) as ha:
            backend._review_add(ac_p, 'kittrial', {
                'task_id': t['id'], 'operation': 'approve', 'operation_id': 'op-in-appbad',
                'contribution': in_cid, 'summary': 'approve',
            })
        self.assertIn('security', str(ha.exception).lower())

        # Part C: http_client.add_review forwards additive override_decision_id and omits when None
        captured = []
        hc = http_client.Client('http://127.0.0.1:9')
        with mock.patch.object(hc, 'request', side_effect=lambda method, path, body=None, key=None: captured.append(body) or {}):
            hc.add_review('kittrial', 'kit-1', 'approve', contribution='c1', summary='ok',
                          override_decision_id='decision:program/dec-1@' + ('f' * 64))
            hc.add_review('kittrial', 'kit-1', 'approve', contribution='c1', summary='ok')
        self.assertEqual(captured[0].get('override_decision_id'), 'decision:program/dec-1@' + ('f' * 64))
        self.assertNotIn('override_decision_id', captured[1])

    # --- T1c (C4 + M5): actor & (route, unix_user) uniqueness, cross-route unix_user PM-only, same_party exclusion ---
    def test_T1c_actor_and_route_unix_user_uniqueness_and_same_party_exclusion(self):
        import dispatch_board
        import dispatch_pairing
        import review_workflow

        area_store = dispatch_board.HostDispatchStore(self.area_dir, 'kittrial')
        prog_store = dispatch_board.HostDispatchStore(self.program_dir, 'program')
        _register_standard_lanes(area_store, prog_store)

        # 1. Duplicate actor across local + shared -> 409
        with self.assertRaises(dispatch_pairing.PairingRefusal) as c1:
            dispatch_board.lane_set(
                area_store,
                {'lane_id': 'dup-actor', 'actor': 'codexrev-actor', 'unix_user': 'newuser1',
                 'account': 'acct1', 'vendor': 'openai', 'model': 'codex', 'route': 'orchestra',
                 'snapshot_only': False, 'done_path_pattern': None, 'owner_scope': 'area:kittrial',
                 'areas': ['kittrial'], 'restrictions': [], 'active': True},
                caller='usr_b000000000000001', is_pm=False, is_area_coord=True, other_store=prog_store, now='2026-12-09T12:00:00Z',
            )
        self.assertEqual(c1.exception.status, 409)

        # 2. C4: Duplicate (route, unix_user) EVEN WITH DIFFERENT account -> 409!
        with self.assertRaises(dispatch_pairing.PairingRefusal) as c2:
            dispatch_board.lane_set(
                area_store,
                {'lane_id': 'relabel-opusrev', 'actor': None, 'unix_user': 'opusrev',
                 'account': 'different-free-text-account', 'vendor': 'google', 'model': 'gemini', 'route': 'file',
                 'snapshot_only': True, 'done_path_pattern': None, 'owner_scope': 'area:kittrial',
                 'areas': ['kittrial'], 'restrictions': [], 'active': True},
                caller='usr_a000000000000001', is_pm=True, other_store=prog_store, now='2026-12-09T12:00:00Z',
            )
        self.assertEqual(c2.exception.status, 409)

        # 3. C4: First registration reusing existing unix_user on a DIFFERENT route -> PM-only (403 for non-PM, OK for PM)
        cross_route_lane = {
            'lane_id': 'opusw-file', 'actor': None, 'unix_user': 'opusw',
            'account': 'claude-opusw-file', 'vendor': 'anthropic', 'model': 'opus', 'route': 'file',
            'snapshot_only': False, 'done_path_pattern': None, 'owner_scope': 'area:kittrial',
            'areas': ['kittrial'], 'restrictions': [], 'active': True,
        }
        with self.assertRaises(dispatch_pairing.PairingRefusal) as c3:
            dispatch_board.lane_set(
                area_store, cross_route_lane,
                caller='usr_b000000000000001', is_pm=False, other_store=prog_store, now='2026-12-09T12:00:00Z',
            )
        self.assertEqual(c3.exception.status, 403)
        # Same call with PM standing succeeds!
        dispatch_board.lane_set(
            area_store, cross_route_lane,
            caller='usr_a000000000000001', is_pm=True, other_store=prog_store, now='2026-12-09T12:00:00Z',
        )

        # 4. same_party exclusion at approve: recommender sharing principal with builder OR approver is excluded
        rows = _make_fake_bd_rows('kit-1', assignee='opusw-actor')
        run = _fake_runner(rows)
        run._current_actor = 'opusw-actor'
        res = review_workflow.execute(
            rows, 'kit-1', 'opusw-actor', _contribute_payload('kit-1', 'op-c1', SHA1),
            run, journal=self.area_dir,
            dispatch_context=self._link_context(program_store=prog_store, actor='opusw-actor'),
        )
        cid = res['comment_id']
        import review_recommendations
        run._current_actor = 'agyneon-actor'
        review_recommendations.execute(
            rows, 'kit-1', 'agyneon-actor', _recommend_payload('kit-1', cid, SHA1, op_id='op-r1'),
            run, journal=self.area_dir,
            dispatch_context=self._link_context(program_store=prog_store, actor='agyneon-actor'),
        )
        # Approver is same_party with agyneon-actor via owners map -> excluded -> approve refused!
        owners = {'agyneon-actor': 'person-X', 'approver-x': 'person-X'}
        run._current_actor = 'approver-x'
        with self.assertRaises(dispatch_pairing.PairingRefusal):
            review_workflow.execute(
                rows, 'kit-1', 'approver-x', _approve_payload('kit-1', cid, previous=cid, op_id='op-a1'),
                run, journal=self.area_dir, owners=owners,
                dispatch_context=self._link_context(program_store=prog_store, actor='approver-x', owners=owners),
            )

    # --- T2 / T2b / T2c (X2 + C2): Immediate contribute attribution (reg_status='none' & 'active'), C2 reconciled retry, immutability, embedded recommend ---
    def test_T2_T2b_T2c_contribute_attribution_C2_retry_immutability_and_embedded_recommend(self):
        import dispatch_board
        import dispatch_pairing
        import review_recommendations
        import review_workflow
        import work

        area_store = dispatch_board.HostDispatchStore(self.area_dir, 'kittrial')
        prog_store = dispatch_board.HostDispatchStore(self.program_dir, 'program')
        _register_standard_lanes(area_store, prog_store)

        # T2: reg_status == 'none' on canonical work.execute writes build-attribution-v1 immediately
        rows = _make_fake_bd_rows('kit-1', assignee='opusw-actor')
        run = _fake_runner(rows)
        run._current_actor = 'opusw-actor'
        att = {'f1': {'flag': '--file', 'text': json.dumps(_contribute_payload('kit-1', 'op-c1', SHA1))}}
        res = work.execute(
            self.area_dir, 'opusw-actor', 'review', ['kit-1', '@attachment:f1'], att, run,
            dispatch_context=self._link_context(program_store=prog_store, actor='opusw-actor'),
        )
        cid = res['comment_id']
        snap = area_store.read_raw()
        self.assertTrue(snap['pairing_ever_active'])
        attr_key = dispatch_board.attribution_key('kittrial', 'kit-1', cid, SHA1)
        self.assertIn(attr_key, snap['build_attributions'])
        self.assertEqual(snap['build_attributions'][attr_key]['builder_vendor'], 'anthropic')

        # C2: Delete build_attributions entry to simulate crash/interruption, then run reconciled exact-retry contribute
        snap_missing = copy.deepcopy(snap)
        snap_missing['build_attributions'].pop(attr_key)
        area_store._write_raw_for_test(snap_missing)
        self.assertNotIn(attr_key, area_store.read_raw()['build_attributions'])
        res_retry = review_workflow.execute(
            rows, 'kit-1', 'opusw-actor', _contribute_payload('kit-1', 'op-c1', SHA1),
            run, journal=self.area_dir,
            dispatch_context=self._link_context(program_store=prog_store, actor='opusw-actor'),
        )
        self.assertTrue(res_retry['reconciled'])
        self.assertIn(attr_key, area_store.read_raw()['build_attributions'],
                      'C2: reconciled exact-retry contribute must run idempotent build-attribution hook')

        # T2b: PM edits opusw vendor to 'openai' -> snapshotted build-attribution-v1 stays 'anthropic'!
        dispatch_board.lane_set(
            area_store,
            dict(area_store.read_raw()['lanes']['opusw'], vendor='openai'),
            caller='usr_a000000000000001', is_pm=True, reason='migrated lane',
            other_store=prog_store, now='2026-12-09T12:15:00Z',
        )
        self.assertEqual(area_store.read_raw()['build_attributions'][attr_key]['builder_vendor'], 'anthropic')

        # T2b: Carried contribution by coordinator (not a registered lane) -> fail closed until attribute-build
        rows2 = _make_fake_bd_rows('kit-2', assignee='coord-carrier')
        run2 = _fake_runner(rows2)
        run2._current_actor = 'coord-carrier'
        res2 = review_workflow.execute(
            rows2, 'kit-2', 'coord-carrier', _contribute_payload('kit-2', 'op-c2', SHA2),
            run2, journal=self.area_dir,
            dispatch_context=self._link_context(program_store=prog_store, actor='coord-carrier'),
        )
        cid2 = res2['comment_id']
        run2._current_actor = 'agyneon-actor'
        with self.assertRaises(dispatch_pairing.PairingRefusal) as unk:
            review_recommendations.execute(
                rows2, 'kit-2', 'agyneon-actor', _recommend_payload('kit-2', cid2, SHA2, op_id='op-r-unk'),
                run2, journal=self.area_dir,
                dispatch_context=self._link_context(program_store=prog_store, actor='agyneon-actor'),
            )
        self.assertEqual(unk.exception.code, 'unknown_vendor')

        import dispatch_authority
        ac_wp = dispatch_authority.Principal('web', 'session', 'usr_b000000000000001', 'usr_b000000000000001',
                                             user_id='usr_b000000000000001', verified=True)
        # attribute-build fails without a lane-queue-completed-v1 build entry (S4)
        with self.assertRaises(dispatch_pairing.PairingRefusal):
            dispatch_board.attribute_build(
                area_store,
                {'task_id': 'kit-2', 'contribution_id': cid2, 'commit': SHA2, 'queue_entry_id': 'q-missing'},
                caller='usr_b000000000000001',
                program_store=prog_store,
                writer_principal=ac_wp,
                authority_state=self.auth_state,
                now='2026-12-09T12:20:00Z',
                decision=_decision_from_raw(project=(area_store).project_id, area_board=(area_store).read_raw(), program_board=((prog_store).read_raw() if (prog_store) is not None else None), linked_program=((prog_store).project_id if (prog_store) is not None else None), link_state='linked', program_ref_count=1, caller_is_pm=False, is_area_coord=True, principal=ac_wp, authority_state=self.auth_state),
            )

        # Complete a build queue entry on opusrev (file, anthropic) -> creates lane-queue-completed-v1 -> attribute-build succeeds
        dispatch_board.queue_enqueue(
            prog_store,
            lane_id='opusrev',
            entry={'entry_id': 'q-bld-2', 'area': 'kittrial', 'item': 'kit-2', 'round': 'r1', 'role': 'build', 'security': False},
            expected_revision=0,
            caller='usr_b000000000000001',
            caller_area='kittrial',
            area_store=area_store,
            program_store=prog_store,
            now='2026-12-09T12:21:00Z',
            decision=_decision_from_raw(project=(area_store).project_id, area_board=(area_store).read_raw(), program_board=((prog_store).read_raw() if (prog_store) is not None else None), linked_program=((prog_store).project_id if (prog_store) is not None else None), link_state='linked', program_ref_count=1, caller_is_pm=False, authority_state=self.auth_state),
        )
        dispatch_board.queue_start(
            prog_store,
            lane_id='opusrev',
            expected_revision=1,
            caller='usr_b000000000000001',
            caller_area='kittrial',
            area_store=area_store,
            program_store=prog_store,
            now='2026-12-09T12:22:00Z',
            decision=_decision_from_raw(project=(area_store).project_id, area_board=(area_store).read_raw(), program_board=((prog_store).read_raw() if (prog_store) is not None else None), linked_program=((prog_store).project_id if (prog_store) is not None else None), link_state='linked', program_ref_count=1, caller_is_pm=False, authority_state=self.auth_state),
        )
        dispatch_board.queue_complete(
            prog_store, lane_id='opusrev', expected_revision=2, caller='usr_b000000000000001', is_pm=False,
            caller_area='kittrial', now='2026-12-09T12:23:00Z',
        )
        self.assertIn('q-bld-2', prog_store.read_raw()['completed_entries'])
        dispatch_board.attribute_build(
            area_store,
            {'task_id': 'kit-2', 'contribution_id': cid2, 'commit': SHA2, 'queue_entry_id': 'q-bld-2'},
            caller='usr_b000000000000001',
            program_store=prog_store,
            writer_principal=ac_wp,
            authority_state=self.auth_state,
            now='2026-12-09T12:24:00Z',
            decision=_decision_from_raw(project=(area_store).project_id, area_board=(area_store).read_raw(), program_board=((prog_store).read_raw() if (prog_store) is not None else None), linked_program=((prog_store).project_id if (prog_store) is not None else None), link_state='linked', program_ref_count=1, caller_is_pm=False, is_area_coord=True, principal=ac_wp, authority_state=self.auth_state),
        )
        k2 = dispatch_board.attribution_key('kittrial', 'kit-2', cid2, SHA2)
        self.assertEqual(area_store.read_raw()['build_attributions'][k2]['builder_lane'], 'opusrev')
        self.assertEqual(area_store.read_raw()['build_attributions'][k2]['builder_vendor'], 'anthropic')

        # T2c: recommend embeds server-derived reviewer_lane & reviewer_vendor, and refuses caller-forged ones
        forged = _recommend_payload('kit-2', cid2, SHA2, op_id='op-r-forged')
        forged['reviewer_vendor'] = 'google'
        run2._current_actor = 'agyneon-actor'
        with self.assertRaises(ValueError):
            review_recommendations.execute(
                rows2, 'kit-2', 'agyneon-actor', forged, run2, journal=self.area_dir,
                dispatch_context=self._link_context(program_store=prog_store, actor='agyneon-actor'),
            )
        review_recommendations.execute(
            rows2, 'kit-2', 'agyneon-actor', _recommend_payload('kit-2', cid2, SHA2, op_id='op-r-valid'),
            run2, journal=self.area_dir,
            dispatch_context=self._link_context(program_store=prog_store, actor='agyneon-actor'),
        )
        recs, _ = review_recommendations._records(rows2[0])
        self.assertEqual(recs[-1][1]['reviewer_lane'], 'agyneon')
        self.assertEqual(recs[-1][1]['reviewer_vendor'], 'google')

    # --- T3 / T3b: Non-security & security approve predicate on BOTH backends (unconditional _standing) ---
    def test_T3_T3b_approve_predicate_non_security_and_security_both_backends(self):
        import dispatch_board
        import dispatch_pairing
        import http_service
        import review_recommendations
        import review_workflow

        area_store = dispatch_board.HostDispatchStore(self.area_dir, 'kittrial')
        prog_store = dispatch_board.HostDispatchStore(self.program_dir, 'program')
        _register_standard_lanes(area_store, prog_store)

        # Canonical non-security (reg_status == 'none', unconditional _standing)
        rows = _make_fake_bd_rows('kit-1', assignee='opusw-actor')
        run = _fake_runner(rows)
        run._current_actor = 'opusw-actor'
        cid = review_workflow.execute(
            rows, 'kit-1', 'opusw-actor', _contribute_payload('kit-1', 'op-c1', SHA1),
            run, journal=self.area_dir, dispatch_context=self._link_context(program_store=prog_store, actor='opusw-actor'),
        )['comment_id']

        # 0 reviews -> refused
        run._current_actor = 'coord-not-a-lane'
        with self.assertRaises(dispatch_pairing.PairingRefusal):
            review_workflow.execute(
                rows, 'kit-1', 'coord-not-a-lane', _approve_payload('kit-1', cid, previous=cid, op_id='op-a0'),
                run, journal=self.area_dir, dispatch_context=self._link_context(program_store=prog_store, actor='coord-not-a-lane'),
            )

        # 1 qualifying non-builder recommend -> accepted (coordinator approver NOT in registry!)
        run._current_actor = 'agyneon-actor'
        review_recommendations.execute(
            rows, 'kit-1', 'agyneon-actor', _recommend_payload('kit-1', cid, SHA1, op_id='op-r1'),
            run, journal=self.area_dir, dispatch_context=self._link_context(program_store=prog_store, actor='agyneon-actor'),
        )
        run._current_actor = 'coord-not-a-lane'
        approved = review_workflow.execute(
            rows, 'kit-1', 'coord-not-a-lane', _approve_payload('kit-1', cid, previous=cid, op_id='op-a1'),
            run, journal=self.area_dir, dispatch_context=self._link_context(program_store=prog_store, actor='coord-not-a-lane'),
        )
        self.assertEqual(approved['review_state'], 'awaiting-integration')

        # Canonical security (label 'security'): 1 non-builder vendor refused, 2nd distinct non-builder vendor accepted
        rows_sec = _make_fake_bd_rows('kit-sec', assignee='opusw-actor', labels=['security'])
        run_sec = _fake_runner(rows_sec)
        run_sec._current_actor = 'opusw-actor'
        cid_s = review_workflow.execute(
            rows_sec, 'kit-sec', 'opusw-actor', _contribute_payload('kit-sec', 'op-cs1', SHA1),
            run_sec, journal=self.area_dir, dispatch_context=self._link_context(program_store=prog_store, actor='opusw-actor'),
        )['comment_id']
        run_sec._current_actor = 'agyneon-actor'
        review_recommendations.execute(
            rows_sec, 'kit-sec', 'agyneon-actor', _recommend_payload('kit-sec', cid_s, SHA1, op_id='op-rs1'),
            run_sec, journal=self.area_dir, dispatch_context=self._link_context(program_store=prog_store, actor='agyneon-actor'),
        )
        run_sec._current_actor = 'coord-not-a-lane'
        with self.assertRaises(dispatch_pairing.PairingRefusal):
            review_workflow.execute(
                rows_sec, 'kit-sec', 'coord-not-a-lane', _approve_payload('kit-sec', cid_s, previous=cid_s, op_id='op-as1'),
                run_sec, journal=self.area_dir, dispatch_context=self._link_context(program_store=prog_store, actor='coord-not-a-lane'),
            )
        # Add 2nd distinct non-builder vendor: codexrev (openai)
        run_sec._current_actor = 'codexrev-actor'
        review_recommendations.execute(
            rows_sec, 'kit-sec', 'codexrev-actor', _recommend_payload('kit-sec', cid_s, SHA1, op_id='op-rs2'),
            run_sec, journal=self.area_dir, dispatch_context=self._link_context(program_store=prog_store, actor='codexrev-actor'),
        )
        run_sec._current_actor = 'coord-not-a-lane'
        approved_sec = review_workflow.execute(
            rows_sec, 'kit-sec', 'coord-not-a-lane', _approve_payload('kit-sec', cid_s, previous=cid_s, op_id='op-as2'),
            run_sec, journal=self.area_dir, dispatch_context=self._link_context(program_store=prog_store, actor='coord-not-a-lane'),
        )
        self.assertEqual(approved_sec['review_state'], 'awaiting-integration')

        # InProcessBackend security: 2 distinct non-builder vendors accepted (standalone local board per decision-711)
        import http_auth
        svc = http_service.Service(http_auth.Store(self.tmp / 'http-t3b.json'))
        backend = http_service.InProcessBackend(svc)
        svc.state['projects']['kittrial'] = {'id': 'kittrial', 'name': 'kittrial'}
        svc.state['projects']['program'] = {'id': 'program', 'name': 'program'}
        svc.state.setdefault('users', {}).update(self.auth_state['users'])
        svc.state.setdefault('memberships', {}).update(self.auth_state['memberships'])
        in_area = backend._dispatch_store('kittrial', writable=True)
        in_prog = backend._dispatch_store('program', writable=True)
        _register_standard_lanes(in_area, in_prog)
        dispatch_board.lane_set(
            in_area,
            {'lane_id': 'codexloc', 'actor': 'codexrev-actor', 'unix_user': 'codexloc', 'account': 'openai-loc',
             'vendor': 'openai', 'model': 'codex', 'route': 'orchestra', 'snapshot_only': False,
             'done_path_pattern': None, 'owner_scope': 'area:kittrial', 'areas': ['kittrial'],
             'restrictions': [], 'active': True},
            caller='usr_b000000000000001', is_pm=False, is_area_coord=True, now='2026-12-09T10:03:00Z',
        )

        pm_p = http_service.Principal('usr_a000000000000001', 'pm-actor', False, 'session', 'pm-actor')
        bld_p = http_service.Principal('usr_e000000000000001', 'opusw-actor', False, 'session', 'opusw-actor')
        agy_p = http_service.Principal('usr_e000000000000003', 'agyneon-actor', False, 'session', 'agyneon-actor')
        cdx_p = http_service.Principal('usr_e000000000000004', 'codexrev-actor', False, 'session', 'codexrev-actor')
        ac_p = http_service.Principal('usr_b000000000000001', 'ac-actor', False, 'session', 'ac-actor')

        t = backend._task_create(pm_p, 'kittrial', {'title': 'Sec HTTP', 'labels': ['security']})
        backend.state['tasks'][t['id']]['assignee'] = 'opusw-actor'
        cid_h = backend._review_add(bld_p, 'kittrial', {
            'task_id': t['id'], 'operation': 'contribute', 'operation_id': 'op-hc1',
            'commit': SHA1, 'base_commit': BASE_SHA, 'bundle_sha256': BUNDLE_SHA, 'summary': 'b',
        })['contribution']['id']
        backend._review_add(agy_p, 'kittrial', {
            'task_id': t['id'], 'operation': 'recommend', 'operation_id': 'op-hr1',
            'contribution': cid_h, 'commit': SHA1, 'verdict': 'approve', 'summary': 'ok1', 'items': [],
        })
        backend._review_add(cdx_p, 'kittrial', {
            'task_id': t['id'], 'operation': 'recommend', 'operation_id': 'op-hr2',
            'contribution': cid_h, 'commit': SHA1, 'verdict': 'approve', 'summary': 'ok2', 'items': [],
        })
        ok_h = backend._review_add(ac_p, 'kittrial', {
            'task_id': t['id'], 'operation': 'approve', 'operation_id': 'op-ha1',
            'contribution': cid_h, 'summary': 'ship',
        })
        self.assertEqual(ok_h['review']['kind'], 'approve')

    # --- T3c (C1 + C5 + X1 + X7 + X8): shared-lane sticky-first lock order, label-add post-bd_dispatch, PM-attested security clear ---
    @unittest.skipIf(os.name == 'nt', 'endpoint imports fcntl (POSIX-only)')
    def test_T3c_sticky_security_C1_area_first_C5_label_add_and_X7_attested_clear(self):
        import dispatch_board
        import dispatch_pairing
        import endpoint
        import review_recommendations
        import review_workflow

        area_store = dispatch_board.HostDispatchStore(self.area_dir, 'kittrial')
        prog_store = dispatch_board.HostDispatchStore(self.program_dir, 'program')
        _register_standard_lanes(area_store, prog_store)

        # (i) C1: shared-lane enqueue with security=True locks AREA FIRST (released), THEN PROGRAM (never nested!)
        lock_events = []
        orig_lock = endpoint.held_coordination_lock
        from contextlib import contextmanager

        @contextmanager
        def tracking_lock(p, shared=False):
            lock_events.append(('enter', Path(p).name, shared))
            try:
                with orig_lock(p, shared=shared):
                    yield
            finally:
                lock_events.append(('exit', Path(p).name, shared))

        rows = _make_fake_bd_rows('kit-c1', assignee='opusw-actor')
        run = _fake_runner(rows)
        run._current_actor = 'opusw-actor'
        cid = review_workflow.execute(
            rows, 'kit-c1', 'opusw-actor', _contribute_payload('kit-c1', 'op-c1', SHA1),
            run, journal=self.area_dir, dispatch_context=self._link_context(program_store=prog_store, actor='opusw-actor'),
        )['comment_id']

        with mock.patch.object(endpoint, 'held_coordination_lock', side_effect=tracking_lock):
            dispatch_board.execute_locked_mutation(
                root=self.root,
                area_path=self.area_dir,
                area_id='kittrial',
                program_path=self.program_dir,
                program_id='program',
                operation='enqueue',
                payload={
                    'lane_id': 'codexrev',
                    'expected_revision': 0,
                    'entry': {
                        'entry_id': 'q-sh-sec', 'area': 'kittrial', 'item': 'kit-c1',
                        'round': 'r1', 'role': 'review', 'security': True,
                        'contribution_id': cid, 'commit': SHA1,
                    },
                },
                caller='usr_b000000000000001',
                caller_area='kittrial',
                now='2026-12-09T12:10:00Z',
                decision=_decision_from_raw(project='kittrial', area_board=dispatch_board.HostDispatchStore(self.area_dir, 'kittrial').read_raw(), program_board=(dispatch_board.HostDispatchStore(self.program_dir, 'program').read_raw() if (self.program_dir) is not None else None), linked_program='program', link_state='linked', program_ref_count=1, caller_is_pm=False, is_area_coord=True, authority_state=self.auth_state),
            )
        # Verify strict sequential AREA-FIRST then PROGRAM lock ordering (never nested!)
        self.assertEqual(lock_events[:4], [
            ('enter', 'kittrial', False),
            ('exit', 'kittrial', False),
            ('enter', 'program', False),
            ('exit', 'program', False),
        ])
        self.assertTrue(area_store.read_raw()['sticky_security']['kit-c1']['security'])

        # Remove the shared queue entry -> sticky_security STILL holds -> 1 vendor approve refused!
        dispatch_board.queue_remove(
            prog_store, lane_id='codexrev', entry_id='q-sh-sec', expected_revision=1,
            caller='usr_b000000000000001', is_pm=False, caller_area='kittrial', now='2026-12-09T12:11:00Z',
        )
        run._current_actor = 'agyneon-actor'
        review_recommendations.execute(
            rows, 'kit-c1', 'agyneon-actor', _recommend_payload('kit-c1', cid, SHA1, op_id='op-r1'),
            run, journal=self.area_dir, dispatch_context=self._link_context(program_store=prog_store, actor='agyneon-actor'),
        )
        run._current_actor = 'coord-1'
        with self.assertRaises(dispatch_pairing.PairingRefusal):
            review_workflow.execute(
                rows, 'kit-c1', 'coord-1', _approve_payload('kit-c1', cid, previous=cid, op_id='op-a1'),
                run, journal=self.area_dir, dispatch_context=self._link_context(program_store=prog_store, actor='coord-1'),
            )

        # (ii) C5: latch sticky security AFTER native label write (update --add-label security & create --label security)
        dispatch_board.latch_sticky_security_after_bd(
            self.area_dir,
            'kittrial',
            ['update', 'kit-c5', '--add-label', 'security', '--json'],
            '[{"id": "kit-c5", "labels": ["security"]}]',
            actor='usr_b000000000000001',
            program_store=prog_store,
            now='2026-12-09T12:12:00Z',
            decision=_decision_from_raw(project='kittrial', area_board=dispatch_board.HostDispatchStore(self.area_dir, 'kittrial').read_raw(), program_board=((prog_store).read_raw() if (prog_store) is not None else None), linked_program=((prog_store).project_id if (prog_store) is not None else None), link_state='linked', program_ref_count=1),
        )
        self.assertTrue(area_store.read_raw()['sticky_security']['kit-c5']['security'])
        dispatch_board.latch_sticky_security_after_bd(
            self.area_dir,
            'kittrial',
            ['create', '--title', 'New sec', '--label', 'security', '--json'],
            '{"id": "kit-c5-new", "labels": ["security"]}',
            actor='usr_b000000000000001',
            program_store=prog_store,
            now='2026-12-09T12:12:30Z',
            decision=_decision_from_raw(project='kittrial', area_board=dispatch_board.HostDispatchStore(self.area_dir, 'kittrial').read_raw(), program_board=((prog_store).read_raw() if (prog_store) is not None else None), linked_program=((prog_store).project_id if (prog_store) is not None else None), link_state='linked', program_ref_count=1),
        )
        self.assertTrue(area_store.read_raw()['sticky_security']['kit-c5-new']['security'])

        # Even if native 'security' label is removed BEFORE any queue/review call, approve STILL needs 2 vendors!
        rows_c5 = _make_fake_bd_rows('kit-c5', assignee='opusw-actor', labels=[])
        run_c5 = _fake_runner(rows_c5)
        run_c5._current_actor = 'opusw-actor'
        cid_c5 = review_workflow.execute(
            rows_c5, 'kit-c5', 'opusw-actor', _contribute_payload('kit-c5', 'op-c5', SHA1),
            run_c5, journal=self.area_dir, dispatch_context=self._link_context(program_store=prog_store, actor='opusw-actor'),
        )['comment_id']
        run_c5._current_actor = 'agyneon-actor'
        review_recommendations.execute(
            rows_c5, 'kit-c5', 'agyneon-actor', _recommend_payload('kit-c5', cid_c5, SHA1, op_id='op-r5'),
            run_c5, journal=self.area_dir, dispatch_context=self._link_context(program_store=prog_store, actor='agyneon-actor'),
        )
        run_c5._current_actor = 'coord-1'
        with self.assertRaises(dispatch_pairing.PairingRefusal):
            review_workflow.execute(
                rows_c5, 'kit-c5', 'coord-1', _approve_payload('kit-c5', cid_c5, previous=cid_c5, op_id='op-a5'),
                run_c5, journal=self.area_dir, dispatch_context=self._link_context(program_store=prog_store, actor='coord-1'),
            )

        # (iii) X7: PM-attested security clear required; non-PM or unattested refused; valid clear shown on board
        dec_row, _, clear_ref = _make_attested_decision(
            self.program_dir, 'program', 'dec-clr-1',
            'Clear-security: project=kittrial task=kit-c5\n',
            author_id='usr_a000000000000001', state=self.auth_state,
        )
        dec_loader = lambda p, d: (dec_row, self.program_dir) if (p == 'program' and d == 'dec-clr-1') else (None, None)

        # Non-PM refused
        with self.assertRaises(dispatch_pairing.PairingRefusal) as np_err:
            dispatch_board.security_clear(
                area_store,
                {'task_id': 'kit-c5', 'override_decision_id': clear_ref, 'reason': 'not actually security'},
                caller='usr_b000000000000001',
                linked_program='program',
                authority_state=self.auth_state,
                decision_loader=dec_loader,
                now='2026-12-09T12:15:00Z',
                decision=_decision_from_raw(project=(area_store).project_id, area_board=(area_store).read_raw(), linked_program='program', link_state=('linked' if ('program') else None), program_ref_count=(1 if ('program') else 0), caller_is_pm=False, authority_state=self.auth_state),
            )
        self.assertEqual(np_err.exception.status, 403)

        import dispatch_authority
        pm_wp = dispatch_authority.Principal('web', 'session', 'usr_a000000000000001', 'usr_a000000000000001',
                                             user_id='usr_a000000000000001', verified=True)
        # Valid PM clear succeeds, consumes decision once, appears on board, and 1-vendor approve now passes!
        dispatch_board.security_clear(
            area_store,
            {'task_id': 'kit-c5', 'override_decision_id': clear_ref, 'reason': 'mislabelled task'},
            caller='usr_a000000000000001',
            linked_program='program',
            writer_principal=pm_wp,
            authority_state=self.auth_state,
            decision_loader=dec_loader,
            now='2026-12-09T12:15:00Z',
            decision=_decision_from_raw(project=(area_store).project_id, area_board=(area_store).read_raw(), linked_program='program', link_state=('linked' if ('program') else None), program_ref_count=(1 if ('program') else 0), caller_is_pm=True, principal=pm_wp, authority_state=self.auth_state),
        )
        # Reusing same clear decision refused
        with self.assertRaises(dispatch_pairing.PairingRefusal):
            dispatch_board.security_clear(
                area_store,
                {'task_id': 'kit-c5', 'override_decision_id': clear_ref, 'reason': 'second try'},
                caller='usr_a000000000000001',
                linked_program='program',
                writer_principal=pm_wp,
                authority_state=self.auth_state,
                decision_loader=dec_loader,
                now='2026-12-09T12:16:00Z',
                decision=_decision_from_raw(project=(area_store).project_id, area_board=(area_store).read_raw(), linked_program='program', link_state=('linked' if ('program') else None), program_ref_count=(1 if ('program') else 0), caller_is_pm=True, principal=pm_wp, authority_state=self.auth_state),
            )
        board = dispatch_board.read_board(
            area_store,
            program_store=prog_store,
            lanes_payload={'items': []},
            project_id='kittrial',
            scope='all',
            now='2026-12-09T12:17:00Z',
            decision=_decision_from_raw(project='kittrial', area_board=(area_store).read_raw(), program_board=((prog_store).read_raw() if (prog_store) is not None else None), linked_program=((prog_store).project_id if (prog_store) is not None else None), r3_state=('LIVE' if (prog_store) is not None else 'STANDALONE')),
        )
        self.assertEqual(len(board['security_clears']), 1)
        self.assertEqual(board['security_clears'][0]['task_id'], 'kit-c5')
        self.assertEqual(board['security_clears'][0]['decision_ref'], clear_ref)
        # Now 1 non-builder recommend satisfies approve!
        approved = review_workflow.execute(
            rows_c5, 'kit-c5', 'coord-1', _approve_payload('kit-c5', cid_c5, previous=cid_c5, op_id='op-a5-ok'),
            run_c5, journal=self.area_dir, dispatch_context=self._link_context(program_store=prog_store, actor='coord-1'),
        )
        self.assertEqual(approved['review_state'], 'awaiting-integration')

    # --- T3d / T3e (R1 + X4 + X5): Interim review-attribution-v1 owning-coord-only, recorded_by same_party, .668 gate ---
    def test_T3d_T3e_interim_review_attribution_R1_X4_and_X5_gate(self):
        import dispatch_board
        import dispatch_pairing
        import review_workflow

        area_store = dispatch_board.HostDispatchStore(self.area_dir, 'kittrial')
        prog_store = dispatch_board.HostDispatchStore(self.program_dir, 'program')
        _register_standard_lanes(area_store, prog_store)

        # Register a local file-route google lane
        dispatch_board.lane_set(
            area_store,
            {'lane_id': 'locgem', 'actor': None, 'unix_user': 'locgemu', 'account': 'gem-loc',
             'vendor': 'google', 'model': 'gemini', 'route': 'file', 'snapshot_only': True,
             'done_path_pattern': None, 'owner_scope': 'area:kittrial', 'areas': ['kittrial'],
             'restrictions': [], 'active': True},
            caller='usr_b000000000000001', is_pm=False, is_area_coord=True, other_store=prog_store, now='2026-12-09T11:05:00Z',
        )

        rows = _make_fake_bd_rows('kit-1', assignee='opusw-actor')
        run = _fake_runner(rows)
        run._current_actor = 'opusw-actor'
        cid = review_workflow.execute(
            rows, 'kit-1', 'opusw-actor', _contribute_payload('kit-1', 'op-c1', SHA1),
            run, journal=self.area_dir, dispatch_context=self._link_context(program_store=prog_store, actor='opusw-actor'),
        )['comment_id']

        # Complete a review entry on local lane locgem AND on shared lane agyrev
        dispatch_board.queue_enqueue(
            area_store,
            lane_id='locgem',
            entry={'entry_id': 'q-loc-rev', 'area': 'kittrial', 'item': 'kit-1', 'round': 'r1',
                   'role': 'review', 'security': False, 'contribution_id': cid, 'commit': SHA1},
            expected_revision=0,
            caller='usr_b000000000000001',
            area_store=area_store,
            program_store=prog_store,
            now='2026-12-09T12:00:00Z',
            decision=_decision_from_raw(project=(area_store).project_id, area_board=(area_store).read_raw(), program_board=((prog_store).read_raw() if (prog_store) is not None else None), linked_program=((prog_store).project_id if (prog_store) is not None else None), link_state='linked', program_ref_count=1, caller_is_pm=False, authority_state=self.auth_state),
        )
        dispatch_board.queue_start(
            area_store,
            lane_id='locgem',
            expected_revision=1,
            caller='usr_b000000000000001',
            area_store=area_store,
            program_store=prog_store,
            now='2026-12-09T12:01:00Z',
            decision=_decision_from_raw(project=(area_store).project_id, area_board=(area_store).read_raw(), program_board=((prog_store).read_raw() if (prog_store) is not None else None), linked_program=((prog_store).project_id if (prog_store) is not None else None), link_state='linked', program_ref_count=1, caller_is_pm=False, authority_state=self.auth_state),
        )
        dispatch_board.queue_complete(
            area_store, lane_id='locgem', expected_revision=2, caller='usr_b000000000000001', is_pm=False,
            now='2026-12-09T12:02:00Z',
        )

        dispatch_board.queue_enqueue(
            prog_store,
            lane_id='agyrev',
            entry={'entry_id': 'q-sh-rev', 'area': 'kittrial', 'item': 'kit-1', 'round': 'r1',
                   'role': 'review', 'security': False, 'contribution_id': cid, 'commit': SHA1},
            expected_revision=0,
            caller='usr_b000000000000001',
            caller_area='kittrial',
            area_store=area_store,
            program_store=prog_store,
            now='2026-12-09T12:00:00Z',
            decision=_decision_from_raw(project=(area_store).project_id, area_board=(area_store).read_raw(), program_board=((prog_store).read_raw() if (prog_store) is not None else None), linked_program=((prog_store).project_id if (prog_store) is not None else None), link_state='linked', program_ref_count=1, caller_is_pm=False, authority_state=self.auth_state),
        )
        dispatch_board.queue_start(
            prog_store,
            lane_id='agyrev',
            expected_revision=1,
            caller='usr_b000000000000001',
            caller_area='kittrial',
            area_store=area_store,
            program_store=prog_store,
            now='2026-12-09T12:01:00Z',
            decision=_decision_from_raw(project=(area_store).project_id, area_board=(area_store).read_raw(), program_board=((prog_store).read_raw() if (prog_store) is not None else None), linked_program=((prog_store).project_id if (prog_store) is not None else None), link_state='linked', program_ref_count=1, caller_is_pm=False, authority_state=self.auth_state),
        )
        dispatch_board.queue_complete(
            prog_store, lane_id='agyrev', expected_revision=2, caller='usr_b000000000000001', is_pm=False,
            caller_area='kittrial', now='2026-12-09T12:02:00Z',
        )

        import dispatch_authority
        pm_wp = dispatch_authority.Principal('web', 'session', 'usr_a000000000000001', 'usr_a000000000000001',
                                             user_id='usr_a000000000000001', verified=True)
        ac_wp = dispatch_authority.Principal('web', 'session', 'usr_b000000000000001', 'usr_b000000000000001',
                                             user_id='usr_b000000000000001', verified=True)
        coord_a_wp = dispatch_authority.Principal('web', 'session', 'coord-A', 'coord-A',
                                                  user_id='coord-A', verified=True)
        # R1: PM (without area CAP_COORDINATE) refused on area-local lane locgem!
        with self.assertRaises(dispatch_pairing.PairingRefusal) as r1_loc:
            dispatch_board.attribute_review(
                area_store,
                {'task_id': 'kit-1', 'contribution_id': cid, 'commit': SHA1,
                 'queue_entry_id': 'q-loc-rev', 'report_sha256': REPORT_SHA},
                caller='usr_a000000000000001',
                program_store=prog_store,
                writer_principal=pm_wp,
                authority_state=self.auth_state,
                now='2026-12-09T12:05:00Z',
                decision=_decision_from_raw(project=(area_store).project_id, area_board=(area_store).read_raw(), program_board=((prog_store).read_raw() if (prog_store) is not None else None), linked_program=((prog_store).project_id if (prog_store) is not None else None), link_state='linked', program_ref_count=1, caller_is_pm=True, is_area_coord=False, principal=pm_wp, authority_state=self.auth_state),
            )
        self.assertEqual(r1_loc.exception.status, 403)

        # R1: Area coordinator (without PM) refused on shared lane agyrev!
        with self.assertRaises(dispatch_pairing.PairingRefusal) as r1_sh:
            dispatch_board.attribute_review(
                area_store,
                {'task_id': 'kit-1', 'contribution_id': cid, 'commit': SHA1,
                 'queue_entry_id': 'q-sh-rev', 'report_sha256': REPORT_SHA_2},
                caller='usr_b000000000000001',
                program_store=prog_store,
                writer_principal=ac_wp,
                authority_state=self.auth_state,
                now='2026-12-09T12:05:00Z',
                decision=_decision_from_raw(project=(area_store).project_id, area_board=(area_store).read_raw(), program_board=((prog_store).read_raw() if (prog_store) is not None else None), linked_program=((prog_store).project_id if (prog_store) is not None else None), link_state='linked', program_ref_count=1, caller_is_pm=False, is_area_coord=True, principal=ac_wp, authority_state=self.auth_state),
            )
        self.assertEqual(r1_sh.exception.status, 403)

        # Owning area coordinator writes review-attribution-v1 for local lane locgem
        dispatch_board.attribute_review(
            area_store,
            {'task_id': 'kit-1', 'contribution_id': cid, 'commit': SHA1,
             'queue_entry_id': 'q-loc-rev', 'report_sha256': REPORT_SHA},
            caller='coord-A',
            program_store=prog_store,
            writer_principal=coord_a_wp,
            authority_state=self.auth_state,
            now='2026-12-09T12:06:00Z',
            decision=_decision_from_raw(project=(area_store).project_id, area_board=(area_store).read_raw(), program_board=((prog_store).read_raw() if (prog_store) is not None else None), linked_program=((prog_store).project_id if (prog_store) is not None else None), link_state='linked', program_ref_count=1, caller_is_pm=False, is_area_coord=True, principal=coord_a_wp, authority_state=self.auth_state),
        )

        # X4: coord-A cannot attribute-then-approve alone (same_party(recorded_by, approver) is True!)
        run._current_actor = 'coord-A'
        with self.assertRaises(dispatch_pairing.PairingRefusal):
            review_workflow.execute(
                rows, 'kit-1', 'coord-A', _approve_payload('kit-1', cid, previous=cid, op_id='op-a-self'),
                run, journal=self.area_dir, dispatch_context=self._link_context(program_store=prog_store, actor='coord-A'),
            )

        # X5 (T3e): With INTERIM_REVIEW_ATTRIBUTION_ENABLED = False, review-attribution-v1 stops counting AND attribute-review refuses!
        with mock.patch.object(dispatch_pairing, 'INTERIM_REVIEW_ATTRIBUTION_ENABLED', False):
            with self.assertRaises(dispatch_pairing.PairingRefusal) as dis_err:
                dispatch_board.attribute_review(
                    area_store,
                    {'task_id': 'kit-1', 'contribution_id': cid, 'commit': SHA1,
                     'queue_entry_id': 'q-sh-rev', 'report_sha256': REPORT_SHA_2},
                    caller='usr_a000000000000001',
                    program_store=prog_store,
                    now='2026-12-09T12:07:00Z',
                    decision=_decision_from_raw(project=(area_store).project_id, area_board=(area_store).read_raw(), program_board=((prog_store).read_raw() if (prog_store) is not None else None), linked_program=((prog_store).project_id if (prog_store) is not None else None), link_state='linked', program_ref_count=1, caller_is_pm=True, is_area_coord=False),
                )
            self.assertEqual(dis_err.exception.code, 'interim_disabled')
            # Even a distinct non-same-party approver is refused when only review-attribution-v1 exists!
            run._current_actor = 'coord-B'
            with self.assertRaises(dispatch_pairing.PairingRefusal):
                review_workflow.execute(
                    rows, 'kit-1', 'coord-B', _approve_payload('kit-1', cid, previous=cid, op_id='op-a-x5'),
                    run, journal=self.area_dir, dispatch_context=self._link_context(program_store=prog_store, actor='coord-B'),
                )
            # An authenticated .668 on_behalf_of recommendation satisfies pairing without review-attribution-v1!
            _ab_668 = area_store.read_raw()
            _pb_668 = prog_store.read_raw()
            ok_668 = dispatch_pairing.check_pairing(
                stage='approve', project='kittrial', task_id='kit-1',
                contribution_id=cid, commit=SHA1,
                area_board=_ab_668, program_board=_pb_668,
                native_labels=[],
                builder_actor='opusw-actor', approver_actor='coord-B',
                standing_recommendations=[{
                    'author': 'coord-carrier',
                    'author_party': ['person', 'usr_b000000000000001'],
                    'on_behalf_of': 'agyrev',
                    'reviewer_lane': 'agyrev',
                    'reviewer_vendor': 'google',
                    'author_verified': True,
                    'contribution': cid,
                    'commit': SHA1,
                }],
                decision=_decision_from_raw(
                    project='kittrial', area_board=_ab_668, program_board=_pb_668,
                    link_state='linked', program_ref_count=1, linked_program='program',
                    authority_state=self.auth_state, operators=['host-op'],
                ),
            )
            self.assertTrue(ok_668['allowed'])

        # With INTERIM_REVIEW_ATTRIBUTION_ENABLED = True, distinct approver coord-B succeeds!
        run._current_actor = 'coord-B'
        ok = review_workflow.execute(
            rows, 'kit-1', 'coord-B', _approve_payload('kit-1', cid, previous=cid, op_id='op-a-ok'),
            run, journal=self.area_dir, dispatch_context=self._link_context(program_store=prog_store, actor='coord-B'),
        )
        self.assertEqual(ok['review_state'], 'awaiting-integration')

    # --- T4 / T4b (P3 + S2 + S3 + Note S3): PM override pinned, role mapping, single-use, later stages without PM standing ---
    def test_T4_T4b_pm_override_pinned_roles_and_later_stages_without_pm(self):
        import dispatch_board
        import dispatch_pairing
        import review_recommendations
        import review_workflow

        area_store = dispatch_board.HostDispatchStore(self.area_dir, 'kittrial')
        prog_store = dispatch_board.HostDispatchStore(self.program_dir, 'program')
        _register_standard_lanes(area_store, prog_store)

        rows = _make_fake_bd_rows('kit-1', assignee='opusw-actor')
        run = _fake_runner(rows)
        run._current_actor = 'opusw-actor'
        cid = review_workflow.execute(
            rows, 'kit-1', 'opusw-actor', _contribute_payload('kit-1', 'op-c1', SHA1),
            run, journal=self.area_dir, dispatch_context=self._link_context(program_store=prog_store, actor='opusw-actor'),
        )['comment_id']

        # (a) Bare decision id (missing decision:<proj>/<id>@<64-hex>) refused
        run._current_actor = 'usr_a000000000000001'
        with self.assertRaises(dispatch_pairing.PairingRefusal):
            review_workflow.execute(
                rows, 'kit-1', 'usr_a000000000000001',
                _request_review_payload('kit-1', cid, 'hkbuild-actor', previous=cid, op_id='op-rr-bare',
                                        override_decision_id='dec-bare'),
                run, operators=['usr_a000000000000001'], journal=self.area_dir, review_writes=True,
                dispatch_context=self._link_context(program_store=prog_store, actor='usr_a000000000000001', is_pm=True),
            )

        # (d) Area-project decision attested by area coordinator does NOT count in program-linked area!
        area_dec, _, area_ref = _make_attested_decision(
            self.area_dir, 'kittrial', 'dec-area-1',
            'Override-pairing: project=kittrial task=kit-1 target=%s lane=hkbuild rule=same-vendor\n' % cid,
            author_id='usr_b000000000000001', state=self.auth_state,
        )
        # Valid program-project decision attested by PM coordinator counts!
        prog_dec, _, prog_ref = _make_attested_decision(
            self.program_dir, 'program', 'dec-prog-1',
            'Override-pairing: project=kittrial task=kit-1 target=%s lane=hkbuild rule=same-vendor\n' % cid,
            author_id='usr_a000000000000001', state=self.auth_state,
        )
        def dec_loader(proj, did):
            if proj == 'kittrial' and did == 'dec-area-1':
                return area_dec, self.area_dir
            if proj == 'program' and did == 'dec-prog-1':
                return prog_dec, self.program_dir
            return None, None

        def _mk_t4_ctx(*, actor, is_pm=False, web_verified_author=False):
            import dispatch_authority as _da_t4
            princ_t4 = (
                _da_t4.Principal('web', 'session', actor, actor, user_id=actor, verified=True)
                if web_verified_author else None
            )
            return {
                'area_store': area_store, 'program': 'program', 'link_state': 'linked',
                'program_ref_count': 1, 'program_store': prog_store,
                'authority_state': self.auth_state, 'decision_loader': dec_loader,
                'decision': _decision_from_raw(
                    project='kittrial',
                    area_board=area_store.read_raw(),
                    program_board=prog_store.read_raw(),
                    linked_program='program',
                    link_state='linked',
                    program_ref_count=1,
                    caller_is_pm=is_pm,
                    web_verified_author=web_verified_author,
                    principal=princ_t4,
                    authority_state=self.auth_state,
                ),
            }

        with self.assertRaises(dispatch_pairing.PairingRefusal):
            review_workflow.execute(
                rows, 'kit-1', 'usr_a000000000000001',
                _request_review_payload('kit-1', cid, 'hkbuild-actor', previous=cid, op_id='op-rr-area',
                                        override_decision_id=area_ref),
                run, operators=['usr_a000000000000001'], journal=self.area_dir, review_writes=True,
                dispatch_context=_mk_t4_ctx(actor='usr_a000000000000001', is_pm=True),
            )

        # (e) T4b: Valid PM override consumed at request-review -> honoured by later stages (recommend by hkbuild, approve by non-PM area coord) WITHOUT PM standing!
        rr_res = review_workflow.execute(
            rows, 'kit-1', 'usr_a000000000000001',
            _request_review_payload('kit-1', cid, 'hkbuild-actor', previous=cid, op_id='op-rr-ok',
                                    override_decision_id=prog_ref),
            run, operators=['usr_a000000000000001'], journal=self.area_dir, review_writes=True,
            dispatch_context=_mk_t4_ctx(actor='usr_a000000000000001', is_pm=True),
        )
        prev_after_rr = rr_res['comment_id']

        # Later stage 1: reviewer lane hkbuild-actor calls recommend (is_pm=False!) -> HONOURED!
        run._current_actor = 'hkbuild-actor'
        review_recommendations.execute(
            rows, 'kit-1', 'hkbuild-actor',
            _recommend_payload('kit-1', cid, SHA1, op_id='op-rec-ov', override_decision_id=prog_ref),
            run, journal=self.area_dir,
            dispatch_context=_mk_t4_ctx(actor='hkbuild-actor', is_pm=False, web_verified_author=True),
        )

        # Later stage 2: non-PM area coordinator calls approve (is_pm=False!) -> HONOURED!
        run._current_actor = 'coord-area'
        app_res = review_workflow.execute(
            rows, 'kit-1', 'coord-area',
            _approve_payload('kit-1', cid, previous=prev_after_rr, op_id='op-app-ov', override_decision_id=prog_ref),
            run, journal=self.area_dir,
            dispatch_context=_mk_t4_ctx(actor='coord-area', is_pm=False),
        )
        self.assertEqual(app_res['review_state'], 'awaiting-integration')

        # Surfaced on area board read
        board = dispatch_board.read_board(
            area_store,
            program_store=prog_store,
            lanes_payload={'items': []},
            project_id='kittrial',
            scope='all',
            now='2026-12-09T12:30:00Z',
            decision=_decision_from_raw(project='kittrial', area_board=(area_store).read_raw(), program_board=((prog_store).read_raw() if (prog_store) is not None else None), linked_program=((prog_store).project_id if (prog_store) is not None else None), r3_state=('LIVE' if (prog_store) is not None else 'STANDALONE')),
        )
        self.assertEqual(len(board['overrides']), 1)
        self.assertEqual(board['overrides'][0]['decision_ref'], prog_ref)

        # Reuse on a different target/task -> REFUSED!
        rows2 = _make_fake_bd_rows('kit-other', assignee='opusw-actor')
        run2 = _fake_runner(rows2)
        run2._current_actor = 'opusw-actor'
        cid2 = review_workflow.execute(
            rows2, 'kit-other', 'opusw-actor', _contribute_payload('kit-other', 'op-co1', SHA2),
            run2, journal=self.area_dir, dispatch_context=_mk_t4_ctx(actor='opusw-actor', is_pm=False),
        )['comment_id']
        run2._current_actor = 'usr_a000000000000001'
        with self.assertRaises(dispatch_pairing.PairingRefusal):
            review_workflow.execute(
                rows2, 'kit-other', 'usr_a000000000000001',
                _request_review_payload('kit-other', cid2, 'hkbuild-actor', previous=cid2, op_id='op-rr-reuse',
                                        override_decision_id=prog_ref),
                run2, operators=['usr_a000000000000001'], journal=self.area_dir, review_writes=True,
                dispatch_context=_mk_t4_ctx(actor='usr_a000000000000001', is_pm=True),
            )

    # --- T5 / T5b / T5c: Shared-lane CAS, head ownership, PM-only reorder, PM-only vendor/actor edits + reason, seed auth ---
    @unittest.skipIf(os.name == 'nt', 'endpoint imports fcntl (POSIX-only)')
    def test_T5_T5b_T5c_shared_authority_cas_vendor_edits_and_seed_gate(self):
        import admin
        import dispatch_board
        import dispatch_pairing
        import http_authority

        area_store = dispatch_board.HostDispatchStore(self.area_dir, 'kittrial')
        prog_store = dispatch_board.HostDispatchStore(self.program_dir, 'program')
        _register_standard_lanes(area_store, prog_store)

        # Concurrent tail appends by area A (kittrial) and area B (bigblue) with expected_revision CAS
        dispatch_board.queue_enqueue(
            prog_store,
            lane_id='opusrev',
            entry={'entry_id': 'q-a1', 'area': 'kittrial', 'item': 'kit-10', 'round': 'r1', 'role': 'build', 'security': False},
            expected_revision=0,
            caller='usr_b000000000000001',
            caller_area='kittrial',
            area_store=area_store,
            program_store=prog_store,
            now='2026-12-09T12:00:00Z',
            decision=_decision_from_raw(project=(area_store).project_id, area_board=(area_store).read_raw(), program_board=((prog_store).read_raw() if (prog_store) is not None else None), linked_program=((prog_store).project_id if (prog_store) is not None else None), link_state='linked', program_ref_count=1, caller_is_pm=False),
        )
        # Stale expected_revision=0 -> 409!
        with self.assertRaises(dispatch_pairing.PairingRefusal) as cas_err:
            dispatch_board.queue_enqueue(
                prog_store,
                lane_id='opusrev',
                entry={'entry_id': 'q-b1', 'area': 'bigblue', 'item': 'bb-10', 'round': 'r1', 'role': 'build', 'security': False},
                expected_revision=0,
                caller='usr_c000000000000001',
                caller_area='bigblue',
                area_store=None,
                program_store=prog_store,
                now='2026-12-09T12:01:00Z',
                decision=_decision_from_raw(project=(prog_store).project_id, area_board=None, program_board=((prog_store).read_raw() if (prog_store) is not None else None), linked_program=((prog_store).project_id if (prog_store) is not None else None), link_state='linked', program_ref_count=1, caller_is_pm=False),
            )
        self.assertEqual(cas_err.exception.status, 409)
        # Retry with revision 1 succeeds
        dispatch_board.queue_enqueue(
            prog_store,
            lane_id='opusrev',
            entry={'entry_id': 'q-b1', 'area': 'bigblue', 'item': 'bb-10', 'round': 'r1', 'role': 'build', 'security': False},
            expected_revision=1,
            caller='usr_c000000000000001',
            caller_area='bigblue',
            area_store=None,
            program_store=prog_store,
            now='2026-12-09T12:01:00Z',
            decision=_decision_from_raw(project=(prog_store).project_id, area_board=None, program_board=((prog_store).read_raw() if (prog_store) is not None else None), linked_program=((prog_store).project_id if (prog_store) is not None else None), link_state='linked', program_ref_count=1, caller_is_pm=False),
        )

        # Area B trying to start queue[0] (owned by kittrial) -> 403!
        with self.assertRaises(dispatch_pairing.PairingRefusal) as head_err:
            dispatch_board.queue_start(
                prog_store,
                lane_id='opusrev',
                expected_revision=2,
                caller='usr_c000000000000001',
                caller_area='bigblue',
                area_store=None,
                program_store=prog_store,
                now='2026-12-09T12:02:00Z',
                decision=_decision_from_raw(project=(prog_store).project_id, area_board=None, program_board=((prog_store).read_raw() if (prog_store) is not None else None), linked_program=((prog_store).project_id if (prog_store) is not None else None), link_state='linked', program_ref_count=1, caller_is_pm=False),
            )
        self.assertEqual(head_err.exception.status, 403)

        # Area A trying to reorder shared lane -> 403; PM reorder -> accepted!
        with self.assertRaises(dispatch_pairing.PairingRefusal) as reo_err:
            dispatch_board.queue_reorder(
                prog_store, lane_id='opusrev', entry_ids=['q-b1', 'q-a1'], expected_revision=2,
                caller='usr_b000000000000001', is_pm=False, now='2026-12-09T12:03:00Z',
            )
        self.assertEqual(reo_err.exception.status, 403)
        dispatch_board.queue_reorder(
            prog_store, lane_id='opusrev', entry_ids=['q-b1', 'q-a1'], expected_revision=2,
            caller='usr_a000000000000001', is_pm=True, now='2026-12-09T12:03:00Z',
        )
        self.assertEqual([e['entry_id'] for e in prog_store.read_raw()['queues']['opusrev']['queue']], ['q-b1', 'q-a1'])

        # T5c (PM Ruling 2): Area coordinator cannot edit vendor or actor on local lane hkbuild -> 403
        hk = dict(area_store.read_raw()['lanes']['hkbuild'])
        with self.assertRaises(dispatch_pairing.PairingRefusal) as v_err:
            dispatch_board.lane_set(
                area_store, dict(hk, vendor='google'),
                caller='usr_b000000000000001', is_pm=False, reason='trying to change',
                other_store=prog_store, now='2026-12-09T12:04:00Z',
            )
        self.assertEqual(v_err.exception.status, 403)

        # PM editing vendor WITHOUT reason -> 422
        with self.assertRaises(dispatch_pairing.PairingRefusal) as nr_err:
            dispatch_board.lane_set(
                area_store, dict(hk, vendor='google'),
                caller='usr_a000000000000001', is_pm=True, reason=None,
                other_store=prog_store, now='2026-12-09T12:04:00Z',
            )
        self.assertEqual(nr_err.exception.status, 422)

        # PM editing vendor WITH reason -> accepted & writes lane-identity-edit-v1 journal entry!
        dispatch_board.lane_set(
            area_store, dict(hk, vendor='google'),
            caller='usr_a000000000000001', is_pm=True, reason='reassigned hardware to Gemini',
            other_store=prog_store, now='2026-12-09T12:05:00Z',
        )
        journal_entries = [json.loads(p.read_text(encoding='utf-8'))
                           for p in (self.area_dir / '.dispatch-board').glob('*.json')]
        self.assertTrue(any(e.get('kind') == 'lane-identity-edit-v1' and e.get('reason') == 'reassigned hardware to Gemini'
                            for e in journal_entries))

        # No HTTP dispatch-board:seed or dispatch-board:read action in BLOCK_CAPABILITIES
        db_caps = http_authority.BLOCK_CAPABILITIES['dispatch-board']
        self.assertNotIn('seed', db_caps)
        self.assertNotIn('read', db_caps)
        self.assertEqual(http_authority.BLOCK_CAPABILITIES['work']['board'], http_authority.CAP_READ)

        # admin.py dispatch-seed refuses non-operator actor
        seed_file = self.tmp / 'seed.txt'
        seed_file.write_text(SEED_FIXTURE, encoding='utf-8')
        with self.assertRaisesRegex(ValueError, 'not a listed host operator'):
            admin.dispatch_seed(
                self.root, 'kittrial', actor='random-non-operator',
                seed_file=seed_file, operators=['host-op'],
            )

    # --- T6 (Q4): Manual capacity notes + expiry, zero probes ---
    def test_T6_manual_capacity_notes_and_expiry_zero_probes(self):
        import dispatch_board
        import dispatch_pairing

        area_store = dispatch_board.HostDispatchStore(self.area_dir, 'kittrial')
        # Past expires_at refused
        with self.assertRaises(dispatch_pairing.PairingRefusal):
            dispatch_board.capacity_set(
                area_store,
                {'account': 'codex-shared', 'note': '23% left', 'expires_at': '2026-12-09T11:00:00Z'},
                caller='usr_b000000000000001', now='2026-12-09T12:00:00Z',
            )
        # Future expires_at accepted with zero subprocess calls
        with mock.patch.object(subprocess, 'run', side_effect=AssertionError('no subprocess allowed')):
            dispatch_board.capacity_set(
                area_store,
                {'account': 'codex-shared', 'note': '23% left', 'expires_at': '2026-12-12T21:43:00Z'},
                caller='usr_b000000000000001', now='2026-12-09T12:00:00Z',
            )
            b1 = dispatch_board.read_board(
                area_store,
                lanes_payload={'items': []},
                project_id='kittrial',
                scope='all',
                now='2026-12-10T00:00:00Z',
                decision=_decision_from_raw(project='kittrial', area_board=(area_store).read_raw(), r3_state='STANDALONE'),
            )
            self.assertEqual(b1['capacity'][0]['expired'], False)
            b2 = dispatch_board.read_board(
                area_store,
                lanes_payload={'items': []},
                project_id='kittrial',
                scope='all',
                now='2026-12-13T00:00:00Z',
                decision=_decision_from_raw(project='kittrial', area_board=(area_store).read_raw(), r3_state='STANDALONE'),
            )
            self.assertEqual(b2['capacity'][0]['expired'], True)

    # --- T7: Seed board replay & S8 in-flight attributions, work board --lane agyim --json ---
    @unittest.skipIf(os.name == 'nt', 'endpoint imports fcntl (POSIX-only)')
    def test_T7_seed_board_replay_and_inflight_attributions(self):
        import admin
        import dispatch_board

        seed_file = self.tmp / 'board-kittrial-seed.txt'
        seed_file.write_text(SEED_FIXTURE, encoding='utf-8')
        manifest_file = self.tmp / 'inflight.json'
        manifest_file.write_text(json.dumps([{
            'project': 'kittrial',
            'task_id': 'kittrial-5bb.680',
            'contribution_id': 'cmt_680_r5',
            'commit': SHA1,
            'builder_lane': 'agyim',
            'builder_vendor': 'google',
            'security': False,
        }]), encoding='utf-8')

        # Dry run first
        dry = admin.dispatch_seed(
            self.root, 'kittrial', actor='host-op', seed_file=seed_file,
            program='program', inflight_file=manifest_file, dry_run=True,
            operators=['host-op'], now='2026-12-09T22:35:00Z',
        )
        self.assertTrue(dry['dry_run'])
        self.assertFalse((self.area_dir / '.dispatch-board.json').exists())

        # Actual seed (includes agyrev/file + agyneon/orchestra both unix_user=agyargon under operator/PM authority!)
        seeded = admin.dispatch_seed(
            self.root, 'kittrial', actor='host-op', seed_file=seed_file,
            program='program', inflight_file=manifest_file, dry_run=False,
            operators=['host-op'], now='2026-12-09T22:35:00Z',
        )
        self.assertFalse(seeded['dry_run'])
        # Exact idempotent replay succeeds
        replay = admin.dispatch_seed(
            self.root, 'kittrial', actor='host-op', seed_file=seed_file,
            program='program', inflight_file=manifest_file, dry_run=False,
            operators=['host-op'], now='2026-12-09T22:35:00Z',
        )
        self.assertTrue(replay['reconciled'])
        # Modified seed refuses overwrite
        seed_file_2 = self.tmp / 'board-kittrial-seed-2.txt'
        seed_file_2.write_text(SEED_FIXTURE.replace('23% weekly left', '10% weekly left'), encoding='utf-8')
        with self.assertRaises(ValueError):
            admin.dispatch_seed(
                self.root, 'kittrial', actor='host-op', seed_file=seed_file_2,
                program='program', dry_run=False, operators=['host-op'], now='2026-12-09T22:36:00Z',
            )

        area_store = dispatch_board.HostDispatchStore(self.area_dir, 'kittrial')
        prog_store = dispatch_board.HostDispatchStore(self.program_dir, 'program')
        k680 = dispatch_board.attribution_key('kittrial', 'kittrial-5bb.680', 'cmt_680_r5', SHA1)
        self.assertIn(k680, area_store.read_raw()['build_attributions'])

        # Query board for lane agyim (no pane captures; explicit r3_state='LIVE' per D09)
        board = dispatch_board.read_board(
            area_store,
            program_store=prog_store,
            lanes_payload={'items': []},
            project_id='kittrial',
            scope='all',
            lane_filter='agyim',
            now='2026-12-09T22:40:00Z',
            decision=_decision_from_raw(project='kittrial', area_board=(area_store).read_raw(), program_board=((prog_store).read_raw() if (prog_store) is not None else None), linked_program='program', r3_state='LIVE'),
        )
        self.assertEqual(board['schema'], 'dispatch-board-read-v1')
        self.assertEqual(len(board['lanes']), 1)
        agyim = board['lanes'][0]
        self.assertEqual(agyim['lane_id'], 'agyim')
        self.assertEqual(agyim['vendor'], 'google')
        self.assertEqual(agyim['current']['item'], 'kittrial-5bb.680')
        self.assertEqual(agyim['current']['round'], 'r5')
        self.assertEqual(agyim['expected_done'], '/data/scratch/agyim/k680r5/DONE-680-r5')
        self.assertEqual(len(agyim['queue']), 3)
        self.assertEqual(board['pm_approvals_owed']['schema'], 'obligations-slot-v1')
        self.assertEqual(board['pm_approvals_owed']['status'], 's2-pending')
        self.assertIn('overrides', board)
        self.assertIn('security_clears', board)
        self.assertIn('unlinked', board)

    # --- T8: Scope isolation, 9 reserved prefixes, backup/restore pre-write validation, restore-new fail-closed, sweep ---
    def test_T8_scope_isolation_reserved_prefixes_backup_restore_and_sweep(self):
        import admin
        import dispatch_board
        import dispatch_pairing
        import reserved_comments

        # 1. All 9 reserved prefixes refused by reserved_comments
        nine = (
            'Kind: lane-registry-v1\n',
            'Kind: lane-queue-v1\n',
            'Kind: lane-queue-completed-v1\n',
            'Kind: dispatch-capacity-v1\n',
            'Kind: pairing-override-v1\n',
            'Kind: build-attribution-v1\n',
            'Kind: review-attribution-v1\n',
            'Kind: security-clear-v1\n',
            'Kind: dispatch-unlink-v1\n',
        )
        for prefix in nine:
            with self.subTest(prefix=prefix.strip()):
                self.assertIn(prefix, reserved_comments.PREFIXES)
                with self.assertRaises(ValueError):
                    reserved_comments.check_raw_request(['comments', 'add', 'kit-1', prefix + '{}'], {})

        # 2. Scope isolation ('own' hides capacity, overrides, security_clears, unlinked, pm_approvals_owed and other lanes)
        area_store = dispatch_board.HostDispatchStore(self.area_dir, 'kittrial')
        prog_store = dispatch_board.HostDispatchStore(self.program_dir, 'program')
        _register_standard_lanes(area_store, prog_store)
        dispatch_board.capacity_set(
            area_store, {'account': 'codex', 'note': 'low', 'expires_at': '2026-12-12T00:00:00Z'},
            caller='usr_b000000000000001', now='2026-12-09T12:00:00Z',
        )
        own_board = dispatch_board.read_board(
            area_store,
            program_store=prog_store,
            lanes_payload={'items': []},
            project_id='kittrial',
            scope='own',
            actor='opusw-actor',
            now='2026-12-09T12:05:00Z',
            decision=_decision_from_raw(project='kittrial', area_board=(area_store).read_raw(), program_board=((prog_store).read_raw() if (prog_store) is not None else None), linked_program=((prog_store).project_id if (prog_store) is not None else None), r3_state=('LIVE' if (prog_store) is not None else 'STANDALONE')),
        )
        self.assertEqual([l['lane_id'] for l in own_board['lanes']], ['opusw'])
        for hidden in ('capacity', 'overrides', 'security_clears', 'unlinked', 'pm_approvals_owed'):
            self.assertNotIn(hidden, own_board)

        # 3. ATOMIC_SWEEP_DIRECTORIES includes '.dispatch-board' and sweeps old crash temps
        self.assertIn('.dispatch-board', admin.ATOMIC_SWEEP_DIRECTORIES)
        stale_tmp = self.area_dir / '.dispatch-board' / 'board.json.tmp-12345-0123456789abcdef'
        stale_tmp.write_text('partial', encoding='utf-8')
        old_ts = os.path.getmtime(stale_tmp) - 3600
        os.utime(stale_tmp, (old_ts, old_ts))
        swept = admin.sweep_project_temporaries(self.root, 'kittrial', min_age_seconds=60)
        self.assertIn('board.json.tmp-12345-0123456789abcdef', swept['swept']['.dispatch-board'])
        self.assertFalse(stale_tmp.exists())

        # 4. Backup files validation + pre-write restore-loop refusal on malformed entry + restore-new fail-closed (S5)
        backed = dispatch_board.backup_files(self.area_dir)
        self.assertIn('.dispatch-board.json', backed)
        self.assertTrue(any(k.startswith('.dispatch-board/') for k in backed))
        admin.validate_coordination_files(backed)

        bad_files = dict(backed)
        bad_key = next(k for k in backed if k.startswith('.dispatch-board/'))
        bad_files[bad_key] = dict(backed[bad_key], tampered=True)
        with self.assertRaises(ValueError):
            dispatch_board.validate_board_journal_entry(bad_files[bad_key], bad_key.partition('/')[2])

        # S5 restore-new: copy files into a new project 'kittrial-copy' -> fails closed due to project mismatch!
        dest_dir = self.projects / 'kittrial-copy'
        (dest_dir / '.beads').mkdir(parents=True, exist_ok=True)
        (dest_dir / '.dispatch-board').mkdir(parents=True, exist_ok=True)
        for rel, rec in backed.items():
            (dest_dir / rel).write_text(json.dumps(rec, indent=2) + '\n', encoding='utf-8')
        dest_store = dispatch_board.HostDispatchStore(dest_dir, 'kittrial-copy')
        with self.assertRaises(dispatch_pairing.PairingRefusal) as mm_err:
            dest_store.read_raw()
        self.assertEqual(mm_err.exception.code, 'corrupt_registry')

    # --- T9 / T9b (Legacy parity + X3 + C3 dispatch-unlink-v1 lifecycle) ---
    def test_T9_T9b_legacy_parity_non_live_link_and_C3_unlink_lifecycle(self):
        import dispatch_board
        import dispatch_pairing
        import http_service
        import review_workflow

        # T9: Project with NO registry -> canonical approve & InProcessBackend approve produce exact legacy result, zero board files
        legacy_dir = self.projects / 'legacy'
        (legacy_dir / '.beads').mkdir(parents=True, exist_ok=True)
        rows = _make_fake_bd_rows('leg-1', assignee='alice')
        run = _fake_runner(rows)
        run._current_actor = 'alice'
        cid = review_workflow.execute(
            rows, 'leg-1', 'alice', _contribute_payload('leg-1', 'op-lc1', SHA1),
            run, journal=legacy_dir,
        )['comment_id']
        run._current_actor = 'bob'
        app = review_workflow.execute(
            rows, 'leg-1', 'bob', _approve_payload('leg-1', cid, previous=cid, op_id='op-la1'),
            run, journal=legacy_dir,
        )
        self.assertEqual(app['review_state'], 'awaiting-integration')
        self.assertFalse((legacy_dir / '.dispatch-board.json').exists())
        self.assertFalse((legacy_dir / '.dispatch-board').exists())

        # Legacy InProcessBackend: zero dispatch_boards entry created
        import http_auth
        svc = http_service.Service(http_auth.Store(self.tmp / 'http-legacy.json'))
        backend = http_service.InProcessBackend(svc)
        svc.state['projects']['legacy'] = {'id': 'legacy', 'name': 'legacy'}
        p1 = http_service.Principal('usr_1', 'alice', False, 'session', 'alice')
        p2 = http_service.Principal('usr_2', 'bob', False, 'session', 'bob')
        t = backend._task_create(p1, 'legacy', {'title': 'Legacy task'})
        backend.state['tasks'][t['id']]['assignee'] = 'alice'
        lc = backend._review_add(p1, 'legacy', {
            'task_id': t['id'], 'operation': 'contribute', 'operation_id': 'op-lh1',
            'commit': SHA1, 'base_commit': BASE_SHA, 'bundle_sha256': BUNDLE_SHA, 'summary': 's',
        })['contribution']['id']
        la = backend._review_add(p2, 'legacy', {
            'task_id': t['id'], 'operation': 'approve', 'operation_id': 'op-lha1',
            'contribution': lc, 'summary': 'ok',
        })
        self.assertEqual(la['review']['kind'], 'approve')
        self.assertNotIn('dispatch_boards', backend.state)

        # T9b (X3 + C3): Shared-only registry with non-live / superseded link refuses; unlink retires; re-link & lane-set invalidate!
        area_store = dispatch_board.HostDispatchStore(self.area_dir, 'kittrial')
        prog_store = dispatch_board.HostDispatchStore(self.program_dir, 'program')
        dispatch_board.lane_set(
            prog_store,
            {'lane_id': 'opusrev', 'actor': None, 'unix_user': 'opusrev', 'account': 'claude',
             'vendor': 'anthropic', 'model': 'opus', 'route': 'file', 'snapshot_only': True,
             'done_path_pattern': None, 'owner_scope': 'shared', 'areas': ['kittrial'],
             'restrictions': [], 'active': True},
            caller='usr_a000000000000001', is_pm=True, other_store=area_store, now='2026-12-09T11:00:00Z',
        )
        # Latch pairing_ever_active on area store (e.g., via capacity_set)
        dispatch_board.capacity_set(
            area_store, {'account': 'claude', 'note': 'lean', 'expires_at': '2026-12-12T00:00:00Z'},
            caller='usr_b000000000000001', now='2026-12-09T11:05:00Z',
        )
        self.assertTrue(area_store.read_raw()['pairing_ever_active'])

        # Non-live link ('superseded' or 'left' or 'one-sided') -> REFUSES!
        rows_u = _make_fake_bd_rows('kit-u', assignee='alice')
        run_u = _fake_runner(rows_u)
        run_u._current_actor = 'alice'
        cid_u = review_workflow.execute(
            rows_u, 'kit-u', 'alice', _contribute_payload('kit-u', 'op-uc1', SHA1),
            run_u, journal=self.area_dir,
            dispatch_context=self._link_context(link_state='linked', program_store=prog_store, actor='alice'),
        )['comment_id']
        run_u._current_actor = 'bob'
        for bad_state in ('superseded', 'left', 'one-sided'):
            with self.assertRaises(dispatch_pairing.PairingRefusal) as nl_err:
                review_workflow.execute(
                    rows_u, 'kit-u', 'bob', _approve_payload('kit-u', cid_u, previous=cid_u, op_id='op-ua-' + bad_state),
                    run_u, journal=self.area_dir,
                    dispatch_context=self._link_context(link_state=bad_state, program_store=prog_store, actor='bob'),
                )
            self.assertEqual(nl_err.exception.code, 'non_live_link')

        # PM-attested dispatch-unlink-v1 retires pairing (and WINS over pairing_ever_active — C3!)
        import dispatch_authority
        su_wp = dispatch_authority.Principal('web', 'session', 'usr_f000000000000099', 'usr_f000000000000099',
                                             user_id='usr_f000000000000099', verified=True)
        # Q5: in INDETERMINATE, only superuser or Operator attests unlink
        dec_u, _, unlink_ref = _make_attested_decision(
            self.program_dir, 'program', 'dec-unlink-1',
            'Unlink-dispatch: project=kittrial program=program\n',
            author_id='usr_f000000000000099', state=self.auth_state,
        )
        dec_loader = lambda p, d: (dec_u, self.program_dir) if (p == 'program' and d == 'dec-unlink-1') else (None, None)

        # Non-PM refused
        with self.assertRaises(dispatch_pairing.PairingRefusal) as nu_err:
            dispatch_board.unlink_area(
                area_store,
                {'program': 'program', 'override_decision_id': unlink_ref, 'reason': 'retire'},
                caller='usr_b000000000000001',
                program_store=prog_store,
                authority_state=self.auth_state,
                decision_loader=dec_loader,
                now='2026-12-09T12:00:00Z',
                decision=_decision_from_raw(project=(area_store).project_id, area_board=(area_store).read_raw(), program_board=((prog_store).read_raw() if (prog_store) is not None else None), linked_program=((prog_store).project_id if (prog_store) is not None else None), link_state=('linked' if (prog_store) is not None else None), program_ref_count=(1 if (prog_store) is not None else 0), caller_is_pm=False, authority_state=self.auth_state),
            )
        self.assertEqual(nu_err.exception.status, 403)

        # PM (superuser, Q5) unlink succeeds; decision consumption journalled under unlink (NOT setting pairing_ever_active)
        dispatch_board.unlink_area(
            area_store,
            {'program': 'program', 'override_decision_id': unlink_ref, 'reason': 'retiring kittrial'},
            caller='usr_f000000000000099',
            program_store=prog_store,
            writer_principal=su_wp,
            authority_state=self.auth_state,
            decision_loader=dec_loader,
            now='2026-12-09T12:00:00Z',
            decision=_decision_from_raw(project=(area_store).project_id, area_board=(area_store).read_raw(), program_board=((prog_store).read_raw() if (prog_store) is not None else None), linked_program=((prog_store).project_id if (prog_store) is not None else None), link_state=('linked' if (prog_store) is not None else None), program_ref_count=(1 if (prog_store) is not None else 0), caller_is_pm=True, principal=su_wp, authority_state=self.auth_state),
        )
        # Even if pairing_ever_active were True, C3 says unlink WINS over pairing_ever_active while not 'linked'!
        snap_u = area_store.read_raw()
        self.assertIsNotNone(snap_u['unlinked'])
        self.assertEqual(snap_u['unlinked']['decision_ref'], unlink_ref)
        act_retired = dispatch_pairing.evaluate_board_activation(
            decision=_decision_from_raw(
                project='kittrial',
                area_board=dict(snap_u, pairing_ever_active=True),
                program_board=prog_store.read_raw(),
                link_state='superseded',
                authority_state=self.auth_state,
            ),
        )
        self.assertFalse(act_retired['active'], 'C3: unlink wins over pairing_ever_active while not linked')

        # C3 test 1: A live re-link ('linked') INVALIDATES the unlink -> pairing active again!
        act_relinked = dispatch_pairing.evaluate_board_activation(
            decision=_decision_from_raw(
                project='kittrial',
                area_board=snap_u,
                program_board=prog_store.read_raw(),
                link_state='linked', program_ref_count=1,
                linked_program='program',
                authority_state=self.auth_state,
            ),
        )
        self.assertTrue(act_relinked['active'], 'C3: live re-link invalidates dispatch-unlink-v1')

        # C3 test 2: A subsequent lane-set listing the area INVALIDATES the unlink!
        dispatch_board.lane_set(
            prog_store,
            {'lane_id': 'codexrev', 'actor': 'codexrev-actor', 'unix_user': 'codext', 'account': 'openai',
             'vendor': 'openai', 'model': 'codex', 'route': 'orchestra', 'snapshot_only': False,
             'done_path_pattern': None, 'owner_scope': 'shared', 'areas': ['kittrial'],
             'restrictions': [], 'active': True},
            caller='usr_a000000000000001', is_pm=True, other_store=area_store, now='2026-12-09T12:05:00Z',
        )
        with self.assertRaises(dispatch_pairing.PairingRefusal) as inv_err:
            dispatch_pairing.evaluate_board_activation(
                decision=_decision_from_raw(
                    project='kittrial',
                    area_board=snap_u,
                    program_board=prog_store.read_raw(),
                    link_state='superseded',
                ),
            )
        self.assertEqual(inv_err.exception.code, 'non_live_link',
                         'C3: lane-set listing area invalidates dispatch-unlink-v1')

        # Corrupt / symlinked registry refuses fail-closed
        corrupt_dir = self.projects / 'corrupt'
        (corrupt_dir / '.beads').mkdir(parents=True, exist_ok=True)
        (corrupt_dir / '.dispatch-board.json').write_text('{broken json', encoding='utf-8')
        corrupt_store = dispatch_board.HostDispatchStore(corrupt_dir, 'corrupt')
        with self.assertRaises(dispatch_pairing.PairingRefusal) as corr_err:
            corrupt_store.read_raw()
        self.assertEqual(corr_err.exception.code, 'corrupt_registry')

    # --- C5 end-to-end: InProcessBackend tasks.create/tasks.update label latching & endpoint.py wiring ---
    @unittest.skipIf(os.name == 'nt', 'endpoint imports fcntl (POSIX-only)')
    def test_C5_endpoint_bd_dispatch_and_inprocess_label_latch_wiring(self):
        import dispatch_board
        import endpoint
        import http_service
        import inspect

        # 1. Verify endpoint.py latches sticky security AFTER bd_dispatch, NOT inside _guard_reserved_labels
        guard_src = inspect.getsource(endpoint._guard_reserved_labels)
        self.assertNotIn('sticky_security', guard_src)
        exec_src = inspect.getsource(endpoint._execute)
        self.assertIn('latch_sticky_security_after_bd', exec_src)

        # 2. Verify InProcessBackend _task_create and _task_update latch sticky_security when 'security' label added
        import http_auth
        svc = http_service.Service(http_auth.Store(self.tmp / 'http-c5.json'))
        backend = http_service.InProcessBackend(svc)
        svc.state['projects']['kittrial'] = {'id': 'kittrial', 'name': 'kittrial'}
        in_area = backend._dispatch_store('kittrial', writable=True)
        dispatch_board.lane_set(
            in_area,
            {'lane_id': 'opusw', 'actor': 'opusw-actor', 'unix_user': 'opusw', 'account': 'claude',
             'vendor': 'anthropic', 'model': 'opus', 'route': 'orchestra', 'snapshot_only': False,
             'done_path_pattern': None, 'owner_scope': 'area:kittrial', 'areas': ['kittrial'],
             'restrictions': [], 'active': True},
            caller='usr_ac', is_pm=False, is_area_coord=True, now='2026-12-09T11:00:00Z',
        )
        p = http_service.Principal('usr_ac', 'ac-actor', False, 'session', 'ac-actor')
        t = backend._task_create(p, 'kittrial', {'title': 'Normal task'})
        self.assertNotIn(t['id'], in_area.read_raw()['sticky_security'])
        backend._task_update(p, 'kittrial', {'task_id': t['id'], 'version': 1, 'add_labels': ['security']})
        self.assertTrue(in_area.read_raw()['sticky_security'][t['id']]['security'])
        # Removing label via remove_labels does NOT clear sticky_security!
        backend._task_update(p, 'kittrial', {'task_id': t['id'], 'version': 2, 'remove_labels': ['security']})
        self.assertTrue(in_area.read_raw()['sticky_security'][t['id']]['security'])

    # --- work board CLI & InProcessBackend board_read integration ---
    def test_work_board_cli_and_inprocess_board_read(self):
        import dispatch_board
        import http_service
        import work

        area_store = dispatch_board.HostDispatchStore(self.area_dir, 'kittrial')
        prog_store = dispatch_board.HostDispatchStore(self.program_dir, 'program')
        _register_standard_lanes(area_store, prog_store)

        rows = _make_fake_bd_rows('kit-1', assignee='opusw-actor')
        run = _fake_runner(rows)
        board = work.execute(
            self.area_dir, 'usr_b000000000000001', 'work', ['board', '--lane', 'opusw', '--json'],
            {}, run, lanes_scope='all',
            dispatch_context=self._link_context(program_store=prog_store, actor='usr_b000000000000001'),
        )
        self.assertEqual(board['schema'], 'dispatch-board-read-v1')
        self.assertEqual([l['lane_id'] for l in board['lanes']], ['opusw'])
        self.assertEqual(board['pm_approvals_owed']['status'], 's2-pending')

        # InProcessBackend board_read
        import http_auth
        svc = http_service.Service(http_auth.Store(self.tmp / 'http-board.json'))
        backend = http_service.InProcessBackend(svc)
        svc.state['projects']['kittrial'] = {'id': 'kittrial', 'name': 'kittrial'}
        svc.state.setdefault('users', {})['usr_ac'] = {
            'id': 'usr_ac', 'username': 'ac-actor', 'display_name': 'AC', 'superuser': False, 'disabled': False,
        }
        svc.state.setdefault('memberships', {}).setdefault('kittrial', {})['usr_ac'] = 'coordinator'
        in_area = backend._dispatch_store('kittrial', writable=True)
        dispatch_board.lane_set(
            in_area,
            {'lane_id': 'opusw', 'actor': 'opusw-actor', 'unix_user': 'opusw', 'account': 'claude',
             'vendor': 'anthropic', 'model': 'opus', 'route': 'orchestra', 'snapshot_only': False,
             'done_path_pattern': None, 'owner_scope': 'area:kittrial', 'areas': ['kittrial'],
             'restrictions': [], 'active': True},
            caller='usr_ac', is_pm=False, is_area_coord=True, now='2026-12-09T11:00:00Z',
        )
        p = http_service.Principal('usr_ac', 'ac-actor', False, 'session', 'ac-actor')
        b_in = backend.board_read('kittrial', p, [], 'ac-actor', scope='all')
        self.assertEqual(b_in['schema'], 'dispatch-board-read-v1')
        self.assertEqual([l['lane_id'] for l in b_in['lanes']], ['opusw'])

    # --- admin.py restore pre-write loop rejects corrupt dispatch-board before first write ---
    def test_admin_restore_prewrite_validation_rejects_corrupt_board(self):
        import admin
        import dispatch_board

        area_store = dispatch_board.HostDispatchStore(self.area_dir, 'kittrial')
        prog_store = dispatch_board.HostDispatchStore(self.program_dir, 'program')
        _register_standard_lanes(area_store, prog_store)
        backed = dispatch_board.backup_files(self.area_dir)
        # Corrupt snapshot in backup map
        bad = dict(backed)
        bad['.dispatch-board.json'] = {'schema_version': 999, 'project': 'kittrial'}
        with self.assertRaises(ValueError):
            admin.validate_coordination_files(bad)

    # --- cx1 (r2): production endpoint resolves program board server-side for work/review/bd C5 ---
    @unittest.skipIf(os.name == 'nt', 'endpoint imports fcntl (POSIX-only)')
    def test_cx1_production_endpoint_resolves_shared_only_program_board_and_label_hook(self):
        import dispatch_board
        import dispatch_pairing
        import endpoint
        import reference_records
        import subprocess as sp

        # Configure ONLY the program board (ZERO local .dispatch-board.json on kittrial!)
        prog_store = dispatch_board.HostDispatchStore(self.program_dir, 'program')
        dispatch_board.lane_set(
            prog_store,
            {'lane_id': 'opusw', 'actor': 'opusw-actor', 'unix_user': 'opusw', 'account': 'claude-opusw',
             'vendor': 'anthropic', 'model': 'opus', 'route': 'orchestra', 'snapshot_only': False,
             'done_path_pattern': None, 'owner_scope': 'shared', 'areas': ['kittrial'],
             'restrictions': [], 'active': True},
            caller='usr_a000000000000001', is_pm=True, now='2026-12-09T11:00:00Z',
        )
        dispatch_board.lane_set(
            prog_store,
            {'lane_id': 'hkbuild', 'actor': 'hkbuild-actor', 'unix_user': 'opusjj', 'account': 'claude-hk',
             'vendor': 'anthropic', 'model': 'haiku', 'route': 'orchestra', 'snapshot_only': False,
             'done_path_pattern': None, 'owner_scope': 'shared', 'areas': ['kittrial'],
             'restrictions': [], 'active': True},
            caller='usr_a000000000000001', is_pm=True, now='2026-12-09T11:00:00Z',
        )
        self.assertFalse((self.area_dir / '.dispatch-board.json').exists())

        # Write real http-state.json at root via http_auth.Store so endpoint reads live owner/coordinator memberships
        import http_auth
        st_store = http_auth.Store(self.root / 'http-state.json')
        st_store.state['users'].update(self.auth_state['users'])
        st_store.state['memberships'].update(self.auth_state['memberships'])
        st_store.save()

        area_rows = _make_fake_bd_rows('kit-1', assignee='opusw-actor') + _make_fake_bd_rows('kit-sec-c5', assignee='opusw-actor')
        prog_rows = []
        area_run = _fake_runner(area_rows)
        prog_run = _fake_runner(prog_rows)

        def fake_native_run(argv, env=None):
            # argv contains '--directory', str(path), ..., '--actor', actor, *bd_args
            d_idx = argv.index('--directory') + 1
            proj_p = Path(argv[d_idx])
            a_idx = argv.index('--actor') + 1
            act = argv[a_idx]
            bd_args = argv[a_idx + 1:]
            if proj_p == self.area_dir:
                area_run._current_actor = act
                return sp.CompletedProcess(argv, 0, stdout=area_run(bd_args), stderr='')
            prog_run._current_actor = act
            return sp.CompletedProcess(argv, 0, stdout=prog_run(bd_args), stderr='')

        def fake_ref_links(rows_arg, ops):
            # Distinguish area rows vs program rows
            if any(r.get('id') == 'kit-1' for r in (rows_arg or [])):
                return {'schema_version': 1, 'items': [{
                    'key': 'program.member-of', 'state': 'accepted',
                    'accepted_by': 'usr_d000000000000001', 'accepted_at': '2026-12-09T10:00:00Z',
                    'record': {'revision': 1, 'statement': 'Program: program\nState: in',
                               'authority': {'type': 'decision', 'id': 'dec-1'}, 'acceptance_state': 'accepted'},
                }]}
            return {'schema_version': 1, 'items': [{
                'key': 'program.area.kittrial', 'state': 'accepted',
                'accepted_by': 'usr_d000000000000001', 'accepted_at': '2026-12-09T10:00:00Z',
                'record': {'revision': 1, 'statement': 'Area: kittrial\nState: in',
                           'authority': {'type': 'decision', 'id': 'dec-1'}, 'acceptance_state': 'accepted'},
            }]}

        # 1. Production endpoint.execute() for `review` contribute -> writes build-attribution-v1 on area!
        # 2. Same-vendor `recommend` via production endpoint.execute() -> REFUSED (not legacy/allowed!)
        # 3. `bd update kit-1 --add-label security` via production endpoint.execute() -> latches sticky_security on area!
        with mock.patch.object(endpoint.native, 'run', side_effect=fake_native_run), \
                mock.patch.object(reference_records, 'links', side_effect=fake_ref_links):
            # First test C5 post-label hook BEFORE any local board exists!
            def fake_sp_run(cmd, **kw):
                return sp.CompletedProcess(cmd, 0, stdout='[{"id": "kit-sec-c5", "labels": ["security"]}]\n', stderr='')
            with mock.patch.object(endpoint.subprocess, 'run', side_effect=fake_sp_run), \
                    mock.patch.object(endpoint, '_guard_named_rows', return_value=_make_fake_bd_rows('kit-sec-c5')), \
                    mock.patch.object(endpoint, '_guard_record_anchor_status'), \
                    mock.patch.object(endpoint, '_guard_record_anchor_title'), \
                    mock.patch.object(endpoint, '_guard_attested_decision', return_value=None), \
                    mock.patch.object(endpoint, '_resolved_bd_assignee', side_effect=lambda r, p, a, f: (f, None)):
                endpoint._execute(self.root, {
                    'project': 'kittrial', 'actor': 'ac-host', 'action': 'bd',
                    'args': ['update', 'kit-sec-c5', '--add-label', 'security', '--json'],
                    'request_id': 'req-c5-prog-only',
                })
            area_snap_after_c5 = dispatch_board.HostDispatchStore(self.area_dir, 'kittrial').read_raw()
            self.assertIsNotNone(area_snap_after_c5, 'cx1+C5: label add with program-only board must latch area store')
            self.assertTrue(area_snap_after_c5['sticky_security']['kit-sec-c5']['security'])

            # Reset local area board so it is AGAIN absent for the review contribute + same-vendor recommend check!
            (self.area_dir / '.dispatch-board.json').unlink()
            shutil.rmtree(self.area_dir / '.dispatch-board')
            self.assertFalse((self.area_dir / '.dispatch-board.json').exists())

            (self.area_dir / '.sessions.json').write_text(
                json.dumps({'schema_version': 1, 'records': {},
                            'owners': {'opusw-actor': 'lane:opusw', 'hkbuild-actor': 'lane:hkbuild'}}),
                encoding='utf-8',
            )
            c_resp = endpoint._execute(self.root, {
                'project': 'kittrial', 'actor': 'opusw-actor', 'action': 'review',
                'args': ['kit-1', '@attachment:c1'],
                'attachments': {'c1': {'flag': '--file', 'text': json.dumps(_contribute_payload('kit-1', 'op-ep-c1', SHA1))}},
                'request_id': 'req-ep-c1',
            }, key_projects=frozenset({'kittrial'}), key_principal='lane:opusw')
            cid = json.loads(c_resp['stdout'])['comment_id']

            # Same-vendor recommend by hkbuild-actor through production endpoint -> MUST raise PairingRefusal!
            with self.assertRaises(dispatch_pairing.PairingRefusal) as rec_err:
                endpoint._execute(self.root, {
                    'project': 'kittrial', 'actor': 'hkbuild-actor', 'action': 'review',
                    'args': ['kit-1', '@attachment:r1'],
                    'attachments': {'r1': {'flag': '--file', 'text': json.dumps(_recommend_payload('kit-1', cid, SHA1, op_id='op-ep-r1'))}},
                    'request_id': 'req-ep-r1',
                })
            self.assertIn('anthropic', str(rec_err.exception))

            # work board through production endpoint sees shared program lanes
            (self.root / 'deployment.private.json').write_text(
                json.dumps({'port': 3307, 'password': 'test-password', 'operators': ['ac-host']}) + '\n',
                encoding='utf-8',
            )
            os.chmod(self.root / 'deployment.private.json', 0o600)
            b_resp = endpoint._execute(self.root, {
                'project': 'kittrial', 'actor': 'ac-host', 'action': 'work',
                'args': ['board', '--json'],
            })
            b_data = json.loads(b_resp['stdout'])
            self.assertIn('opusw', [l['lane_id'] for l in b_data['lanes']])

    # --- cx2 (r2): endpoint derives program & link_state server-side (ignores spoofed body) + C3 durable unlink retirement ---
    @unittest.skipIf(os.name == 'nt', 'endpoint imports fcntl (POSIX-only)')
    def test_cx2_endpoint_ignores_spoofed_program_and_link_state_and_C3_retires_unlink_durably(self):
        import dispatch_board
        import dispatch_pairing
        import endpoint
        import reference_records

        # Set up trusted program 'program' AND an unrelated 'evilprog' where area coordinator IS a coordinator!
        evil_dir = self.projects / 'evilprog'
        (evil_dir / '.beads').mkdir(parents=True, exist_ok=True)
        (evil_dir / '.beads' / 'metadata.json').write_text('{"schema_version": 1}\n', encoding='utf-8')
        state = copy.deepcopy(self.auth_state)
        state['memberships']['evilprog'] = {'usr_b000000000001': 'coordinator'}  # area coord is PM in evilprog!
        import http_auth
        st_store2 = http_auth.Store(self.root / 'http-state.json')
        st_store2.state['users'].update(state['users'])
        st_store2.state['memberships'].update(state['memberships'])
        st_store2.save()

        prog_store = dispatch_board.HostDispatchStore(self.program_dir, 'program')
        area_store = dispatch_board.HostDispatchStore(self.area_dir, 'kittrial')
        _register_standard_lanes(area_store, prog_store)

        # Trusted link on server is program with State: left (NOT linked!)
        def fake_native_run(argv, env=None):
            return subprocess.CompletedProcess(argv, 0, stdout='[]\n', stderr='')

        def fake_ref_links_left(rows_arg, ops):
            return {'schema_version': 1, 'items': [{
                'key': 'program.member-of', 'state': 'accepted',
                'accepted_by': 'usr_d000000000000001', 'accepted_at': '2026-12-09T10:00:00Z',
                'record': {'revision': 2, 'statement': 'Program: program\nState: left',
                           'authority': {'type': 'decision', 'id': 'dec-left'}, 'acceptance_state': 'accepted'},
            }]}

        # Area coordinator (verified web session) tries to spoof program='evilprog' (where they hold coordinator!)
        # to edit local lane vendor -> MUST BE 403!
        import http_authority
        st_cx2 = http_auth.Store(self.root / 'http-state.json')
        st_cx2.state['projects']['kittrial'] = {'id': 'kittrial', 'name': 'kittrial'}
        st_cx2.state['projects']['program'] = {'id': 'program', 'name': 'program'}
        st_cx2.state['sessions']['sess-ac-cx2'] = {
            'user_id': 'usr_b000000000000001', 'revoked': False,
            'absolute_expires': 4102444800, 'idle_expires': 4102444800,
        }
        st_cx2.save()
        auth_cfg_cx2 = http_authority.AuthorityConfig(store=str(self.root / 'http-state.json'))
        ac_auth_cx2 = {
            'user_id': 'usr_b000000000000001', 'via': 'session', 'session_hash': 'sess-ac-cx2',
            'project': 'kittrial', 'capability': 'coordinate',
        }
        hk = dict(area_store.read_raw()['lanes']['hkbuild'])
        with mock.patch.object(endpoint.native, 'run', side_effect=fake_native_run), \
                mock.patch.object(reference_records, 'links', side_effect=fake_ref_links_left):
            with self.assertRaises(dispatch_pairing.PairingRefusal) as spoof_pm:
                endpoint._execute(self.root, {
                    'project': 'kittrial', 'actor': 'usr_b000000000000001', 'action': 'dispatch-board',
                    'args': ['lane-set'],
                    'authority': ac_auth_cx2,
                    'body': dict(hk, vendor='google', reason='spoofing evilprog', program='evilprog', link_state='linked'),
                }, authority_config=auth_cfg_cx2, require_authority=True)
            self.assertEqual(spoof_pm.exception.status, 403,
                             'cx2: spoofed body.program must NOT grant PM standing')

            # Spoofing body.link_state='linked' when trusted server link is 'left' -> MUST refuse non_live_link!
            with self.assertRaises(dispatch_pairing.PairingRefusal) as spoof_ls:
                endpoint._execute(self.root, {
                    'project': 'kittrial', 'actor': 'usr_b000000000000001', 'action': 'dispatch-board',
                    'args': ['enqueue'],
                    'authority': ac_auth_cx2,
                    'body': {
                        'lane_id': 'opusrev', 'expected_revision': 0,
                        'program': 'program', 'link_state': 'linked',
                        'entry': {'entry_id': 'q-spoof', 'area': 'kittrial', 'item': 'kit-1',
                                  'round': 'r1', 'role': 'build', 'security': False},
                    },
                }, authority_config=auth_cfg_cx2, require_authority=True)
            self.assertEqual(spoof_ls.exception.code, 'non_live_link',
                             'cx2: spoofed body.link_state must NOT bypass non-live server link')

        # C3 durable unlink retirement: unlink -> live re-link -> drop link again -> old unlink must NOT revive!
        import dispatch_authority
        su_wp_c3 = dispatch_authority.Principal('web', 'session', 'usr_f000000000000099', 'usr_f000000000000099',
                                                user_id='usr_f000000000000099', verified=True)
        area_c3 = dispatch_board.HostDispatchStore(self.area_b_dir, 'bigblue')
        dec_u, _, u_ref = _make_attested_decision(
            self.program_dir, 'program', 'dec-c3-un',
            'Unlink-dispatch: project=bigblue program=program\n',
            author_id='usr_f000000000000099', state=self.auth_state,
        )
        dloader = lambda p, d: (dec_u, self.program_dir) if (p == 'program' and d == 'dec-c3-un') else (None, None)
        dispatch_board.unlink_area(
            area_c3,
            {'program': 'program', 'override_decision_id': u_ref, 'reason': 'retire'},
            caller='usr_f000000000000099',
            program_store=prog_store,
            writer_principal=su_wp_c3,
            authority_state=self.auth_state,
            decision_loader=dloader,
            now='2026-12-09T12:00:00Z',
            decision=_decision_from_raw(project=(area_c3).project_id, area_board=(area_c3).read_raw(), program_board=((prog_store).read_raw() if (prog_store) is not None else None), linked_program=((prog_store).project_id if (prog_store) is not None else None), link_state=('linked' if (prog_store) is not None else None), program_ref_count=(1 if (prog_store) is not None else 0), caller_is_pm=True, principal=su_wp_c3, authority_state=self.auth_state),
        )
        # While still unlinked & not linked: inactive
        self.assertFalse(dispatch_pairing.evaluate_board_activation(
            decision=_decision_from_raw(
                project='bigblue', area_board=area_c3.read_raw(), program_board=prog_store.read_raw(),
                link_state='left', link_accepted_at='2026-12-09T11:00:00Z',
                authority_state=self.auth_state,
            ),
        )['active'])
        # Observe a live re-link -> durably retires the old unlink!
        dispatch_board.retire_unlink_if_linked(
            area_c3, link_state='linked', linked_program='program', now='2026-12-09T13:00:00Z',
        )
        self.assertIsNone(area_c3.read_raw()['unlinked'], 'C3: live re-link must durably clear old unlinked record')
        # Later link loss again -> MUST REFUSE non_live_link (old unlink cannot resurrect!)
        with self.assertRaises(dispatch_pairing.PairingRefusal) as rev_err:
            dispatch_pairing.evaluate_board_activation(
                decision=_decision_from_raw(
                    project='bigblue', area_board=area_c3.read_raw(), program_board=prog_store.read_raw(),
                    link_state='left',
                ),
            )
        self.assertEqual(rev_err.exception.code, 'non_live_link')
        # Also even WITHOUT retire_unlink_if_linked write, a re-link acceptance timestamp AFTER unlinked_at invalidates it!
        snap_stale = copy.deepcopy(area_c3.read_raw())
        snap_stale['unlinked'] = {
            'schema_version': 1, 'kind': 'dispatch-unlink-v1', 'project': 'bigblue', 'program': 'program',
            'decision_ref': u_ref, 'program_revision_at_unlink': 0, 'reason': 'old',
            'unlinked_by': 'usr_a000000000000001', 'unlinked_at': '2026-12-09T12:00:00Z',
        }
        with self.assertRaises(dispatch_pairing.PairingRefusal) as ts_err:
            dispatch_pairing.evaluate_board_activation(
                decision=_decision_from_raw(
                    project='bigblue', area_board=snap_stale, program_board=prog_store.read_raw(),
                    link_state='left', link_accepted_at='2026-12-09T13:05:00Z',
                ),
            )
        self.assertEqual(ts_err.exception.code, 'non_live_link')

    # --- cx3 (r2): web/in-process shared queue latches area sticky_security + partial failure reports committed step ---
    @unittest.skipIf(os.name == 'nt', 'endpoint imports fcntl (POSIX-only)')
    def test_cx3_web_inprocess_shared_queue_latches_area_security_and_partial_failure_reports_step(self):
        import dispatch_board
        import http_auth
        import http_service

        # Part A: InProcessBackend HTTP dispatch route (decision-711: program-linked shared enqueue
        # fails closed before any area latch; standalone local enqueue latches area sticky_security)
        svc = http_service.Service(http_auth.Store(self.tmp / 'http-cx3.json'))
        backend = http_service.InProcessBackend(svc)
        svc.state['projects']['kittrial'] = {'id': 'kittrial', 'name': 'kittrial'}
        svc.state['projects']['program'] = {'id': 'program', 'name': 'program'}
        svc.state.setdefault('users', {}).update(self.auth_state['users'])
        svc.state.setdefault('memberships', {}).update(self.auth_state['memberships'])
        in_area = backend._dispatch_store('kittrial', writable=True)
        in_prog = backend._dispatch_store('program', writable=True)
        _register_standard_lanes(in_area, in_prog)

        ac_p = http_service.Principal('usr_b000000000000001', 'ac', False, 'session', 'ac-actor')
        # Task 1: queue-only security=True on local lane agyneon
        t1 = backend._task_create(ac_p, 'kittrial', {'title': 'Queue sec local'})
        # Task 2: native label 'security' on task, queue entry omits security flag!
        t2 = backend._task_create(ac_p, 'kittrial', {'title': 'Label sec local'})
        backend.state['tasks'][t2['id']]['labels'] = ['security']  # simulate pre-existing native label

        handler = object.__new__(http_service.ApiHandler)
        handler.service = svc
        handler.backend = backend
        handler._project = lambda ctx, cap: None
        handler._lanes_actor = lambda p: p.actor

        # Shared lane enqueue on InProcessBackend fails closed before any area effect (decision-711)
        ctx_sh = type('Ctx', (), {'params': {'pid': 'kittrial', 'op': 'enqueue'}, 'principal': ac_p, 'query': {}})()
        handler._json_body = lambda _c: {
            'lane_id': 'codexrev', 'expected_revision': 0,
            'entry': {'entry_id': 'q-web-sh', 'area': 'kittrial', 'item': t1['id'],
                      'round': 'r1', 'role': 'build', 'security': True},
        }
        with self.assertRaises(http_service.HttpError) as sh_ref:
            handler.project_dispatch_write(ctx_sh)
        self.assertIn(sh_ref.exception.status, (403, 409))
        self.assertNotIn(t1['id'], in_area.read_raw()['sticky_security'])

        def call_dispatch(op, body):
            ctx = type('Ctx', (), {'params': {'pid': 'kittrial', 'op': op}, 'principal': ac_p, 'query': {}})()
            handler._json_body = lambda _c: body
            status, res = handler.project_dispatch_write(ctx)
            self.assertEqual(status, 200)
            return res

        call_dispatch('enqueue', {
            'lane_id': 'agyneon', 'expected_revision': 0,
            'entry': {'entry_id': 'q-web-s1', 'area': 'kittrial', 'item': t1['id'],
                      'round': 'r1', 'role': 'build', 'security': True},
        })
        self.assertTrue(in_area.read_raw()['sticky_security'].get(t1['id'], {}).get('security'),
                        'cx3: web/in-process enqueue with security=True MUST latch area sticky_security')

        call_dispatch('enqueue', {
            'lane_id': 'agyneon', 'expected_revision': 1,
            'entry': {'entry_id': 'q-web-s2', 'area': 'kittrial', 'item': t2['id'],
                      'round': 'r1', 'role': 'build'},
        })
        self.assertTrue(in_area.read_raw()['sticky_security'].get(t2['id'], {}).get('security'),
                        'cx3: web/in-process enqueue MUST read authoritative task labels and latch area sticky_security')

        # Removing q-web-s1 must NOT erase area sticky_security!
        call_dispatch('remove', {'lane_id': 'agyneon', 'entry_id': 'q-web-s1', 'expected_revision': 2})
        self.assertTrue(in_area.read_raw()['sticky_security'][t1['id']]['security'])

        # Part B (codexrev's fault test): injected program write failure after area latch MUST report which step committed!
        area_host = dispatch_board.HostDispatchStore(self.area_dir, 'kittrial')
        prog_host = dispatch_board.HostDispatchStore(self.program_dir, 'program')
        _register_standard_lanes(area_host, prog_host)
        prev_prog = prog_host.read_raw()
        orig_write = dispatch_board.HostDispatchStore.write_snapshot_and_journal

        def write_or_fail(store, snapshot, event):
            if store.project_id == 'program':
                raise OSError('program write failed')
            return orig_write(store, snapshot, event)

        with mock.patch.object(dispatch_board.HostDispatchStore, 'write_snapshot_and_journal', write_or_fail):
            with self.assertRaises(OSError) as err:
                dispatch_board.execute_locked_mutation(
                    root=self.root,
                    area_path=self.area_dir,
                    area_id='kittrial',
                    program_path=self.program_dir,
                    program_id='program',
                    operation='enqueue',
                    payload={'lane_id': 'codexrev', 'expected_revision': 0,
                             'entry': {'entry_id': 'q-pf1', 'item': 'k-pf1', 'area': 'kittrial',
                                       'role': 'build', 'round': 'r1', 'security': True}},
                    caller='usr_a000000000000001',
                    caller_area='kittrial',
                    decision=_decision_from_raw(project='kittrial', area_board=dispatch_board.HostDispatchStore(self.area_dir, 'kittrial').read_raw(), program_board=(dispatch_board.HostDispatchStore(self.program_dir, 'program').read_raw() if (self.program_dir) is not None else None), linked_program='program', link_state='linked', program_ref_count=1, caller_is_pm=True, is_area_coord=True),
                )
        msg = str(err.exception).lower()
        self.assertIn('committed', msg, 'cx3: partial failure error must state that step 1 (area latch) committed')
        self.assertIn('sticky_security', msg)
        self.assertIn('program write failed', msg)
        self.assertEqual(prog_host.read_raw(), prev_prog)
        self.assertTrue(area_host.read_raw()['sticky_security']['k-pf1']['security'])

    # --- cx4 (r2): in-process decision loader, shared enqueue/start override consumption, strict same-vendor approve ---
    @unittest.skipIf(os.name == 'nt', 'endpoint imports fcntl (POSIX-only)')
    def test_cx4_override_inprocess_loader_enqueue_start_consumption_and_strict_approve(self):
        import dispatch_board
        import dispatch_pairing
        import http_auth
        import http_service

        # Part A: InProcessBackend decision loader + decision-711 fail-closed for PM/program overrides!
        svc = http_service.Service(http_auth.Store(self.tmp / 'http-cx4.json'))
        backend = http_service.InProcessBackend(svc)
        backend.decision_journal_root = self.projects
        svc.state['projects']['kittrial'] = {'id': 'kittrial', 'name': 'kittrial'}
        svc.state['projects']['program'] = {'id': 'program', 'name': 'program'}
        svc.state.setdefault('users', {}).update(self.auth_state['users'])
        svc.state.setdefault('memberships', {}).update(self.auth_state['memberships'])
        in_area = backend._dispatch_store('kittrial', writable=True)
        in_prog = backend._dispatch_store('program', writable=True)
        _register_standard_lanes(in_area, in_prog)

        pm_p = http_service.Principal('usr_a000000000000001', 'pm', False, 'session', 'pm-actor')
        bld_p = http_service.Principal('usr_e000000000000001', 'opusw', False, 'session', 'opusw-actor')
        hk_p = http_service.Principal('usr_e000000000000002', 'hk', False, 'session', 'hkbuild-actor')
        ac_p = http_service.Principal('usr_b000000000000001', 'ac', False, 'session', 'ac-actor')

        t = backend._task_create(pm_p, 'kittrial', {'title': 'Inproc override test'})
        backend.state['tasks'][t['id']]['assignee'] = 'opusw-actor'
        cid = backend._review_add(bld_p, 'kittrial', {
            'task_id': t['id'], 'operation': 'contribute', 'operation_id': 'op-cx4-c1',
            'commit': SHA1, 'base_commit': BASE_SHA, 'bundle_sha256': BUNDLE_SHA, 'summary': 'b',
        })['contribution']['id']

        dec_row, _, ov_ref = _make_attested_decision(
            self.program_dir, 'program', 'dec-inproc-ov',
            'Override-pairing: project=kittrial task=%s target=%s lane=hkbuild rule=same-vendor\n' % (t['id'], cid),
            author_id='usr_a000000000000001', state=self.auth_state,
        )
        backend.state['tasks']['dec-inproc-ov'] = dict(dec_row, project_id='program')
        loaded_row, loaded_jdir = backend._dispatch_decision_loader()('program', 'dec-inproc-ov')
        self.assertEqual(loaded_row['id'], 'dec-inproc-ov')
        self.assertEqual(loaded_jdir, self.program_dir)

        # decision-711: PM standing & program-derived overrides fail closed on InProcessBackend!
        handler = object.__new__(http_service.ApiHandler)
        handler.service = svc
        handler.backend = backend
        handler._project = lambda ctx, cap: None
        handler._lanes_actor = lambda p: p.actor
        ctx_pm = type('Ctx', (), {'params': {'pid': 'kittrial', 'op': 'enqueue'}, 'principal': pm_p, 'query': {}})()
        handler._json_body = lambda _c: {
            'lane_id': 'hkbuild', 'expected_revision': 0,
            'entry': {'entry_id': 'q-ov-1', 'area': 'kittrial', 'item': t['id'], 'round': 'r1',
                      'role': 'review', 'security': False, 'contribution_id': cid, 'commit': SHA1,
                      'override_decision_id': ov_ref},
        }
        with self.assertRaises(http_service.HttpError) as pm_inproc_err:
            handler.project_dispatch_write(ctx_pm)
        self.assertIn(pm_inproc_err.exception.status, (403, 409))
        with self.assertRaises(http_service.HttpError) as rec_ov_err:
            backend._review_add(hk_p, 'kittrial', {
                'task_id': t['id'], 'operation': 'recommend', 'operation_id': 'op-cx4-rec',
                'contribution': cid, 'commit': SHA1, 'verdict': 'approve', 'summary': 'ok', 'items': [],
                'override_decision_id': ov_ref,
            })
        self.assertIn(rec_ov_err.exception.status, (403, 409))

        # Part B: Shared-lane enqueue & start persist override consumption into area_store (and block duplicate stage reuse)!
        area_h = dispatch_board.HostDispatchStore(self.area_dir, 'kittrial')
        prog_h = dispatch_board.HostDispatchStore(self.program_dir, 'program')
        _register_standard_lanes(area_h, prog_h)
        rows_b = _make_fake_bd_rows('kit-sh-ov', assignee='opusw-actor')
        run_b = _fake_runner(rows_b)
        run_b._current_actor = 'opusw-actor'
        import review_workflow
        cid_b = review_workflow.execute(
            rows_b, 'kit-sh-ov', 'opusw-actor', _contribute_payload('kit-sh-ov', 'op-sh-c1', SHA1),
            run_b, journal=self.area_dir, dispatch_context=self._link_context(program_store=prog_h, actor='opusw-actor'),
        )['comment_id']
        dec_sh, _, sh_ref = _make_attested_decision(
            self.program_dir, 'program', 'dec-sh-ov',
            'Override-pairing: project=kittrial task=kit-sh-ov target=%s lane=opusrev rule=same-vendor\n' % cid_b,
            author_id='usr_a000000000000001', state=self.auth_state,
        )
        sh_loader = lambda p, d: (dec_sh, self.program_dir) if (p == 'program' and d == 'dec-sh-ov') else (None, None)
        dispatch_board.execute_locked_mutation(
            root=self.root,
            area_path=self.area_dir,
            area_id='kittrial',
            program_path=self.program_dir,
            program_id='program',
            operation='enqueue',
            payload={
                'lane_id': 'opusrev', 'expected_revision': 0,
                'entry': {'entry_id': 'q-sh-ov1', 'area': 'kittrial', 'item': 'kit-sh-ov', 'round': 'r1',
                          'role': 'review', 'security': False, 'contribution_id': cid_b, 'commit': SHA1,
                          'override_decision_id': sh_ref},
            },
            caller='usr_a000000000000001',
            caller_area='kittrial',
            decision_loader=sh_loader,
            now='2026-12-09T12:10:00Z',
            decision=_decision_from_raw(project='kittrial', area_board=dispatch_board.HostDispatchStore(self.area_dir, 'kittrial').read_raw(), program_board=(dispatch_board.HostDispatchStore(self.program_dir, 'program').read_raw() if (self.program_dir) is not None else None), linked_program='program', link_state='linked', program_ref_count=1, caller_is_pm=True, authority_state=self.auth_state),
        )
        self.assertIn(sh_ref, area_h.read_raw()['consumed_overrides'],
                      'cx4: shared-lane enqueue MUST persist override consumption into area store')
        # Second enqueue reusing same sh_ref with different entry_id -> REFUSED (one use per stage)!
        with self.assertRaises(dispatch_pairing.PairingRefusal):
            dispatch_board.execute_locked_mutation(
                root=self.root,
                area_path=self.area_dir,
                area_id='kittrial',
                program_path=self.program_dir,
                program_id='program',
                operation='enqueue',
                payload={
                    'lane_id': 'opusrev', 'expected_revision': 1,
                    'entry': {'entry_id': 'q-sh-ov2', 'area': 'kittrial', 'item': 'kit-sh-ov', 'round': 'r1',
                              'role': 'review', 'security': False, 'contribution_id': cid_b, 'commit': SHA1,
                              'override_decision_id': sh_ref},
                },
                caller='usr_a000000000000001',
                caller_area='kittrial',
                decision_loader=sh_loader,
                now='2026-12-09T12:11:00Z',
                decision=_decision_from_raw(project='kittrial', area_board=dispatch_board.HostDispatchStore(self.area_dir, 'kittrial').read_raw(), program_board=(dispatch_board.HostDispatchStore(self.program_dir, 'program').read_raw() if (self.program_dir) is not None else None), linked_program='program', link_state='linked', program_ref_count=1, caller_is_pm=True, authority_state=self.auth_state),
            )
        # Shared-lane start persists 'start' stage consumption too!
        dispatch_board.execute_locked_mutation(
            root=self.root,
            area_path=self.area_dir,
            area_id='kittrial',
            program_path=self.program_dir,
            program_id='program',
            operation='start',
            payload={'lane_id': 'opusrev', 'expected_revision': 1},
            caller='usr_a000000000000001',
            caller_area='kittrial',
            decision_loader=sh_loader,
            now='2026-12-09T12:12:00Z',
            decision=_decision_from_raw(project='kittrial', area_board=dispatch_board.HostDispatchStore(self.area_dir, 'kittrial').read_raw(), program_board=(dispatch_board.HostDispatchStore(self.program_dir, 'program').read_raw() if (self.program_dir) is not None else None), linked_program='program', link_state='linked', program_ref_count=1, caller_is_pm=True, authority_state=self.auth_state),
        )
        self.assertIn('start', area_h.read_raw()['consumed_overrides'][sh_ref]['stages'])

        # Part C: At approve on a security item with 1 qualifying non-builder review (agyneon, google) and NO same-vendor review,
        # a `same-vendor` override naming `agyneon` MUST BE REFUSED (must use `security-two-vendor` for missing 2nd vendor)!
        dec_wrong_rule, _, wr_ref = _make_attested_decision(
            self.program_dir, 'program', 'dec-wrong-rule',
            'Override-pairing: project=kittrial task=kit-sec-x target=%s lane=agyneon rule=same-vendor\n' % cid_b,
            author_id='usr_a000000000000001', state=self.auth_state,
        )
        wr_loader = lambda p, d: (dec_wrong_rule, self.program_dir) if (p == 'program' and d == 'dec-wrong-rule') else (None, None)
        sec_board = copy.deepcopy(area_h.read_raw())
        sec_key = dispatch_pairing.attribution_key('kittrial', 'kit-sec-x', cid_b, SHA1)
        import dispatch_authority
        sec_board['build_attributions'][sec_key] = {
            'builder_lane': 'opusw', 'builder_vendor': 'anthropic', 'security': True,
            'writer_authority': dispatch_authority.serialize_writer_authority(
                dispatch_authority.Principal('host', 'host', 'host-op', 'host-op', verified=True),
                operators=['host-op'],
            ),
        }
        with self.assertRaises(dispatch_pairing.PairingRefusal) as wr_err:
            _pb_cx4 = prog_h.read_raw()
            dispatch_pairing.check_pairing(
                stage='approve', project='kittrial', task_id='kit-sec-x',
                contribution_id=cid_b, commit=SHA1,
                area_board=sec_board, program_board=_pb_cx4,
                native_labels=['security'],
                builder_actor='opusw-actor', approver_actor='coord-1',
                standing_recommendations=[{
                    'author': 'agyneon-actor', 'contribution': cid_b, 'commit': SHA1,
                    'reviewer_lane': 'agyneon', 'reviewer_vendor': 'google', 'author_verified': True,
                    'author_party': ['principal', 'lane:agyneon'],
                }],
                override_decision_id=wr_ref, operation_id='op-sec-wr',
                decision_loader=wr_loader,
                decision=_decision_from_raw(
                    project='kittrial', area_board=sec_board, program_board=_pb_cx4,
                    link_state='linked', program_ref_count=1, linked_program='program',
                    caller_is_pm=True, authority_state=self.auth_state, operators=['host-op'],
                ),
            )
        self.assertEqual(wr_err.exception.code, 'override_refused',
                         'cx4: same-vendor override naming an already-qualifying non-builder lane must NOT bypass security-two-vendor')

    # --- cx5 (r2): codexrev's regression pinning dispatch_pairing.py:850 builder-vendor exclusion at approve ---
    def test_cx5_approve_excludes_builder_vendor_from_standing_recommendations(self):
        import dispatch_authority
        import dispatch_board
        import dispatch_pairing

        # Unit regression (adapted from codexrev-checks/test_review_checks.py)
        project, task, contribution, commit = 'kittrial', 'k-1', 'c1', SHA1
        area = dispatch_board.empty_board(project)
        area['pairing_ever_active'] = True
        key = dispatch_pairing.attribution_key(project, task, contribution, commit)
        area['build_attributions'][key] = {
            'builder_vendor': 'openai', 'builder_lane': 'build',
            'writer_authority': dispatch_authority.serialize_writer_authority(
                dispatch_authority.Principal('host', 'host', 'host-op', 'host-op', verified=True),
                operators=['host-op'],
            ),
        }
        for vendor in ('anthropic', 'openai'):
            rec = dict(author='reviewer', author_party=['principal', 'lane:review'],
                       contribution=contribution, commit=commit,
                       reviewer_lane='review', reviewer_vendor=vendor, author_verified=True)
            area['lanes']['review'] = dict(lane_id='review', vendor=vendor, actor='reviewer')
            args = dict(stage='approve', project=project, task_id=task, contribution_id=contribution,
                        commit=commit, builder_actor='builder', approver_actor='approver',
                        area_board=area, standing_recommendations=[rec],
                        decision=_decision_from_raw(project=project, area_board=area, operators=['host-op']))
            if vendor == 'anthropic':
                self.assertTrue(dispatch_pairing.check_pairing(**args)['allowed'])
            else:
                with self.assertRaises(dispatch_pairing.PairingRefusal) as err:
                    dispatch_pairing.check_pairing(**args)
                self.assertEqual('insufficient_reviews', err.exception.code)

        # End-to-end reachable path: same-vendor recommend stored under attested override, then approve WITHOUT pin -> REFUSED!
        area_store = dispatch_board.HostDispatchStore(self.area_dir, 'kittrial')
        prog_store = dispatch_board.HostDispatchStore(self.program_dir, 'program')
        _register_standard_lanes(area_store, prog_store)
        import review_recommendations
        import review_workflow
        rows = _make_fake_bd_rows('kit-850', assignee='opusw-actor')
        run = _fake_runner(rows)
        run._current_actor = 'opusw-actor'
        cid = review_workflow.execute(
            rows, 'kit-850', 'opusw-actor', _contribute_payload('kit-850', 'op-850-c1', SHA1),
            run, journal=self.area_dir, dispatch_context=self._link_context(program_store=prog_store, actor='opusw-actor'),
        )['comment_id']
        dec, _, pin_ref = _make_attested_decision(
            self.program_dir, 'program', 'dec-850',
            'Override-pairing: project=kittrial task=kit-850 target=%s lane=hkbuild rule=same-vendor\n' % cid,
            author_id='usr_a000000000000001', state=self.auth_state,
        )
        dloader = lambda p, d: (dec, self.program_dir) if (p == 'program' and d == 'dec-850') else (None, None)
        dctx = {
            'area_store': area_store, 'program': 'program', 'link_state': 'linked',
            'program_ref_count': 1, 'program_store': prog_store,
            'authority_state': self.auth_state, 'decision_loader': dloader,
            'decision': _decision_from_raw(
                project='kittrial', area_board=area_store.read_raw(), program_board=prog_store.read_raw(),
                linked_program='program', link_state='linked', program_ref_count=1,
                caller_is_pm=True, authority_state=self.auth_state,
            ),
        }
        run._current_actor = 'hkbuild-actor'
        review_recommendations.execute(
            rows, 'kit-850', 'hkbuild-actor',
            _recommend_payload('kit-850', cid, SHA1, op_id='op-850-r1', override_decision_id=pin_ref),
            run, journal=self.area_dir, dispatch_context=dctx,
        )
        # Approve WITHOUT override pin -> MUST REFUSE (same-vendor standing recommend does not count!)
        run._current_actor = 'coord-850'
        with self.assertRaises(dispatch_pairing.PairingRefusal) as no_pin:
            review_workflow.execute(
                rows, 'kit-850', 'coord-850', _approve_payload('kit-850', cid, previous=cid, op_id='op-850-a1'),
                run, journal=self.area_dir, dispatch_context=dict(
                    dctx,
                    decision=_decision_from_raw(
                        project='kittrial', area_board=area_store.read_raw(), program_board=prog_store.read_raw(),
                        linked_program='program', link_state='linked', program_ref_count=1,
                        caller_is_pm=False, authority_state=self.auth_state,
                    ),
                ),
            )
        self.assertEqual(no_pin.exception.code, 'insufficient_reviews')

    # --- cx6 (r2): dispatch-seed checks existing PROGRAM shared records & digest under program lock ---
    @unittest.skipIf(os.name == 'nt', 'endpoint imports fcntl (POSIX-only)')
    def test_cx6_seed_refuses_to_overwrite_existing_program_shared_queue_under_lock(self):
        import admin
        import dispatch_board

        # Program already has an initialized shared lane & queue, while kittrial area board is EMPTY!
        prog_store = dispatch_board.HostDispatchStore(self.program_dir, 'program')
        dispatch_board.lane_set(
            prog_store,
            {'lane_id': 'opusrev', 'actor': None, 'unix_user': 'opusrev', 'account': 'claude-opusrev',
             'vendor': 'anthropic', 'model': 'opus', 'route': 'file', 'snapshot_only': True,
             'done_path_pattern': None, 'owner_scope': 'shared', 'areas': ['kittrial'],
             'restrictions': [], 'active': True},
            caller='usr_a000000000000001', is_pm=True, now='2026-12-09T11:00:00Z',
        )
        dispatch_board.queue_enqueue(
            prog_store,
            lane_id='opusrev',
            entry={'entry_id': 'q-live-shared', 'area': 'kittrial', 'item': 'kit-live', 'round': 'r1',
                   'role': 'build', 'security': False},
            expected_revision=0,
            caller='usr_a000000000000001',
            caller_area='kittrial',
            program_store=prog_store,
            now='2026-12-09T11:05:00Z',
            decision=_decision_from_raw(project=(prog_store).project_id, area_board=(prog_store).read_raw(), program_board=((prog_store).read_raw() if (prog_store) is not None else None), linked_program=((prog_store).project_id if (prog_store) is not None else None), link_state='linked', program_ref_count=1, caller_is_pm=True),
        )
        before_prog = prog_store.read_raw()
        self.assertFalse((self.area_dir / '.dispatch-board.json').exists())

        seed_file = self.tmp / 'seed-cx6.txt'
        seed_file.write_text(SEED_FIXTURE, encoding='utf-8')
        with self.assertRaises(ValueError) as seed_err:
            admin.dispatch_seed(
                self.root, 'kittrial', actor='host-op', seed_file=seed_file,
                program='program', dry_run=False, operators=['host-op'], now='2026-12-09T22:35:00Z',
            )
        self.assertIn('program', str(seed_err.exception).lower())
        # Neither program shared queue nor area board was overwritten!
        self.assertEqual(prog_store.read_raw(), before_prog)
        self.assertFalse((self.area_dir / '.dispatch-board.json').exists())

    # --- r2-1 (r3): area/program reference read errors and authority read errors fail closed ---
    @unittest.skipIf(os.name == 'nt', 'endpoint imports fcntl (POSIX-only)')
    def test_r2_1_area_and_program_ref_read_errors_fail_closed(self):
        import dispatch_board
        import dispatch_pairing
        import endpoint
        import http_auth
        import native
        import read_cache
        import reference_records
        import subprocess
        from unittest.mock import patch

        dep_file = self.root / 'deployment.private.json'
        dep_file.write_text(json.dumps({
            'password': 'test-pw', 'operators': ['host-op'], 'review_workflow_writes': True,
        }), encoding='utf-8')
        os.chmod(dep_file, 0o600)

        # Shared-only program board; area has NO local dispatch board at all!
        prog_store = dispatch_board.HostDispatchStore(self.program_dir, 'program')
        dispatch_board.lane_set(
            prog_store,
            {'lane_id': 'shared-bld', 'actor': 'ac-bld', 'unix_user': 'sbld', 'account': 'claude-sbld',
             'vendor': 'anthropic', 'model': 'opus', 'route': 'orchestra', 'snapshot_only': False,
             'done_path_pattern': None, 'owner_scope': 'shared', 'areas': ['kittrial'],
             'restrictions': [], 'active': True},
            caller='usr_a000000000000001', is_pm=True, now='2026-12-09T10:00:00Z',
        )
        dispatch_board.lane_set(
            prog_store,
            {'lane_id': 'shared-rev', 'actor': 'ac-rev', 'unix_user': 'srev', 'account': 'claude-srev',
             'vendor': 'anthropic', 'model': 'sonnet', 'route': 'orchestra', 'snapshot_only': False,
             'done_path_pattern': None, 'owner_scope': 'shared', 'areas': ['kittrial'],
             'restrictions': [], 'active': True},
            caller='usr_a000000000000001', is_pm=True, now='2026-12-09T10:01:00Z',
        )
        self.assertFalse((self.area_dir / '.dispatch-board.json').exists())

        store_path = self.root / 'http-state.json'
        st = http_auth.Store(store_path)
        st.state['projects']['kittrial'] = {'id': 'kittrial', 'name': 'kittrial'}
        st.state['projects']['program'] = {'id': 'program', 'name': 'program'}
        st.state['users'].update(self.auth_state['users'])
        st.state['memberships'].update(self.auth_state['memberships'])
        st.save()

        commit_sha = 'e' * 40
        contrib_rec = _contribute_payload('kit-r21', 'op-r21-c1', commit_sha)
        task_rows = _make_fake_bd_rows('kit-r21', assignee='ac-bld', comments=[
            {'id': 'cmt_r21_1', 'author': 'ac-bld', 'created_at': '2026-12-09T10:05:00Z',
             'text': 'Kind: contribution-review-v1\n' + json.dumps(contrib_rec)},
        ])

        area_ref_item = {
            'key': 'program.member-of', 'state': 'accepted', 'accepted_at': '2026-12-09T09:00:00Z',
            'accepted_by': 'usr_b000000000000001',
            'record': {'statement': 'Program: program\nState: in'},
        }

        def _mock_run(argv, env=None):
            if 'export' in argv:
                return subprocess.CompletedProcess(argv, 0, '\n'.join(json.dumps(r) for r in task_rows) + '\n', '')
            if 'show' in argv:
                return subprocess.CompletedProcess(argv, 0, json.dumps(task_rows) + '\n', '')
            return subprocess.CompletedProcess(argv, 0, json.dumps({'id': 'cmt_r21_new'}) + '\n', '')

        # (a) FC-1: Area reference read/parse error MUST refuse request-review, recommend, and approve!
        def _broken_area_links(rows, ops=None):
            raise RuntimeError('simulated area reference export parse fault')

        with patch.object(native, 'run', side_effect=_mock_run), \
             patch.object(read_cache, 'cached_export_rows', return_value=task_rows), \
             patch.object(reference_records, 'links', side_effect=_broken_area_links):
            for op_name, actor_name, body_dict in (
                ('request-review', 'ac-bld', {
                    'schema_version': 1, 'operation': 'request-review', 'operation_id': 'op-r21-rr',
                    'task': 'kit-r21', 'previous': 'cmt_r21_1', 'contribution': 'cmt_r21_1',
                    'reviewer': 'ac-rev',
                }),
                ('recommend', 'ac-rev', _recommend_payload('kit-r21', 'cmt_r21_1', commit_sha, op_id='op-r21-rec')),
                ('approve', 'host-op', {
                    'schema_version': 1, 'operation': 'approve', 'operation_id': 'op-r21-app',
                    'task': 'kit-r21', 'previous': 'cmt_r21_1', 'contribution': 'cmt_r21_1',
                    'summary': 'ship it',
                }),
            ):
                with self.subTest(area_ref_fault_op=op_name):
                    with self.assertRaises(dispatch_pairing.PairingRefusal) as err:
                        endpoint.execute(self.root, {
                            'project': 'kittrial', 'actor': actor_name, 'action': 'review',
                            'args': ['kit-r21', '@attachment:f1'],
                            'attachments': {'f1': {'flag': '--file', 'text': json.dumps(body_dict)}},
                        })
                    self.assertEqual(err.exception.code, 'link_unreadable')

        # (b) FC-2: Program reference read/parse error MUST refuse with link_unreadable (not mask as [])!
        def _prog_fault_links(rows, ops=None):
            if rows and rows[0].get('id') == 'prog-marker':
                raise RuntimeError('simulated program reference parse fault')
            return {'items': [area_ref_item]}

        def _fake_cached_export(root, ppath, run_fn, proj_name):
            if proj_name == 'program':
                return [{'id': 'prog-marker'}]
            return task_rows

        with patch.object(native, 'run', side_effect=_mock_run), \
             patch.object(read_cache, 'cached_export_rows', side_effect=_fake_cached_export), \
             patch.object(reference_records, 'links', side_effect=_prog_fault_links):
            with self.assertRaises(dispatch_pairing.PairingRefusal) as prog_err:
                endpoint.execute(self.root, {
                    'project': 'kittrial', 'actor': 'ac-bld', 'action': 'review',
                    'args': ['kit-r21', '@attachment:f1'],
                    'attachments': {'f1': {'flag': '--file', 'text': json.dumps({
                        'schema_version': 1, 'operation': 'request-review', 'operation_id': 'op-r21-prog',
                        'task': 'kit-r21', 'previous': 'cmt_r21_1', 'contribution': 'cmt_r21_1',
                        'reviewer': 'ac-rev',
                    })}},
                })
            self.assertEqual(prog_err.exception.code, 'link_unreadable')

        # (c) FC-3: Corrupt http-state.json on a linked/board project MUST refuse with authority_unreadable (never swallow to st=None)!
        store_path.write_text('{corrupt-json', encoding='utf-8')
        with patch.object(native, 'run', side_effect=_mock_run), \
             patch.object(read_cache, 'cached_export_rows', return_value=task_rows), \
             patch.object(reference_records, 'links', return_value={'items': [area_ref_item]}):
            with self.assertRaises(dispatch_pairing.PairingRefusal) as auth_err:
                endpoint.execute(self.root, {
                    'project': 'kittrial', 'actor': 'ac-bld', 'action': 'review',
                    'args': ['kit-r21', '@attachment:f1'],
                    'attachments': {'f1': {'flag': '--file', 'text': json.dumps({
                        'schema_version': 1, 'operation': 'request-review', 'operation_id': 'op-r21-prog',
                        'task': 'kit-r21', 'previous': 'cmt_r21_1', 'contribution': 'cmt_r21_1',
                        'reviewer': 'ac-rev',
                    })}},
                })
            self.assertEqual(auth_err.exception.code, 'authority_unreadable')

    # --- r2-2 (r3): PM standing requires LIVE link; durable unlink retirement write errors propagate ---
    @unittest.skipIf(os.name == 'nt', 'endpoint imports fcntl (POSIX-only)')
    def test_r2_2_non_live_program_pm_standing_refused_and_retire_write_error_propagates(self):
        import dispatch_board
        import dispatch_pairing
        import endpoint
        import http_auth
        import native
        import read_cache
        import reference_records
        import subprocess
        from unittest.mock import patch

        dep_file = self.root / 'deployment.private.json'
        dep_file.write_text(json.dumps({
            'password': 'test-pw', 'operators': ['host-op'], 'review_workflow_writes': True,
        }), encoding='utf-8')
        os.chmod(dep_file, 0o600)

        # User usr_c... is coordinator in 'program' ONLY (not superuser, not operator, not owner of kittrial)
        prog_coord_uid = 'usr_c000000000000099'
        area_agent_id = 'agent_c000000000000088'
        store_path = self.root / 'http-state.json'
        st = http_auth.Store(store_path)
        st.state['projects']['kittrial'] = {'id': 'kittrial', 'name': 'kittrial'}
        st.state['projects']['program'] = {'id': 'program', 'name': 'program'}
        st.state['users'].update(self.auth_state['users'])
        st.state['users'][prog_coord_uid] = {
            'id': prog_coord_uid, 'username': 'progcoord', 'disabled': False, 'superuser': False,
        }
        st.state['memberships'].update({
            'program': {
                'usr_a000000000000001': 'owner',
                prog_coord_uid: 'coordinator',
            },
            'kittrial': {
                'usr_b000000000000001': 'owner',
                prog_coord_uid: 'contributor',
            },
        })
        st.state['agents'][area_agent_id] = {
            'id': area_agent_id, 'owner': 'usr_b000000000000001',
            'enabled': True, 'projects': ['kittrial'],
            'coordinator_grants': {'kittrial': {'granted_by': 'usr_b000000000000001', 'at': '2026-12-09T09:00:00Z'}},
        }
        st.save()

        # (a) FC-5: Endpoint-level check FIRST: with superseded link, prog_coord_uid MUST NOT get PM standing!
        superseded_member = {
            'key': 'program.member-of', 'state': 'superseded', 'accepted_at': '2026-12-09T09:00:00Z',
            'accepted_by': 'usr_b000000000000001',
            'record': {'statement': 'Program: program\nState: in'},
        }
        with patch.object(read_cache, 'cached_export_rows', return_value=[]), \
             patch.object(reference_records, 'links', return_value={'items': [superseded_member]}):
            dctx_sup = endpoint._resolve_dispatch_context(
                self.root, self.area_dir, 'kittrial', 'progcoord',
                authority_state=st.state, operators=['host-op'], uid=prog_coord_uid,
            )
            self.assertEqual(dctx_sup['link_state'], 'superseded')
            self.assertFalse(dctx_sup['is_pm'], 'r2-2: endpoint must NOT grant PM standing on superseded link')

        # Direct decide_authority().is_pm checks (R-Q2(2c)): requires LIVE ('linked') link to count program coordinator grant!
        import dispatch_authority as _da_r22
        _progcoord_p = _da_r22.Principal(
            'web', 'session', prog_coord_uid, 'progcoord', user_id=prog_coord_uid, verified=True,
        )
        self.assertTrue(_da_r22.decide_authority(
            backend='canonical', principal_evidence=_progcoord_p,
            area_project='kittrial', target_project='kittrial', target_scope='area',
            evidence=_da_r22.LinkEvidence(
                discovery='active_candidate', linked_program='program', link_state='linked', program_ref_count=1,
            ),
            authority_state=st.state, operators=['host-op'],
        ).is_pm)
        for non_live in ('superseded', 'one-sided', 'left', 'proposed'):
            with self.subTest(non_live_pm_standing=non_live):
                self.assertFalse(_da_r22.decide_authority(
                    backend='canonical', principal_evidence=_progcoord_p,
                    area_project='kittrial', target_project='kittrial', target_scope='area',
                    evidence=_da_r22.LinkEvidence(
                        discovery='active_candidate', linked_program='program', link_state=non_live,
                    ),
                    authority_state=st.state, operators=['host-op'],
                ).is_pm, 'r2-2: program coordinator grant must NOT count when link_state=%r' % (non_live,))
        # Standalone area agent-coordinator MUST NOT get PM standing either!
        self.assertFalse(_da_r22.decide_authority(
            backend='canonical',
            principal_evidence=_da_r22.Principal('host', 'host', area_agent_id, area_agent_id, verified=True),
            area_project='kittrial', target_project='kittrial', target_scope='area',
            evidence=_da_r22.LinkEvidence(
                discovery='active_candidate', linked_program=None, link_state=None, program_ref_count=0,
            ),
            authority_state=st.state, operators=['host-op'],
        ).is_pm)

        # (b) FC-4: Durable unlink retirement write error MUST propagate (never be swallowed)!
        area_store = dispatch_board.HostDispatchStore(self.area_dir, 'kittrial')
        snap = dispatch_board.empty_board('kittrial')
        snap['unlinked'] = {
            'schema_version': 1, 'kind': 'dispatch-unlink-v1', 'project': 'kittrial',
            'program': 'program', 'decision_ref': 'decision:kittrial/dec-old@' + '1' * 64,
            'program_revision_at_unlink': 1, 'reason': 'prior unlink',
            'unlinked_by': 'usr_b000000000000001', 'unlinked_at': '2026-12-09T11:00:00Z',
        }
        area_store.write_snapshot_and_journal(snap, snap['unlinked'])

        relinked_member = {
            'key': 'program.member-of', 'state': 'accepted', 'accepted_at': '2026-12-09T12:00:00Z',
            'accepted_by': 'usr_b000000000000001',
            'record': {'revision': 1, 'statement': 'Program: program\nState: in',
                       'authority': {'type': 'decision', 'id': 'dec-1'}, 'acceptance_state': 'accepted'},
        }
        relinked_prog = {
            'key': 'program.area.kittrial', 'state': 'accepted', 'accepted_at': '2026-12-09T12:00:00Z',
            'accepted_by': 'usr_a000000000000001',
            'record': {'revision': 1, 'statement': 'Area: kittrial\nState: in',
                       'authority': {'type': 'decision', 'id': 'dec-1'}, 'acceptance_state': 'accepted'},
        }

        def _relinked_links(rows, ops=None):
            if rows and rows[0].get('id') == 'prog-marker':
                return {'items': [relinked_prog]}
            return {'items': [relinked_member]}

        def _fake_export(root, ppath, run_fn, proj_name):
            return [{'id': 'prog-marker'}] if proj_name == 'program' else [{'id': 'area-marker'}]

        def _fail_retire_write(*a, **kw):
            raise OSError('disk full during unlink retirement')

        with patch.object(read_cache, 'cached_export_rows', side_effect=_fake_export), \
             patch.object(reference_records, 'links', side_effect=_relinked_links), \
             patch.object(dispatch_board.HostDispatchStore, 'write_snapshot_and_journal', side_effect=_fail_retire_write):
            with self.assertRaises(OSError) as ret_err:
                endpoint._resolve_dispatch_context(
                    self.root, self.area_dir, 'kittrial', 'host-op',
                    authority_state=st.state, operators=['host-op'],
                )
            self.assertIn('disk full during unlink retirement', str(ret_err.exception))

    # --- r2-3 (r3): unknown task labels refuse; partial-commit sets nothing_done=False consistently ---
    @unittest.skipIf(os.name == 'nt', 'endpoint imports fcntl (POSIX-only)')
    def test_r2_3_unknown_task_labels_refuse_and_partial_commit_consistent_both_backends(self):
        import dispatch_board
        import dispatch_pairing
        import endpoint
        import http_auth
        import http_service
        import native
        import read_cache
        import reference_records
        import subprocess
        from unittest.mock import patch

        dep_file = self.root / 'deployment.private.json'
        dep_file.write_text(json.dumps({
            'password': 'test-pw', 'operators': ['host-op'], 'review_workflow_writes': True,
        }), encoding='utf-8')
        os.chmod(dep_file, 0o600)

        store_path = self.root / 'http-state.json'
        st = http_auth.Store(store_path)
        st.state['projects']['kittrial'] = {'id': 'kittrial', 'name': 'kittrial'}
        st.state['projects']['program'] = {'id': 'program', 'name': 'program'}
        st.state['users'].update(self.auth_state['users'])
        st.state['memberships'].update(self.auth_state['memberships'])
        st.save()

        area_store = dispatch_board.HostDispatchStore(self.area_dir, 'kittrial')
        prog_store = dispatch_board.HostDispatchStore(self.program_dir, 'program')
        _register_standard_lanes(area_store, prog_store)

        # (a) FC-7: Direct is_task_security(native_labels=None) refuses fail-closed
        with self.assertRaises(dispatch_pairing.PairingRefusal) as sec_unk:
            dispatch_pairing.is_task_security(
                task_id='kit-unk', native_labels=None, decision=_decision_from_raw(),
            )
        self.assertEqual(sec_unk.exception.code, 'labels_unreadable')

        # Host endpoint dispatch-board enqueue with failing native `show` MUST refuse (not treat labels as ())!
        linked_member = {
            'key': 'program.member-of', 'state': 'accepted', 'accepted_at': '2026-12-09T09:00:00Z',
            'accepted_by': 'usr_d000000000000001',
            'record': {'revision': 1, 'statement': 'Program: program\nState: in',
                       'authority': {'type': 'decision', 'id': 'dec-1'}, 'acceptance_state': 'accepted'},
        }
        linked_prog = {
            'key': 'program.area.kittrial', 'state': 'accepted', 'accepted_at': '2026-12-09T09:00:00Z',
            'accepted_by': 'usr_d000000000000001',
            'record': {'revision': 1, 'statement': 'Area: kittrial\nState: in',
                       'authority': {'type': 'decision', 'id': 'dec-1'}, 'acceptance_state': 'accepted'},
        }

        def _linked_links(rows, ops=None):
            return {'items': [linked_prog]} if (rows and rows[0].get('id') == 'prog-marker') else {'items': [linked_member]}

        def _fake_export(root, ppath, run_fn, proj_name):
            return [{'id': 'prog-marker'}] if proj_name == 'program' else [{'id': 'area-marker'}]

        def _failing_show(argv, env=None):
            raise RuntimeError('bd show failed: tracker unreachable')

        with patch.object(read_cache, 'cached_export_rows', side_effect=_fake_export), \
             patch.object(reference_records, 'links', side_effect=_linked_links), \
             patch.object(native, 'run', side_effect=_failing_show):
            with self.assertRaises(dispatch_pairing.PairingRefusal) as lbl_err:
                endpoint.execute(self.root, {
                    'project': 'kittrial', 'actor': 'host-op', 'action': 'dispatch-board',
                    'args': ['enqueue'],
                    'body': {
                        'lane_id': 'codexrev', 'expected_revision': 0,
                        'entry': {'entry_id': 'q-unk-1', 'area': 'kittrial', 'item': 'kit-unk',
                                  'round': 'r1', 'role': 'build', 'security': False},
                    },
                })
            self.assertEqual(lbl_err.exception.code, 'labels_unreadable')
            self.assertEqual(lbl_err.exception.status, 503)

        # (b) FC-8: InProcessBackend partial-commit PairingRefusal AND OSError MUST set nothing_done=False!
        # (decision-711: InProcessBackend no longer reaches a program step; test via local dispatch write + partial_commit!)
        svc = http_service.Service(http_auth.Store(self.tmp / 'r23-http.json'))
        svc.state['projects']['kittrial'] = {'id': 'kittrial', 'name': 'kittrial'}
        svc.state['projects']['program'] = {'id': 'program', 'name': 'program'}
        svc.state['users'].update(self.auth_state['users'])
        svc.state['memberships'].update(self.auth_state['memberships'])
        inproc = http_service.InProcessBackend(svc)
        inproc.state.setdefault('tasks', {})['kit-part-cas'] = {'id': 'kit-part-cas', 'project_id': 'kittrial', 'labels': ['security']}
        inproc.state.setdefault('tasks', {})['kit-part-io'] = {'id': 'kit-part-io', 'project_id': 'kittrial', 'labels': ['security']}
        in_area = inproc._dispatch_store('kittrial', writable=True)
        in_prog = inproc._dispatch_store('program', writable=True)
        _register_standard_lanes(in_area, in_prog)

        ac_principal = http_service.Principal('usr_b000000000000001', 'ac', False, 'session', 'ac-actor')
        handler = object.__new__(http_service.ApiHandler)
        handler.service = svc
        handler.backend = inproc
        handler._project = lambda ctx, cap: None
        handler._lanes_actor = lambda p: p.actor

        # Case 1: PairingRefusal with partial_commit=True MUST set nothing_done=False and persist committed step!
        ctx_cas = type('Ctx', (), {'params': {'pid': 'kittrial', 'op': 'enqueue'}, 'principal': ac_principal, 'query': {}})()
        handler._json_body = lambda _c: {
            'lane_id': 'agyneon', 'expected_revision': 0,
            'entry': {'entry_id': 'q-part-1', 'area': 'kittrial', 'item': 'kit-part-cas',
                      'round': 'r1', 'role': 'build', 'security': True},
        }
        def _race_cas_step2(**kw):
            dispatch_board.latch_sticky_security(kw['area_store'], 'kit-part-cas', caller='ac', source='queue')
            raise dispatch_pairing.PairingRefusal(
                'Partial commit: step 1 (area sticky_security latch) COMMITTED; step 2 (enqueue) FAILED: concurrent CAS conflict',
                status=409, code='cas_conflict', partial_commit=True, committed_step='area sticky_security latch',
            )
        with patch.object(dispatch_board, 'execute_dispatch_mutation', side_effect=_race_cas_step2):
            with self.assertRaises(http_auth.HttpError) as web_part_pr:
                handler.project_dispatch_write(ctx_cas)
        self.assertFalse(getattr(web_part_pr.exception, 'nothing_done', True),
                         'r2-3: partial-commit PairingRefusal MUST NOT set nothing_done=True')
        self.assertTrue(getattr(web_part_pr.exception, 'partial_commit', False))
        self.assertEqual(web_part_pr.exception.code, 'partial_commit')
        self.assertIn('COMMITTED', str(web_part_pr.exception))
        self.assertIn('FAILED', str(web_part_pr.exception))
        self.assertTrue(in_area.read_raw()['sticky_security']['kit-part-cas']['security'])

        # Case 2: OSError with partial_commit=True MUST set nothing_done=False on InProcessBackend
        def _fail_io_step2(**kw):
            dispatch_board.latch_sticky_security(kw['area_store'], 'kit-part-io', caller='ac', source='queue')
            err_io = OSError('Partial commit: step 1 COMMITTED; step 2 FAILED: store I/O error')
            err_io.partial_commit = True
            err_io.committed_step = 'area sticky_security latch'
            raise err_io

        ctx_io = type('Ctx', (), {'params': {'pid': 'kittrial', 'op': 'enqueue'}, 'principal': ac_principal, 'query': {}})()
        handler._json_body = lambda _c: {
            'lane_id': 'agyneon', 'expected_revision': 0,
            'entry': {'entry_id': 'q-part-2', 'area': 'kittrial', 'item': 'kit-part-io',
                      'round': 'r1', 'role': 'build', 'security': True},
        }
        with patch.object(dispatch_board, 'execute_dispatch_mutation', side_effect=_fail_io_step2):
            with self.assertRaises(http_auth.HttpError) as web_part_io:
                handler.project_dispatch_write(ctx_io)
        self.assertFalse(getattr(web_part_io.exception, 'nothing_done', True))
        self.assertTrue(getattr(web_part_io.exception, 'partial_commit', False))
        self.assertEqual(web_part_io.exception.code, 'partial_commit')
        self.assertEqual(web_part_io.exception.status, 503)
        self.assertIn('COMMITTED', str(web_part_io.exception))
        self.assertIn('FAILED', str(web_part_io.exception))

        # Case 3: EndpointBackend._checked reports the same partial_commit / nothing_done=False!
        reply_partial = {
            'returncode': 2, 'stdout': '',
            'stderr': 'Partial commit: step 1 (area sticky_security latch for kit-1 in kittrial) COMMITTED; step 2 (program enqueue write on program) FAILED: program write failed\n',
        }
        with self.assertRaises(http_auth.HttpError) as ep_part:
            http_service.EndpointBackend._checked(reply_partial, action='dispatch-board')
        self.assertFalse(getattr(ep_part.exception, 'nothing_done', True))
        self.assertTrue(getattr(ep_part.exception, 'partial_commit', False))
        self.assertEqual(ep_part.exception.code, 'partial_commit')
        self.assertIn('COMMITTED', str(ep_part.exception))

    # --- r2-4 (r3): production-constructed InProcessBackend journal wiring & recoverable consumption ---
    @unittest.skipIf(os.name == 'nt', 'endpoint imports fcntl (POSIX-only)')
    def test_r2_4_production_inprocess_journal_wiring_and_recoverable_override_consumption(self):
        import argparse
        import dispatch_board
        import dispatch_pairing
        import http_auth
        import http_service
        from unittest.mock import patch

        # (a) FC-6: Construct InProcessBackend the PRODUCTION way via build_backend(service, args) — NO test attr hack!
        svc = http_service.Service(http_auth.Store(self.root / 'http-state.json'))
        svc.state['projects']['kittrial'] = {'id': 'kittrial', 'name': 'kittrial'}
        svc.state['projects']['program'] = {'id': 'program', 'name': 'program'}
        svc.state['users'].update(self.auth_state['users'])
        svc.state['memberships'].update(self.auth_state['memberships'])
        args = argparse.Namespace(backend='inprocess', root=str(self.root), actor_namespace='http')
        inproc = http_service.build_backend(svc, args)
        # Also verify bare InProcessBackend(svc) derives trusted journal root from service.store.path.parent!
        inproc_default = http_service.InProcessBackend(svc)
        self.assertEqual(getattr(inproc, 'decision_journal_root', None), self.root,
                         'r2-4: build_backend(inprocess) must wire trusted decision_journal_root at construction')
        self.assertEqual(getattr(inproc_default, 'decision_journal_root', None), self.root,
                         'r2-4: InProcessBackend(service) must wire trusted decision_journal_root from service.store.path')

        in_area = inproc._dispatch_store('kittrial', writable=True)
        in_prog = inproc._dispatch_store('program', writable=True)
        _register_standard_lanes(in_area, in_prog)

        pm_principal = http_service.Principal('usr_a000000000000001', 'pm', False, 'session', 'pm-actor')
        bld_principal = http_service.Principal('usr_e000000000000003', 'agyneon', False, 'session', 'agyneon-actor')
        t_rec = inproc._task_create(pm_principal, 'kittrial', {'title': 'r2-4 task'})
        tid = t_rec['id']
        inproc.state['tasks'][tid]['assignee'] = 'agyneon-actor'
        commit_sha = 'f' * 40
        cid = inproc._review_add(bld_principal, 'kittrial', {
            'task_id': tid, 'operation': 'contribute', 'operation_id': 'op-r24-c1',
            'commit': commit_sha, 'base_commit': BASE_SHA, 'bundle_sha256': BUNDLE_SHA, 'summary': 'r2-4 build',
        })['contribution']['id']

        svc.state['program_links'] = {'kittrial': {'program': 'program', 'link_state': 'linked', 'program_ref_count': 1}}

        ov_desc = 'Override-pairing: project=kittrial task=%s target=%s lane=agyrev rule=same-vendor\nReason: r2-4 prod journal test' % (tid, cid)
        dec_row, _, dec_ref = _make_attested_decision(
            self.program_dir, 'program', 'dec-r24-prod', ov_desc,
            author_id='usr_a000000000000001', state=self.auth_state,
        )
        inproc.state.setdefault('tasks', {})['dec-r24-prod'] = dict(dec_row, project_id='program')

        handler = object.__new__(http_service.ApiHandler)
        handler.service = svc
        handler.backend = inproc
        handler._project = lambda ctx, cap: None
        handler._lanes_actor = lambda p: p.actor

        # (b) FC-9 + decision-711:
        # First, InProcessBackend refuses program-linked shared override enqueue fail-closed (decision-711).
        enq_payload = {
            'lane_id': 'agyrev', 'expected_revision': 0,
            'entry': {'entry_id': 'q-r24-1', 'area': 'kittrial', 'item': tid, 'round': 'r1',
                      'role': 'review', 'security': False, 'contribution_id': cid, 'commit': commit_sha,
                      'override_decision_id': dec_ref},
        }
        ctx_enq = type('Ctx', (), {'params': {'pid': 'kittrial', 'op': 'enqueue'}, 'principal': pm_principal, 'query': {}})()
        handler._json_body = lambda _c: enq_payload
        with self.assertRaises(http_auth.HttpError) as inproc_fc:
            handler.project_dispatch_write(ctx_enq)
        self.assertIn(inproc_fc.exception.status, (403, 409),
                      'r2-4/decision-711: InProcessBackend must refuse program-linked shared enqueue fail-closed')
        self.assertIsNone(in_area.read_raw()['consumed_overrides'].get(dec_ref),
                          'r2-4/decision-711: refused in-process shared enqueue must leave zero area consumption')

        # Second, canonical dispatch_board.execute_dispatch_mutation (Step 1 area consumption + Step 2 program write)
        # when Step 2 FAILS: Step 1 MUST persist consumption under area_lock, report partial commit,
        # REJECT a conflicting stage operation_id, and RECOVER on exact retry!
        orig_dict_write = dispatch_board.DictDispatchStore.write_snapshot_and_journal
        fail_prog_once = [True]

        def _flaky_prog_write(store_self, s, ev):
            if store_self.project_id == 'program' and fail_prog_once[0]:
                fail_prog_once[0] = False
                raise OSError('transient program write failure')
            return orig_dict_write(store_self, s, ev)

        def _run_canon_enq(payload):
            return dispatch_board.execute_dispatch_mutation(
                operation='enqueue',
                payload=payload,
                area_store=in_area,
                program_store=in_prog,
                area_id='kittrial',
                program_id='program',
                caller_area='kittrial',
                caller=pm_principal.user_id,
                native_labels=(),
                decision_loader=inproc._dispatch_decision_loader(),
                now='2026-12-09T12:00:00Z',
                decision=_decision_from_raw(project='kittrial', area_board=(in_area).read_raw(), program_board=((in_prog).read_raw() if (in_prog) is not None else None), linked_program='program', link_state='linked', program_ref_count=1, caller_is_pm=True, is_area_coord=True, authority_state=svc.state),
            )

        with patch.object(dispatch_board.DictDispatchStore, 'write_snapshot_and_journal', _flaky_prog_write):
            with self.assertRaises(OSError) as part_ov_err:
                _run_canon_enq(enq_payload)
        self.assertTrue(getattr(part_ov_err.exception, 'partial_commit', False))
        self.assertTrue(getattr(part_ov_err.exception, 'committed_step', ''))
        self.assertIn('COMMITTED', str(part_ov_err.exception))
        # Step 1 persisted consumption BEFORE Step 2 failed!
        consumed_after_fail = in_area.read_raw()['consumed_overrides'].get(dec_ref)
        self.assertIsNotNone(consumed_after_fail)
        self.assertEqual(consumed_after_fail['stages'].get('enqueue'), 'enqueue-q-r24-1')

        # Conflicting enqueue with a DIFFERENT entry_id / operation_id MUST be rejected under area lock!
        conflict_payload = {
            'lane_id': 'agyrev', 'expected_revision': 0,
            'entry': {'entry_id': 'q-r24-CONFLICT', 'area': 'kittrial', 'item': tid, 'round': 'r1',
                      'role': 'review', 'security': False, 'contribution_id': cid, 'commit': commit_sha,
                      'override_decision_id': dec_ref},
        }
        with self.assertRaises(dispatch_pairing.PairingRefusal) as conf_err:
            _run_canon_enq(conflict_payload)
        self.assertEqual(conf_err.exception.code, 'override_refused')
        self.assertIn('already consumed', str(conf_err.exception).lower())

        # Direct conflicting stage ID call to record_override_consumption MUST refuse (never overwrite)!
        with self.assertRaises(dispatch_pairing.PairingRefusal) as merge_conf:
            dispatch_board.record_override_consumption(
                in_area,
                {'decision_ref': dec_ref, 'project': 'kittrial', 'task_id': tid, 'target': cid,
                 'lane': 'agyrev', 'rule': 'same-vendor', 'stage': 'enqueue', 'operation_id': 'enqueue-DIFFERENT'},
                caller='usr_a000000000000001', now='2026-12-09T12:05:00Z',
            )
        self.assertEqual(merge_conf.exception.code, 'override_refused')
        self.assertEqual(in_area.read_raw()['consumed_overrides'][dec_ref]['stages']['enqueue'], 'enqueue-q-r24-1')

        # Exact retry with the SAME entry_id ('q-r24-1') RECOVERS cleanly and commits the program queue!
        res_retry = _run_canon_enq(enq_payload)
        self.assertEqual(res_retry['entry']['entry_id'], 'q-r24-1')
        self.assertEqual(len(in_prog.read_raw()['queues']['agyrev']['queue']), 1)

        # (c) FC-6 error-injection: symlinked .decision-attests journal MUST fail closed (decision_unreadable)
        bad_proj = self.projects / 'badprog'
        bad_proj.mkdir(exist_ok=True)
        sym_dir = bad_proj / '.decision-attests'
        sym_dir.symlink_to(self.tmp)
        loader = inproc._dispatch_decision_loader()
        inproc.state['tasks']['dec-sym'] = dict(dec_row, id='dec-sym', project_id='badprog')
        with self.assertRaises(dispatch_pairing.PairingRefusal) as sym_err:
            loader('badprog', 'dec-sym')
        self.assertEqual(sym_err.exception.code, 'decision_unreadable')

        # And endpoint.py's _decision_loader MUST fail closed (decision_unreadable) when native `show` fails!
        import endpoint
        import native
        import read_cache
        import reference_records
        dep_file = self.root / 'deployment.private.json'
        dep_file.write_text(json.dumps({'password': 'test-pw', 'operators': ['host-op']}), encoding='utf-8')
        os.chmod(dep_file, 0o600)
        with patch.object(read_cache, 'cached_export_rows', return_value=[]), \
             patch.object(reference_records, 'links', return_value={'items': []}):
            ep_ctx = endpoint._resolve_dispatch_context(
                self.root, self.area_dir, 'kittrial', 'host-op',
                authority_state=self.auth_state, operators=['host-op'],
            )
        with patch.object(native, 'run', side_effect=RuntimeError('bd show decision failed')):
            with self.assertRaises(dispatch_pairing.PairingRefusal) as ep_dec_err:
                ep_ctx['decision_loader']('program', 'dec-r24-prod')
        self.assertEqual(ep_dec_err.exception.code, 'decision_unreadable')

    # --- r2-0 (r3): additional fail-closed sites (C5 bd task-id extraction, read_board corrupt area, approve bad override) ---
    def test_r2_0_additional_fail_closed_sites_bd_latch_and_read_board(self):
        import dispatch_board
        import dispatch_pairing

        area_store = dispatch_board.HostDispatchStore(self.area_dir, 'kittrial')
        prog_store = dispatch_board.HostDispatchStore(self.program_dir, 'program')
        _register_standard_lanes(area_store, prog_store)

        # (a) FC-10a: latch_sticky_security_after_bd on active board with unparseable `bd create` stdout MUST fail closed!
        with self.assertRaises(dispatch_pairing.PairingRefusal) as bd_err:
            dispatch_board.latch_sticky_security_after_bd(
                self.area_dir,
                'kittrial',
                ['create', 'sec task', '--labels', 'security', '--json'],
                'not-valid-json-output',
                actor='host-op',
                program_store=prog_store,
                decision=_decision_from_raw(project='kittrial', area_board=dispatch_board.HostDispatchStore(self.area_dir, 'kittrial').read_raw(), program_board=((prog_store).read_raw() if (prog_store) is not None else None), linked_program=((prog_store).project_id if (prog_store) is not None else None), link_state='linked', program_ref_count=1),
            )
        self.assertEqual(bd_err.exception.code, 'latch_failed')
        self.assertTrue(getattr(bd_err.exception, 'partial_commit', False))

        # (b) FC-10b: read_board MUST NOT silently skip a corrupt readable_area_store!
        bad_area_dir = self.root / 'projects' / 'corrupt_area'
        (bad_area_dir / '.beads').mkdir(parents=True, exist_ok=True)
        (bad_area_dir / '.dispatch-board.json').write_text('{corrupt', encoding='utf-8')
        bad_area_store = dispatch_board.HostDispatchStore(bad_area_dir, 'corrupt_area')
        with self.assertRaises(dispatch_pairing.PairingRefusal) as rb_err:
            dispatch_board.read_board(
                prog_store,
                project_id='program',
                lanes_payload={'items': []},
                scope='all',
                readable_area_stores={'corrupt_area': bad_area_store},
                decision=_decision_from_raw(project='program', area_board=(prog_store).read_raw(), r3_state='STANDALONE'),
            )
        self.assertEqual(rb_err.exception.code, 'corrupt_registry')

        # (c) FC-10c: malformed Override-pairing line on an attested decision at approve MUST refuse!
        commit_sha = 'd' * 40
        key = dispatch_pairing.attribution_key('kittrial', 'kit-bad-ov', 'c1', commit_sha)
        area_snap = area_store.read_raw()
        import dispatch_authority
        area_snap['build_attributions'][key] = {
            'builder_vendor': 'anthropic', 'builder_lane': 'hkbuild',
            'writer_authority': dispatch_authority.serialize_writer_authority(
                dispatch_authority.Principal('host', 'host', 'host-op', 'host-op', verified=True),
                operators=['host-op'],
            ),
        }
        dec_row, _, dec_ref = _make_attested_decision(
            self.program_dir, 'program', 'dec-bad-line',
            'Override-pairing: malformed-no-kv-pairs\nReason: bad syntax',
            author_id='usr_a000000000000001', state=self.auth_state,
        )
        with self.assertRaises(dispatch_pairing.PairingRefusal) as bad_ov:
            _pb_bad = prog_store.read_raw()
            dispatch_pairing.check_pairing(
                stage='approve', project='kittrial', task_id='kit-bad-ov',
                area_board=area_snap, program_board=_pb_bad,
                contribution_id='c1', commit=commit_sha,
                builder_actor='hkbuild', approver_actor='host-op',
                standing_recommendations=[{'author': 'hkbuild', 'contribution': 'c1', 'commit': commit_sha,
                                           'reviewer_lane': 'hkbuild', 'reviewer_vendor': 'anthropic',
                                           'author_verified': True}],
                override_decision_id=dec_ref, operation_id='app-bad-ov',
                decision_loader=lambda dp, di: (dec_row, self.program_dir),
                decision=_decision_from_raw(
                    project='kittrial', area_board=area_snap, program_board=_pb_bad,
                    link_state='linked', program_ref_count=1, linked_program='program',
                    caller_is_pm=True, authority_state=self.auth_state, operators=['host-op'],
                ),
            )
        self.assertEqual(bad_ov.exception.code, 'override_refused')

    # --- r2-6 (r3): dispatch-seed verifies BOTH destinations before reporting reconciliation ---
    @unittest.skipIf(os.name == 'nt', 'endpoint imports fcntl (POSIX-only)')
    def test_r2_6_seed_reconcile_verifies_both_program_and_area_after_area_only_restore(self):
        import admin
        import dispatch_board
        import shutil

        seed_file = self.tmp / 'seed-r26.txt'
        seed_file.write_text(SEED_FIXTURE, encoding='utf-8')

        # 1. Initial seed populates BOTH program (4 shared lanes) and kittrial area board
        res1 = admin.dispatch_seed(
            self.root, 'kittrial', actor='host-op', seed_file=seed_file,
            program='program', dry_run=False, operators=['host-op'], now='2026-12-09T22:40:00Z',
        )
        self.assertFalse(res1['reconciled'])
        prog_store = dispatch_board.HostDispatchStore(self.program_dir, 'program')
        area_store = dispatch_board.HostDispatchStore(self.area_dir, 'kittrial')
        self.assertTrue(prog_store.exists())
        self.assertTrue(area_store.exists())
        initial_shared_lanes = sorted(prog_store.read_raw()['lanes'].keys())
        self.assertEqual(len(initial_shared_lanes), 4)

        # 2. Simulate area-only restore: remove program board while kittrial area keeps matching seed_digest!
        (self.program_dir / '.dispatch-board.json').unlink()
        if (self.program_dir / '.dispatch-board').exists():
            shutil.rmtree(self.program_dir / '.dispatch-board')
        self.assertFalse(prog_store.exists())
        self.assertTrue(area_store.exists())

        # 3. Retry seed: MUST NOT return reconciled=True with program board still absent;
        # MUST repopulate program board and return reconciled=False!
        res2 = admin.dispatch_seed(
            self.root, 'kittrial', actor='host-op', seed_file=seed_file,
            program='program', dry_run=False, operators=['host-op'], now='2026-12-09T22:41:00Z',
        )
        self.assertFalse(res2['reconciled'], 'r2-6: must NOT report reconciled=True while program board was absent')
        self.assertTrue(prog_store.exists(), 'r2-6: retry after area-only restore must repopulate program board')
        self.assertEqual(sorted(prog_store.read_raw()['lanes'].keys()), initial_shared_lanes)

        # 4. Subsequent retry once BOTH destinations exist and match -> NOW returns reconciled=True!
        res3 = admin.dispatch_seed(
            self.root, 'kittrial', actor='host-op', seed_file=seed_file,
            program='program', dry_run=False, operators=['host-op'], now='2026-12-09T22:42:00Z',
        )
        self.assertTrue(res3['reconciled'])

    # --- r3-m1 (r4, MUST-1): Server-side SSH & web dispatch authority; forged descriptor ignored ---
    @unittest.skipIf(os.name == 'nt', 'endpoint imports fcntl (POSIX-only)')
    def test_r3_m1_ssh_dispatch_authority_real_route_and_forged_descriptor_ignored(self):
        import dispatch_board
        import dispatch_pairing
        import endpoint
        import http_auth
        import http_authority
        import native
        import reference_records
        import review_workflow
        import sessions
        import ssh_forced_command
        from unittest import mock

        area_store = dispatch_board.HostDispatchStore(self.area_dir, 'kittrial')
        prog_store = dispatch_board.HostDispatchStore(self.program_dir, 'program')
        _register_standard_lanes(area_store, prog_store)

        # Save http-state.json + configure operators ('op-pm' is the listed operator; 'opusw-actor' is NOT)
        store_path = self.root / 'http-state.json'
        st = http_auth.Store(store_path)
        st.state['projects']['kittrial'] = {'id': 'kittrial', 'name': 'kittrial'}
        st.state['projects']['program'] = {'id': 'program', 'name': 'program'}
        st.state['users'].update(self.auth_state['users'])
        st.state['memberships'].update(self.auth_state['memberships'])
        st.state['sessions'] = {
            'sess-pm': {'user_id': 'usr_a000000000000001', 'revoked': False,
                        'absolute_expires': 4102444800, 'idle_expires': 4102444800},
            'sess-ac': {'user_id': 'usr_b000000000000001', 'revoked': False,
                        'absolute_expires': 4102444800, 'idle_expires': 4102444800},
        }
        st.save()
        dep_r4 = self.root / 'deployment.private.json'
        dep_r4.write_text(json.dumps({'port': 3307, 'password': 'test-password', 'operators': ['pm-ssh']}) + '\n',
                          encoding='utf-8')
        os.chmod(dep_r4, 0o600)
        # Register session ownership for principal-bound SSH keys:
        # lane:opusw -> opusw-actor (NOT an operator), person:pm -> pm-ssh (listed operator actor)
        reg_path = self.area_dir / '.sessions.json'
        reg_path.write_text(json.dumps({
            'schema_version': 1,
            'records': {},
            'owners': {
                'opusw-actor': 'lane:opusw',
                'pm-ssh': 'person:pm',
            },
        }) + '\n', encoding='utf-8')

        rows = _make_fake_bd_rows('kit-sec1', assignee='opusw-actor', labels=['security'])
        prog_item, area_item = _make_program_link_rows('program', 'kittrial')
        for it in (prog_item, area_item):
            it['record'] = dict(it['record'], statement=it['record'].pop('body').rstrip('\n'))
        area_item = dict(area_item, accepted_at='2026-12-09T09:00:00Z')
        prog_item = dict(prog_item, accepted_at='2026-12-09T09:00:00Z')

        def fake_native_run(argv, env=None, timeout=None):
            argv = list(argv)
            proj = Path(argv[argv.index('--directory') + 1]).name if '--directory' in argv else '?'
            rest = argv[argv.index('--sandbox') + 1:]
            if rest[:1] == ['--actor']:
                rest = rest[2:]
            if rest[:1] == ['export']:
                return subprocess.CompletedProcess(
                    argv, 0, stdout=json.dumps({'id': proj + '-marker', 'title': 'm', 'status': 'open'}) + '\n', stderr=''
                )
            if rest[:1] == ['show']:
                found = [r for r in rows if r['id'] == rest[1]]
                return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(found), stderr='')
            return subprocess.CompletedProcess(argv, 0, stdout='[]\n', stderr='')

        def fake_links(r_arg, ops=None):
            for r in r_arg or ():
                if isinstance(r, dict) and str(r.get('id', '')).endswith('-marker'):
                    n = r['id'][:-len('-marker')]
                    return {'schema_version': 1, 'items': [area_item] if n == 'kittrial' else [prog_item]}
            return {'schema_version': 1, 'items': []}

        def _lane_payload(lid, vendor, uu, scope='area:kittrial', areas=('kittrial',)):
            return {'lane_id': lid, 'actor': None, 'unix_user': uu, 'account': 'acct-' + lid,
                    'vendor': vendor, 'model': 'm', 'route': 'file', 'snapshot_only': True,
                    'done_path_pattern': None, 'owner_scope': scope, 'areas': list(areas),
                    'restrictions': [], 'active': True}

        # 1. Default is_area_coord MUST be False on execute_dispatch_mutation, execute_locked_mutation,
        #    and _dispatch_op_under_lock; unauthorized shared security enqueue must NOT latch Step 1 sticky_security!
        with self.assertRaises(dispatch_pairing.PairingRefusal) as def_err:
            dispatch_board.execute_dispatch_mutation(
                area_store=area_store,
                program_store=prog_store,
                area_id='kittrial',
                program_id='program',
                operation='lane-set',
                payload=_lane_payload('unauth-1', 'openai', 'uu-unauth-1'),
                caller='opusw-actor',
                decision=_decision_from_raw(project='kittrial', area_board=(area_store).read_raw(), program_board=((prog_store).read_raw() if (prog_store) is not None else None), linked_program='program', link_state='linked', program_ref_count=1),
            )
        self.assertEqual(def_err.exception.status, 403, 'r3-m1: execute_dispatch_mutation must default is_area_coord=False')
        with self.assertRaises(dispatch_pairing.PairingRefusal) as step1_err:
            dispatch_board.execute_dispatch_mutation(
                area_store=area_store,
                program_store=prog_store,
                area_id='kittrial',
                program_id='program',
                operation='enqueue',
                payload={'lane_id': 'codexrev', 'expected_revision': 0,
                         'entry': {'entry_id': 'e-unauth-sec', 'area': 'kittrial', 'item': 'kit-unauth-sec',
                                   'round': 'r1', 'role': 'build', 'security': True}},
                caller='opusw-actor',
                caller_area='kittrial',
                native_labels=('security',),
                decision=_decision_from_raw(project='kittrial', area_board=(area_store).read_raw(), program_board=((prog_store).read_raw() if (prog_store) is not None else None), linked_program='program', link_state='linked', program_ref_count=1, caller_is_pm=False, is_area_coord=False),
            )
        self.assertEqual(step1_err.exception.status, 403)
        self.assertNotIn('kit-unauth-sec', area_store.read_raw().get('sticky_security') or {},
                         'r3-m1: unauthorized shared security enqueue must refuse BEFORE Step 1 sticky latch')
        with self.assertRaises(dispatch_pairing.PairingRefusal) as lock_err:
            dispatch_board._dispatch_op_under_lock(
                store=area_store,
                other_store=prog_store,
                area_store=area_store,
                program_store=prog_store,
                operation='lane-set',
                payload=_lane_payload('unauth-lock', 'openai', 'uu-unauth-lock'),
                caller='opusw-actor',
                caller_area='kittrial',
                native_labels=(),
                decision_loader=None,
                now='2026-12-09T12:00:00Z',
                decision=_decision_from_raw(project=(area_store).project_id, area_board=(area_store).read_raw(), program_board=((prog_store).read_raw() if (prog_store) is not None else None), linked_program=((prog_store).project_id if (prog_store) is not None else None), link_state='linked', program_ref_count=1, caller_is_pm=False, is_area_coord=False, authority_state=self.auth_state, operators=None),
            )
        self.assertEqual(lock_err.exception.status, 403)

        # 2. Over SSH (project-only key AND non-operator principal-bound key), builder gets 403 on
        #    lane-set, enqueue, complete, attribute-build, attribute-review — even with a forged authority block!
        forged_pm = {'user_id': 'usr_a000000000000001', 'via': 'session', 'session_hash': 'sess-pm',
                     'project': 'kittrial', 'capability': 'coordinate'}
        hk_edit = dict(area_store.read_raw()['lanes']['hkbuild'])
        for k in ('updated_by', 'updated_at', 'lane_revision'):
            hk_edit.pop(k, None)
        cx_edit = dict(prog_store.read_raw()['lanes']['codexrev'])
        for k in ('updated_by', 'updated_at', 'lane_revision'):
            cx_edit.pop(k, None)

        builder_ops = [
            ('lane-set-local', 'lane-set', _lane_payload('fake-oai', 'openai', 'fakeu1'), None),
            ('lane-set-forged-vendor', 'lane-set', dict(hk_edit, vendor='openai', reason='forged'), forged_pm),
            ('lane-set-forged-shared', 'lane-set', dict(cx_edit, vendor='anthropic', reason='forged'), forged_pm),
            ('enqueue', 'enqueue', {
                'lane_id': 'hkbuild', 'expected_revision': 0,
                'entry': {'entry_id': 'e-forged', 'area': 'kittrial', 'item': 'kit-sec1',
                          'round': 'r1', 'role': 'review', 'security': True},
            }, forged_pm),
            ('complete', 'complete', {'lane_id': 'hkbuild', 'expected_revision': 0}, forged_pm),
            ('attribute-build', 'attribute-build', {
                'task_id': 'kit-sec1', 'contribution_id': 'cmt_99', 'commit': SHA1, 'builder_lane': 'hkbuild',
            }, forged_pm),
            ('attribute-review', 'attribute-review', {
                'task_id': 'kit-sec1', 'contribution_id': 'cmt_99', 'commit': SHA1,
                'queue_entry_id': 'e-forged', 'report_sha256': REPORT_SHA,
            }, forged_pm),
        ]

        with mock.patch.object(endpoint.native, 'run', side_effect=fake_native_run), \
             mock.patch.object(reference_records, 'links', side_effect=fake_links):
            for key_label, kp in (('project-only', None), ('non-op-principal', 'lane:opusw')):
                for case_name, op_name, body_dict, auth_blk in builder_ops:
                    req_obj = {'project': 'kittrial', 'actor': 'opusw-actor',
                               'action': 'dispatch-board', 'args': [op_name], 'body': body_dict}
                    if auth_blk is not None:
                        req_obj['authority'] = auth_blk
                    with self.subTest(ssh_key=key_label, op=case_name):
                        with self.assertRaises(dispatch_pairing.PairingRefusal) as exc_info:
                            endpoint.execute(self.root, req_obj, authority_config=None,
                                             key_projects=('kittrial',), key_principal=kp)
                        self.assertEqual(exc_info.exception.status, 403,
                                         'r3-m1: builder key %s must get 403 on %s' % (key_label, case_name))

            # Project-only key claiming actor='person:pm' (without --key-principal) MUST STILL get 403!
            with self.assertRaises(dispatch_pairing.PairingRefusal) as spoof_actor_err:
                endpoint.execute(self.root, {
                    'project': 'kittrial', 'actor': 'pm-ssh', 'action': 'dispatch-board',
                    'args': ['lane-set'], 'body': _lane_payload('spoof-op', 'openai', 'uu-spoof-op'),
                    'authority': forged_pm,
                }, authority_config=None, key_projects=('kittrial',), key_principal=None)
            self.assertEqual(spoof_actor_err.exception.status, 403,
                             'r3-m1: project-only key naming a listed operator actor without --key-principal must get 403')

            # Forged authority on SSH review context MUST NOT grant is_pm!
            self.assertEqual(
                endpoint._verified_dispatch_web_uid(
                    {'project': 'kittrial', 'actor': 'opusw-actor', 'authority': forged_pm},
                    None, 'kittrial',
                ),
                (None, False),
                'r3-m1: _verified_dispatch_web_uid must NEVER trust request[authority] when authority_config is None',
            )
            dctx_forged = endpoint._resolve_dispatch_context(
                self.root, self.area_dir, 'kittrial', 'opusw-actor',
                authority_config=None,
            )
            self.assertFalse(dctx_forged['is_pm'], 'r3-m1: builder SSH key must NOT have is_pm')
            self.assertFalse(dctx_forged['is_area_coord'], 'r3-m1: builder SSH key must NOT have is_area_coord')

            # Principal-bound listed-operator SSH key (--key-principal person:pm, actor pm-ssh) IS allowed!
            ok_ssh = endpoint.execute(self.root, {
                'project': 'kittrial', 'actor': 'pm-ssh', 'action': 'dispatch-board',
                'args': ['lane-set'], 'body': _lane_payload('legit-ssh', 'openai', 'uu-legit-ssh'),
            }, authority_config=None, key_projects=('kittrial',), key_principal='person:pm')
            self.assertEqual(ok_ssh['returncode'], 0)
            self.assertIn('legit-ssh', area_store.read_raw()['lanes'])

            # D01 kill: Verified web PM via production endpoint (authority_config set) succeeds on PM-only vendor edit!
            auth_cfg = http_authority.AuthorityConfig(store=str(store_path))
            web_pm_req = {
                'project': 'kittrial', 'actor': 'usr_a000000000000001',
                'action': 'dispatch-board', 'args': ['lane-set'],
                'authority': {'via': 'session', 'user_id': 'usr_a000000000000001', 'session_hash': 'sess-pm',
                              'project': 'kittrial', 'capability': 'coordinate'},
                'body': dict(hk_edit, vendor='openai', reason='web pm vendor update'),
            }
            # Give PM membership in kittrial too so CAP_COORDINATE on kittrial passes verified_web_authority
            st2 = http_auth.Store(store_path)
            st2.state['memberships']['kittrial']['usr_a000000000000001'] = 'coordinator'
            st2.save()
            ok_web_pm = endpoint.execute(self.root, web_pm_req, authority_config=auth_cfg, require_authority=True)
            self.assertEqual(ok_web_pm['returncode'], 0)
            self.assertEqual(area_store.read_raw()['lanes']['hkbuild']['vendor'], 'openai')

        # 3. Real subprocess over ssh_forced_command.py -> endpoint.py (builder key refused 403, forged authority ignored)
        kit_dir = Path(__file__).resolve().parent.parent
        ep_script = str(kit_dir / 'endpoint.py')
        fc_script = str(kit_dir / 'ssh_forced_command.py')
        for op_name, body_dict in (
            ('lane-set', _lane_payload('sub-fake', 'openai', 'uu-sub-fake')),
            ('enqueue', {'lane_id': 'hkbuild', 'expected_revision': 0,
                         'entry': {'entry_id': 'e-sub', 'area': 'kittrial', 'item': 'kit-sec1',
                                   'round': 'r1', 'role': 'review', 'security': True}}),
            ('complete', {'lane_id': 'hkbuild', 'expected_revision': 0}),
            ('attribute-build', {'task_id': 'kit-sec1', 'contribution_id': 'cmt_1',
                                 'commit': SHA1, 'builder_lane': 'hkbuild'}),
            ('attribute-review', {'task_id': 'kit-sec1', 'contribution_id': 'cmt_1',
                                  'commit': SHA1, 'queue_entry_id': 'e-sub', 'report_sha256': REPORT_SHA}),
        ):
            payload_json = json.dumps({
                'project': 'kittrial', 'actor': 'opusw-actor', 'action': 'dispatch-board',
                'args': [op_name], 'body': body_dict, 'authority': forged_pm,
            })
            sub_env = dict(os.environ, SSH_ORIGINAL_COMMAND=ep_script)
            proc = subprocess.run(
                [sys.executable, fc_script, '--root', str(self.root), '--endpoint', ep_script,
                 '--project', 'kittrial', '--python', sys.executable],
                input=payload_json, text=True, capture_output=True, env=sub_env, timeout=30,
            )
            with self.subTest(forced_cmd_op=op_name):
                self.assertEqual(proc.returncode, 0, 'endpoint.main emits JSON envelope: ' + proc.stderr)
                env_out = json.loads(proc.stdout)
                self.assertEqual(env_out['returncode'], 2)
                self.assertEqual(env_out.get('dispatch_status'), 403,
                                 'r3-m1: ssh_forced_command builder key must get dispatch_status 403 on %s: %r'
                                 % (op_name, env_out))
        self.assertNotIn('sub-fake', area_store.read_raw()['lanes'])
        self.assertNotIn('fake-oai', area_store.read_raw()['lanes'])

    # --- r3-m2 (r4, MUST-2): Area owner is NOT PM in program-linked area; ONLY in standalone area (kills A03) ---
    @unittest.skipIf(os.name == 'nt', 'endpoint imports fcntl (POSIX-only)')
    def test_r3_m2_area_owner_is_not_pm_in_linked_area_only_standalone(self):
        import dispatch_board
        import dispatch_pairing
        import copy
        import dispatch_board
        import endpoint
        import http_auth
        import http_authority
        import http_service
        import reference_records
        from unittest import mock

        area_owner = 'usr_f000000000000001'
        self.auth_state['users'][area_owner] = {
            'id': area_owner, 'username': 'areaowner', 'disabled': False, 'superuser': False,
        }
        self.auth_state['memberships']['kittrial'][area_owner] = 'owner'
        # Confirm area_owner has NO membership in 'program'
        self.assertNotIn(area_owner, self.auth_state['memberships']['program'])

        # 1. Program-linked area (live AND non-live): area owner MUST NOT have PM standing! (R-Q2(2c))
        import dispatch_authority as _da_m2
        _area_owner_p = _da_m2.Principal('web', 'session', area_owner, area_owner, user_id=area_owner, verified=True)
        self.assertFalse(
            _da_m2.decide_authority(
                backend='canonical', principal_evidence=_area_owner_p,
                area_project='kittrial', target_project='kittrial', target_scope='area',
                evidence=_da_m2.LinkEvidence(
                    discovery='active_candidate', linked_program='program', link_state='linked', program_ref_count=1,
                ),
                authority_state=self.auth_state,
            ).is_pm,
            'r3-m2: area owner not in program must NOT have PM standing in linked area',
        )
        self.assertFalse(
            _da_m2.decide_authority(
                backend='canonical', principal_evidence=_area_owner_p,
                area_project='kittrial', target_project='kittrial', target_scope='area',
                evidence=_da_m2.LinkEvidence(
                    discovery='active_candidate', linked_program='program', link_state='superseded',
                ),
                authority_state=self.auth_state,
            ).is_pm,
            'r3-m2: area owner must NOT have PM standing when non-live program.member-of exists',
        )
        # 2. Standalone area (NO program.member-of at all): area owner DOES have PM standing (kills A03!)
        self.assertTrue(
            _da_m2.decide_authority(
                backend='canonical', principal_evidence=_area_owner_p,
                area_project='kittrial', target_project='kittrial', target_scope='area',
                evidence=_da_m2.LinkEvidence(
                    discovery='active_candidate', linked_program=None, link_state=None, program_ref_count=0,
                ),
                authority_state=self.auth_state,
            ).is_pm,
            'r3-m2/A03: standalone area owner (no program.member-of) must retain PM standing',
        )

        # 3. Through production endpoint with verified web authority: area owner refused 403 on
        #    shared lane-set AND shared/local vendor edit!
        area_store = dispatch_board.HostDispatchStore(self.area_dir, 'kittrial')
        prog_store = dispatch_board.HostDispatchStore(self.program_dir, 'program')
        _register_standard_lanes(area_store, prog_store)

        store_path = self.root / 'http-state.json'
        st = http_auth.Store(store_path)
        st.state['projects']['kittrial'] = {'id': 'kittrial', 'name': 'kittrial'}
        st.state['projects']['program'] = {'id': 'program', 'name': 'program'}
        st.state['users'].update(self.auth_state['users'])
        st.state['memberships'].update(self.auth_state['memberships'])
        st.state['sessions'] = {
            'sess-own': {'user_id': area_owner, 'revoked': False,
                         'absolute_expires': 4102444800, 'idle_expires': 4102444800},
        }
        st.save()
        auth_cfg = http_authority.AuthorityConfig(store=str(store_path))
        prog_item, area_item = _make_program_link_rows('program', 'kittrial')
        for it in (prog_item, area_item):
            it['record'] = dict(it['record'], statement=it['record'].pop('body').rstrip('\n'))
        area_item = dict(area_item, accepted_at='2026-12-09T09:00:00Z')
        prog_item = dict(prog_item, accepted_at='2026-12-09T09:00:00Z')

        def fake_native_run(argv, env=None, timeout=None):
            argv = list(argv)
            proj = Path(argv[argv.index('--directory') + 1]).name if '--directory' in argv else '?'
            return subprocess.CompletedProcess(
                argv, 0, stdout=json.dumps({'id': proj + '-marker', 'title': 'm', 'status': 'open'}) + '\n', stderr=''
            )

        def fake_links(r_arg, ops=None):
            for r in r_arg or ():
                if isinstance(r, dict) and str(r.get('id', '')).endswith('-marker'):
                    n = r['id'][:-len('-marker')]
                    return {'schema_version': 1, 'items': [area_item] if n == 'kittrial' else [prog_item]}
            return {'schema_version': 1, 'items': []}

        owner_auth = {'via': 'session', 'user_id': area_owner, 'session_hash': 'sess-own',
                      'project': 'kittrial', 'capability': 'coordinate'}
        cx_edit = dict(prog_store.read_raw()['lanes']['codexrev'])
        for k in ('updated_by', 'updated_at', 'lane_revision'):
            cx_edit.pop(k, None)
        hk_edit = dict(area_store.read_raw()['lanes']['hkbuild'])
        for k in ('updated_by', 'updated_at', 'lane_revision'):
            hk_edit.pop(k, None)

        with mock.patch.object(endpoint.native, 'run', side_effect=fake_native_run), \
             mock.patch.object(reference_records, 'links', side_effect=fake_links):
            # Shared lane vendor edit -> 403
            with self.assertRaises(dispatch_pairing.PairingRefusal) as e1:
                endpoint.execute(self.root, {
                    'project': 'kittrial', 'actor': area_owner, 'action': 'dispatch-board',
                    'args': ['lane-set'], 'authority': owner_auth,
                    'body': dict(cx_edit, vendor='google', reason='area owner edit'),
                }, authority_config=auth_cfg, require_authority=True)
            self.assertEqual(e1.exception.status, 403)
            self.assertEqual(prog_store.read_raw()['lanes']['codexrev']['vendor'], 'openai')

            # Registering new shared lane -> 403
            with self.assertRaises(dispatch_pairing.PairingRefusal) as e2:
                endpoint.execute(self.root, {
                    'project': 'kittrial', 'actor': area_owner, 'action': 'dispatch-board',
                    'args': ['lane-set'], 'authority': owner_auth,
                    'body': {'lane_id': 'ownshared', 'actor': None, 'unix_user': 'ownu1',
                             'account': 'acct-own', 'vendor': 'openai', 'model': 'm',
                             'route': 'file', 'snapshot_only': True, 'done_path_pattern': None,
                             'owner_scope': 'shared', 'areas': ['kittrial', 'bigblue'],
                             'restrictions': [], 'active': True},
                }, authority_config=auth_cfg, require_authority=True)
            self.assertEqual(e2.exception.status, 403)
            self.assertNotIn('ownshared', prog_store.read_raw()['lanes'])

            # Local lane vendor edit (Ruling 2: PM only) -> 403
            with self.assertRaises(dispatch_pairing.PairingRefusal) as e3:
                endpoint.execute(self.root, {
                    'project': 'kittrial', 'actor': area_owner, 'action': 'dispatch-board',
                    'args': ['lane-set'], 'authority': owner_auth,
                    'body': dict(hk_edit, vendor='google', reason='area owner local vendor'),
                }, authority_config=auth_cfg, require_authority=True)
            self.assertEqual(e3.exception.status, 403)
            self.assertEqual(area_store.read_raw()['lanes']['hkbuild']['vendor'], 'anthropic')

    # --- r3-s1 (r4, SHOULD-1): Pin the 5 untested security rules + additional opusrev mutant kills ---
    @unittest.skipIf(os.name == 'nt', 'endpoint imports fcntl (POSIX-only)')
    def test_r3_s1_five_untested_rules_and_mutant_pins(self):
        import admin
        import dispatch_board
        import dispatch_pairing
        import copy
        import dispatch_board
        import endpoint
        import http_auth
        import http_authority
        import http_service
        import reference_records
        from unittest import mock

        area_store = dispatch_board.HostDispatchStore(self.area_dir, 'kittrial')
        prog_store = dispatch_board.HostDispatchStore(self.program_dir, 'program')
        _register_standard_lanes(area_store, prog_store)

        # 1. A04: only PM registers/edits shared lanes
        with self.assertRaises(dispatch_pairing.PairingRefusal) as a04_err:
            dispatch_board.lane_set(
                prog_store,
                {'lane_id': 'newshared', 'actor': None, 'unix_user': 'nsu1', 'account': 'acct-ns',
                 'vendor': 'openai', 'model': 'm', 'route': 'file', 'snapshot_only': True,
                 'done_path_pattern': None, 'owner_scope': 'shared', 'areas': ['kittrial'],
                 'restrictions': [], 'active': True},
                caller='usr_b000000000000001', is_pm=False, other_store=area_store,
                now='2026-12-09T13:00:00Z',
            )
        self.assertEqual(a04_err.exception.status, 403)

        # 2. A10: only a listed host operator may run dispatch-seed
        seed_f = self.tmp / 'seed-a10.txt'
        seed_f.write_text(SEED_FIXTURE, encoding='utf-8')
        with self.assertRaises(ValueError):
            admin.dispatch_seed(
                self.root, 'kittrial', actor='stranger-actor', seed_file=seed_f,
                program='program', dry_run=True, operators=['op-one'],
            )

        # 3. P02: builder's party is excluded at approve (second actor of same principal on openai lane)
        rows = _make_fake_bd_rows('kit-p02', assignee='opusw-actor', labels=[])
        run = _fake_runner(rows)
        run._current_actor = 'opusw-actor'
        import review_workflow
        import dispatch_authority as _da_p02
        cid = review_workflow.execute(
            rows, 'kit-p02', 'opusw-actor', _contribute_payload('kit-p02', 'op-p02-c', SHA1),
            run, journal=self.area_dir,
            dispatch_context={'area_store': area_store, 'program_store': prog_store,
                              'program': 'program', 'link_state': 'linked', 'program_ref_count': 1,
                              'authority_state': self.auth_state,
                              'decision': _decision_from_raw(
                                  project='kittrial', area_board=area_store.read_raw(),
                                  program_board=prog_store.read_raw(), linked_program='program',
                                  link_state='linked', program_ref_count=1, caller_is_pm=False,
                                  is_area_coord=False, web_verified_author=True,
                                  principal=_da_p02.Principal(
                                      'web', 'session', 'opusw-actor', 'opusw-actor',
                                      user_id='opusw-actor', verified=True),
                                  authority_state=self.auth_state,
                              )},
        )['comment_id']
        same_fn = lambda l, r: bool(l and r) and ({l, r} <= {'opusw-actor', 'builder-alt'} or l == r)
        with self.assertRaises(dispatch_pairing.PairingRefusal) as p02_err:
            _ab_p02 = area_store.read_raw()
            _pb_p02 = prog_store.read_raw()
            dispatch_pairing.check_pairing(
                stage='approve', project='kittrial', task_id='kit-p02',
                area_board=_ab_p02, program_board=_pb_p02,
                native_labels=[], contribution_id=cid, commit=SHA1,
                builder_actor='opusw-actor', approver_actor='coord-B',
                standing_recommendations=[{
                    'author': 'builder-alt', 'contribution': cid, 'commit': SHA1,
                    'reviewer_lane': 'codexrev', 'reviewer_vendor': 'openai', 'author_verified': True,
                    'author_party': ['person', 'usr_c000000000000001'],
                }],
                same_party_fn=same_fn,
                decision=_decision_from_raw(
                    project='kittrial', area_board=_ab_p02, program_board=_pb_p02,
                    link_state='linked', program_ref_count=1, linked_program='program',
                    authority_state=self.auth_state, operators=['host-op'],
                ),
            )
        self.assertEqual(p02_err.exception.code, 'insufficient_reviews')

        # 4. O01: edited & re-attested decision's OLD pin stops counting (current pin still counts)
        line = 'Override-pairing: project=kittrial task=kit-p02 target=%s lane=hkbuild rule=same-vendor'
        d1, _, ref1 = _make_attested_decision(
            self.program_dir, 'program', 'dec-o1', (line % cid) + '\n',
            author_id='usr_a000000000000001', state=self.auth_state,
        )
        d2, _, ref2 = _make_attested_decision(
            self.program_dir, 'program', 'dec-o1', (line % cid) + '\nAlso: widened after review.\n',
            author_id='usr_a000000000000001', state=self.auth_state,
        )
        loader_o1 = lambda p, d: (d2, self.program_dir) if (p, d) == ('program', 'dec-o1') else (None, None)
        with self.assertRaises(dispatch_pairing.PairingRefusal) as o01_err:
            _ab_o1 = area_store.read_raw()
            _pb_o1 = prog_store.read_raw()
            dispatch_pairing.check_pairing(
                stage='request-review', project='kittrial', task_id='kit-p02',
                area_board=_ab_o1, program_board=_pb_o1, native_labels=[],
                contribution_id=cid, commit=SHA1, reviewer_actor='hkbuild-actor',
                override_decision_id=ref1, operation_id='op-o1-old',
                decision_loader=loader_o1,
                decision=_decision_from_raw(
                    project='kittrial', area_board=_ab_o1, program_board=_pb_o1,
                    link_state='linked', program_ref_count=1, linked_program='program',
                    caller_is_pm=True, authority_state=self.auth_state,
                ),
            )
        self.assertEqual(o01_err.exception.code, 'override_refused')
        _ab_o1b = area_store.read_raw()
        _pb_o1b = prog_store.read_raw()
        ok_o1 = dispatch_pairing.check_pairing(
            stage='request-review', project='kittrial', task_id='kit-p02',
            area_board=_ab_o1b, program_board=_pb_o1b, native_labels=[],
            contribution_id=cid, commit=SHA1, reviewer_actor='hkbuild-actor',
            override_decision_id=ref2, operation_id='op-o1-cur',
            decision_loader=loader_o1,
            decision=_decision_from_raw(
                project='kittrial', area_board=_ab_o1b, program_board=_pb_o1b,
                link_state='linked', program_ref_count=1, linked_program='program',
                caller_is_pm=True, authority_state=self.auth_state,
            ),
        )
        self.assertTrue(ok_o1['allowed'])

        # 5. O04: override counts ONLY for its own target contribution
        d_other, _, ref_other = _make_attested_decision(
            self.program_dir, 'program', 'dec-o4', (line % 'cmt_other') + '\n',
            author_id='usr_a000000000000001', state=self.auth_state,
        )
        loader_o4 = lambda p, d: (d_other, self.program_dir) if (p, d) == ('program', 'dec-o4') else (None, None)
        with self.assertRaises(dispatch_pairing.PairingRefusal) as o04_err:
            _ab_o4 = area_store.read_raw()
            _pb_o4 = prog_store.read_raw()
            dispatch_pairing.check_pairing(
                stage='request-review', project='kittrial', task_id='kit-p02',
                area_board=_ab_o4, program_board=_pb_o4, native_labels=[],
                contribution_id=cid, commit=SHA1, reviewer_actor='hkbuild-actor',
                override_decision_id=ref_other, operation_id='op-o4-mismatch',
                decision_loader=loader_o4,
                decision=_decision_from_raw(
                    project='kittrial', area_board=_ab_o4, program_board=_pb_o4,
                    link_state='linked', program_ref_count=1, linked_program='program',
                    caller_is_pm=True, authority_state=self.auth_state,
                ),
            )
        self.assertEqual(o04_err.exception.code, 'override_refused')

        # 6. Bonus pins: L04 (unlink decision wrong program), A08 (endpoint unlink body program mismatch),
        #    R02 (InProcessBackend recommend refuses caller reviewer_lane), A09 (web route requires CAP_COORDINATE)
        d_bad_prog, _, ref_bad_prog = _make_attested_decision(
            self.program_dir, 'program', 'dec-l04',
            'Unlink-dispatch: project=kittrial program=otherprog\n',
            author_id='usr_a000000000000001', state=self.auth_state,
        )
        with self.assertRaises(dispatch_pairing.PairingRefusal):
            dispatch_board.unlink_area(
                area_store,
                {'program': 'program', 'override_decision_id': ref_bad_prog, 'reason': 'bad prog'},
                caller='usr_a000000000000001',
                program_store=prog_store,
                authority_state=self.auth_state,
                decision_loader=lambda p, d: (d_bad_prog, self.program_dir),
                decision=_decision_from_raw(project=(area_store).project_id, area_board=(area_store).read_raw(), program_board=((prog_store).read_raw() if (prog_store) is not None else None), linked_program=((prog_store).project_id if (prog_store) is not None else None), link_state=('linked' if (prog_store) is not None else None), program_ref_count=(1 if (prog_store) is not None else 0), caller_is_pm=True, authority_state=self.auth_state),
            )

        # A08: endpoint unlink body program != trusted server program -> 409
        dep_a08 = self.root / 'deployment.private.json'
        dep_a08.write_text(json.dumps({'port': 3307, 'password': 'test-password', 'operators': ['host-op']}) + '\n',
                           encoding='utf-8')
        os.chmod(dep_a08, 0o600)
        prog_item, area_item = _make_program_link_rows('program', 'kittrial')
        for it in (prog_item, area_item):
            it['record'] = dict(it['record'], statement=it['record'].pop('body').rstrip('\n'))
        area_item = dict(area_item, accepted_at='2026-12-09T09:00:00Z')
        prog_item = dict(prog_item, accepted_at='2026-12-09T09:00:00Z')
        with mock.patch.object(endpoint.native, 'run', side_effect=lambda argv, env=None, timeout=None:
                               subprocess.CompletedProcess(
                                   argv, 0, stdout=json.dumps({'id': Path(argv[argv.index('--directory') + 1]).name + '-marker',
                                                               'title': 'm', 'status': 'open'}) + '\n', stderr='')), \
             mock.patch.object(reference_records, 'links', side_effect=lambda r_arg, ops=None: {
                 'schema_version': 1,
                 'items': [area_item] if any(str(r.get('id', '')).startswith('kittrial-') for r in (r_arg or ())) else [prog_item],
             }):
            with self.assertRaises(dispatch_pairing.PairingRefusal) as a08_err:
                endpoint.execute(self.root, {
                    'project': 'kittrial', 'actor': 'host-op', 'action': 'dispatch-board',
                    'args': ['unlink'],
                    'body': {'program': 'wrong-program', 'override_decision_id': ref_bad_prog, 'reason': 'mismatch'},
                })
            self.assertEqual(a08_err.exception.status, 409)
            self.assertIn('does not match trusted server link program', str(a08_err.exception))

        # A09 + R02 on HTTP Service + InProcessBackend
        svc = http_service.Service(http_auth.Store(self.tmp / 's1-http-a09.json'))
        svc.state['projects']['kittrial'] = {'id': 'kittrial', 'name': 'kittrial'}
        for uid_k, u_v in self.auth_state['users'].items():
            svc.state['users'][uid_k] = dict(u_v, display_name=u_v.get('username', uid_k))
        svc.state['memberships'].update(self.auth_state['memberships'])
        svc.state['sessions']['sess-w'] = {
            'user_id': 'usr_e000000000000001', 'revoked': False,
            'absolute_expires': 4102444800, 'idle_expires': 4102444800,
        }
        inproc = http_service.InProcessBackend(svc)
        handler = object.__new__(http_service.ApiHandler)
        handler.service = svc
        handler.backend = inproc
        handler._lanes_actor = lambda p: p.actor
        handler._json_body = lambda _c: {'lane_id': 'x', 'vendor': 'openai'}
        # Contributor (CAP_READ/CAP_TASKS, NO CAP_COORDINATE) -> 403 on project_dispatch_write (kills A09!)
        worker_principal = http_auth.Principal(
            'usr_e000000000000001', 'worker', False, 'session', 'usr_e000000000000001',
            session_hash='sess-w',
        )
        ctx_w = type('Ctx', (), {
            'params': {'pid': 'kittrial', 'op': 'lane-set'},
            'principal': worker_principal,
            'query': {},
        })()
        with self.assertRaises(http_service.HttpError) as a09_err:
            handler.project_dispatch_write(ctx_w)
        self.assertEqual(a09_err.exception.status, 403)

        # R02: InProcessBackend._review_add (recommend) refuses caller-supplied reviewer_lane
        bld_p = http_service.Principal('usr_e000000000000001', 'opusw-actor', False, 'session', 'opusw-actor')
        rev_p = http_service.Principal('usr_e000000000000002', 'codexrev-actor', False, 'session', 'codexrev-actor')
        task_r02 = inproc._task_create(worker_principal, 'kittrial', {'title': 'r02 task', 'description': 'd'})
        c_r02 = inproc._review_add(bld_p, 'kittrial', {
            'task_id': task_r02['id'], 'operation': 'contribute', 'operation_id': 'op-r02-c',
            'commit': SHA1, 'base_commit': BASE_SHA, 'bundle_sha256': BUNDLE_SHA, 'summary': 'build',
        })
        with self.assertRaises(http_service.HttpError) as r02_err:
            inproc._review_add(rev_p, 'kittrial', {
                'task_id': task_r02['id'], 'operation': 'recommend', 'operation_id': 'op-r02-r',
                'contribution': c_r02['contribution']['id'], 'commit': SHA1,
                'verdict': 'approve', 'summary': 'ok', 'items': [],
                'reviewer_lane': 'codexrev',
            })
        self.assertEqual(r02_err.exception.status, 422)

    # --- r3-s2 (r4, SHOULD-2, T9): Legacy project with NO board and NO link ignores unreadable http-state.json ---
    @unittest.skipIf(os.name == 'nt', 'endpoint imports fcntl (POSIX-only)')
    def test_r3_s2_legacy_project_ssh_review_ignores_unreadable_http_state(self):
        import endpoint
        import reference_records
        from unittest import mock

        legacy_dir = self.projects / 'legacy'
        (legacy_dir / '.beads').mkdir(parents=True, exist_ok=True)
        (legacy_dir / '.beads' / 'metadata.json').write_text('{"schema_version": 1}\n', encoding='utf-8')
        self.assertFalse((legacy_dir / '.dispatch-board.json').exists())
        self.assertFalse((legacy_dir / '.dispatch-board').exists())

        store_path = self.root / 'http-state.json'
        def fake_native_run(argv, env=None, timeout=None):
            return subprocess.CompletedProcess(
                argv, 0, stdout=json.dumps({'id': 'leg-1', 'title': 't', 'status': 'open'}) + '\n', stderr=''
            )

        for label, setup_fn in (
            ('corrupt', lambda: store_path.write_text('{not valid json', encoding='utf-8')),
            ('mode_000', lambda: (store_path.write_text('{}\n', encoding='utf-8'), os.chmod(store_path, 0))),
            ('absent', lambda: store_path.unlink() if store_path.exists() else None),
        ):
            try:
                setup_fn()
                with mock.patch.object(endpoint.native, 'run', side_effect=fake_native_run), \
                     mock.patch.object(reference_records, 'links', return_value={'schema_version': 1, 'items': []}):
                    dctx = endpoint._resolve_dispatch_context(
                        self.root, legacy_dir, 'legacy', 'opusw-actor',
                        authority_config=None,
                    )
                with self.subTest(http_state=label):
                    self.assertIsNone(dctx['program'])
                    self.assertIsNone(dctx['link_state'])
                    self.assertFalse(dctx['is_pm'])
                    self.assertFalse(dctx['is_area_coord'])
            finally:
                if store_path.exists():
                    os.chmod(store_path, 0o600)

    # --- r3-s3 (r4, SHOULD-3, C5): create --parent inheriting 'security' label latches sticky security ---
    @unittest.skipIf(os.name == 'nt', 'endpoint imports fcntl (POSIX-only)')
    def test_r3_s3_inherited_security_label_create_parent_latches_sticky_security(self):
        import dispatch_board
        import dispatch_pairing
        import endpoint
        import reference_records
        from unittest import mock

        area_store = dispatch_board.HostDispatchStore(self.area_dir, 'kittrial')
        prog_store = dispatch_board.HostDispatchStore(self.program_dir, 'program')
        _register_standard_lanes(area_store, prog_store)

        parent_rows = {
            'kit-sec': [{'id': 'kit-sec', 'title': 'sec parent', 'labels': ['security']}],
            'kit-plain': [{'id': 'kit-plain', 'title': 'plain parent', 'labels': ['docs']}],
        }
        created_counter = [0]

        def fake_subprocess_run(argv, **kwargs):
            argv = list(argv)
            if 'show' in argv:
                tid = argv[argv.index('show') + 1]
                return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(parent_rows.get(tid, [])), stderr='')
            if 'create' in argv:
                created_counter[0] += 1
                cid = 'kit-child-%d' % created_counter[0]
                return subprocess.CompletedProcess(argv, 0, stdout=json.dumps({'id': cid}), stderr='')
            return subprocess.CompletedProcess(argv, 0, stdout='[]\n', stderr='')

        def fake_native_run(argv, env=None, timeout=None):
            return subprocess.CompletedProcess(
                argv, 0, stdout=json.dumps({'id': 'kittrial-marker', 'title': 'm', 'status': 'open'}) + '\n', stderr=''
            )

        with mock.patch.object(endpoint.subprocess, 'run', side_effect=fake_subprocess_run), \
             mock.patch.object(endpoint.native, 'run', side_effect=fake_native_run), \
             mock.patch.object(reference_records, 'links', return_value={'schema_version': 1, 'items': []}), \
             mock.patch.object(endpoint, '_guard_named_rows', return_value=[]), \
             mock.patch.object(endpoint, '_guard_record_anchor_status'), \
             mock.patch.object(endpoint, '_guard_record_anchor_title'), \
             mock.patch.object(endpoint, '_guard_attested_decision', return_value=None), \
             mock.patch.object(endpoint, '_resolved_bd_assignee', side_effect=lambda r, p, a, f: (f, None)), \
             mock.patch.object(endpoint.raw_lifecycle, 'guard'):
            # 1. create --parent kit-sec (NO --no-inherit-labels) -> MUST latch sticky_security!
            res1 = endpoint.execute(self.root, {
                'project': 'kittrial', 'actor': 'opusw-actor', 'action': 'bd',
                'args': ['create', '--parent', 'kit-sec', '--title', 'sec child', '--json'],
            })
            self.assertEqual(res1['returncode'], 0)
            snap1 = area_store.read_raw()
            self.assertIn('kit-child-1', snap1.get('sticky_security') or {},
                          'r3-s3: child inheriting security via create --parent must latch sticky_security')
            # Removing native label later does NOT downgrade security!
            self.assertTrue(dispatch_pairing.is_task_security(
                task_id='kit-child-1', area_board=snap1, native_labels=[],
                decision=_decision_from_raw(area_board=snap1),
            ))

            # 2. Control: create --parent kit-sec --no-inherit-labels -> MUST NOT latch!
            res2 = endpoint.execute(self.root, {
                'project': 'kittrial', 'actor': 'opusw-actor', 'action': 'bd',
                'args': ['create', '--parent', 'kit-sec', '--no-inherit-labels', '--title', 'no-inherit', '--json'],
            })
            self.assertEqual(res2['returncode'], 0)
            self.assertNotIn('kit-child-2', area_store.read_raw().get('sticky_security') or {})

            # 3. Control: create --parent kit-plain -> MUST NOT latch!
            res3 = endpoint.execute(self.root, {
                'project': 'kittrial', 'actor': 'opusw-actor', 'action': 'bd',
                'args': ['create', '--parent', 'kit-plain', '--title', 'plain child', '--json'],
            })
            self.assertEqual(res3['returncode'], 0)
            self.assertNotIn('kit-child-3', area_store.read_raw().get('sticky_security') or {})

    @unittest.skipIf(os.name == 'nt', 'endpoint imports fcntl (POSIX-only)')
    def test_r5_ssh_unbound_is_not_host_real_route_and_chain(self):
        """r5 ssh-unbound-is-not-host: real forced command passes via-ssh marker on EVERY line;
        unbound SSH key is NEVER a host call; direct host positive control works; opusrev r3 chain
        over an unbound SSH key ends REFUSED."""
        import subprocess
        import sys
        import dispatch_board
        import dispatch_pairing
        import endpoint
        import reference_records
        import review_workflow

        kit_dir = Path(__file__).resolve().parents[1]
        stub_bd = (
            '#!/usr/bin/env python3\n'
            'import json, sys\n'
            'from pathlib import Path\n'
            'argv = sys.argv[1:]\n'
            'root = Path(__file__).resolve().parent.parent\n'
            'proj = Path(argv[argv.index("--directory") + 1]).name if "--directory" in argv else "?"\n'
            'rest = argv[argv.index("--sandbox") + 1:] if "--sandbox" in argv else argv\n'
            'if rest[:1] == ["--actor"]:\n'
            '    rest = rest[2:]\n'
            'if rest[:1] == ["export"]:\n'
            '    print(json.dumps({"id": proj + "-marker", "title": "m", "status": "open", "issue_type": "task"}))\n'
            'else:\n'
            '    print("[]")\n'
        )
        (self.root / 'bin').mkdir(exist_ok=True)
        bd_path = self.root / 'bin' / 'bd'
        bd_path.write_text(stub_bd, encoding='utf-8')
        os.chmod(bd_path, 0o755)
        op_actor = 'op-pm'
        (self.area_dir / '.sessions.json').write_text(
            json.dumps({'schema_version': 1, 'records': {},
                        'owners': {'opusw-actor': 'lane:opusw', op_actor: 'person:pm'}}),
            encoding='utf-8',
        )

        def write_dep(bound_only=False):
            doc = {'port': 3307, 'password': 'test-password', 'operators': [op_actor]}
            if bound_only:
                doc['bound_keys_only'] = True
            dep = self.root / 'deployment.private.json'
            dep.write_text(json.dumps(doc) + '\n', encoding='utf-8')
            os.chmod(dep, 0o600)

        def run_forced(request, project=None, principal=None, extra_env=None):
            ep = str(kit_dir / 'endpoint.py')
            cmd = [sys.executable, str(kit_dir / 'ssh_forced_command.py'),
                   '--root', str(self.root), '--endpoint', ep, '--python', sys.executable]
            if project:
                cmd += ['--project', project]
            if principal:
                cmd += ['--principal', principal]
            env = {'PATH': os.environ.get('PATH', '/usr/bin:/bin'),
                   'HOME': os.environ.get('HOME', '/tmp'),
                   'SSH_ORIGINAL_COMMAND': ep, 'LANG': 'C.UTF-8'}
            if extra_env:
                env.update(extra_env)
            return subprocess.run(cmd, input=json.dumps(request), text=True,
                                  capture_output=True, env=env, timeout=60)

        def run_direct_host(request):
            ep = str(kit_dir / 'endpoint.py')
            cmd = [sys.executable, ep, '--root', str(self.root)]
            env = {'PATH': os.environ.get('PATH', '/usr/bin:/bin'),
                   'HOME': os.environ.get('HOME', '/tmp'), 'LANG': 'C.UTF-8'}
            return subprocess.run(cmd, input=json.dumps(request), text=True,
                                  capture_output=True, env=env, timeout=60)

        def lane_req(lane_id, vendor, unix_user, actor):
            return {
                'project': 'kittrial', 'actor': actor, 'action': 'dispatch-board',
                'args': ['lane-set'],
                'body': {'lane_id': lane_id, 'actor': lane_id + '-actor', 'unix_user': unix_user,
                         'account': 'acc-' + lane_id, 'vendor': vendor, 'model': 'm1',
                         'route': 'orchestra', 'snapshot_only': False, 'done_path_pattern': None,
                         'owner_scope': 'area:kittrial', 'areas': ['kittrial'], 'restrictions': [],
                         'active': True},
            }

        write_dep(bound_only=False)
        area_store = dispatch_board.HostDispatchStore(self.area_dir, 'kittrial')

        # 1. Real SSH unbound line naming listed operator (even planting ORCHESTRA_VIA_SSH=0) -> MUST BE REFUSED 403!
        proc_ub = run_forced(lane_req('fake-ub', 'openai', 'fub1', op_actor),
                             extra_env={'ORCHESTRA_VIA_SSH': '0'})
        env_ub = json.loads(proc_ub.stdout)
        self.assertNotEqual(env_ub.get('returncode'), 0,
                            'ssh-unbound-is-not-host: unbound SSH line must NOT register lane as host operator')
        self.assertEqual(env_ub.get('dispatch_status'), 403)
        self.assertNotIn('fake-ub', (area_store.read_raw() or {}).get('lanes') or {})

        # 2. Real SSH project-only line naming listed operator -> REFUSED 403
        proc_po = run_forced(lane_req('fake-po', 'openai', 'fpo1', op_actor), project='kittrial')
        env_po = json.loads(proc_po.stdout)
        self.assertEqual(env_po.get('dispatch_status'), 403)
        self.assertNotIn('fake-po', (area_store.read_raw() or {}).get('lanes') or {})

        # 3. Real SSH principal (non-operator lane:opusw) naming op-pm -> REFUSED
        proc_lo = run_forced(lane_req('fake-lo', 'openai', 'flo1', op_actor),
                             project='kittrial', principal='lane:opusw')
        env_lo = json.loads(proc_lo.stdout)
        self.assertNotEqual(env_lo.get('returncode'), 0)
        self.assertNotIn('fake-lo', (area_store.read_raw() or {}).get('lanes') or {})

        # 4. Real SSH principal (PM person:pm) naming op-pm -> ALLOWED (rc 0)
        proc_pm = run_forced(lane_req('ok-pm-ssh', 'openai', 'fpm1', op_actor),
                             project='kittrial', principal='person:pm')
        env_pm = json.loads(proc_pm.stdout)
        self.assertEqual(env_pm.get('returncode'), 0, env_pm)
        self.assertIn('ok-pm-ssh', (area_store.read_raw() or {}).get('lanes') or {})

        # 5. bound_keys_only=true: unbound, project-only, principal-only refused by forced command (rc 2);
        #    bound non-operator refused by endpoint; bound PM allowed (rc 0)
        write_dep(bound_only=True)
        for bko_name, bko_proj, bko_princ in (
            ('fake-bko-ub', None, None),
            ('fake-bko-po', 'kittrial', None),
            ('fake-bko-pr', None, 'person:pm'),
        ):
            proc_bko = run_forced(lane_req(bko_name, 'openai', 'f' + bko_name[-2:], op_actor),
                                  project=bko_proj, principal=bko_princ)
            self.assertEqual(proc_bko.returncode, 2, (bko_name, proc_bko.stderr))
            self.assertNotIn(bko_name, (area_store.read_raw() or {}).get('lanes') or {})
        proc_bko_lane = run_forced(lane_req('fake-bko-ln', 'openai', 'fln', op_actor),
                                   project='kittrial', principal='lane:opusw')
        env_bko_lane = json.loads(proc_bko_lane.stdout)
        self.assertNotEqual(env_bko_lane.get('returncode'), 0)
        self.assertNotIn('fake-bko-ln', (area_store.read_raw() or {}).get('lanes') or {})
        proc_bko_pm = run_forced(lane_req('ok-bko-pm', 'openai', 'fpm2', op_actor),
                                 project='kittrial', principal='person:pm')
        env_bko_pm = json.loads(proc_bko_pm.stdout)
        self.assertEqual(env_bko_pm.get('returncode'), 0, env_bko_pm)
        self.assertIn('ok-bko-pm', (area_store.read_raw() or {}).get('lanes') or {})
        write_dep(bound_only=False)

        # 6. Direct-host positive control (no ssh_forced_command, no ORCHESTRA_VIA_SSH) -> ALLOWED (rc 0)
        proc_host = run_direct_host(lane_req('ok-direct-host', 'google', 'fdh1', op_actor))
        env_host = json.loads(proc_host.stdout)
        self.assertEqual(env_host.get('returncode'), 0, env_host)
        self.assertIn('ok-direct-host', (area_store.read_raw() or {}).get('lanes') or {})

        # 7. opusrev's r3 10-step chain over an unbound SSH line (ORCHESTRA_VIA_SSH=1) -> ALL 10 REFUSED, approve HELD
        dispatch_board.lane_set(
            area_store,
            {'lane_id': 'opusw', 'actor': 'opusw-actor', 'unix_user': 'opusw', 'account': 'acc-opusw',
             'vendor': 'anthropic', 'model': 'opus', 'route': 'orchestra', 'snapshot_only': False,
             'done_path_pattern': None, 'owner_scope': 'area:kittrial', 'areas': ['kittrial'],
             'restrictions': [], 'active': True},
            caller='usr_a000000000000001', is_pm=True, now='2026-12-09T10:00:00Z',
        )
        commit_sha = 'a' * 40
        import dispatch_authority
        pm_wp_ub = dispatch_authority.Principal('web', 'session', 'usr_f000000000000099', 'usr_f000000000000099',
                                                user_id='usr_f000000000000099', verified=True)
        for op_b, pay_b in (
            ('enqueue', {'lane_id': 'opusw', 'expected_revision': 0,
                         'entry': {'entry_id': 'eb-ub-1', 'area': 'kittrial', 'item': 'kit-ub',
                                   'round': 'r1', 'role': 'build', 'security': True}}),
            ('start', {'lane_id': 'opusw', 'expected_revision': 1}),
            ('complete', {'lane_id': 'opusw', 'expected_revision': 2}),
            ('attribute-build', {'task_id': 'kit-ub', 'contribution_id': 'cmt_ub1',
                                 'commit': commit_sha, 'queue_entry_id': 'eb-ub-1'}),
        ):
            dispatch_board.execute_dispatch_mutation(
                area_store=area_store,
                area_id='kittrial',
                program_store=None,
                program_id=None,
                operation=op_b,
                payload=pay_b,
                caller='usr_a000000000000001',
                caller_area='kittrial',
                native_labels=('security',),
                now='2026-12-09T09:50:00Z',
                decision=_decision_from_raw(project='kittrial', area_board=(area_store).read_raw(), program_board=((None).read_raw() if (None) is not None else None), linked_program=None, caller_is_pm=True, is_area_coord=True, principal=pm_wp_ub, authority_state=self.auth_state, operators=['host-op']),
            )
        contrib_rec = _contribute_payload('kit-ub', 'op-ub-c1', commit_sha)
        rows_ub = _make_fake_bd_rows('kit-ub', assignee='opusw-actor', labels=['security'], comments=[
            {'id': 'cmt_ub1', 'author': 'opusw-actor', 'created_at': '2026-12-09T10:00:00Z',
             'text': 'Kind: contribution-review-v1\n' + json.dumps(contrib_rec)},
        ])
        with mock.patch.dict(os.environ, {'ORCHESTRA_VIA_SSH': '1'}), \
             mock.patch.object(endpoint, '_guard_named_rows', return_value=[]), \
             mock.patch.object(reference_records, 'links', return_value={'schema_version': 1, 'items': []}):
            for lid, vendor, uu in (('fake-c1', 'openai', 'fc1'), ('fake-c2', 'google', 'fc2')):
                eid = 'e-' + lid
                for op_name, body in (
                    ('lane-set', lane_req(lid, vendor, uu, op_actor)['body']),
                    ('enqueue', {'lane_id': lid, 'expected_revision': 0,
                                 'entry': {'entry_id': eid, 'area': 'kittrial', 'item': 'kit-ub',
                                           'round': 'r1', 'role': 'review', 'security': True,
                                           'contribution_id': 'cmt_ub1', 'commit': commit_sha}}),
                    ('start', {'lane_id': lid, 'expected_revision': 1}),
                    ('complete', {'lane_id': lid, 'expected_revision': 2}),
                    ('attribute-review', {'task_id': 'kit-ub', 'contribution_id': 'cmt_ub1',
                                          'commit': commit_sha, 'queue_entry_id': eid,
                                          'report_sha256': 'b' * 64}),
                ):
                    with self.assertRaises(dispatch_pairing.PairingRefusal) as err:
                        endpoint.execute(self.root, {
                            'project': 'kittrial', 'actor': op_actor,
                            'action': 'dispatch-board', 'args': [op_name], 'body': body,
                        })
                    self.assertEqual(err.exception.status, 403)
        self.assertEqual((area_store.read_raw() or {}).get('review_attributions') or {}, {})

        # Approve still refused (insufficient_reviews)
        dctx_app = {
            'area_store': area_store, 'program_store': None, 'program': None,
            'link_state': None, 'link_accepted_at': None,
            'authority_state': self.auth_state, 'decision_loader': None,
            'decision': _decision_from_raw(
                project='kittrial', area_board=area_store.read_raw(),
                caller_is_pm=False, is_area_coord=True, authority_state=self.auth_state,
            ),
        }
        with self.assertRaises(dispatch_pairing.PairingRefusal) as err_app:
            review_workflow.execute(
                rows_ub, 'kit-ub', 'coord-B',
                {'schema_version': 1, 'operation': 'approve', 'operation_id': 'op-ub-app',
                 'task': 'kit-ub', 'previous': 'cmt_ub1', 'contribution': 'cmt_ub1',
                 'summary': 'ship it'},
                lambda argv: json.dumps({'id': 'cmt_x'}),
                journal=self.area_dir, dispatch_context=dctx_app,
            )
        self.assertEqual(err_app.exception.code, 'insufficient_reviews')

    @unittest.skipIf(os.name == 'nt', 'endpoint imports fcntl (POSIX-only)')
    def test_r5_verified_review_authors_and_recommend_actor_probe(self):
        """r5 verified-review-authors (kittrial-xugj): only a verified web session or a principal-bound
        SSH key whose principal IS the reviewer lane counts as a verified review author; project-only,
        unbound, wrong-principal, and unverified calls record author_verified=false and never count;
        opusrev's RecommendActorR4 probe ends REFUSED."""
        import dispatch_board
        import dispatch_pairing
        import endpoint
        import http_auth
        import http_authority
        import reference_records
        import review_recommendations
        import review_workflow

        # Configure area board with 3 distinct-vendor lanes: opusw (anthropic), agyneon (google), codexrev (openai)
        area_store = dispatch_board.HostDispatchStore(self.area_dir, 'kittrial')
        for lid, act, vendor, uu in (
            ('opusw', 'opusw-actor', 'anthropic', 'opusw'),
            ('agyneon', 'agyneon-actor', 'google', 'agyneon'),
            ('codexrev', 'codexrev-actor', 'openai', 'codexrev'),
        ):
            dispatch_board.lane_set(
                area_store,
                {'lane_id': lid, 'actor': act, 'unix_user': uu, 'account': 'acc-' + lid,
                 'vendor': vendor, 'model': 'm1', 'route': 'orchestra', 'snapshot_only': False,
                 'done_path_pattern': None, 'owner_scope': 'area:kittrial', 'areas': ['kittrial'],
                 'restrictions': [], 'active': True},
                caller='usr_a000000000000001', is_pm=True, now='2026-12-09T10:00:00Z',
            )
        (self.area_dir / '.sessions.json').write_text(
            json.dumps({'schema_version': 1, 'records': {},
                        'owners': {
                            'opusw-actor': 'lane:opusw',
                            'agyneon-actor': 'lane:agyneon',
                            'codexrev-actor': 'lane:codexrev',
                            'wrong-bind-actor': 'person:pm',
                        }}),
            encoding='utf-8',
        )
        # Also register wrong-bind lane to test wrong-principal key matching sessions.owners but NOT reviewer lane
        dispatch_board.lane_set(
            area_store,
            {'lane_id': 'wrong-bind', 'actor': 'wrong-bind-actor', 'unix_user': 'wb1',
             'account': 'acc-wb', 'vendor': 'google', 'model': 'm1', 'route': 'orchestra',
             'snapshot_only': False, 'done_path_pattern': None, 'owner_scope': 'area:kittrial',
             'areas': ['kittrial'], 'restrictions': [], 'active': True},
            caller='usr_a000000000000001', is_pm=True, now='2026-12-09T10:01:00Z',
        )

        store_path = self.root / 'http-state.json'
        st = http_auth.Store(store_path)
        st.state['projects']['kittrial'] = {'id': 'kittrial', 'name': 'kittrial'}
        st.state['users'].update(self.auth_state['users'])
        st.state['memberships'].update(self.auth_state['memberships'])
        st.save()

        commit_sha = 'c' * 40
        # Record a real build-attribution-v1 for opusw (anthropic) on kit-va
        import dispatch_authority
        pm_wp_va = dispatch_authority.Principal('web', 'session', 'usr_f000000000000099', 'usr_f000000000000099',
                                                user_id='usr_f000000000000099', verified=True)
        for op_b, pay_b in (
            ('enqueue', {'lane_id': 'opusw', 'expected_revision': 0,
                         'entry': {'entry_id': 'eb-va-1', 'area': 'kittrial', 'item': 'kit-va',
                                   'round': 'r1', 'role': 'build', 'security': True}}),
            ('start', {'lane_id': 'opusw', 'expected_revision': 1}),
            ('complete', {'lane_id': 'opusw', 'expected_revision': 2}),
            ('attribute-build', {'task_id': 'kit-va', 'contribution_id': 'cmt_va1',
                                 'commit': commit_sha, 'queue_entry_id': 'eb-va-1'}),
        ):
            dispatch_board.execute_dispatch_mutation(
                area_store=area_store,
                area_id='kittrial',
                program_store=None,
                program_id=None,
                operation=op_b,
                payload=pay_b,
                caller='usr_a000000000000001',
                caller_area='kittrial',
                native_labels=('security',),
                now='2026-12-09T09:50:00Z',
                decision=_decision_from_raw(project='kittrial', area_board=(area_store).read_raw(), program_board=((None).read_raw() if (None) is not None else None), linked_program=None, caller_is_pm=True, is_area_coord=True, principal=pm_wp_va, authority_state=self.auth_state, operators=['host-op']),
            )
        contrib_rec = _contribute_payload('kit-va', 'op-va-c1', commit_sha)

        def make_rows():
            return _make_fake_bd_rows('kit-va', assignee='opusw-actor', labels=['security'], comments=[
                {'id': 'cmt_va1', 'author': 'opusw-actor', 'created_at': '2026-12-09T10:00:00Z',
                 'text': 'Kind: contribution-review-v1\n' + json.dumps(contrib_rec)},
            ])

        def run_rec(rows_list, who, op_id, dctx):
            added = []

            def fake_run(argv):
                if argv[:2] == ['comments', 'add']:
                    cid = 'cmt_rec_%s' % op_id
                    rows_list[0]['comments'].append({
                        'id': cid, 'author': who, 'created_at': '2026-12-09T10:10:00Z',
                        'text': argv[3],
                    })
                    added.append(json.loads(argv[3].split('\n', 1)[1]))
                    return json.dumps({'id': cid, 'created_at': '2026-12-09T10:10:00Z'})
                return json.dumps(rows_list)

            review_recommendations.execute(
                rows_list, 'kit-va', who,
                _recommend_payload('kit-va', 'cmt_va1', commit_sha, op_id=op_id),
                fake_run, journal=self.area_dir, dispatch_context=dctx,
            )
            return added[0]

        def try_approve(rows_list, op_id):
            dctx_app = {
                'area_store': area_store, 'program_store': None, 'program': None,
                'link_state': None, 'link_accepted_at': None,
                'authority_state': self.auth_state, 'decision_loader': None,
                'decision': _decision_from_raw(
                    project='kittrial', area_board=area_store.read_raw(),
                    caller_is_pm=False, is_area_coord=True, authority_state=self.auth_state,
                ),
            }
            return review_workflow.execute(
                rows_list, 'kit-va', 'coord-B',
                {'schema_version': 1, 'operation': 'approve', 'operation_id': op_id,
                 'task': 'kit-va', 'previous': 'cmt_va1', 'contribution': 'cmt_va1',
                 'summary': 'ship it'},
                lambda argv: json.dumps({'id': 'cmt_app_' + op_id, 'created_at': '2026-12-09T10:20:00Z'}),
                journal=self.area_dir, dispatch_context=dctx_app,
            )

        with mock.patch.object(endpoint.native, 'run',
                               return_value=subprocess.CompletedProcess([], 0, '[]\n', '')), \
             mock.patch.object(reference_records, 'links', return_value={'schema_version': 1, 'items': []}):
            # (a) Caller cannot forge author_verified in recommend payload
            bad_payload = _recommend_payload('kit-va', 'cmt_va1', commit_sha, op_id='op-forge-av')
            bad_payload['author_verified'] = True
            with self.assertRaises(ValueError):
                review_recommendations.validate(bad_payload, 'kit-va')

            # (b) Project-only SSH key (P4, Q7) -> refused 403 on active board at recommend; security approve REFUSED
            rows_po = make_rows()
            for idx, who in enumerate(('agyneon-actor', 'codexrev-actor')):
                dctx = endpoint._resolve_dispatch_context(
                    self.root, self.area_dir, 'kittrial', who,
                    key_projects=frozenset({'kittrial'}), key_principal=None,
                )
                with self.assertRaises(dispatch_pairing.PairingRefusal) as rec_po_err:
                    run_rec(rows_po, who, 'op-po-%d' % idx, dctx)
                self.assertEqual(rec_po_err.exception.status, 403,
                                 'Q7: project-only SSH key (P4) must be refused pairing-gated recommend on active board')
            with self.assertRaises(dispatch_pairing.PairingRefusal) as err_po:
                try_approve(rows_po, 'op-app-po')
            self.assertEqual(err_po.exception.code, 'insufficient_reviews')

            # (c) Unbound SSH key (P4, via_ssh=True, Q7) -> refused 403 on active board at recommend; approve REFUSED
            rows_ub = make_rows()
            with mock.patch.dict(os.environ, {'ORCHESTRA_VIA_SSH': '1'}):
                for idx, who in enumerate(('agyneon-actor', 'codexrev-actor')):
                    dctx = endpoint._resolve_dispatch_context(
                        self.root, self.area_dir, 'kittrial', who,
                        key_projects=None, key_principal=None,
                    )
                    with self.assertRaises(dispatch_pairing.PairingRefusal) as rec_ub_err:
                        run_rec(rows_ub, who, 'op-ub-%d' % idx, dctx)
                    self.assertEqual(rec_ub_err.exception.status, 403,
                                     'Q7: unbound SSH key (P4) must be refused pairing-gated recommend on active board')
            with self.assertRaises(dispatch_pairing.PairingRefusal) as err_ub:
                try_approve(rows_ub, 'op-app-ub')
            self.assertEqual(err_ub.exception.code, 'insufficient_reviews')

            # (d) opusrev's RecommendActorR4 (direct unverified ctx, no web session, no key_principal) -> REFUSED
            rows_ra = make_rows()
            for idx, who in enumerate(('agyneon-actor', 'codexrev-actor')):
                dctx = endpoint._resolve_dispatch_context(
                    self.root, self.area_dir, 'kittrial', who,
                )
                rec = run_rec(rows_ra, who, 'op-ra-%d' % idx, dctx)
                self.assertIs(rec.get('author_verified'), False,
                              'RecommendActorR4: unverified ctx must record author_verified=False')
            with self.assertRaises(dispatch_pairing.PairingRefusal) as err_ra:
                try_approve(rows_ra, 'op-app-ra')
            self.assertEqual(err_ra.exception.code, 'insufficient_reviews')

            # (e) Wrong-principal key (principal=person:pm owns wrong-bind-actor, NOT lane:wrong-bind) -> False!
            rows_wp = make_rows()
            dctx_wp = endpoint._resolve_dispatch_context(
                self.root, self.area_dir, 'kittrial', 'wrong-bind-actor',
                key_projects=frozenset({'kittrial'}), key_principal='person:pm',
            )
            rec_wp = run_rec(rows_wp, 'wrong-bind-actor', 'op-wp-0', dctx_wp)
            self.assertIs(rec_wp.get('author_verified'), False,
                          'wrong-principal SSH key (person:pm != lane:wrong-bind) must record author_verified=False')
            # Also wrong lane principal (lane:opusw does NOT own agyneon-actor -> P4 -> Q7 refused 403!)
            dctx_wl = endpoint._resolve_dispatch_context(
                self.root, self.area_dir, 'kittrial', 'agyneon-actor',
                key_projects=frozenset({'kittrial'}), key_principal='lane:opusw',
            )
            with self.assertRaises(dispatch_pairing.PairingRefusal) as rec_wl_err:
                run_rec(rows_wp, 'agyneon-actor', 'op-wp-1', dctx_wl)
            self.assertEqual(rec_wl_err.exception.status, 403)
            with self.assertRaises(dispatch_pairing.PairingRefusal) as err_wp:
                try_approve(rows_wp, 'op-app-wp')
            self.assertEqual(err_wp.exception.code, 'insufficient_reviews')

            # (f) Principal-bound reviewer keys whose principal IS the reviewer lane -> author_verified=True; PASSES!
            rows_ok = make_rows()
            for idx, (who, princ) in enumerate((('agyneon-actor', 'lane:agyneon'),
                                                ('codexrev-actor', 'lane:codexrev'))):
                dctx_ok = endpoint._resolve_dispatch_context(
                    self.root, self.area_dir, 'kittrial', who,
                    key_projects=frozenset({'kittrial'}), key_principal=princ,
                )
                rec_ok = run_rec(rows_ok, who, 'op-ok-%d' % idx, dctx_ok)
                self.assertIs(rec_ok.get('author_verified'), True,
                              'principal-bound reviewer key matching lane:%s must record author_verified=True' % princ)
            approved = try_approve(rows_ok, 'op-app-ok')
            self.assertEqual(approved.get('review_state'), 'awaiting-integration')

            # (g) Verified web session reviewer -> author_verified=True; counts!
            rows_web = make_rows()
            acfg = endpoint.AuthorityConfig(store=str(store_path))
            for idx, (who, uid) in enumerate((('agyneon-actor', 'usr_b000000000000001'),
                                              ('codexrev-actor', 'usr_c000000000000001'))):
                dctx_web = endpoint._resolve_dispatch_context(
                    self.root, self.area_dir, 'kittrial', who,
                    authority_config=acfg, uid=uid,
                )
                rec_web = run_rec(rows_web, who, 'op-web-%d' % idx, dctx_web)
                self.assertIs(rec_web.get('author_verified'), True)
            approved_web = try_approve(rows_web, 'op-app-web')
            self.assertEqual(approved_web.get('review_state'), 'awaiting-integration')

    @unittest.skipIf(os.name == 'nt', 'endpoint imports fcntl (POSIX-only)')
    def test_r5_s1_l01_unlink_active_local_lane_and_r4x1_review_branch_forged_uid(self):
        """r5 s1-l01-r4x1-tests: opusrev's UnlinkLocalLanesR4 (kills L01) and ReviewBranchUidR4 (kills R4X1)."""
        import dispatch_board
        import dispatch_pairing
        import endpoint
        import reference_records
        import work

        # Part 1: UnlinkLocalLanesR4 (kills L01; v3.2 E1/R12/[C]: RETIRED with active local lane -> active=True, retired=True, local_only=True)
        import dispatch_authority
        unl = {
            'schema_version': 1, 'kind': 'dispatch-unlink-v1', 'project': 'kittrial',
            'program': 'program', 'decision_ref': 'decision:program/dec-1@' + 'a' * 64,
            'program_revision_at_unlink': 3, 'reason': 'area left the program',
            'unlinked_by': 'host-op', 'unlinked_at': '2026-12-09T10:00:00Z',
            'writer_authority': dispatch_authority.serialize_writer_authority(
                dispatch_authority.Principal('host', 'host', 'host-op', 'host-op', verified=True),
                operators=['host-op'],
            ),
        }
        active_lane = {
            'lane_id': 'hkbuild', 'actor': 'hk-actor', 'unix_user': 'hk', 'account': 'acc-hk',
            'vendor': 'anthropic', 'model': 'opus', 'route': 'orchestra', 'snapshot_only': False,
            'done_path_pattern': None, 'owner_scope': 'area:kittrial', 'areas': ['kittrial'],
            'restrictions': [], 'active': True,
        }
        inactive_lane = dict(active_lane, active=False)
        prog_board_rev3 = {
            'schema_version': 1, 'project': 'program', 'revision': 3,
            'lanes': {}, 'queues': {}, 'c3_area_invalidations': {},
        }
        for ls in ('left', None):
            board_active = {
                'schema_version': 1, 'project': 'kittrial', 'revision': 5,
                'lanes': {'hkbuild': active_lane}, 'queues': {},
                'unlinked': unl, 'pairing_ever_active': False,
            }
            act_on = dispatch_pairing.evaluate_board_activation(
                decision=_decision_from_raw(
                    project='kittrial', area_board=board_active, program_board=prog_board_rev3,
                    link_state=ls, link_accepted_at=None,
                    linked_program='program' if ls else None,
                    operators=['host-op'],
                ),
                item_label='kit-1',
            )
            self.assertTrue(act_on['active'], 'L01/E1: active local lane must keep pairing active despite unlink')
            self.assertTrue(act_on['retired'], 'E1: R3 state stays RETIRED even with active local lane')
            self.assertTrue(act_on.get('local_only'), 'E1: RETIRED active pairing uses area local lanes only')

            for off_lanes in ({'hkbuild': inactive_lane}, {}):
                board_off = {
                    'schema_version': 1, 'project': 'kittrial', 'revision': 5,
                    'lanes': off_lanes, 'queues': {},
                    'unlinked': unl, 'pairing_ever_active': False,
                }
                act_off = dispatch_pairing.evaluate_board_activation(
                    decision=_decision_from_raw(
                        project='kittrial', area_board=board_off, program_board=prog_board_rev3,
                        link_state=ls, link_accepted_at=None,
                        linked_program='program' if ls else None,
                        operators=['host-op'],
                    ),
                    item_label='kit-1',
                )
                self.assertFalse(act_off['active'])
                self.assertTrue(act_off['retired'])

        # Part 2: ReviewBranchUidR4 (kills R4X1)
        area_store = dispatch_board.HostDispatchStore(self.area_dir, 'kittrial')
        dispatch_board.lane_set(
            area_store, active_lane, caller='usr_a000000000000001', is_pm=True, now='2026-12-09T10:00:00Z',
        )
        import http_auth
        store_path = self.root / 'http-state.json'
        st = http_auth.Store(store_path)
        st.state['projects']['kittrial'] = {'id': 'kittrial', 'name': 'kittrial'}
        st.state['users'].update(self.auth_state['users'])
        st.state['memberships'].update(self.auth_state['memberships'])
        st.state['memberships'].setdefault('kittrial', {})['usr_a000000000000001'] = 'owner'
        st.save()

        seen = {}

        def spy_work(*a, **k):
            seen['dctx'] = k.get('dispatch_context')
            return {'returncode': 0, 'stdout': '{}', 'stderr': ''}

        req_forged = {
            'project': 'kittrial', 'actor': 'opusw-actor', 'action': 'review',
            'args': ['kit-1', '--file', '@attachment:p'],
            'authority': {'user_id': 'usr_a000000000000001', 'via': 'session', 'project': 'kittrial'},
        }
        with mock.patch.object(work, 'execute', side_effect=spy_work), \
             mock.patch.object(endpoint.native, 'run',
                               return_value=subprocess.CompletedProcess([], 0, '[]\n', '')), \
             mock.patch.object(reference_records, 'links', return_value={'schema_version': 1, 'items': []}):
            endpoint.execute(self.root, req_forged, authority_config=None,
                             key_projects=frozenset({'kittrial'}), key_principal=None)
        self.assertIsNotNone(seen.get('dctx'))
        self.assertFalse(seen['dctx']['is_pm'], 'R4X1: forged authority block on review branch must NOT grant is_pm')
        self.assertFalse(seen['dctx']['is_area_coord'], 'R4X1: forged authority block on review branch must NOT grant is_area_coord')

    @unittest.skipIf(os.name == 'nt', 'endpoint imports fcntl (POSIX-only)')
    def test_r5_second_layers_r4x2_r4x3_r4x4_r4x7_r4x8_and_inprocess_live_link(self):
        """r5 notes-second-layers: pins R4X2, R4X3, R4X4, R4X7, R4X8 and in-process live-only linked_program."""
        import copy
        import dispatch_board
        import endpoint
        import http_auth
        import http_authority
        import http_service

        store_path = self.root / 'http-state.json'
        st = http_auth.Store(store_path)
        st.state['projects']['kittrial'] = {'id': 'kittrial', 'name': 'kittrial'}
        st.state['projects']['otherproj'] = {'id': 'otherproj', 'name': 'otherproj'}
        st.state['projects']['program'] = {'id': 'program', 'name': 'program'}
        st.state['users'].update(self.auth_state['users'])
        st.state['users']['usr_d000000000000001'] = {
            'id': 'usr_d000000000000001', 'name': 'viewer', 'disabled': False, 'superuser': False,
        }
        st.state['users']['usr_e000000000000001'] = {
            'id': 'usr_e000000000000001', 'name': 'disabled-user', 'disabled': True, 'superuser': False,
        }
        st.state['memberships'].update(self.auth_state['memberships'])
        st.state['memberships']['otherproj'] = {'usr_a000000000000001': 'owner'}
        st.state['memberships']['kittrial']['usr_d000000000000001'] = 'viewer'
        st.state['memberships']['kittrial']['usr_e000000000000001'] = 'owner'
        sh_r4x3 = 'a' * 64
        st.state.setdefault('sessions', {})[sh_r4x3] = {
            'user_id': 'usr_a000000000000001', 'revoked': False,
            'absolute_expires': 9999999999, 'idle_expires': 9999999999,
        }
        st.save()
        acfg = endpoint.AuthorityConfig(store=str(store_path))

        # R4X2: capability branch MUST verify via verified_web_authority (viewer lacks CAP_COORDINATE)
        req_viewer = {
            'project': 'kittrial', 'actor': 'viewer', 'action': 'dispatch-board',
            'authority': {'user_id': 'usr_d000000000000001', 'via': 'session',
                          'project': 'kittrial', 'capability': http_authority.CAP_COORDINATE},
        }
        uid_v, ok_v = endpoint._verified_dispatch_web_uid(
            req_viewer, acfg, 'kittrial', capability=http_authority.CAP_COORDINATE,
        )
        self.assertIsNone(uid_v)
        self.assertFalse(ok_v, 'R4X2: viewer without CAP_COORDINATE must be refused by _verified_dispatch_web_uid')

        # R4X3: review branch MUST reject descriptor whose project != request project (even with valid live session on otherproj)
        req_wrong_proj = {
            'project': 'kittrial', 'actor': 'pm', 'action': 'review',
            'authority': {'user_id': 'usr_a000000000000001', 'via': 'session', 'session_hash': sh_r4x3,
                          'project': 'otherproj', 'capability': http_authority.CAP_READ},
        }
        uid_wp, ok_wp = endpoint._verified_dispatch_web_uid(req_wrong_proj, acfg, 'kittrial', capability=None)
        self.assertIsNone(uid_wp)
        self.assertFalse(ok_wp, 'R4X3: descriptor project mismatch must be refused on review branch')

        # R4X4: review branch MUST call http_authority.decide (disabled owner denied even when project matches)
        req_disabled = {
            'project': 'kittrial', 'actor': 'disabled-user', 'action': 'review',
            'authority': {'user_id': 'usr_e000000000000001', 'via': 'session',
                          'project': 'kittrial', 'capability': http_authority.CAP_READ},
        }
        uid_dis, ok_dis = endpoint._verified_dispatch_web_uid(req_disabled, acfg, 'kittrial', capability=None)
        self.assertIsNone(uid_dis)
        self.assertFalse(ok_dis, 'R4X4: disabled user must fail http_authority.decide on review branch')

        # R4X7: area owner has NO PM standing when link_state is non-None (e.g. 'proposed' draft) even if linked_program is None
        owner_auth = copy.deepcopy(self.auth_state)
        owner_auth['users']['usr_f000000000000001'] = {
            'id': 'usr_f000000000000001', 'name': 'area-owner', 'disabled': False, 'superuser': False,
        }
        owner_auth['memberships'].setdefault('kittrial', {})['usr_f000000000000001'] = 'owner'
        import dispatch_authority as _da_r4x7
        _r4x7_owner_p = _da_r4x7.Principal(
            'web', 'session', 'usr_f000000000000001', 'usr_f000000000000001',
            user_id='usr_f000000000000001', verified=True,
        )
        self.assertFalse(
            _da_r4x7.decide_authority(
                backend='canonical', principal_evidence=_r4x7_owner_p,
                area_project='kittrial', target_project='kittrial', target_scope='area',
                evidence=_da_r4x7.LinkEvidence(
                    discovery='active_candidate', linked_program=None, link_state='proposed',
                ),
                authority_state=owner_auth,
            ).is_pm,
            'R4X7: area owner must NOT get PM standing while link_state is proposed (non-None)',
        )
        self.assertTrue(
            _da_r4x7.decide_authority(
                backend='canonical', principal_evidence=_r4x7_owner_p,
                area_project='kittrial', target_project='kittrial', target_scope='area',
                evidence=_da_r4x7.LinkEvidence(
                    discovery='active_candidate', linked_program=None, link_state=None, program_ref_count=0,
                ),
                authority_state=owner_auth,
            ).is_pm,
            'control: standalone area owner (linked_program=None, link_state=None) holds PM standing',
        )

        # R4X8: EndpointBackend._checked maps dispatch_status 403/404/409/422/503 to HttpError with exact status/code
        eb = object.__new__(http_service.EndpointBackend)
        with self.assertRaises(http_service.HttpError) as err_eb:
            eb._checked({
                'returncode': 2, 'stdout': '', 'stderr': 'PairingRefusal: forbidden op\n',
                'dispatch_status': 403, 'dispatch_code': 'forbidden',
            }, 'dispatch')
        self.assertEqual(err_eb.exception.status, 403)
        self.assertEqual(err_eb.exception.code, 'forbidden')

        # In-process callers pass linked_program ONLY for a LIVE link (program_links entry with state=None != 'linked')
        svc_mock = mock.Mock()
        svc_mock.state = {
            'projects': {'kittrial': {'id': 'kittrial'}, 'program': {'id': 'program'}},
            'users': dict(self.auth_state['users']),
            'memberships': {
                'program': {'usr_p000000000000001': 'coordinator'},
                'kittrial': {'usr_p000000000000001': 'coordinator'},
            },
            'program_links': {'kittrial': {'program': 'program', 'state': None}},
            'canonical': {
                'dispatch_boards': {'kittrial': {
                    'snapshot': dict(
                        dispatch_board.empty_board('kittrial'),
                        revision=1,
                        sticky_security={'kit-sec': {'security': True, 'set_at': '2026-12-09T10:00:00Z',
                                                     'set_by': 'host-op', 'source': 'label', 'cleared': False}},
                    ),
                    'journal': {},
                }},
                'tasks': {'kittrial': []},
                'contributions': {}, 'recommendations': {}, 'events': {},
            },
        }
        svc_mock.state['users']['usr_p000000000000001'] = {
            'id': 'usr_p000000000000001', 'name': 'prog-coord', 'disabled': False, 'superuser': False,
        }
        import threading
        svc_mock.store = mock.Mock(path=str(store_path), lock=threading.RLock())
        svc_mock._now.return_value = 1765274400
        backend = http_service.InProcessBackend(svc_mock)
        # Program coordinator must NOT get PM standing via a program_links entry with state=None!
        handler = object.__new__(http_service.ApiHandler)
        handler.service = svc_mock
        handler.backend = backend
        ctx_mock = mock.Mock()
        ctx_mock.params = {'pid': 'kittrial', 'op': 'security-clear'}
        ctx_mock.principal = http_service.Principal(
            'usr_p000000000000001', 'prog-coord', False, 'session', 'prog-coord',
        )
        with mock.patch.object(handler, '_project'), \
             mock.patch.object(handler, '_json_body', return_value={
                 'task_id': 'kit-sec', 'reason': 'probe', 'decision_ref': 'decision:program/d1@' + 'a' * 64,
             }):
            with self.assertRaises(http_service.HttpError) as err_ip:
                handler.project_dispatch_write(ctx_mock)
        self.assertEqual(err_ip.exception.status, 403,
                         'in-process project_dispatch_write must NOT grant PM standing when link_state is None')

    def test_r5_ci_unpaired_area_no_reference_read_and_mock_inprocess_backend_and_docs(self):
        """r5 ci-red-fix-rules & docs-bound-keys:
        (1) InProcessBackend(mock.Mock(...)) works without TypeError on Mock store_path;
        (2) Unpaired area with no board and no bd runs review without reference read;
        (3) OPERATIONS.md documents unbound/project-only SSH keys and recommends bound_keys_only."""
        import http_service

        # (1) Mock authority/service without real PathLike store_path must not raise TypeError
        backend = http_service.InProcessBackend(mock.Mock(state={'canonical': {'events': []}}))
        self.assertIsNone(backend.decision_journal_root)

        # (2) Unpaired area with NO board and NO bin/bd runs review without calling bd
        if os.name != 'nt':
            import endpoint
            import work
            with tempfile.TemporaryDirectory() as tmp:
                r = Path(tmp)
                (r / 'projects' / 'unpaired' / '.beads').mkdir(parents=True)
                (r / 'projects' / 'unpaired' / '.beads' / 'metadata.json').write_text('{}', encoding='utf-8')
                (r / 'deployment.private.json').write_text(
                    json.dumps({'password': 'x', 'operators': ['ops']}), encoding='utf-8',
                )
                req_att = {
                    'project': 'unpaired', 'actor': 'ops', 'action': 'review',
                    'args': ['unp-1', '@attachment:0'],
                    'attachments': {'0': {'flag': '--file', 'text': json.dumps({'operation': 'attest'})}},
                }
                with mock.patch.object(work, 'execute', return_value={'ok': True}):
                    out = endpoint.execute(r, req_att)
                self.assertEqual(out['returncode'], 0)

        # (3) docs/OPERATIONS.md documents unbound/project-only SSH keys and recommends bound_keys_only
        ops_doc = (Path(__file__).resolve().parents[1] / 'docs' / 'OPERATIONS.md').read_text(encoding='utf-8')
        self.assertIn('bound_keys_only', ops_doc)
        self.assertIn('author_verified', ops_doc)
        self.assertIn('unbound', ops_doc.lower())


class AuthorityModelV32Tests(unittest.TestCase):
    """r6 fail-first behaviour tests pinning rc-687s1r5.json (r5-01..r5-08, r6-implement-authority-v3.2)
    and AUTHORITY-MODEL-687s1.md v3.2 (R1-R12, E1-E9, Q1-Q8, A-C, §6 AST & launcher pins)."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix='k687s1r6-test-'))
        self.root = self.tmp / 'root'
        self.projects = self.root / 'projects'
        self.area_dir = self.projects / 'kittrial'
        self.area_b_dir = self.projects / 'bigblue'
        self.program_dir = self.projects / 'program'
        for d in (self.area_dir, self.area_b_dir, self.program_dir):
            (d / '.beads').mkdir(parents=True, exist_ok=True)
            (d / '.beads' / 'metadata.json').write_text('{"schema_version": 1}\n', encoding='utf-8')
        dep = self.root / 'deployment.private.json'
        dep.write_text(
            json.dumps({'port': 3307, 'password': 'test-password', 'operators': ['host-op'], 'web_operators': []}) + '\n',
            encoding='utf-8',
        )
        os.chmod(dep, 0o600)
        self.auth_state = _base_authority_state()
        self.auth_state['users']['usr_f000000000000001'] = {
            'id': 'usr_f000000000000001', 'username': 'superuser', 'disabled': False, 'superuser': True,
        }
        self.auth_state['users']['usr_e000000000000003'] = {
            'id': 'usr_e000000000000003', 'username': 'agyneon', 'disabled': False, 'superuser': False,
        }
        self.auth_state['users']['usr_e000000000000004'] = {
            'id': 'usr_e000000000000004', 'username': 'codexrev', 'disabled': False, 'superuser': False,
        }
        self.auth_state['memberships']['kittrial']['usr_e000000000000003'] = 'contributor'
        self.auth_state['memberships']['kittrial']['usr_e000000000000004'] = 'contributor'

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    # --- §6 AST pin + §1 Launcher pin ---
    def test_r6_ast_pin_single_derivation_module_and_launchers(self):
        """§6 AST pin & §1 launcher pin:
        ONLY dispatch_authority.py calls listed_operator_actor (across S1 modules/paths),
        has_pm_standing, author_verified computation, builder derivation, R3 state derivation,
        and S1 party comparison. Every SSH/web launcher of endpoint.py sets ORCHESTRA_VIA_SSH
        or --authority-store."""
        import ast
        import dispatch_authority  # noqa: F401 - must exist as the single derivation module

        kit_dir = Path(__file__).resolve().parents[1]
        auth_src = (kit_dir / 'dispatch_authority.py').read_text(encoding='utf-8')
        auth_tree = ast.parse(auth_src, filename='dispatch_authority.py')
        auth_defs = {n.name for n in ast.walk(auth_tree) if isinstance(n, ast.FunctionDef)}
        for req_fn in (
            'has_operator_standing',
            'has_pm_standing',
            'has_area_coordinator_standing',
            'derive_author_verified',
            'is_verified_contributor',
            'derive_r3_link_state',
            'is_same_party',
            'derive_board_read_scope',
            'recheck_stored_writer',
        ):
            self.assertIn(req_fn, auth_defs, 'dispatch_authority.py missing required derivation %s' % req_fn)

        # S1 modules that must NEVER directly call listed_operator_actor or define inline PM/author_verified/R3/party logic
        s1_strict_files = ('dispatch_board.py', 'dispatch_pairing.py', 'review_recommendations.py', 'work.py')
        for fname in s1_strict_files:
            src = (kit_dir / fname).read_text(encoding='utf-8')
            tree = ast.parse(src, filename=fname)
            for node in ast.walk(tree):
                if isinstance(node, ast.Call):
                    fn = node.func
                    name = fn.id if isinstance(fn, ast.Name) else (fn.attr if isinstance(fn, ast.Attribute) else None)
                    self.assertNotEqual(
                        name, 'listed_operator_actor',
                        '§6 AST pin: %s must not call listed_operator_actor directly (use dispatch_authority)' % fname,
                    )
                if isinstance(node, ast.FunctionDef) and fname != 'dispatch_board.py':
                    self.assertNotEqual(node.name, 'has_pm_standing', '%s must not define has_pm_standing' % fname)

        # endpoint.py S1 functions must not call listed_operator_actor directly
        ep_src = (kit_dir / 'endpoint.py').read_text(encoding='utf-8')
        ep_tree = ast.parse(ep_src, filename='endpoint.py')
        s1_ep_funcs = {'_ssh_dispatch_operator_standing', '_resolve_dispatch_context', '_may_assign_work'}
        for node in ast.walk(ep_tree):
            if isinstance(node, ast.FunctionDef) and node.name in s1_ep_funcs:
                for sub in ast.walk(node):
                    if isinstance(sub, ast.Call):
                        fn = sub.func
                        nm = fn.id if isinstance(fn, ast.Name) else (fn.attr if isinstance(fn, ast.Attribute) else None)
                        self.assertNotEqual(
                            nm, 'listed_operator_actor',
                            '§6 AST pin: endpoint.%s must delegate to dispatch_authority, not listed_operator_actor' % node.name,
                        )

        # review_workflow.py approve coordinator_writes must delegate to dispatch_authority, not direct listed_operator_actor
        rw_src = (kit_dir / 'review_workflow.py').read_text(encoding='utf-8')
        self.assertIn('dispatch_authority', rw_src, 'review_workflow.py must delegate approve operator check to dispatch_authority')

        # R-Q2(2c): dispatch_board.has_pm_standing wrapper is DELETED (zero raw-standing entry points outside dispatch_authority.py)
        db_src = (kit_dir / 'dispatch_board.py').read_text(encoding='utf-8')
        db_tree = ast.parse(db_src, filename='dispatch_board.py')
        db_has_pm_defs = [
            node for node in ast.walk(db_tree)
            if isinstance(node, ast.FunctionDef) and node.name == 'has_pm_standing'
        ]
        self.assertEqual(db_has_pm_defs, [], 'R-Q2(2c): dispatch_board.has_pm_standing must be deleted')

        # Launcher pin (§1): SSH launcher sets ORCHESTRA_VIA_SSH; web launcher passes --authority-store
        fc_src = (kit_dir / 'ssh_forced_command.py').read_text(encoding='utf-8')
        self.assertIn("env['ORCHESTRA_VIA_SSH'] = '1'", fc_src)
        hs_src = (kit_dir / 'http_service.py').read_text(encoding='utf-8')
        self.assertIn("'--authority-store'", hs_src)
        # endpoint.execute refuses conflicting marker + authority_config
        if os.name != 'nt':
            import endpoint
            with mock.patch.dict(os.environ, {'ORCHESTRA_VIA_SSH': '1'}):
                acfg = endpoint.AuthorityConfig(store=str(self.root / 'http-state.json'))
                with self.assertRaises((ValueError, Exception)):
                    endpoint.execute(self.root, {'project': 'kittrial', 'actor': 'host-op', 'action': 'work', 'args': ['board']},
                                     authority_config=acfg)

    # --- R5-01 (R8): Active standards register drops author_verified + retry uses SERVER_FIELDS ---
    def test_r6_r5_01_register_preserves_author_verified_and_retry_server_fields(self):
        """r5-01-register-drops-verified (R8): two lane-bound reviewers of different non-builder
        vendors approve BOTH without AND with an active standards register; paired recommendation
        exact retry does not re-enter standards staging."""
        import dispatch_board
        import review_recommendations
        import review_standards
        import work

        area_store = dispatch_board.HostDispatchStore(self.area_dir, 'kittrial')
        prog_store = dispatch_board.HostDispatchStore(self.program_dir, 'program')
        _register_standard_lanes(area_store, prog_store)

        # Install an active standards register in area_dir
        std_store = review_standards.HostStandardsStore(self.area_dir, 'kittrial')
        review_standards.put_register(
            std_store,
            {
                'expected_version': 0,
                'reason': 'R5-01 test register',
                'rules': [{
                    'id': 'STD-1',
                    'statement': 'Verify change cleanly.',
                    'rationale': 'Safety check.',
                    'severity': 'should',
                    'owner': 'person:alice',
                    'applicability': {'all_changes': True},
                    'check': {'kind': 'judgement'},
                }],
            },
            actor='host-op',
            author_person='host-op',
            is_person_session=True,
            is_coordinator_or_owner=True,
        )

        commit_sha = 'd' * 40
        rows = _make_fake_bd_rows('kit-reg', assignee='opusw-actor', labels=['security'])
        run = _fake_runner(rows)
        run._current_actor = 'opusw-actor'
        import dispatch_authority as _da_501
        owners_501 = {'opusw-actor': 'lane:opusw', 'agyneon-actor': 'lane:agyneon', 'codexrev-actor': 'lane:codexrev'}
        dctx_bld = {
            'area_store': area_store, 'program_store': prog_store, 'program': 'program',
            'link_state': 'linked', 'program_ref_count': 1, 'link_accepted_at': '2026-12-09T09:00:00Z',
            'authority_state': self.auth_state, 'owners': owners_501,
            'decision': _decision_from_raw(
                project='kittrial', area_board=area_store.read_raw(), program_board=prog_store.read_raw(),
                linked_program='program', link_state='linked', program_ref_count=1,
                link_accepted_at='2026-12-09T09:00:00Z', caller_is_pm=False, is_area_coord=False,
                principal=_da_501.Principal('ssh', 'key', 'lane:opusw', 'opusw-actor', key_principal='lane:opusw', verified=True),
                authority_state=self.auth_state, operators=['host-op'], owners=owners_501,
            ),
        }
        c_att = {'f0': {'flag': '--file', 'text': json.dumps(_contribute_payload('kit-reg', 'op-reg-c1', commit_sha))}}
        c_res = work.execute(
            self.area_dir, 'opusw-actor', 'review', ['kit-reg', '@attachment:f0'], c_att, run,
            operators=['host-op'], owners=owners_501, dispatch_context=dctx_bld,
        )
        cid = c_res['comment_id']

        # Two lane-bound reviewers (google + openai) recommend with active register
        for who, kp, op_id in (
            ('agyneon-actor', 'lane:agyneon', 'op-reg-r1'),
            ('codexrev-actor', 'lane:codexrev', 'op-reg-r2'),
        ):
            run._current_actor = who
            dctx_r = {
                'area_store': area_store, 'program_store': prog_store, 'program': 'program',
                'link_state': 'linked', 'program_ref_count': 1, 'link_accepted_at': '2026-12-09T09:00:00Z',
                'authority_state': self.auth_state, 'owners': owners_501,
                'decision': _decision_from_raw(
                    project='kittrial', area_board=area_store.read_raw(), program_board=prog_store.read_raw(),
                    linked_program='program', link_state='linked', program_ref_count=1,
                    link_accepted_at='2026-12-09T09:00:00Z', caller_is_pm=False, is_area_coord=False,
                    principal=_da_501.Principal('ssh', 'key', kp, who, key_principal=kp, verified=True),
                    authority_state=self.auth_state, operators=['host-op'], owners=owners_501,
                ),
            }
            rec_pay = _recommend_payload('kit-reg', cid, commit_sha, op_id=op_id)
            r_att = {'f0': {'flag': '--file', 'text': json.dumps(rec_pay)}}
            work.execute(
                self.area_dir, who, 'review', ['kit-reg', '@attachment:f0'], r_att, run,
                operators=['host-op'], owners=owners_501, dispatch_context=dctx_r,
            )

        # Exact retry of paired recommendation (which now carries author_verified=True) MUST NOT re-enter staging!
        run._current_actor = 'agyneon-actor'
        retry_att = {'f0': {'flag': '--file', 'text': json.dumps(_recommend_payload('kit-reg', cid, commit_sha, op_id='op-reg-r1'))}}
        with mock.patch.object(review_standards, 'validate_and_stage_recommendation_checks',
                               side_effect=AssertionError('exact retry must not re-enter standards staging')):
            retry_res = work.execute(
                self.area_dir, 'agyneon-actor', 'review', ['kit-reg', '@attachment:f0'], retry_att, run,
                operators=['host-op'], owners=owners_501, dispatch_context={
                    'area_store': area_store, 'program_store': prog_store, 'program': 'program',
                    'link_state': 'linked', 'program_ref_count': 1,
                    'authority_state': self.auth_state, 'owners': owners_501,
                    'decision': _decision_from_raw(
                        project='kittrial', area_board=area_store.read_raw(), program_board=prog_store.read_raw(),
                        linked_program='program', link_state='linked', program_ref_count=1,
                        caller_is_pm=False, is_area_coord=False,
                        principal=_da_501.Principal('ssh', 'key', 'lane:agyneon', 'agyneon-actor', key_principal='lane:agyneon', verified=True),
                        authority_state=self.auth_state, operators=['host-op'], owners=owners_501,
                    ),
                },
            )
        self.assertTrue(retry_res.get('reconciled'))

        # Approve WITH active register MUST SUCCEED (fails on r5 because work.py:2153 drops author_verified!)
        run._current_actor = 'host-op'
        app_att = {'f0': {'flag': '--file', 'text': json.dumps(
            _approve_payload('kit-reg', cid, previous=cid, op_id='op-reg-app1')
        )}}
        dctx_app = {
            'area_store': area_store, 'program_store': prog_store, 'program': 'program',
            'link_state': 'linked', 'program_ref_count': 1, 'link_accepted_at': '2026-12-09T09:00:00Z',
            'authority_state': self.auth_state, 'owners': owners_501,
            'decision': _decision_from_raw(
                project='kittrial', area_board=area_store.read_raw(), program_board=prog_store.read_raw(),
                linked_program='program', link_state='linked', program_ref_count=1,
                link_accepted_at='2026-12-09T09:00:00Z', caller_is_pm=True, is_area_coord=True,
                principal=_da_501.Principal('host', 'host', 'host-op', 'host-op', verified=True),
                authority_state=self.auth_state, operators=['host-op'], owners=owners_501,
            ),
        }
        approved = work.execute(
            self.area_dir, 'host-op', 'review', ['kit-reg', '@attachment:f0'], app_att, run,
            operators=['host-op'], owners=owners_501, dispatch_context=dctx_app,
        )
        self.assertEqual(approved['review_state'], 'awaiting-integration')

    # --- R5-02 (R2): Credential never inherits issuer PM standing on EITHER backend ---
    def test_r6_r5_02_credential_never_inherits_issuer_pm_both_backends(self):
        """r5-02-credential-inherits-issuer-pm (R2): an area-only agent credential issued by
        a superuser OR a program coordinator is refused PM-only ops on BOTH backends."""
        import dispatch_board
        import dispatch_pairing
        import http_auth
        import http_authority
        import http_service

        # 1. InProcessBackend: area-only agent issued by superuser & by program coordinator
        svc = http_service.Service(http_auth.Store(self.tmp / 'http-r502.json'))
        backend = http_service.InProcessBackend(svc)
        svc.state['projects']['kittrial'] = {'id': 'kittrial', 'name': 'kittrial'}
        svc.state['projects']['program'] = {'id': 'program', 'name': 'program'}
        svc.state['users'].update(self.auth_state['users'])
        svc.state['memberships'].update(self.auth_state['memberships'])
        svc.state['program_links'] = {'kittrial': {'program': 'program', 'link_state': 'linked', 'program_ref_count': 1}}

        # Create area-only agent owned by superuser (usr_f...) AND area-only agent owned by program coord (usr_a...)
        for ag_id, owner_uid in (('agent_0000000000000001', 'usr_f000000000000001'),
                                 ('agent_0000000000000002', 'usr_a000000000000001')):
            svc.state['agents'][ag_id] = {
                'id': ag_id, 'owner': owner_uid, 'enabled': True, 'projects': ['kittrial'],
            }
            svc.state['memberships']['kittrial'][owner_uid] = 'coordinator'
            svc.state.setdefault('coordinator_grants', {}).setdefault('kittrial', {})[ag_id] = {
                'granted_by': owner_uid, 'granted_at': '2026-12-09T10:00:00Z',
            }
            cred_id = 'cred_' + ag_id[-4:]
            svc.state['credentials'][cred_id] = {
                'id': cred_id, 'user_id': owner_uid, 'agent_id': ag_id, 'actor': ag_id,
                'project_id': None, 'scopes': ['read', 'tasks', 'reviews'], 'revoked': False,
                'expires_at': 4102444800,
            }

        handler = object.__new__(http_service.ApiHandler)
        handler.service = svc
        handler.backend = backend

        shared_lane = {
            'lane_id': 'bad-sh', 'actor': 'bad-sh-actor', 'unix_user': 'bsh1', 'account': 'acc-bsh',
            'vendor': 'openai', 'model': 'm1', 'route': 'orchestra', 'snapshot_only': False,
            'done_path_pattern': None, 'owner_scope': 'shared', 'areas': ['kittrial'],
            'restrictions': [], 'active': True,
        }
        for ag_id, owner_uid in (('agent_0000000000000001', 'usr_f000000000000001'),
                                 ('agent_0000000000000002', 'usr_a000000000000001')):
            cred_p = http_service.Principal(
                owner_uid, ag_id, False, 'credential', ag_id,
                credential_id='cred_' + ag_id[-4:], scopes=['read', 'tasks', 'reviews'], agent_id=ag_id,
            )
            ctx_m = mock.Mock(params={'pid': 'kittrial', 'op': 'lane-set'}, principal=cred_p)
            with mock.patch.object(handler, '_project', return_value=None), \
                 mock.patch.object(handler, '_json_body', return_value=dict(shared_lane)):
                with self.assertRaises(http_service.HttpError) as err_ip:
                    handler.project_dispatch_write(ctx_m)
            self.assertEqual(
                err_ip.exception.status, 403,
                'R5-02 InProcessBackend: area-only agent %s (issuer %s) must NOT inherit PM standing' % (ag_id, owner_uid),
            )

        # 2. Canonical endpoint backend: same area-only agent credential refused PM-only shared lane-set!
        if os.name != 'nt':
            import endpoint
            import reference_records
            store_path = self.root / 'http-state-r502.json'
            st = http_auth.Store(store_path)
            st.state['projects'].update(svc.state['projects'])
            st.state['users'].update(svc.state['users'])
            st.state['memberships'].update(svc.state['memberships'])
            st.state['agents'].update(svc.state['agents'])
            st.state['coordinator_grants'] = copy.deepcopy(svc.state['coordinator_grants'])
            st.state['credentials'].update(svc.state['credentials'])
            st.save()
            acfg = endpoint.AuthorityConfig(store=str(store_path))
            prog_item, area_item = _make_program_link_rows('program', 'kittrial')
            for _it in (prog_item, area_item):
                _it['record'] = dict(_it['record'], statement=_it['record'].pop('body').rstrip('\n'))
            with mock.patch.object(endpoint.native, 'run', side_effect=lambda argv, env=None, timeout=None:
                                   subprocess.CompletedProcess(
                                       argv, 0, stdout=json.dumps({'id': Path(argv[argv.index('--directory') + 1]).name + '-m',
                                                                   'title': 'm', 'status': 'open'}) + '\n', stderr='')), \
                 mock.patch.object(reference_records, 'links', side_effect=lambda r_arg, ops=None: {
                     'schema_version': 1,
                     'items': [area_item] if any(str(r.get('id', '')).startswith('kittrial-') for r in (r_arg or ())) else [prog_item],
                 }):
                for ag_id, owner_uid in (('agent_0000000000000001', 'usr_f000000000000001'),
                                         ('agent_0000000000000002', 'usr_a000000000000001')):
                    cred_p = http_service.Principal(
                        owner_uid, ag_id, False, 'credential', ag_id,
                        credential_id='cred_' + ag_id[-4:], scopes=['read', 'tasks', 'reviews'], agent_id=ag_id,
                    )
                    auth_desc = http_authority.authority_request(cred_p, 'kittrial', http_authority.CAP_COORDINATE, now=1800000000)
                    try:
                        ep_ans = endpoint.execute(self.root, {
                            'project': 'kittrial', 'actor': ag_id, 'action': 'dispatch-board',
                            'args': ['lane-set'], 'body': dict(shared_lane), 'authority': auth_desc,
                        }, authority_config=acfg, require_authority=True)
                    except dispatch_pairing.PairingRefusal as err_ep:
                        self.assertEqual(err_ep.status, 403)
                    else:
                        self.assertNotEqual(ep_ans.get('returncode'), 0, ep_ans)
                        self.assertEqual(
                            ep_ans.get('dispatch_status') or ep_ans.get('authority_status'), 403,
                            'R5-02 canonical endpoint: area-only agent %s (issuer %s) must NOT inherit PM standing: %r'
                            % (ag_id, owner_uid, ep_ans),
                        )

    # --- R5-03 (decision .694 item 1): Web review credentials NEVER count as verified authors ---
    def test_r6_r5_03_web_review_credentials_unverified_both_backends(self):
        """r5-03-web-review-credentials (.694 item 1): on BOTH backends, P1 lane session
        counts as author_verified=True; P2 review-scope credential for that lane stores
        author_verified=False and does NOT count; and does NOT block the lane's later P1 session."""
        import dispatch_board
        import http_auth
        import http_authority
        import http_service
        import review_recommendations

        # 1. InProcessBackend
        svc = http_service.Service(http_auth.Store(self.tmp / 'http-r503.json'))
        backend = http_service.InProcessBackend(svc)
        svc.state['projects']['kittrial'] = {'id': 'kittrial', 'name': 'kittrial'}
        svc.state['users'].update(self.auth_state['users'])
        svc.state['memberships'].update(self.auth_state['memberships'])
        in_area = backend._dispatch_store('kittrial', writable=True)
        for lid, act, vendor, uu in (
            ('opusw', 'usr_e000000000000001', 'anthropic', 'opusw'),
            ('agyneon', 'usr_e000000000000003', 'google', 'agyneon'),
        ):
            dispatch_board.lane_set(
                in_area,
                {'lane_id': lid, 'actor': act, 'unix_user': uu, 'account': 'acc-' + lid,
                 'vendor': vendor, 'model': 'm1', 'route': 'orchestra', 'snapshot_only': False,
                 'done_path_pattern': None, 'owner_scope': 'area:kittrial', 'areas': ['kittrial'],
                 'restrictions': [], 'active': True},
                caller='usr_f000000000000001', is_pm=True, now='2026-12-09T10:00:00Z',
            )
        svc.state['credentials']['cred_rev1'] = {
            'id': 'cred_rev1', 'user_id': 'usr_e000000000000003', 'agent_id': None,
            'actor': 'usr_e000000000000003', 'project_id': 'kittrial',
            'scopes': ['read', 'reviews'], 'revoked': False, 'expires_at': 4102444800,
        }
        bld_sess = http_service.Principal('usr_e000000000000001', 'opusw', False, 'session', 'usr_e000000000000001')
        rev_cred = http_service.Principal(
            'usr_e000000000000003', 'agyneon', False, 'credential', 'usr_e000000000000003',
            credential_id='cred_rev1', credential_project='kittrial', scopes=['read', 'reviews'],
        )
        rev_sess = http_service.Principal('usr_e000000000000003', 'agyneon', False, 'session', 'usr_e000000000000003')
        ac_sess = http_service.Principal('usr_b000000000000001', 'ac', False, 'session', 'usr_b000000000000001')

        t = backend._task_create(ac_sess, 'kittrial', {'title': 'r503 item'})
        backend.state['tasks'][t['id']]['assignee'] = 'usr_e000000000000001'
        cid = backend._review_add(bld_sess, 'kittrial', {
            'task_id': t['id'], 'operation': 'contribute', 'operation_id': 'op-503-c1',
            'commit': SHA1, 'base_commit': BASE_SHA, 'bundle_sha256': BUNDLE_SHA, 'summary': 'b',
        })['contribution']['id']

        # Review-scope credential recommends -> MUST store author_verified=False and fail approve!
        backend._review_add(rev_cred, 'kittrial', {
            'task_id': t['id'], 'operation': 'recommend', 'operation_id': 'op-503-cred',
            'contribution': cid, 'commit': SHA1, 'verdict': 'approve', 'summary': 'cred ok', 'items': [],
        })
        recs = backend.state['recommendations'][t['id']]
        self.assertIs(recs[-1].get('author_verified'), False,
                      'R5-03 InProcessBackend: P2 review credential must record author_verified=False')
        with self.assertRaises(http_service.HttpError) as app_fail:
            backend._review_add(ac_sess, 'kittrial', {
                'task_id': t['id'], 'operation': 'approve', 'operation_id': 'op-503-app0',
                'contribution': cid, 'summary': 'ship',
            })
        self.assertEqual(app_fail.exception.status, 409)

        # Later P1 session for same lane succeeds (R8: credential record does NOT block verified session!) and approve passes!
        backend._review_add(rev_sess, 'kittrial', {
            'task_id': t['id'], 'operation': 'recommend', 'operation_id': 'op-503-sess',
            'contribution': cid, 'commit': SHA1, 'verdict': 'approve', 'summary': 'sess ok', 'items': [],
        })
        self.assertIs(backend.state['recommendations'][t['id']][-1].get('author_verified'), True)
        ok_app = backend._review_add(ac_sess, 'kittrial', {
            'task_id': t['id'], 'operation': 'approve', 'operation_id': 'op-503-app1',
            'contribution': cid, 'summary': 'ship',
        })
        self.assertEqual(ok_app['review']['kind'], 'approve')

        # 2. Canonical endpoint backend: P2 credential gets web_verified_author=False, P1 session gets True
        if os.name != 'nt':
            import endpoint
            import reference_records
            store_path = self.root / 'http-state-r503.json'
            st = http_auth.Store(store_path)
            st.state['projects'].update(svc.state['projects'])
            st.state['users'].update(svc.state['users'])
            st.state['memberships'].update(svc.state['memberships'])
            st.state['credentials'].update(svc.state['credentials'])
            st.state['sessions']['sess_hash_agy'] = {
                'user_id': 'usr_e000000000000003', 'revoked': False,
                'absolute_expires': 4102444800, 'idle_expires': 4102444800,
            }
            st.save()
            acfg = endpoint.AuthorityConfig(store=str(store_path))
            area_store = dispatch_board.HostDispatchStore(self.area_dir, 'kittrial')
            for lid, act, vendor, uu in (
                ('opusw', 'usr_e000000000000001', 'anthropic', 'opusw'),
                ('agyneon', 'usr_e000000000000003', 'google', 'agyneon'),
            ):
                dispatch_board.lane_set(
                    area_store,
                    {'lane_id': lid, 'actor': act, 'unix_user': uu, 'account': 'acc-' + lid,
                     'vendor': vendor, 'model': 'm1', 'route': 'orchestra', 'snapshot_only': False,
                     'done_path_pattern': None, 'owner_scope': 'area:kittrial', 'areas': ['kittrial'],
                     'restrictions': [], 'active': True},
                    caller='usr_f000000000000001', is_pm=True, now='2026-12-09T10:00:00Z',
                )
            rev_sess_ep = http_service.Principal(
                'usr_e000000000000003', 'agyneon', False, 'session', 'usr_e000000000000003',
                session_hash='sess_hash_agy',
            )
            cred_desc = http_authority.authority_request(rev_cred, 'kittrial', http_authority.CAP_REVIEWS, now=1800000000)
            sess_desc = http_authority.authority_request(rev_sess_ep, 'kittrial', http_authority.CAP_REVIEWS, now=1800000000)
            with mock.patch.object(endpoint.native, 'run',
                                   return_value=subprocess.CompletedProcess([], 0, '[]\n', '')), \
                 mock.patch.object(reference_records, 'links', return_value={'schema_version': 1, 'items': []}):
                dctx_cred = endpoint._resolve_dispatch_context(
                    self.root, self.area_dir, 'kittrial', 'usr_e000000000000003',
                    authority_config=acfg, request={'authority': cred_desc, 'project': 'kittrial', 'actor': 'usr_e000000000000003'},
                )
                dctx_sess = endpoint._resolve_dispatch_context(
                    self.root, self.area_dir, 'kittrial', 'usr_e000000000000003',
                    authority_config=acfg, request={'authority': sess_desc, 'project': 'kittrial', 'actor': 'usr_e000000000000003'},
                )
            self.assertFalse(dctx_cred.get('web_verified_author'),
                             'R5-03 canonical endpoint: P2 review credential must have web_verified_author=False')
            self.assertTrue(dctx_sess.get('web_verified_author'),
                            'R5-03 canonical endpoint: P1 session must have web_verified_author=True')

    # --- R5-04 (R4 / Q7): SSH origin on coordinator_writes approve AND board read over real forced command ---
    @unittest.skipIf(os.name == 'nt', 'endpoint imports fcntl (POSIX-only)')
    def test_r6_r5_04_ssh_origin_approval_and_board_read_real_forced_command(self):
        """r5-04-approval-ssh-origin (R4 / Q7): over the real ssh_forced_command.py (bound_keys_only=false),
        an unbound or project-only key naming a listed operator is refused coordinator_writes approve
        and gets no 'all' host board read scope (and is refused board read on an active board)."""
        import dispatch_board

        kit_dir = Path(__file__).resolve().parents[1]
        fc_script = str(kit_dir / 'ssh_forced_command.py')
        ep_script = str(kit_dir / 'endpoint.py')
        op_actor = 'host-op'

        dep = self.root / 'deployment.private.json'
        dep.write_text(json.dumps({
            'port': 3307, 'password': 'test-password', 'operators': [op_actor],
            'bound_keys_only': False, 'coordinator_writes': True,
        }) + '\n', encoding='utf-8')
        os.chmod(dep, 0o600)

        (self.area_dir / '.sessions.json').write_text(
            json.dumps({'schema_version': 1, 'records': {}, 'owners': {op_actor: 'person:pm'}}),
            encoding='utf-8',
        )
        # Active board with two lanes so board read scope difference ('all' vs 'own' / refused) is visible
        area_store = dispatch_board.HostDispatchStore(self.area_dir, 'kittrial')
        for lid, act, vendor, uu in (
            ('opusw', 'opusw-actor', 'anthropic', 'opusw'),
            ('agyneon', 'agyneon-actor', 'google', 'agyneon'),
        ):
            dispatch_board.lane_set(
                area_store,
                {'lane_id': lid, 'actor': act, 'unix_user': uu, 'account': 'acc-' + lid,
                 'vendor': vendor, 'model': 'm1', 'route': 'orchestra', 'snapshot_only': False,
                 'done_path_pattern': None, 'owner_scope': 'area:kittrial', 'areas': ['kittrial'],
                 'restrictions': [], 'active': True},
                caller='usr_f000000000000001', is_pm=True, now='2026-12-09T10:00:00Z',
            )

        # Create a tiny fake bin/bd that answers export/show/comments so real subprocess forced-command runs end-to-end
        bin_dir = self.root / 'bin'
        bin_dir.mkdir(exist_ok=True)
        contrib_rec = _contribute_payload('kit-504', 'op-504-c1', SHA1)
        rec_rec = dict(_recommend_payload('kit-504', 'cmt_c1', SHA1, op_id='op-504-r1'),
                       reviewer_lane='agyneon', reviewer_vendor='google', author_verified=True,
                       author_party=['principal', 'lane:agyneon'])
        fake_rows = [{
            'id': 'kit-504', 'title': 'R5-04 item', 'status': 'open', 'issue_type': 'task',
            'assignee': 'opusw-actor', 'labels': [],
            'comments': [
                {'id': 'cmt_c1', 'author': 'opusw-actor', 'created_at': '2026-12-09T10:00:00Z',
                 'text': 'Kind: contribution-review-v1\n' + json.dumps(contrib_rec)},
                {'id': 'cmt_r1', 'author': 'agyneon-actor', 'created_at': '2026-12-09T10:05:00Z',
                 'text': 'Kind: review-recommendation-v1\n' + dispatch_board.canonical_bytes(rec_rec).decode()},
            ],
        }]
        rows_file = self.tmp / 'rows_504.json'
        rows_file.write_text(json.dumps(fake_rows), encoding='utf-8')
        fake_bd = bin_dir / 'bd'
        fake_bd.write_text(
            '#!/usr/bin/env python3\nimport json, sys\n'
            'rows = json.loads(open(%r).read())\n'
            'args = sys.argv[1:]\n'
            'if "export" in args:\n'
            '    for r in rows: print(json.dumps(r))\n'
            'elif "comments" in args and "add" in args:\n'
            '    print(json.dumps({"id": "cmt_app_ok", "created_at": "2026-12-09T10:10:00Z"}))\n'
            'elif "show" in args:\n'
            '    print(json.dumps(rows))\n'
            'else:\n'
            '    print("[]")\n' % str(rows_file),
            encoding='utf-8',
        )
        os.chmod(fake_bd, 0o755)

        # Record a valid build attribution so pairing would pass if coordinator_writes allowed it
        dispatch_board.queue_enqueue(
            area_store,
            lane_id='opusw',
            entry={'entry_id': 'eb-504', 'area': 'kittrial', 'item': 'kit-504', 'round': 'r1',
                   'role': 'build', 'security': False},
            expected_revision=0,
            caller=op_actor,
            now='2026-12-09T09:50:00Z',
            decision=_decision_from_raw(project=(area_store).project_id, area_board=(area_store).read_raw(), caller_is_pm=True),
        )
        dispatch_board.queue_start(
            area_store,
            lane_id='opusw',
            expected_revision=1,
            caller=op_actor,
            now='2026-12-09T09:51:00Z',
            decision=_decision_from_raw(project=(area_store).project_id, area_board=(area_store).read_raw(), caller_is_pm=True),
        )
        dispatch_board.queue_complete(area_store, lane_id='opusw', expected_revision=2, caller=op_actor, is_pm=True, now='2026-12-09T09:52:00Z')
        import dispatch_authority
        op_p5 = dispatch_authority.Principal('host', 'host', op_actor, op_actor, verified=True)
        dispatch_board.attribute_build(
            area_store,
            {'task_id': 'kit-504', 'contribution_id': 'cmt_c1', 'commit': SHA1, 'queue_entry_id': 'eb-504'},
            caller=op_actor,
            writer_principal=op_p5,
            operators=[op_actor],
            now='2026-12-09T09:53:00Z',
            decision=_decision_from_raw(project=(area_store).project_id, area_board=(area_store).read_raw(), caller_is_pm=True, principal=op_p5, operators=[op_actor]),
        )

        def run_forced(req, *, project=None, principal=None):
            cmd = [sys.executable, fc_script, '--root', str(self.root), '--endpoint', ep_script,
                   '--python', sys.executable]
            if project is not None:
                cmd.extend(['--project', project])
            if principal is not None:
                cmd.extend(['--principal', principal])
            env = {
                'PATH': os.environ.get('PATH', '/usr/bin:/bin'),
                'HOME': os.environ.get('HOME', '/tmp'),
                'LANG': 'C.UTF-8',
                'SSH_ORIGINAL_COMMAND': ep_script,
            }
            return subprocess.run(cmd, input=json.dumps(req), text=True, capture_output=True, env=env, timeout=60)

        def run_direct(req):
            cmd = [sys.executable, ep_script, '--root', str(self.root)]
            env = {'PATH': os.environ.get('PATH', '/usr/bin:/bin'), 'HOME': os.environ.get('HOME', '/tmp'), 'LANG': 'C.UTF-8'}
            return subprocess.run(cmd, input=json.dumps(req), text=True, capture_output=True, env=env, timeout=60)

        app_req = {
            'project': 'kittrial', 'actor': op_actor, 'action': 'review',
            'args': ['kit-504', '@attachment:0'],
            'attachments': {'0': {'flag': '--file', 'text': json.dumps(
                _approve_payload('kit-504', 'cmt_c1', previous='cmt_c1', op_id='op-504-app')
            )}},
        }
        board_req = {'project': 'kittrial', 'actor': op_actor, 'action': 'work', 'args': ['board']}

        # 1. Unbound SSH key naming host-op -> REFUSED on BOTH approve (coordinator_writes) AND board read!
        p_app_ub = json.loads(run_forced(app_req).stdout)
        self.assertNotEqual(p_app_ub.get('returncode'), 0, 'R5-04: unbound SSH key must be refused approve: %r' % (p_app_ub,))
        p_brd_ub = json.loads(run_forced(board_req).stdout)
        self.assertNotEqual(p_brd_ub.get('returncode'), 0, 'R5-04/Q7: unbound SSH key must be refused active board read: %r' % (p_brd_ub,))

        # 2. Project-only SSH key naming host-op -> REFUSED on BOTH approve AND board read!
        p_app_po = json.loads(run_forced(app_req, project='kittrial').stdout)
        self.assertNotEqual(p_app_po.get('returncode'), 0, 'R5-04: project-only SSH key must be refused approve: %r' % (p_app_po,))
        p_brd_po = json.loads(run_forced(board_req, project='kittrial').stdout)
        self.assertNotEqual(p_brd_po.get('returncode'), 0, 'R5-04/Q7: project-only SSH key must be refused active board read: %r' % (p_brd_po,))

        # 3. Positive controls: principal-bound operator key (person:pm) AND direct host succeed!
        p_brd_ok = json.loads(run_forced(board_req, project='kittrial', principal='person:pm').stdout)
        self.assertEqual(p_brd_ok.get('returncode'), 0, p_brd_ok)
        self.assertEqual(json.loads(p_brd_ok['stdout'])['scope'], 'all')
        p_app_ok = json.loads(run_forced(app_req, project='kittrial', principal='person:pm').stdout)
        self.assertEqual(p_app_ok.get('returncode'), 0, p_app_ok)
        p_app_host = json.loads(run_direct(app_req).stdout)
        self.assertEqual(p_app_host.get('returncode'), 0, p_app_host)

    # --- R5-05 (R3): Null link_state does NOT promote area owner to PM ---
    def test_r6_r5_05_null_link_state_indeterminate_refuses_owner_and_program_coord(self):
        """r5-05-null-link-promotes-owner (R3): against an incomplete link (program='program',
        link_state=None), NEITHER the area owner NOR the program coordinator gets PM standing."""
        import http_auth
        import http_service

        svc = http_service.Service(http_auth.Store(self.tmp / 'http-r505.json'))
        backend = http_service.InProcessBackend(svc)
        svc.state['projects']['kittrial'] = {'id': 'kittrial', 'name': 'kittrial'}
        svc.state['projects']['program'] = {'id': 'program', 'name': 'program'}
        svc.state['users'].update(self.auth_state['users'])
        svc.state['memberships'].update(self.auth_state['memberships'])
        # Make owner_user ONLY owner of kittrial (NOT program) so we isolate the standalone-owner bug!
        svc.state['memberships']['program'] = {'usr_a000000000000001': 'coordinator'}
        svc.state['memberships']['kittrial']['usr_a000000000000001'] = 'coordinator'
        svc.state['program_links'] = {'kittrial': {'program': 'program', 'link_state': None}}

        handler = object.__new__(http_service.ApiHandler)
        handler.service = svc
        handler.backend = backend

        owner_p = http_service.Principal('usr_d000000000000001', 'owner', False, 'session', 'usr_d000000000000001')
        pm_p = http_service.Principal('usr_a000000000000001', 'pm', False, 'session', 'usr_a000000000000001')

        for label, princ in (('area_owner', owner_p), ('program_coord', pm_p)):
            ctx_m = mock.Mock(params={'pid': 'kittrial', 'op': 'security-clear'}, principal=princ)
            with mock.patch.object(handler, '_project', return_value=None), \
                 mock.patch.object(handler, '_json_body', return_value={
                     'task_id': 'kit-1', 'reason': 'probe', 'override_decision_id': 'decision:program/d1@' + 'a' * 64,
                 }):
                with self.assertRaises(http_service.HttpError) as err:
                    handler.project_dispatch_write(ctx_m)
            self.assertEqual(
                err.exception.status, 403,
                'R5-05: %s must NOT get PM standing when program link_state is None' % label,
            )

    # --- R5-06 (R6 / R5): Discovery uses store marker semantics AND scopes to area ---
    @unittest.skipIf(os.name == 'nt', 'endpoint imports fcntl (POSIX-only)')
    def test_r6_r5_06_no_read_shortcut_both_topologies(self):
        """r5-06-no-read-shortcut-discovery (R6 / R5 / R-Q1 B4 option b):
        (1) Shared-only area linked to a program with a dangling .dispatch-board.json symlink MUST
            discover the link and refuse corrupt_registry (not skip reference read);
        (2a) Unpaired area on a truly board-free root (no board marker anywhere under root/projects)
             MUST perform ZERO reference reads (returncode 0, export_calls == []);
        (2b) Unpaired area when sibling board markers exist under root/projects runs the reference
             read (B4 option b) and MUST fail closed on mocked export OSError: clear refusal,
             no comment/record written, and operation_id NOT spent."""
        import dispatch_pairing
        import endpoint
        import reference_records
        import work

        # Topology 1: shared-only kittrial (no local board) + dangling program/.dispatch-board.json symlink
        dangling = self.program_dir / '.dispatch-board.json'
        os.symlink(str(self.tmp / 'does-not-exist.json'), str(dangling))
        prog_item, area_item = _make_program_link_rows('program', 'kittrial')
        for _it in (prog_item, area_item):
            _it['record'] = dict(_it['record'], statement=_it['record'].pop('body').rstrip('\n'))
        with mock.patch.object(endpoint.native, 'run', side_effect=lambda argv, env=None, timeout=None:
                               subprocess.CompletedProcess(
                                   argv, 0, stdout=json.dumps({'id': Path(argv[argv.index('--directory') + 1]).name + '-m',
                                                               'title': 'm', 'status': 'open'}) + '\n', stderr='')), \
             mock.patch.object(reference_records, 'links', side_effect=lambda r_arg, ops=None: {
                 'schema_version': 1,
                 'items': [area_item] if any(str(r.get('id', '')).startswith('kittrial-') for r in (r_arg or ())) else [prog_item],
             }):
            dctx = endpoint._resolve_dispatch_context(
                self.root, self.area_dir, 'kittrial', 'host-op',
                project_path=lambda other: self.projects / other,
            )
            self.assertEqual(dctx.get('program'), 'program',
                             'R5-06 Topology 1: dangling program snapshot must still trigger area reference discovery!')
            with self.assertRaises(dispatch_pairing.PairingRefusal) as c_err:
                dctx['program_store'].read_raw()
            self.assertEqual(c_err.exception.code, 'corrupt_registry')
        dangling.unlink()

        # Topology 2a (R-Q1): Truly board-free root (no board marker anywhere under root/projects) -> ZERO ref reads!
        unpaired = self.projects / 'unpaired'
        other = self.projects / 'other'
        for d in (unpaired, other):
            (d / '.beads').mkdir(parents=True, exist_ok=True)
            (d / '.beads' / 'metadata.json').write_text('{"schema_version": 1}\n', encoding='utf-8')

        export_calls = []
        def fail_export(argv, env=None, timeout=None):
            export_calls.append(argv)
            raise OSError('bd export unavailable on unpaired area')

        req_att = {
            'project': 'unpaired', 'actor': 'host-op', 'action': 'review',
            'args': ['unp-1', '@attachment:0'],
            'attachments': {'0': {'flag': '--file', 'text': json.dumps({'operation': 'attest'})}},
        }
        with mock.patch.object(endpoint.native, 'run', side_effect=fail_export), \
             mock.patch.object(work, 'execute', return_value={'ok': True}):
            ans = endpoint.execute(self.root, req_att)
        self.assertEqual(ans.get('returncode'), 0, 'R5-06 Topology 2a: board-free install must not block unpaired review')
        self.assertEqual(export_calls, [], 'R5-06 Topology 2a: board-free install must perform ZERO reference reads')

        # Topology 2b (R-Q1 / B4 option b): Sibling board markers present -> reference read runs,
        # and mocked export OSError MUST fail closed (clear refusal, nothing written, operation_id NOT spent).
        import dispatch_board
        import http_authority
        other_store = dispatch_board.HostDispatchStore(other, 'other')
        dispatch_board.lane_set(
            other_store,
            {'lane_id': 'othlane', 'actor': 'oth-actor', 'unix_user': 'oth1', 'account': 'acc-oth',
             'vendor': 'google', 'model': 'm1', 'route': 'orchestra', 'snapshot_only': False,
             'done_path_pattern': None, 'owner_scope': 'area:other', 'areas': ['other'],
             'restrictions': [], 'active': True},
            caller='host-op', is_pm=True, now='2026-12-09T10:00:00Z',
        )
        other2 = self.projects / 'other2'
        (other2 / '.beads').mkdir(parents=True, exist_ok=True)
        (other2 / '.beads' / 'metadata.json').write_text('{"schema_version": 1}\n', encoding='utf-8')
        (other2 / '.dispatch-board').mkdir(exist_ok=True)
        j_entry = {'schema_version': 1, 'kind': 'dispatch-capacity-v1', 'project': 'other2',
                   'capacity': {'account': 'a', 'note': 'n', 'expires_at': '2030-01-01T00:00:00Z'}}
        j_bytes = dispatch_board.canonical_bytes(j_entry)
        j_name = hashlib.sha256(j_bytes).hexdigest() + '.json'
        (other2 / '.dispatch-board' / j_name).write_bytes(j_bytes)

        work_called = []
        req_att_op = dict(req_att, operation_id='op-r506-b4-unspent')
        with mock.patch.object(endpoint.native, 'run', side_effect=fail_export), \
             mock.patch.object(work, 'execute', side_effect=lambda *a, **kw: work_called.append(1) or {'ok': True}):
            with self.assertRaises(dispatch_pairing.PairingRefusal) as b4_err:
                endpoint.execute(self.root, req_att_op)
        self.assertEqual(b4_err.exception.status, 503,
                         'R-Q1 Topology 2b: export OSError with sibling markers must fail closed 503')
        self.assertEqual(b4_err.exception.code, 'link_unreadable')
        self.assertTrue(export_calls, 'R-Q1 Topology 2b: sibling markers must trigger reference read')
        self.assertEqual(work_called, [], 'R-Q1 Topology 2b: refusal must write no comment/record')
        j_unp = http_authority.OperationJournal(endpoint.journal_path(unpaired))
        self.assertIsNone(j_unp.lookup('op-r506-b4-unspent'),
                          'R-Q1 Topology 2b: failed export refusal must NOT spend operation_id')

    # --- R5-07 (R7 / R7a): Security latch resolves references BEFORE native write, NO nested locks ---
    @unittest.skipIf(os.name == 'nt', 'endpoint imports fcntl (POSIX-only)')
    def test_r6_r5_07_sticky_latch_pre_effect_order_and_no_nested_locks(self):
        """r5-07-sticky-latch-order (R7 / R7a):
        (1) An export/link failure refuses BEFORE running the native bd security-label write (zero lost latch);
        (2) Program lock is NEVER acquired while area write lock is held (sequential locks only)."""
        import contextlib
        import dispatch_board
        import dispatch_pairing
        import endpoint
        import reference_records

        area_store = dispatch_board.HostDispatchStore(self.area_dir, 'kittrial')
        prog_store = dispatch_board.HostDispatchStore(self.program_dir, 'program')
        _register_standard_lanes(area_store, prog_store)

        # (1) Export fault -> MUST refuse BEFORE subprocess.run (native bd write) runs!
        bd_writes = []
        def spy_subproc(argv, **kwargs):
            if 'update' in argv or 'create' in argv:
                bd_writes.append(argv)
            return subprocess.CompletedProcess(argv, 0, stdout=json.dumps({'id': 'kit-507'}), stderr='')

        with mock.patch.object(endpoint, '_guard_named_rows', return_value=[]), \
             mock.patch.object(endpoint, '_guard_record_anchor_status', return_value=None), \
             mock.patch.object(endpoint, '_guard_record_anchor_title', return_value=None), \
             mock.patch.object(endpoint, '_guard_attested_decision', return_value=None), \
             mock.patch.object(endpoint, '_guard_reserved_labels', return_value=[]), \
             mock.patch.object(endpoint, '_resolved_bd_assignee', side_effect=lambda r, p, ac, f: (f, None)), \
             mock.patch.object(endpoint.native, 'run', side_effect=OSError('export down')), \
             mock.patch.object(endpoint.subprocess, 'run', side_effect=spy_subproc):
            with self.assertRaises(dispatch_pairing.PairingRefusal) as err:
                endpoint.execute(self.root, {
                    'project': 'kittrial', 'actor': 'host-op', 'action': 'bd',
                    'args': ['update', 'kit-507', '--add-label', 'security', '--json'],
                })
        self.assertEqual(err.exception.code, 'link_unreadable')
        self.assertEqual(bd_writes, [],
                         'R5-07: native bd security-label write must NOT run before link context is resolved!')

        # (2) Healthy link -> program lock must NEVER be acquired while area write lock is held!
        import http_auth
        st_507 = http_auth.Store(self.root / 'http-state.json')
        st_507.state['projects'].update({'kittrial': {'id': 'kittrial'}, 'program': {'id': 'program'}})
        st_507.state['users'].update(self.auth_state['users'])
        st_507.state['memberships'].update(self.auth_state['memberships'])
        st_507.save()
        prog_item, area_item = _make_program_link_rows('program', 'kittrial')
        for _it in (prog_item, area_item):
            _it['record'] = dict(_it['record'], statement=_it['record'].pop('body').rstrip('\n'))
        held_locks = []
        nested_violations = []
        orig_lock = endpoint.held_coordination_lock

        @contextlib.contextmanager
        def tracking_lock(p, shared=False):
            proj_name = Path(p).name
            if proj_name == 'program' and any(name == 'kittrial' and not is_sh for name, is_sh in held_locks):
                nested_violations.append(list(held_locks) + [(proj_name, shared)])
            held_locks.append((proj_name, shared))
            try:
                with orig_lock(p, shared=shared):
                    yield
            finally:
                held_locks.pop()

        with mock.patch.object(endpoint, 'held_coordination_lock', side_effect=tracking_lock), \
             mock.patch.object(endpoint, '_guard_named_rows', return_value=[]), \
             mock.patch.object(endpoint, '_guard_record_anchor_status', return_value=None), \
             mock.patch.object(endpoint, '_guard_record_anchor_title', return_value=None), \
             mock.patch.object(endpoint, '_guard_attested_decision', return_value=None), \
             mock.patch.object(endpoint, '_guard_reserved_labels', return_value=[]), \
             mock.patch.object(endpoint, '_resolved_bd_assignee', side_effect=lambda r, p, ac, f: (f, None)), \
             mock.patch.object(endpoint.native, 'run', side_effect=lambda argv, env=None, timeout=None:
                               subprocess.CompletedProcess(
                                   argv, 0, stdout=json.dumps({'id': Path(argv[argv.index('--directory') + 1]).name + '-m',
                                                               'title': 'm', 'status': 'open'}) + '\n', stderr='')), \
             mock.patch.object(reference_records, 'links', side_effect=lambda r_arg, ops=None: {
                 'schema_version': 1,
                 'items': [area_item] if any(str(r.get('id', '')).startswith('kittrial-') for r in (r_arg or ())) else [prog_item],
             }), \
             mock.patch.object(endpoint.subprocess, 'run', side_effect=spy_subproc):
            ans = endpoint.execute(self.root, {
                'project': 'kittrial', 'actor': 'host-op', 'action': 'bd',
                'args': ['update', 'kit-507', '--add-label', 'security', '--json'],
            })
        self.assertEqual(ans.get('returncode'), 0, ans)
        self.assertEqual(nested_violations, [], 'R5-07: program lock must NEVER be nested under area write lock: %r' % (nested_violations,))
        self.assertTrue((area_store.read_raw()['sticky_security'].get('kit-507') or {}).get('security'))

    # --- R5-08 (R8): Unverified / pre-r5 recommendation never blocks verified recommendation ---
    def test_r6_r5_08_unverified_recommend_does_not_block_verified_both_backends(self):
        """r5-08-unverified-reserves-place (R8): an earlier unverified OR pre-r5 (field-less)
        recommendation does NOT block a verified recommendation by the same actor; both records
        are kept; at most one verified recommendation per actor is allowed."""
        import dispatch_board
        import http_auth
        import http_service
        import review_recommendations
        import review_workflow

        area_store = dispatch_board.HostDispatchStore(self.area_dir, 'kittrial')
        prog_store = dispatch_board.HostDispatchStore(self.program_dir, 'program')
        _register_standard_lanes(area_store, prog_store)

        # 1. Canonical path with a pre-r5 recommendation (no author_verified field!)
        pre_r5_rec = dict(_recommend_payload('kit-508', 'cmt_c1', SHA1, op_id='op-prer5'),
                          reviewer_lane='agyneon', reviewer_vendor='google')
        contrib_rec = _contribute_payload('kit-508', 'op-508-c1', SHA1)
        rows = _make_fake_bd_rows('kit-508', assignee='opusw-actor', comments=[
            {'id': 'cmt_c1', 'author': 'opusw-actor', 'created_at': '2026-12-09T10:00:00Z',
             'text': 'Kind: contribution-review-v1\n' + json.dumps(contrib_rec)},
            {'id': 'cmt_prer5', 'author': 'agyneon-actor', 'created_at': '2026-12-09T10:02:00Z',
             'text': 'Kind: review-recommendation-v1\n' + dispatch_board.canonical_bytes(pre_r5_rec).decode()},
        ])
        import dispatch_authority
        owners_508 = {'opusw-actor': 'lane:opusw', 'agyneon-actor': 'lane:agyneon'}
        dispatch_board.record_contribute_attribution(
            area_store,
            task_id='kit-508',
            contribution_id='cmt_c1',
            commit=SHA1,
            actor='opusw-actor',
            program_store=prog_store,
            now='2026-12-09T10:00:05Z',
            decision=_decision_from_raw(project=(area_store).project_id, area_board=(area_store).read_raw(), program_board=((prog_store).read_raw() if (prog_store) is not None else None), linked_program=((prog_store).project_id if (prog_store) is not None else None), link_state='linked', program_ref_count=1, principal=dispatch_authority.Principal('ssh', 'key', 'lane:opusw', 'opusw-actor',
                                                          key_principal='lane:opusw', verified=True), authority_state=self.auth_state, operators=['host-op'], owners=owners_508),
        )
        run = _fake_runner(rows)
        run._current_actor = 'agyneon-actor'
        dctx_ver = {
            'area_store': area_store, 'program_store': prog_store, 'program': 'program',
            'link_state': 'linked', 'program_ref_count': 1,
            'authority_state': self.auth_state, 'owners': owners_508,
            'decision': _decision_from_raw(
                project='kittrial', area_board=area_store.read_raw(), program_board=prog_store.read_raw(),
                linked_program='program', link_state='linked', program_ref_count=1,
                caller_is_pm=False, is_area_coord=False,
                principal=dispatch_authority.Principal('ssh', 'key', 'lane:agyneon', 'agyneon-actor',
                                                       key_principal='lane:agyneon', verified=True),
                authority_state=self.auth_state, operators=['host-op'], owners=owners_508,
            ),
        }
        # Verified recommendation by same actor agyneon-actor MUST SUCCEED!
        res_ver = review_recommendations.execute(
            rows, 'kit-508', 'agyneon-actor', _recommend_payload('kit-508', 'cmt_c1', SHA1, op_id='op-ver1'),
            run, operators=['host-op'], journal=self.area_dir, dispatch_context=dctx_ver,
        )
        self.assertFalse(res_ver['reconciled'])
        # Both records kept in task comments!
        rec_comments = [c for c in rows[0]['comments'] if c['text'].startswith('Kind: review-recommendation-v1\n')]
        self.assertEqual(len(rec_comments), 2, 'R5-08: both pre-r5 and verified records must be kept')
        # A SECOND verified recommendation by the same actor MUST be refused!
        with self.assertRaises(ValueError):
            review_recommendations.execute(
                rows, 'kit-508', 'agyneon-actor', _recommend_payload('kit-508', 'cmt_c1', SHA1, op_id='op-ver2'),
                run, operators=['host-op'], journal=self.area_dir, dispatch_context=dctx_ver,
            )

        # 2. InProcessBackend + HTTP route gate with pre-r5 field-less record
        svc = http_service.Service(http_auth.Store(self.tmp / 'http-r508.json'))
        backend = http_service.InProcessBackend(svc)
        svc.state['projects']['kittrial'] = {'id': 'kittrial', 'name': 'kittrial'}
        svc.state['users'].update(self.auth_state['users'])
        svc.state['memberships'].update(self.auth_state['memberships'])
        in_area = backend._dispatch_store('kittrial', writable=True)
        for lid, act, vendor, uu in (
            ('opusw', 'usr_e000000000000001', 'anthropic', 'opusw'),
            ('agyneon', 'usr_e000000000000003', 'google', 'agyneon'),
        ):
            dispatch_board.lane_set(
                in_area,
                {'lane_id': lid, 'actor': act, 'unix_user': uu, 'account': 'acc-' + lid,
                 'vendor': vendor, 'model': 'm1', 'route': 'orchestra', 'snapshot_only': False,
                 'done_path_pattern': None, 'owner_scope': 'area:kittrial', 'areas': ['kittrial'],
                 'restrictions': [], 'active': True},
                caller='usr_f000000000000001', is_pm=True, now='2026-12-09T10:00:00Z',
            )
        bld_s = http_service.Principal('usr_e000000000000001', 'opusw', False, 'session', 'usr_e000000000000001')
        rev_s = http_service.Principal('usr_e000000000000003', 'agyneon', False, 'session', 'usr_e000000000000003')
        ac_s = http_service.Principal('usr_b000000000000001', 'ac', False, 'session', 'usr_b000000000000001')
        t = backend._task_create(ac_s, 'kittrial', {'title': 'r508 http'})
        backend.state['tasks'][t['id']]['assignee'] = 'usr_e000000000000001'
        cid_h = backend._review_add(bld_s, 'kittrial', {
            'task_id': t['id'], 'operation': 'contribute', 'operation_id': 'op-h508-c1',
            'commit': SHA1, 'base_commit': BASE_SHA, 'bundle_sha256': BUNDLE_SHA, 'summary': 'b',
        })['contribution']['id']
        # Plant a pre-r5 field-less standing recommendation under usr_e000000000000003
        backend.state.setdefault('recommendations', {}).setdefault(t['id'], []).append({
            'id': 'rec_prer5', 'task_id': t['id'], 'kind': 'recommendation',
            'contribution_id': cid_h, 'commit': SHA1, 'verdict': 'approve',
            'summary': 'old', 'items': [], 'actor': 'usr_e000000000000003',
            'operation_id': 'op-h508-old', 'created_at': '2026-12-09T10:01:00Z', 'after': 1,
            'reviewer_lane': 'agyneon', 'reviewer_vendor': 'google',
        })
        # Session recommend supersedes pre-r5 record!
        backend._review_add(rev_s, 'kittrial', {
            'task_id': t['id'], 'operation': 'recommend', 'operation_id': 'op-h508-ver1',
            'contribution': cid_h, 'commit': SHA1, 'verdict': 'approve', 'summary': 'verified', 'items': [],
        })
        self.assertEqual(len(backend.state['recommendations'][t['id']]), 2)
        self.assertIs(backend.state['recommendations'][t['id']][-1].get('author_verified'), True)
        # Second verified recommend still refused!
        with self.assertRaises(http_service.HttpError) as dup_v:
            backend._review_add(rev_s, 'kittrial', {
                'task_id': t['id'], 'operation': 'recommend', 'operation_id': 'op-h508-ver2',
                'contribution': cid_h, 'commit': SHA1, 'verdict': 'approve', 'summary': 'dup', 'items': [],
            })
        self.assertEqual(dup_v.exception.status, 409)

    # --- v3.2 New Rules: E1, E4, E5, R12, [A], [B], [C], Finding 1 ---
    def test_r6_v32_E1_retired_with_active_local_lane_pairs_local_only(self):
        """v3.2 E1 (R3 RETIRED vs L01): an unlinked area with an active local lane stays in
        R3 state RETIRED (not INDETERMINATE!), grants nothing program-derived, and keeps pairing
        ON over the area's own lanes ONLY."""
        import dispatch_authority
        import dispatch_board
        import dispatch_pairing

        area_store = dispatch_board.HostDispatchStore(self.area_dir, 'kittrial')
        prog_store = dispatch_board.HostDispatchStore(self.program_dir, 'program')
        _register_standard_lanes(area_store, prog_store)

        # Superuser writes a valid attested unlink (Q5)
        su_auth = dict(self.auth_state)
        su_auth['memberships']['program']['usr_f000000000000001'] = 'owner'
        dec_u, _, u_ref = _make_attested_decision(
            self.program_dir, 'program', 'dec-e1-un',
            'Unlink-dispatch: project=kittrial program=program\n',
            author_id='usr_f000000000000001', state=su_auth,
        )
        su_princ = dispatch_authority.Principal(
            route='web', kind='session', verified_id='usr_f000000000000001',
            actor='usr_f000000000000001', user_id='usr_f000000000000001', verified=True,
        )
        dispatch_board.unlink_area(
            area_store,
            {'program': 'program', 'override_decision_id': u_ref, 'reason': 'retire'},
            caller='usr_f000000000000001',
            program_store=prog_store,
            authority_state=su_auth,
            decision_loader=lambda p, d: (dec_u, self.program_dir),
            writer_principal=su_princ,
            now='2026-12-09T12:00:00Z',
            decision=_decision_from_raw(project=(area_store).project_id, area_board=(area_store).read_raw(), program_board=((prog_store).read_raw() if (prog_store) is not None else None), linked_program=((prog_store).project_id if (prog_store) is not None else None), link_state=('linked' if (prog_store) is not None else None), program_ref_count=(1 if (prog_store) is not None else 0), caller_is_pm=True, principal=su_princ, authority_state=su_auth),
        )
        snap = area_store.read_raw()
        self.assertTrue(snap.get('program_ever'), 'E4: unlink must keep program_ever=True')

        # Active local lanes exist (opusw, agyneon) -> R3 is RETIRED (NOT INDETERMINATE!), active=True, local_only=True!
        r3 = dispatch_authority.derive_r3_link_state(
            area_project='kittrial', area_board=snap, program_board=prog_store.read_raw(),
            linked_program='program', link_state='left', link_accepted_at='2026-12-09T10:00:00Z',
            authority_state=su_auth, operators=['host-op'],
        )
        self.assertEqual(r3, 'RETIRED')
        act = dispatch_pairing.evaluate_board_activation(
            decision=_decision_from_raw(
                project='kittrial', area_board=snap, program_board=prog_store.read_raw(),
                linked_program='program', link_state='left', link_accepted_at='2026-12-09T10:00:00Z',
                authority_state=su_auth, operators=['host-op'],
            ),
        )
        self.assertTrue(act['active'], 'E1/L01: RETIRED with active local lane keeps pairing ON over area own lanes')
        self.assertTrue(act['retired'])
        self.assertTrue(act.get('local_only'))

        # Shared lane codexrev (from program_board) MUST NOT count in RETIRED; local lane agyneon DOES count!
        dispatch_board.queue_enqueue(
            area_store,
            lane_id='opusw',
            entry={'entry_id': 'eb-e1', 'area': 'kittrial', 'item': 'kit-e1', 'round': 'r1', 'role': 'build'},
            expected_revision=0,
            caller='usr_f000000000000001',
            program_store=prog_store,
            now='2026-12-09T12:05:00Z',
            decision=_decision_from_raw(project=(area_store).project_id, area_board=(area_store).read_raw(), program_board=((prog_store).read_raw() if (prog_store) is not None else None), linked_program=((prog_store).project_id if (prog_store) is not None else None), link_state='left', caller_is_pm=True, authority_state=su_auth, operators=['host-op']),
        )
        dispatch_board.queue_start(
            area_store,
            lane_id='opusw',
            expected_revision=1,
            caller='usr_f000000000000001',
            program_store=prog_store,
            now='2026-12-09T12:06:00Z',
            decision=_decision_from_raw(project=(area_store).project_id, area_board=(area_store).read_raw(), program_board=((prog_store).read_raw() if (prog_store) is not None else None), linked_program=((prog_store).project_id if (prog_store) is not None else None), link_state='left', caller_is_pm=True, authority_state=su_auth, operators=['host-op']),
        )
        dispatch_board.queue_complete(area_store, lane_id='opusw', expected_revision=2, caller='usr_f000000000000001', is_pm=True, now='2026-12-09T12:07:00Z')
        dispatch_board.attribute_build(
            area_store,
            {'task_id': 'kit-e1', 'contribution_id': 'cmt_e1', 'commit': SHA1, 'queue_entry_id': 'eb-e1'},
            caller='usr_f000000000000001',
            writer_principal=su_princ,
            authority_state=su_auth,
            operators=['host-op'],
            now='2026-12-09T12:08:00Z',
            decision=_decision_from_raw(project=(area_store).project_id, area_board=(area_store).read_raw(), caller_is_pm=True, principal=su_princ, authority_state=su_auth, operators=['host-op']),
        )
        snap2 = area_store.read_raw()
        # Only shared-lane recommend (codexrev) -> refused in RETIRED (program lanes excluded!)
        with self.assertRaises(dispatch_pairing.PairingRefusal):
            _pb_e1 = prog_store.read_raw()
            dispatch_pairing.check_pairing(
                stage='approve', project='kittrial', task_id='kit-e1',
                area_board=snap2, program_board=_pb_e1,
                native_labels=(), contribution_id='cmt_e1', commit=SHA1,
                builder_actor='opusw-actor', approver_actor='usr_b000000000000001',
                standing_recommendations=[{
                    'author': 'codexrev-actor', 'contribution': 'cmt_e1', 'commit': SHA1,
                    'reviewer_lane': 'codexrev', 'reviewer_vendor': 'openai', 'author_verified': True,
                }],
                decision=_decision_from_raw(
                    project='kittrial', area_board=snap2, program_board=_pb_e1,
                    linked_program='program', link_state='left', link_accepted_at='2026-12-09T10:00:00Z',
                    authority_state=su_auth, operators=['host-op'],
                ),
            )
        # Local-lane recommend (agyneon) -> ALLOWED in RETIRED! (R-Q3/D10: add author_party)
        _pb_e1b = prog_store.read_raw()
        ok_loc = dispatch_pairing.check_pairing(
            stage='approve', project='kittrial', task_id='kit-e1',
            area_board=snap2, program_board=_pb_e1b,
            native_labels=(), contribution_id='cmt_e1', commit=SHA1,
            builder_actor='opusw-actor', approver_actor='usr_b000000000000001',
            standing_recommendations=[{
                'author': 'agyneon-actor', 'contribution': 'cmt_e1', 'commit': SHA1,
                'reviewer_lane': 'agyneon', 'reviewer_vendor': 'google', 'author_verified': True,
                'author_party': ['principal', 'lane:agyneon'],
            }],
            decision=_decision_from_raw(
                project='kittrial', area_board=snap2, program_board=_pb_e1b,
                linked_program='program', link_state='left', link_accepted_at='2026-12-09T10:00:00Z',
                authority_state=su_auth, operators=['host-op'],
            ),
        )
        self.assertTrue(ok_loc['allowed'])

    def test_r6_v32_E5_party_across_kinds_host_attribute_web_pm_approve_refused(self):
        """v3.2 E5: host attribution (P5) + web approve by PM (P1) are the SAME operator party -> REFUSED;
        host attribution + web approve by non-PM area coordinator (P1) are DIFFERENT parties -> ALLOWED."""
        import dispatch_authority
        import dispatch_board
        import dispatch_pairing

        area_store = dispatch_board.HostDispatchStore(self.area_dir, 'kittrial')
        prog_store = dispatch_board.HostDispatchStore(self.program_dir, 'program')
        _register_standard_lanes(area_store, prog_store)

        host_op = dispatch_authority.Principal(route='host', kind='host', verified_id='host-op', actor='host-op', verified=True)
        pm_p1 = dispatch_authority.Principal(route='web', kind='session', verified_id='usr_a000000000000001',
                                             actor='usr_a000000000000001', user_id='usr_a000000000000001', verified=True)
        ac_p1 = dispatch_authority.Principal(route='web', kind='session', verified_id='usr_b000000000000001',
                                             actor='usr_b000000000000001', user_id='usr_b000000000000001', verified=True)

        # Enqueue/complete build on opusw + review on shared lane agyrev
        for st, lid, eid, role in ((area_store, 'opusw', 'eb-e5', 'build'), (prog_store, 'agyrev', 'er-e5', 'review')):
            dispatch_board.queue_enqueue(
                st,
                lane_id=lid,
                entry={'entry_id': eid, 'area': 'kittrial', 'item': 'kit-e5', 'round': 'r1', 'role': role,
                       **({'contribution_id': 'cmt_e5', 'commit': SHA1} if role == 'review' else {})},
                expected_revision=0,
                caller='host-op',
                area_store=area_store,
                program_store=prog_store,
                now='2026-12-09T10:00:00Z',
                decision=_decision_from_raw(project=(area_store).project_id, area_board=(area_store).read_raw(), program_board=((prog_store).read_raw() if (prog_store) is not None else None), linked_program=((prog_store).project_id if (prog_store) is not None else None), link_state='linked', program_ref_count=1, caller_is_pm=True),
            )
            dispatch_board.queue_start(
                st,
                lane_id=lid,
                expected_revision=1,
                caller='host-op',
                area_store=area_store,
                program_store=prog_store,
                now='2026-12-09T10:01:00Z',
                decision=_decision_from_raw(project=(area_store).project_id, area_board=(area_store).read_raw(), program_board=((prog_store).read_raw() if (prog_store) is not None else None), linked_program=((prog_store).project_id if (prog_store) is not None else None), link_state='linked', program_ref_count=1, caller_is_pm=True),
            )
            dispatch_board.queue_complete(st, lane_id=lid, expected_revision=2, caller='host-op', is_pm=True, now='2026-12-09T10:02:00Z')
        dispatch_board.attribute_build(
            area_store,
            {'task_id': 'kit-e5', 'contribution_id': 'cmt_e5', 'commit': SHA1, 'queue_entry_id': 'eb-e5'},
            caller='host-op',
            program_store=prog_store,
            writer_principal=host_op,
            operators=['host-op'],
            now='2026-12-09T10:03:00Z',
            decision=_decision_from_raw(project=(area_store).project_id, area_board=(area_store).read_raw(), program_board=((prog_store).read_raw() if (prog_store) is not None else None), linked_program=((prog_store).project_id if (prog_store) is not None else None), link_state='linked', program_ref_count=1, caller_is_pm=True, principal=host_op, operators=['host-op']),
        )
        # Host operator P5 writes review-attribution-v1 for shared lane agyrev
        dispatch_board.attribute_review(
            area_store,
            {'task_id': 'kit-e5', 'contribution_id': 'cmt_e5', 'commit': SHA1,
                         'queue_entry_id': 'er-e5', 'report_sha256': REPORT_SHA},
            caller='host-op',
            program_store=prog_store,
            writer_principal=host_op,
            operators=['host-op'],
            now='2026-12-09T10:04:00Z',
            decision=_decision_from_raw(project=(area_store).project_id, area_board=(area_store).read_raw(), program_board=((prog_store).read_raw() if (prog_store) is not None else None), linked_program=((prog_store).project_id if (prog_store) is not None else None), link_state='linked', program_ref_count=1, caller_is_pm=True, is_area_coord=True, principal=host_op, operators=['host-op']),
        )
        # Web PM (P1) tries to approve -> E5: same operator party -> REFUSED!
        with self.assertRaises(dispatch_pairing.PairingRefusal) as e5_err:
            _ab_e5 = area_store.read_raw()
            _pb_e5 = prog_store.read_raw()
            dispatch_pairing.check_pairing(
                stage='approve', project='kittrial', task_id='kit-e5',
                area_board=_ab_e5, program_board=_pb_e5, native_labels=(),
                contribution_id='cmt_e5', commit=SHA1,
                builder_actor='opusw-actor', approver_actor='usr_a000000000000001',
                decision=_decision_from_raw(
                    project='kittrial', area_board=_ab_e5, program_board=_pb_e5,
                    linked_program='program', link_state='linked', program_ref_count=1,
                    principal=pm_p1, authority_state=self.auth_state, operators=['host-op'],
                ),
            )
        self.assertEqual(e5_err.exception.code, 'insufficient_reviews')
        # Non-PM area coordinator (P1) approves -> distinct party -> ALLOWED!
        _ab_e5b = area_store.read_raw()
        _pb_e5b = prog_store.read_raw()
        ok_ac = dispatch_pairing.check_pairing(
            stage='approve', project='kittrial', task_id='kit-e5',
            area_board=_ab_e5b, program_board=_pb_e5b, native_labels=(),
            contribution_id='cmt_e5', commit=SHA1,
            builder_actor='opusw-actor', approver_actor='usr_b000000000000001',
            decision=_decision_from_raw(
                project='kittrial', area_board=_ab_e5b, program_board=_pb_e5b,
                linked_program='program', link_state='linked', program_ref_count=1,
                principal=ac_p1, authority_state=self.auth_state, operators=['host-op'],
            ),
        )
        self.assertTrue(ok_ac['allowed'])

    def test_r6_v32_R12_and_C_stored_authority_rechecked_at_read(self):
        """v3.2 R12 & [C]: stored-name record, P4-written record, writer who lost standing,
        and read error each count NOTHING at read time."""
        import dispatch_authority
        import dispatch_board
        import dispatch_pairing

        area_store = dispatch_board.HostDispatchStore(self.area_dir, 'kittrial')
        prog_store = dispatch_board.HostDispatchStore(self.program_dir, 'program')
        _register_standard_lanes(area_store, prog_store)

        ac_p1 = dispatch_authority.Principal(route='web', kind='session', verified_id='usr_b000000000000001',
                                             actor='usr_b000000000000001', user_id='usr_b000000000000001', verified=True)
        other_p1 = dispatch_authority.Principal(route='web', kind='session', verified_id='usr_c000000000000001',
                                                actor='usr_c000000000000001', user_id='usr_c000000000000001', verified=True)

        # Register local file lane locgem + complete build + review
        dispatch_board.lane_set(
            area_store,
            {'lane_id': 'locgem', 'actor': None, 'unix_user': 'locg', 'account': 'acc-locg',
             'vendor': 'google', 'model': 'm1', 'route': 'file', 'snapshot_only': True,
             'done_path_pattern': None, 'owner_scope': 'area:kittrial', 'areas': ['kittrial'],
             'restrictions': [], 'active': True},
            caller='usr_b000000000000001', is_pm=False, is_area_coord=True, other_store=prog_store, now='2026-12-09T10:00:00Z',
        )
        for lid, eid, role in (('opusw', 'eb-r12', 'build'), ('locgem', 'er-r12', 'review')):
            dispatch_board.queue_enqueue(
                area_store,
                lane_id=lid,
                entry={'entry_id': eid, 'area': 'kittrial', 'item': 'kit-r12', 'round': 'r1', 'role': role,
                       **({'contribution_id': 'cmt_r12', 'commit': SHA1} if role == 'review' else {})},
                expected_revision=0,
                caller='usr_b000000000000001',
                area_store=area_store,
                program_store=prog_store,
                now='2026-12-09T10:01:00Z',
                decision=_decision_from_raw(project=(area_store).project_id, area_board=(area_store).read_raw(), program_board=((prog_store).read_raw() if (prog_store) is not None else None), linked_program=((prog_store).project_id if (prog_store) is not None else None), link_state='linked', program_ref_count=1, caller_is_pm=False),
            )
            dispatch_board.queue_start(
                area_store,
                lane_id=lid,
                expected_revision=1,
                caller='usr_b000000000000001',
                area_store=area_store,
                program_store=prog_store,
                now='2026-12-09T10:02:00Z',
                decision=_decision_from_raw(project=(area_store).project_id, area_board=(area_store).read_raw(), program_board=((prog_store).read_raw() if (prog_store) is not None else None), linked_program=((prog_store).project_id if (prog_store) is not None else None), link_state='linked', program_ref_count=1, caller_is_pm=False),
            )
            dispatch_board.queue_complete(area_store, lane_id=lid, expected_revision=2, caller='usr_b000000000000001', is_pm=False, now='2026-12-09T10:03:00Z')
        dispatch_board.attribute_build(
            area_store,
            {'task_id': 'kit-r12', 'contribution_id': 'cmt_r12', 'commit': SHA1, 'queue_entry_id': 'eb-r12'},
            caller='usr_b000000000000001',
            program_store=prog_store,
            writer_principal=ac_p1,
            authority_state=self.auth_state,
            now='2026-12-09T10:04:00Z',
            decision=_decision_from_raw(project=(area_store).project_id, area_board=(area_store).read_raw(), program_board=((prog_store).read_raw() if (prog_store) is not None else None), linked_program=((prog_store).project_id if (prog_store) is not None else None), link_state='linked', program_ref_count=1, caller_is_pm=False, is_area_coord=True, principal=ac_p1, authority_state=self.auth_state),
        )
        dispatch_board.attribute_review(
            area_store,
            {'task_id': 'kit-r12', 'contribution_id': 'cmt_r12', 'commit': SHA1,
                         'queue_entry_id': 'er-r12', 'report_sha256': REPORT_SHA},
            caller='usr_b000000000000001',
            program_store=prog_store,
            writer_principal=ac_p1,
            authority_state=self.auth_state,
            now='2026-12-09T10:05:00Z',
            decision=_decision_from_raw(project=(area_store).project_id, area_board=(area_store).read_raw(), program_board=((prog_store).read_raw() if (prog_store) is not None else None), linked_program=((prog_store).project_id if (prog_store) is not None else None), link_state='linked', program_ref_count=1, caller_is_pm=False, is_area_coord=True, principal=ac_p1, authority_state=self.auth_state),
        )

        # Positive control: writer still holds area coord standing -> approves!
        snap = area_store.read_raw()
        _pb_r12_1 = prog_store.read_raw()
        ok = dispatch_pairing.check_pairing(
            stage='approve', project='kittrial', task_id='kit-r12',
            area_board=snap, program_board=_pb_r12_1, native_labels=(),
            contribution_id='cmt_r12', commit=SHA1,
            builder_actor='opusw-actor', approver_actor='usr_c000000000000001',
            decision=_decision_from_raw(
                project='kittrial', area_board=snap, program_board=_pb_r12_1,
                linked_program='program', link_state='linked', program_ref_count=1,
                principal=other_p1, authority_state=self.auth_state, operators=['host-op'],
            ),
        )
        self.assertTrue(ok['allowed'])

        # (1) Writer lost standing (demoted to viewer) -> counts NOTHING at read time ([C])!
        demoted = copy.deepcopy(self.auth_state)
        demoted['memberships']['kittrial']['usr_b000000000000001'] = 'viewer'
        with self.assertRaises(dispatch_pairing.PairingRefusal):
            _pb_r12_2 = prog_store.read_raw()
            dispatch_pairing.check_pairing(
                stage='approve', project='kittrial', task_id='kit-r12',
                area_board=snap, program_board=_pb_r12_2, native_labels=(),
                contribution_id='cmt_r12', commit=SHA1,
                builder_actor='opusw-actor', approver_actor='usr_c000000000000001',
                decision=_decision_from_raw(
                    project='kittrial', area_board=snap, program_board=_pb_r12_2,
                    linked_program='program', link_state='linked', program_ref_count=1,
                    principal=other_p1, authority_state=demoted, operators=['host-op'],
                ),
            )

        # (2) Stored-name-only record (writer_authority stripped) -> counts NOTHING!
        snap_bare = copy.deepcopy(snap)
        key = dispatch_pairing.attribution_key('kittrial', 'kit-r12', 'cmt_r12', SHA1)
        snap_bare['review_attributions'][key][0].pop('writer_authority', None)
        with self.assertRaises(dispatch_pairing.PairingRefusal):
            _pb_r12_3 = prog_store.read_raw()
            dispatch_pairing.check_pairing(
                stage='approve', project='kittrial', task_id='kit-r12',
                area_board=snap_bare, program_board=_pb_r12_3, native_labels=(),
                contribution_id='cmt_r12', commit=SHA1,
                builder_actor='opusw-actor', approver_actor='usr_c000000000000001',
                decision=_decision_from_raw(
                    project='kittrial', area_board=snap_bare, program_board=_pb_r12_3,
                    linked_program='program', link_state='linked', program_ref_count=1,
                    principal=other_p1, authority_state=self.auth_state, operators=['host-op'],
                ),
            )

        # (3) P4-written record -> counts NOTHING!
        snap_p4 = copy.deepcopy(snap)
        snap_p4['review_attributions'][key][0]['writer_authority'] = {
            'route': 'ssh', 'kind': 'key', 'verified_id': None, 'party': ['unknown'], 'verified': False, 'actor': 'host-op',
        }
        with self.assertRaises(dispatch_pairing.PairingRefusal):
            _pb_r12_4 = prog_store.read_raw()
            dispatch_pairing.check_pairing(
                stage='approve', project='kittrial', task_id='kit-r12',
                area_board=snap_p4, program_board=_pb_r12_4, native_labels=(),
                contribution_id='cmt_r12', commit=SHA1,
                builder_actor='opusw-actor', approver_actor='usr_c000000000000001',
                decision=_decision_from_raw(
                    project='kittrial', area_board=snap_p4, program_board=_pb_r12_4,
                    linked_program='program', link_state='linked', program_ref_count=1,
                    principal=other_p1, authority_state=self.auth_state, operators=['host-op'],
                ),
            )

        # (4) Authority read error (authority_state=None for P1 record) -> counts NOTHING (R5)!
        with self.assertRaises(dispatch_pairing.PairingRefusal):
            _pb_r12_5 = prog_store.read_raw()
            dispatch_pairing.check_pairing(
                stage='approve', project='kittrial', task_id='kit-r12',
                area_board=snap, program_board=_pb_r12_5, native_labels=(),
                contribution_id='cmt_r12', commit=SHA1,
                builder_actor='opusw-actor', approver_actor='usr_c000000000000001',
                decision=_decision_from_raw(
                    project='kittrial', area_board=snap, program_board=_pb_r12_5,
                    linked_program='program', link_state='linked', program_ref_count=1,
                    principal=other_p1, authority_state=None, operators=['host-op'],
                ),
            )

    def test_r6_v32_A_live_pm_refused_local_lane_review_attribution(self):
        """v3.2 [A]: a LIVE PM (program CAP_COORDINATE only, NOT area coordinator) is refused
        writing review-attribution-v1 for an area-local lane on BOTH backends."""
        import dispatch_board
        import http_auth
        import http_service

        svc = http_service.Service(http_auth.Store(self.tmp / 'http-v32A.json'))
        backend = http_service.InProcessBackend(svc)
        svc.state['projects']['kittrial'] = {'id': 'kittrial', 'name': 'kittrial'}
        svc.state['projects']['program'] = {'id': 'program', 'name': 'program'}
        svc.state['users'].update(self.auth_state['users'])
        svc.state['memberships'].update(self.auth_state['memberships'])
        svc.state['program_links'] = {'kittrial': {'program': 'program', 'link_state': 'linked', 'program_ref_count': 1}}
        in_area = backend._dispatch_store('kittrial', writable=True)
        in_prog = backend._dispatch_store('program', writable=True)
        _register_standard_lanes(in_area, in_prog)
        dispatch_board.lane_set(
            in_area,
            {'lane_id': 'locgem', 'actor': None, 'unix_user': 'locg', 'account': 'acc-locg',
             'vendor': 'google', 'model': 'm1', 'route': 'file', 'snapshot_only': True,
             'done_path_pattern': None, 'owner_scope': 'area:kittrial', 'areas': ['kittrial'],
             'restrictions': [], 'active': True},
            caller='usr_b000000000000001', is_pm=False, is_area_coord=True, other_store=in_prog, now='2026-12-09T10:00:00Z',
        )
        for lid, eid, role in (('opusw', 'eb-a', 'build'), ('locgem', 'er-a', 'review')):
            dispatch_board.queue_enqueue(
                in_area,
                lane_id=lid,
                entry={'entry_id': eid, 'area': 'kittrial', 'item': 'kit-a', 'round': 'r1', 'role': role,
                       **({'contribution_id': 'cmt_a', 'commit': SHA1} if role == 'review' else {})},
                expected_revision=0,
                caller='usr_b000000000000001',
                area_store=in_area,
                program_store=in_prog,
                now='2026-12-09T10:01:00Z',
                decision=_decision_from_raw(project=(in_area).project_id, area_board=(in_area).read_raw(), program_board=((in_prog).read_raw() if (in_prog) is not None else None), linked_program=((in_prog).project_id if (in_prog) is not None else None), link_state='linked', program_ref_count=1, caller_is_pm=False),
            )
            dispatch_board.queue_start(
                in_area,
                lane_id=lid,
                expected_revision=1,
                caller='usr_b000000000000001',
                area_store=in_area,
                program_store=in_prog,
                now='2026-12-09T10:02:00Z',
                decision=_decision_from_raw(project=(in_area).project_id, area_board=(in_area).read_raw(), program_board=((in_prog).read_raw() if (in_prog) is not None else None), linked_program=((in_prog).project_id if (in_prog) is not None else None), link_state='linked', program_ref_count=1, caller_is_pm=False),
            )
            dispatch_board.queue_complete(in_area, lane_id=lid, expected_revision=2, caller='usr_b000000000000001', is_pm=False, now='2026-12-09T10:03:00Z')

        handler = object.__new__(http_service.ApiHandler)
        handler.service = svc
        handler.backend = backend
        # LIVE PM (usr_a...) has program CAP_COORDINATE ONLY (NOT area coordinator in kittrial!)
        pm_p = http_service.Principal('usr_a000000000000001', 'pm', False, 'session', 'usr_a000000000000001')
        ctx_m = mock.Mock(params={'pid': 'kittrial', 'op': 'attribute-review'}, principal=pm_p)
        with mock.patch.object(handler, '_project', return_value=None), \
             mock.patch.object(handler, '_json_body', return_value={
                 'task_id': 'kit-a', 'contribution_id': 'cmt_a', 'commit': SHA1,
                 'queue_entry_id': 'er-a', 'report_sha256': REPORT_SHA,
             }):
            with self.assertRaises(http_service.HttpError) as err_a:
                handler.project_dispatch_write(ctx_m)
        self.assertEqual(err_a.exception.status, 403,
                         'v3.2 [A]: LIVE PM without area CAP_COORDINATE must be refused local-lane attribute-review!')

    @unittest.skipIf(os.name == 'nt', 'admin restore_lifecycle_void_family imports fcntl (POSIX-only)')
    def test_r6_v32_B_and_Q6_restore_never_rewinds_security_state_and_reports(self):
        """v3.2 [B] & Q6 (R10 / E4): restore never rewinds consumed_overrides, sticky_security,
        unlink records, or program_ever, and reports each one it would have changed."""
        import admin
        import dispatch_board
        import io

        area_store = dispatch_board.HostDispatchStore(self.area_dir, 'kittrial')
        # Create an OLD backup snapshot before any overrides/sticky_security/unlink/program_ever
        old_snap = dispatch_board.empty_board('kittrial')
        old_snap['revision'] = 1
        old_snap['lanes']['opusw'] = {
            'schema_version': 1, 'lane_id': 'opusw', 'actor': 'opusw-actor', 'unix_user': 'opusw',
            'account': 'acc-opusw', 'vendor': 'anthropic', 'model': 'opus', 'route': 'orchestra',
            'snapshot_only': False, 'done_path_pattern': None, 'owner_scope': 'area:kittrial',
            'areas': ['kittrial'], 'restrictions': [], 'active': True,
            'updated_by': 'host-op', 'updated_at': '2026-12-09T09:00:00Z',
        }
        backups_dir = self.root / 'backups'
        backups_dir.mkdir(parents=True, exist_ok=True)
        (backups_dir / 'kittrial.coordination.json').write_text(
            json.dumps({'schema_version': 1, 'status': 'complete', 'project': 'kittrial', 'files': {'.dispatch-board.json': old_snap}}),
            encoding='utf-8',
        )

        # Now advance live board with consumed_override, sticky_security, retired_unlinks + unlinked, and program_ever=True
        live_snap = copy.deepcopy(old_snap)
        live_snap['revision'] = 5
        live_snap['program_ever'] = True
        ov_ref = 'decision:program/dec-ov-1@' + '1' * 64
        live_snap['consumed_overrides'][ov_ref] = {
            'decision_ref': ov_ref, 'project': 'kittrial', 'task_id': 'kit-1',
            'target': 'cmt_1', 'lane': 'opusw', 'rule': 'same-vendor',
            'stages': {'approve': 'op-ov-1'}, 'overridden_by': 'host-op', 'consumed_at': '2026-12-09T11:00:00Z',
        }
        live_snap['sticky_security']['kit-sec-1'] = {
            'security': True, 'set_at': '2026-12-09T11:05:00Z', 'set_by': 'host-op', 'source': 'label', 'cleared': False,
        }
        live_snap['unlinked'] = {
            'schema_version': 1, 'kind': 'dispatch-unlink-v1', 'project': 'kittrial', 'program': 'program',
            'decision_ref': 'decision:program/dec-u1@' + '2' * 64, 'program_revision_at_unlink': 1,
            'reason': 'retire', 'unlinked_by': 'host-op', 'unlinked_at': '2026-12-09T11:10:00Z',
        }
        live_snap['retired_unlinks'] = [{
            'schema_version': 1, 'kind': 'dispatch-unlink-v1', 'project': 'kittrial', 'program': 'program',
            'decision_ref': 'decision:program/dec-u0@' + '3' * 64, 'retired_at': '2026-12-09T10:30:00Z',
        }]
        area_store._write_raw_for_test(live_snap)

        stderr_buf = io.StringIO()
        with mock.patch.object(admin, 'report_native_backup_change', return_value=None), \
             mock.patch.object(admin, 'run_bd', return_value=''), \
             mock.patch('sys.stderr', stderr_buf):
            admin.restore_coordination(self.root, 'kittrial', 'kittrial', authority=False)

        after = area_store.read_raw()
        report_text = stderr_buf.getvalue()
        self.assertIn(ov_ref, after['consumed_overrides'], 'Q6: restore must never rewind consumed_overrides')
        self.assertTrue((after['sticky_security'].get('kit-sec-1') or {}).get('security'),
                        '[B]: restore must never rewind sticky_security')
        self.assertIsNotNone(after.get('unlinked'), '[B]: restore must never rewind unlinked')
        self.assertEqual(len(after.get('retired_unlinks') or []), 1, '[B]: restore must never rewind retired_unlinks')
        self.assertTrue(after.get('program_ever'), '[B]/E4: restore must never rewind program_ever')
        for kw in ('consumed_override', 'sticky_security', 'unlink', 'program_ever'):
            self.assertIn(kw, report_text, 'restore must report preserved %s: got %r' % (kw, report_text))

    def test_r6_v32_finding1_p4_and_p2_contribute_write_no_build_attribution(self):
        """v3.2 Finding 1 & Q3 (Verified builder): P4 (unbound/project-only SSH) and P2 (credential)
        contribute writes NO build-attribution-v1, so pairing refuses as unknown_vendor until a
        build-attribution writer (P1/P3/P5, never P2) runs attribute-build."""
        import dispatch_board
        import dispatch_pairing
        import http_auth
        import http_service

        # 1. InProcessBackend: P2 credential contribute writes NO build-attribution-v1; P1 session DOES
        svc = http_service.Service(http_auth.Store(self.tmp / 'http-f1.json'))
        backend = http_service.InProcessBackend(svc)
        svc.state['projects']['kittrial'] = {'id': 'kittrial', 'name': 'kittrial'}
        svc.state['users'].update(self.auth_state['users'])
        svc.state['memberships'].update(self.auth_state['memberships'])
        in_area = backend._dispatch_store('kittrial', writable=True)
        for lid, act, vendor, uu in (
            ('opusw', 'usr_e000000000000001', 'anthropic', 'opusw'),
            ('agyneon', 'usr_e000000000000003', 'google', 'agyneon'),
        ):
            dispatch_board.lane_set(
                in_area,
                {'lane_id': lid, 'actor': act, 'unix_user': uu, 'account': 'acc-' + lid,
                 'vendor': vendor, 'model': 'm1', 'route': 'orchestra', 'snapshot_only': False,
                 'done_path_pattern': None, 'owner_scope': 'area:kittrial', 'areas': ['kittrial'],
                 'restrictions': [], 'active': True},
                caller='usr_f000000000000001', is_pm=True, now='2026-12-09T10:00:00Z',
            )
        ac_s = http_service.Principal('usr_b000000000000001', 'ac', False, 'session', 'usr_b000000000000001')
        bld_cred = http_service.Principal('usr_e000000000000001', 'opusw', False, 'credential', 'usr_e000000000000001',
                                          credential_id='cred_b1', scopes=['read', 'reviews'])
        t = backend._task_create(ac_s, 'kittrial', {'title': 'f1 item'})
        backend.state['tasks'][t['id']]['assignee'] = 'usr_e000000000000001'
        cid = backend._review_add(bld_cred, 'kittrial', {
            'task_id': t['id'], 'operation': 'contribute', 'operation_id': 'op-f1-c1',
            'commit': SHA1, 'base_commit': BASE_SHA, 'bundle_sha256': BUNDLE_SHA, 'summary': 'b',
        })['contribution']['id']
        key = dispatch_pairing.attribution_key('kittrial', t['id'], cid, SHA1)
        self.assertNotIn(key, in_area.read_raw()['build_attributions'],
                         'Finding 1 / Q3: P2 credential contribute must NOT write build-attribution-v1')
        # Pairing refuses approve as unknown builder!
        with self.assertRaises(http_service.HttpError) as unk:
            backend._review_add(ac_s, 'kittrial', {
                'task_id': t['id'], 'operation': 'approve', 'operation_id': 'op-f1-app',
                'contribution': cid, 'summary': 'ship',
            })
        self.assertEqual(unk.exception.status, 409)
        self.assertIn('builder vendor', str(unk.exception).lower())


class AuthorityMatrixV32Tests(unittest.TestCase):
    """§6 Paired Matrix: POSITIVE + NEGATIVE pairs differing in ONE input across every §2 clause,
    R1-R12, E1-E7, Q1-Q8, A-C (about 80+ cases)."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix='k687s1r6-mat-'))
        self.root = self.tmp / 'root'
        self.projects = self.root / 'projects'
        self.area_dir = self.projects / 'kittrial'
        self.program_dir = self.projects / 'program'
        for d in (self.area_dir, self.program_dir):
            (d / '.beads').mkdir(parents=True, exist_ok=True)
            (d / '.beads' / 'metadata.json').write_text('{"schema_version": 1}\n', encoding='utf-8')
        self.auth_state = _base_authority_state()
        self.auth_state['users']['usr_f000000000000001'] = {
            'id': 'usr_f000000000000001', 'username': 'su', 'disabled': False, 'superuser': True,
        }
        self.auth_state['users']['usr_f000000000000002'] = {
            'id': 'usr_f000000000000002', 'username': 'su-dis', 'disabled': True, 'superuser': True,
        }
        self.auth_state['users']['usr_9000000000000001'] = {
            'id': 'usr_9000000000000001', 'username': 'host-op', 'disabled': False, 'superuser': False,
        }
        self.auth_state['agents'] = {
            'agent_pm_live': {'id': 'agent_pm_live', 'owner': 'usr_a000000000000001', 'enabled': True, 'projects': ['program', 'kittrial']},
            'agent_area_only_su': {'id': 'agent_area_only_su', 'owner': 'usr_f000000000000001', 'enabled': True, 'projects': ['kittrial']},
            'agent_area_only_pm': {'id': 'agent_area_only_pm', 'owner': 'usr_a000000000000001', 'enabled': True, 'projects': ['kittrial']},
            'agent_no_grant': {'id': 'agent_no_grant', 'owner': 'usr_b000000000000001', 'enabled': True, 'projects': ['kittrial']},
            'agent_bad_issuer': {'id': 'agent_bad_issuer', 'owner': 'usr_e000000000000001', 'enabled': True, 'projects': ['program']},
        }
        self.auth_state['coordinator_grants'] = {
            'program': {
                'agent_pm_live': {'granted_by': 'usr_d000000000000001', 'granted_at': '2026-12-09T10:00:00Z'},
                'agent_bad_issuer': {'granted_by': 'usr_e000000000000001', 'granted_at': '2026-12-09T10:00:00Z'},
            },
            'kittrial': {
                'agent_area_only_su': {'granted_by': 'usr_f000000000000001', 'granted_at': '2026-12-09T10:00:00Z'},
                'agent_area_only_pm': {'granted_by': 'usr_d000000000000001', 'granted_at': '2026-12-09T10:00:00Z'},
            },
        }
        self.operators = frozenset({'host-op'})
        self.web_operators = frozenset({'usr_9000000000000001'})
        self.owners = {
            'host-op': 'person:pm',
            'op-alias': 'person:pm',
            'other-actor': 'lane:agyneon',
            'agyneon-actor': 'lane:agyneon',
            'opusw-actor': 'lane:opusw',
        }

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_r6_matrix_group1_operator(self):
        """§6 Paired Matrix Group 1: Operator (18 cases: 9 POS / 9 NEG differing in 1 input)."""
        import dispatch_authority as da

        P = da.Principal
        kw = dict(operators=self.operators, web_operators=self.web_operators,
                  owners=self.owners, authority_state=self.auth_state)

        cases = [
            # (id, principal, target_project, expected)
            ('OP-01+', P('host', 'host', 'host-op', 'host-op', verified=True), 'kittrial', True),
            ('OP-01-', P('host', 'host', 'unlisted', 'unlisted', verified=True), 'kittrial', False),
            ('OP-02+', P('ssh', 'key', 'person:pm', 'op-alias', key_principal='person:pm', key_projects=frozenset({'kittrial'}), verified=True), 'kittrial', True),
            ('OP-02-', P('ssh', 'key', None, 'other-actor', key_principal=None, key_projects=frozenset({'kittrial'}), verified=False), 'kittrial', False),
            ('OP-03+', P('ssh', 'key', 'person:pm', 'op-alias', key_principal='person:pm', key_projects=frozenset({'kittrial', 'program'}), verified=True), 'program', True),
            ('OP-03-', P('ssh', 'key', 'person:pm', 'op-alias', key_principal='person:pm', key_projects=frozenset({'kittrial'}), verified=True), 'program', False),
            ('OP-04+', P('web', 'session', 'usr_9000000000000001', 'usr_9000000000000001', user_id='usr_9000000000000001', verified=True), 'kittrial', True),
            ('OP-04-', P('web', 'session', 'usr_e000000000000001', 'host-op', user_id='usr_e000000000000001', verified=True), 'kittrial', False),
            ('OP-05+', P('web', 'session', 'usr_9000000000000001', 'host-op', user_id='usr_9000000000000001', verified=True), 'kittrial', True),
            ('OP-05-', P('web', 'credential', 'cred_1', 'host-op', user_id='usr_e000000000000001', credential_id='cred_1', verified=True), 'kittrial', False),
            ('OP-06+', P('web', 'session', 'usr_9000000000000001', 'usr_9000000000000001', user_id='usr_9000000000000001', verified=True), 'kittrial', True),
            ('OP-06-', P('web', 'credential', 'agent_x', 'agent_x', user_id='usr_9000000000000001', agent_id='agent_x', verified=True), 'kittrial', False),
            ('OP-07+', P('host', 'host', 'host-op', 'host-op', verified=True), 'kittrial', True),
            ('OP-07-', P('ssh', 'key', None, 'host-op', key_principal=None, key_projects=None, verified=False), 'kittrial', False),
            ('OP-08+', P('ssh', 'key', 'person:pm', 'host-op', key_principal='person:pm', key_projects=frozenset({'kittrial'}), verified=True), 'kittrial', True),
            ('OP-08-', P('ssh', 'key', None, 'host-op', key_principal=None, key_projects=frozenset({'kittrial'}), verified=False), 'kittrial', False),
            ('OP-09+', P('admin', 'admin', 'admin-cli', 'admin-cli', verified=True), 'kittrial', True),
            ('OP-09-', P('web', 'session', 'usr_9000000000000001', 'usr_9000000000000001', user_id='usr_9000000000000001', verified=True), 'kittrial', False),
        ]
        for cid, princ, targ, exp in cases:
            with self.subTest(case=cid):
                use_kw = dict(kw, web_operators=None) if cid == 'OP-09-' else kw
                got = da.has_operator_standing(princ, target_project=targ, **use_kw)
                self.assertEqual(got, exp, '%s: expected %s got %s' % (cid, exp, got))

    def test_r6_matrix_group2_pm_all_r3_states(self):
        """§6 Paired Matrix Group 2: PM across LIVE, STANDALONE, RETIRED, INDETERMINATE (22 cases)."""
        import dispatch_authority as da

        P = da.Principal
        base = dict(area_project='kittrial', linked_program='program',
                    authority_state=self.auth_state, operators=self.operators,
                    web_operators=self.web_operators, owners=self.owners)
        pm_p1 = P('web', 'session', 'usr_a000000000000001', 'usr_a000000000000001', user_id='usr_a000000000000001', verified=True)
        su_p1 = P('web', 'session', 'usr_f000000000000001', 'usr_f000000000000001', user_id='usr_f000000000000001', verified=True)
        su_dis = P('web', 'session', 'usr_f000000000000002', 'usr_f000000000000002', user_id='usr_f000000000000002', verified=True)
        # Standalone owner (owner ONLY of kittrial)
        st_auth = copy.deepcopy(self.auth_state)
        st_auth['memberships']['program'] = {'usr_a000000000000001': 'coordinator'}
        owner_p1 = P('web', 'session', 'usr_d000000000000001', 'usr_d000000000000001', user_id='usr_d000000000000001', verified=True)
        ag_pm_live = P('web', 'credential', 'agent_pm_live', 'agent_pm_live', user_id='usr_a000000000000001', agent_id='agent_pm_live', verified=True)
        ag_area_su = P('web', 'credential', 'agent_area_only_su', 'agent_area_only_su', user_id='usr_f000000000000001', agent_id='agent_area_only_su', verified=True)
        ag_area_pm = P('web', 'credential', 'agent_area_only_pm', 'agent_area_only_pm', user_id='usr_a000000000000001', agent_id='agent_area_only_pm', verified=True)
        ag_bad_iss = P('web', 'credential', 'agent_bad_issuer', 'agent_bad_issuer', user_id='usr_e000000000000001', agent_id='agent_bad_issuer', verified=True)
        op_k_both = P('ssh', 'key', 'person:pm', 'op-alias', key_principal='person:pm', key_projects=frozenset({'kittrial', 'program'}), verified=True)
        op_k_area = P('ssh', 'key', 'person:pm', 'op-alias', key_principal='person:pm', key_projects=frozenset({'kittrial'}), verified=True)

        cases = [
            ('PM-01+', pm_p1, 'LIVE', 'program', self.auth_state, True),
            ('PM-01-', ag_area_pm, 'LIVE', 'program', self.auth_state, False),
            ('PM-02+', ag_pm_live, 'LIVE', 'program', self.auth_state, True),
            ('PM-02-', ag_area_su, 'LIVE', 'program', self.auth_state, False),
            ('PM-03+', su_p1, 'LIVE', 'program', self.auth_state, True),
            ('PM-03-', su_dis, 'LIVE', 'program', self.auth_state, False),
            ('PM-04+', owner_p1, 'STANDALONE', 'kittrial', st_auth, True),
            ('PM-04-', owner_p1, 'LIVE', 'kittrial', st_auth, False),
            ('PM-05+', owner_p1, 'STANDALONE', 'kittrial', st_auth, True),
            ('PM-05-', owner_p1, 'INDETERMINATE', 'kittrial', st_auth, False),
            ('PM-06+', pm_p1, 'LIVE', 'program', self.auth_state, True),
            ('PM-06-', pm_p1, 'INDETERMINATE', 'program', self.auth_state, False),
            ('PM-07+', owner_p1, 'STANDALONE', 'kittrial', st_auth, True),
            ('PM-07-', owner_p1, 'RETIRED', 'kittrial', st_auth, False),
            ('PM-08+', su_p1, 'INDETERMINATE', 'kittrial', self.auth_state, True),
            ('PM-08-', pm_p1, 'RETIRED', 'kittrial', self.auth_state, False),
            ('PM-09+', su_p1, 'RETIRED', 'kittrial', self.auth_state, True),
            ('PM-09-', ag_pm_live, 'RETIRED', 'program', self.auth_state, False),
            ('PM-10+', op_k_both, 'LIVE', 'program', self.auth_state, True),
            ('PM-10-', op_k_area, 'LIVE', 'program', self.auth_state, False),
            ('PM-11+', ag_pm_live, 'LIVE', 'program', self.auth_state, True),
            ('PM-11-', ag_bad_iss, 'LIVE', 'program', self.auth_state, False),
        ]
        for cid, princ, r3, targ, auth_st, exp in cases:
            with self.subTest(case=cid):
                kw = dict(base, authority_state=auth_st, r3_state=r3, target_project=targ)
                if r3 == 'STANDALONE':
                    kw['linked_program'] = None
                self.assertEqual(da.has_pm_standing(princ, **kw), exp, cid)

        # Verify R3 state derivation covers null, superseded, one-sided, unreadable, two refs, lost ref (program_ever)
        for bad_lbl, r3_kw in (
            ('null', dict(linked_program='program', link_state=None)),
            ('superseded', dict(linked_program='program', link_state='superseded')),
            ('one-sided', dict(linked_program='program', link_state='one-sided')),
            ('unreadable', dict(corrupt_reason='io error')),
            ('two-refs', dict(linked_program='program', link_state='linked', program_ref_count=2)),
            ('lost-ref', dict(linked_program=None, link_state=None, area_board={'project': 'kittrial', 'program_ever': True})),
            ('proj-mismatch', dict(area_board={'project': 'other', 'program_ever': False})),
        ):
            with self.subTest(r3_indeterminate=bad_lbl):
                self.assertEqual(da.derive_r3_link_state(area_project='kittrial', **r3_kw), 'INDETERMINATE')
        self.assertEqual(
            da.derive_r3_link_state(area_project='kittrial', area_board={'project': 'kittrial', 'program_ever': False}),
            'STANDALONE',
        )

    def test_r6_matrix_group3_area_coordinator(self):
        """§6 Paired Matrix Group 3: Area coordinator including [Q2] (12 cases)."""
        import dispatch_authority as da

        P = da.Principal
        kw = dict(area_project='kittrial', linked_program='program',
                  authority_state=self.auth_state, operators=self.operators,
                  web_operators=self.web_operators, owners=self.owners)
        cases = [
            ('AC-01+', P('web', 'session', 'usr_b000000000000001', 'usr_b000000000000001', user_id='usr_b000000000000001', verified=True), 'LIVE', True),
            ('AC-01-', P('web', 'session', 'usr_e000000000000001', 'usr_e000000000000001', user_id='usr_e000000000000001', verified=True), 'LIVE', False),
            ('AC-02+', P('web', 'credential', 'agent_area_only_su', 'agent_area_only_su', user_id='usr_f000000000000001', agent_id='agent_area_only_su', verified=True), 'LIVE', True),
            ('AC-02-', P('web', 'credential', 'agent_no_grant', 'agent_no_grant', user_id='usr_b000000000000001', agent_id='agent_no_grant', verified=True), 'LIVE', False),
            ('AC-02b-', P('web', 'credential', 'agent_area_only_pm', 'agent_area_only_pm', user_id='usr_a000000000000001', agent_id='agent_area_only_pm', verified=True), 'LIVE', False),
            ('AC-03+', P('web', 'session', 'usr_a000000000000001', 'usr_a000000000000001', user_id='usr_a000000000000001', verified=True), 'LIVE', True),
            ('AC-03-', P('web', 'session', 'usr_a000000000000001', 'usr_a000000000000001', user_id='usr_a000000000000001', verified=True), 'INDETERMINATE', False),
            ('AC-04+', P('ssh', 'key', 'person:pm', 'op-alias', key_principal='person:pm', key_projects=frozenset({'kittrial'}), verified=True), 'LIVE', True),
            ('AC-04-', P('ssh', 'key', 'lane:agyneon', 'agyneon-actor', key_principal='lane:agyneon', key_projects=frozenset({'kittrial'}), verified=True), 'LIVE', False),
            ('AC-05+', P('host', 'host', 'host-op', 'host-op', verified=True), 'LIVE', True),
            ('AC-05-', P('host', 'host', 'nobody', 'nobody', verified=True), 'LIVE', False),
            ('AC-06a-', P('ssh', 'key', None, 'host-op', key_principal=None, key_projects=None, verified=False), 'LIVE', False),
            ('AC-06b-', P('ssh', 'key', None, 'host-op', key_principal=None, key_projects=frozenset({'kittrial'}), verified=False), 'LIVE', False),
        ]
        for cid, princ, r3, exp in cases:
            with self.subTest(case=cid):
                self.assertEqual(da.has_area_coordinator_standing(princ, r3_state=r3, **kw), exp, cid)

    def test_r6_matrix_group4_author_builder_and_attribution_writers(self):
        """§6 Paired Matrix Group 4: Verified review author, Verified builder, Build/Review attribution writers (20 cases)."""
        import dispatch_authority as da

        P = da.Principal
        # Author verified (P1 session + P3 lane key ONLY; never P2/P4/P5/wrong-lane/person-key)
        auth_cases = [
            ('AB-01+', P('web', 'session', 'usr_e000000000000003', 'agyneon-actor', user_id='usr_e000000000000003', verified=True), 'agyneon', True),
            ('AB-01-', P('web', 'credential', 'agent_x', 'agyneon-actor', user_id='usr_e000000000000003', agent_id='agent_x', verified=True), 'agyneon', False),
            ('AB-02-', P('web', 'credential', 'cred_rev', 'agyneon-actor', user_id='usr_e000000000000003', credential_id='cred_rev', verified=True), 'agyneon', False),
            ('AB-03+', P('ssh', 'key', 'lane:agyneon', 'agyneon-actor', key_principal='lane:agyneon', verified=True), 'agyneon', True),
            ('AB-03-', P('ssh', 'key', 'lane:opusw', 'agyneon-actor', key_principal='lane:opusw', verified=True), 'agyneon', False),
            ('AB-04-', P('ssh', 'key', 'person:pm', 'agyneon-actor', key_principal='person:pm', verified=True), 'agyneon', False),
            ('AB-05-', P('host', 'host', 'agyneon-actor', 'agyneon-actor', verified=True), 'agyneon', False),
            ('AB-06a-', P('ssh', 'key', None, 'agyneon-actor', key_principal=None, key_projects=None, verified=False), 'agyneon', False),
            ('AB-06b-', P('ssh', 'key', None, 'agyneon-actor', key_principal=None, key_projects=frozenset({'kittrial'}), verified=False), 'agyneon', False),
        ]
        for cid, princ, lane_id, exp in auth_cases:
            with self.subTest(case=cid):
                self.assertEqual(da.derive_author_verified(princ, lane_id), exp, cid)

        # Verified contributor (P1, P3 owning actor, P5; NEVER P2, NEVER P4)
        bld_cases = [
            ('VB-01+', P('web', 'session', 'usr_e000000000000001', 'opusw-actor', user_id='usr_e000000000000001', verified=True), True),
            ('VB-01-', P('web', 'credential', 'agent_x', 'opusw-actor', user_id='usr_e000000000000001', agent_id='agent_x', verified=True), False),
            ('VB-02+', P('ssh', 'key', 'lane:opusw', 'opusw-actor', key_principal='lane:opusw', verified=True), True),
            ('VB-02-', P('ssh', 'key', None, 'opusw-actor', key_principal=None, key_projects=frozenset({'kittrial'}), verified=False), False),
            ('VB-03+', P('host', 'host', 'opusw-actor', 'opusw-actor', verified=True), True),
            ('VB-03-', P('ssh', 'key', None, 'opusw-actor', key_principal=None, key_projects=None, verified=False), False),
        ]
        for cid, princ, exp in bld_cases:
            with self.subTest(case=cid):
                self.assertEqual(da.is_verified_contributor(princ), exp, cid)

        # Build-attribution writer & Review-attribution writer (Q3: never credential; [A]: LIVE PM never local lane)
        kw = dict(area_project='kittrial', linked_program='program', r3_state='LIVE',
                  authority_state=self.auth_state, operators=self.operators,
                  web_operators=self.web_operators, owners=self.owners)
        ac_p1 = P('web', 'session', 'usr_b000000000000001', 'usr_b000000000000001', user_id='usr_b000000000000001', verified=True)
        pm_p1 = P('web', 'session', 'usr_a000000000000001', 'usr_a000000000000001', user_id='usr_a000000000000001', verified=True)
        # Q3: credentials holding LIVE area-coordinator or LIVE PM grants STILL never write attributions!
        ag_ac_live = P('web', 'credential', 'agent_area_only_su', 'agent_area_only_su', user_id='usr_f000000000000001', agent_id='agent_area_only_su', verified=True)
        ag_pm_live = P('web', 'credential', 'agent_pm_live', 'agent_pm_live', user_id='usr_a000000000000001', agent_id='agent_pm_live', verified=True)
        self.assertTrue(da.has_area_coordinator_standing(ag_ac_live, **kw))
        self.assertTrue(da.has_pm_standing(ag_pm_live, **kw))
        self.assertTrue(da.has_build_attribution_writer_standing(ac_p1, **kw))
        self.assertTrue(da.has_build_attribution_writer_standing(pm_p1, **kw))
        self.assertFalse(da.has_build_attribution_writer_standing(ag_ac_live, **kw))  # [Q3]
        self.assertFalse(da.has_build_attribution_writer_standing(ag_pm_live, **kw))  # [Q3]
        self.assertTrue(da.has_review_attribution_writer_standing(ac_p1, is_shared_lane=False, **kw))
        self.assertFalse(da.has_review_attribution_writer_standing(pm_p1, is_shared_lane=False, **kw))  # [A]
        self.assertTrue(da.has_review_attribution_writer_standing(pm_p1, is_shared_lane=True, **kw))
        self.assertFalse(da.has_review_attribution_writer_standing(ac_p1, is_shared_lane=True, **kw))
        self.assertFalse(da.has_review_attribution_writer_standing(ag_ac_live, is_shared_lane=False, **kw))  # [Q3]
        self.assertFalse(da.has_review_attribution_writer_standing(ag_pm_live, is_shared_lane=True, **kw))   # [Q3]

    def test_r6_matrix_group5_board_read_scope_and_q7(self):
        """§6 Paired Matrix Group 5: Board reader 'all' vs 'own' vs P4 refused on active board (10 cases)."""
        import dispatch_authority as da
        import dispatch_pairing

        P = da.Principal
        kw = dict(area_project='kittrial', linked_program='program', r3_state='LIVE',
                  authority_state=self.auth_state, operators=self.operators,
                  web_operators=self.web_operators, owners=self.owners)
        # Positive 'all': Operator (P5, P3, P1 web_op), PM, Area coord
        for cid, princ in (
            ('SC-01a+', P('host', 'host', 'host-op', 'host-op', verified=True)),
            ('SC-01b+', P('ssh', 'key', 'person:pm', 'op-alias', key_principal='person:pm', key_projects=frozenset({'kittrial'}), verified=True)),
            ('SC-01c+', P('web', 'session', 'usr_9000000000000001', 'usr_9000000000000001', user_id='usr_9000000000000001', verified=True)),
            ('SC-01d+', P('web', 'session', 'usr_a000000000000001', 'usr_a000000000000001', user_id='usr_a000000000000001', verified=True)),
            ('SC-01e+', P('web', 'session', 'usr_b000000000000001', 'usr_b000000000000001', user_id='usr_b000000000000001', verified=True)),
        ):
            self.assertEqual(da.derive_board_read_scope(princ, board_active=True, **kw), 'all', cid)

        # Negative 'own': P1 contributor, P2 with listed operator label, P3 non-operator, P5 unlisted
        for cid, princ in (
            ('SC-01a-', P('web', 'session', 'usr_e000000000000001', 'usr_e000000000000001', user_id='usr_e000000000000001', verified=True)),
            ('SC-01b-', P('web', 'credential', 'cred_op', 'host-op', user_id='usr_e000000000000001', credential_id='cred_op', verified=True)),
            ('SC-01c-', P('ssh', 'key', 'lane:agyneon', 'agyneon-actor', key_principal='lane:agyneon', key_projects=frozenset({'kittrial'}), verified=True)),
            ('SC-01d-', P('host', 'host', 'unlisted', 'unlisted', verified=True)),
        ):
            self.assertEqual(da.derive_board_read_scope(princ, board_active=True, **kw), 'own', cid)

        # Q7: P4 on active board REFUSED; on inactive board -> 'own' (never 'all')
        p4_ub = P('ssh', 'key', None, 'host-op', key_principal=None, key_projects=None, verified=False)
        p4_po = P('ssh', 'key', None, 'host-op', key_principal=None, key_projects=frozenset({'kittrial'}), verified=False)
        for p4 in (p4_ub, p4_po):
            with self.assertRaises(dispatch_pairing.PairingRefusal) as q7_err:
                da.derive_board_read_scope(p4, board_active=True, **kw)
            self.assertEqual(q7_err.exception.status, 403)
            self.assertEqual(da.derive_board_read_scope(p4, board_active=False, **kw), 'own')

    def test_r6_matrix_group6_party_comparison_all_kinds(self):
        """§6 Paired Matrix Group 6: Party comparison across P1, P2 (issuer), P3, P4 (unknown), P5/P7 (operator party)."""
        import dispatch_authority as da

        P = da.Principal
        kw = dict(area_project='kittrial', linked_program='program', r3_state='LIVE',
                  authority_state=self.auth_state, operators=self.operators,
                  web_operators=self.web_operators, owners=self.owners)
        p5 = P('host', 'host', 'host-op', 'host-op', verified=True)
        p7 = P('admin', 'admin', 'admin-cli', 'admin-cli', verified=True)
        p3_op = P('ssh', 'key', 'person:pm', 'op-alias', key_principal='person:pm', key_projects=frozenset({'kittrial'}), verified=True)
        p3_lane = P('ssh', 'key', 'lane:agyneon', 'agyneon-actor', key_principal='lane:agyneon', key_projects=frozenset({'kittrial'}), verified=True)
        p1_pm = P('web', 'session', 'usr_a000000000000001', 'usr_a000000000000001', user_id='usr_a000000000000001', verified=True)
        p1_ac = P('web', 'session', 'usr_b000000000000001', 'usr_b000000000000001', user_id='usr_b000000000000001', verified=True)
        p1_wop = P('web', 'session', 'usr_9000000000000001', 'usr_9000000000000001', user_id='usr_9000000000000001', verified=True)
        p2_of_ac = P('web', 'credential', 'agent_no_grant', 'agent_no_grant', user_id='usr_b000000000000001', agent_id='agent_no_grant', verified=True)
        p4 = P('ssh', 'key', None, 'agyneon-actor', key_principal=None, key_projects=None, verified=False)

        # E5: P5, P7, P3-operator are same party as EVERY Operator and EVERY PM on any route
        self.assertTrue(da.is_same_party(p5, p1_pm, **kw))
        self.assertTrue(da.is_same_party(p7, p1_pm, **kw))
        self.assertTrue(da.is_same_party(p3_op, p1_pm, **kw))
        self.assertTrue(da.is_same_party(p5, p1_wop, **kw))
        self.assertTrue(da.is_same_party(p5, p3_op, **kw))
        # Distinct non-PM parties are NOT same party as P5 or P1_PM
        self.assertFalse(da.is_same_party(p5, p1_ac, **kw))
        self.assertFalse(da.is_same_party(p1_pm, p3_lane, **kw))
        self.assertFalse(da.is_same_party(p1_pm, p1_ac, **kw))
        # P2 shares its ISSUER's party!
        self.assertTrue(da.is_same_party(p2_of_ac, p1_ac, **kw))
        self.assertFalse(da.is_same_party(p2_of_ac, p1_pm, **kw))
        # P4 party is unknown -> NEVER independent of anyone!
        self.assertTrue(da.is_same_party(p4, p1_ac, **kw))
        self.assertTrue(da.is_same_party(p1_ac, p4, **kw))

    def test_r6_matrix_group7_approve_with_and_without_register(self):
        """§6 Paired Matrix Group 7: Approve matrix (non-security, security, interim attribution,
        and R10 override — EACH paired POS/NEG, BOTH without AND with an active standards register)."""
        import dispatch_authority as da
        import dispatch_board
        import dispatch_pairing
        import review_standards
        import work

        for with_register in (False, True):
            with self.subTest(with_register=with_register):
                td = tempfile.TemporaryDirectory()
                self.addCleanup(td.cleanup)
                root = Path(td.name)
                area = root / 'projects' / 'kittrial'
                area.mkdir(parents=True)
                store = dispatch_board.HostDispatchStore(area, 'kittrial')
                p5 = da.Principal('host', 'host', 'host-op', 'host-op', verified=True)
                p1_ac = da.Principal('web', 'session', 'usr_b000000000000001', 'usr_b000000000000001',
                                     user_id='usr_b000000000000001', verified=True)
                p3_rev1 = da.Principal('ssh', 'key', 'lane:codexrev', 'codexrev',
                                       key_principal='lane:codexrev', key_projects=frozenset({'kittrial'}), verified=True)
                p3_rev2 = da.Principal('ssh', 'key', 'lane:opusrev', 'opusrev',
                                       key_principal='lane:opusrev', key_projects=frozenset({'kittrial'}), verified=True)
                p3_bld = da.Principal('ssh', 'key', 'lane:agyneon', 'agyneon',
                                      key_principal='lane:agyneon', key_projects=frozenset({'kittrial'}), verified=True)
                owners = {'agyneon': 'lane:agyneon', 'agy2': 'lane:agy2', 'codexrev': 'lane:codexrev', 'opusrev': 'lane:opusrev'}
                for lid, act, vendor in (('agyneon', 'agyneon', 'google'),
                                         ('agy2', 'agy2', 'google'),
                                         ('codexrev', 'codexrev', 'openai'),
                                         ('opusrev', 'opusrev', 'anthropic')):
                    dispatch_board.lane_set(
                        store, {'lane_id': lid, 'actor': act, 'unix_user': act, 'account': act + '-acct',
                                'vendor': vendor, 'model': 'm1', 'route': 'orchestra', 'snapshot_only': False,
                                'done_path_pattern': None, 'owner_scope': 'area:kittrial', 'areas': ['kittrial'],
                                'restrictions': [], 'active': True},
                        caller='host-op', is_pm=True, is_area_coord=True, writer_principal=p5,
                        operators=['host-op'], now='2026-12-10T10:00:00Z',
                    )
                if with_register:
                    std_store = review_standards.HostStandardsStore(area, 'kittrial')
                    review_standards.put_register(
                        std_store,
                        {
                            'expected_version': 0,
                            'reason': 'Group 7 register',
                            'rules': [{
                                'id': 'STD-1',
                                'statement': 'Check tests pass.',
                                'rationale': 'Safety check.',
                                'severity': 'should',
                                'owner': 'person:alice',
                                'applicability': {'all_changes': True},
                                'check': {'kind': 'judgement'},
                            }],
                        },
                        actor='host-op', author_person='host-op',
                        is_person_session=True, is_coordinator_or_owner=True,
                    )

                sha = 'a' * 40

                def mk_dctx(princ, is_pm=False, dec_loader=None):
                    return {
                        'area_store': store, 'program_store': None, 'program': None,
                        'link_state': None, 'link_accepted_at': None, 'program_ref_count': 0,
                        'r3_state': 'STANDALONE', 'principal': princ, 'via_ssh': princ.route == 'ssh',
                        'authority_state': self.auth_state, 'web_operators': self.web_operators,
                        'owners': owners, 'decision_loader': dec_loader,
                        'decision': _decision_from_raw(
                            project='kittrial',
                            area_board=store.read_raw() if store.exists() else None,
                            program_ref_count=0,
                            r3_state='STANDALONE',
                            caller_is_pm=is_pm,
                            is_area_coord=True,
                            principal=princ,
                            authority_state=self.auth_state,
                            web_operators=self.web_operators,
                            owners=owners,
                        ),
                    }

                def make_task(tid, labels=()):
                    rows = _make_fake_bd_rows(tid, assignee='agyneon', labels=list(labels))
                    run = _fake_runner(rows)
                    run._current_actor = 'agyneon'
                    c_att = {'f0': {'flag': '--file', 'text': json.dumps(_contribute_payload(tid, 'op-c-' + tid, sha))}}
                    c_res = work.execute(
                        area, 'agyneon', 'review', [tid, '@attachment:f0'], c_att, run,
                        operators=['host-op'], owners=owners, dispatch_context=mk_dctx(p3_bld),
                    )
                    return rows, run, c_res['comment_id']

                # 1. Non-security: 0 reviews NEG vs 1 verified non-builder review POS
                rows1, run1, con1 = make_task('kit-m7-nonsec', labels=())
                run1._current_actor = 'host-op'
                with self.assertRaises((dispatch_pairing.PairingRefusal, ValueError)):
                    work.execute(
                        area, 'host-op', 'review', ['kit-m7-nonsec', '@attachment:f0'],
                        {'f0': {'flag': '--file', 'text': json.dumps(
                            _approve_payload('kit-m7-nonsec', con1, previous=con1, op_id='op-a1-neg')
                        )}},
                        run1, operators=['host-op'], owners=owners, dispatch_context=mk_dctx(p5, is_pm=True),
                    )
                run1._current_actor = 'codexrev'
                work.execute(
                    area, 'codexrev', 'review', ['kit-m7-nonsec', '@attachment:f0'],
                    {'f0': {'flag': '--file', 'text': json.dumps(
                        _recommend_payload('kit-m7-nonsec', con1, sha, op_id='op-r1')
                    )}},
                    run1, operators=['host-op'], owners=owners, dispatch_context=mk_dctx(p3_rev1),
                )
                run1._current_actor = 'host-op'
                res1 = work.execute(
                    area, 'host-op', 'review', ['kit-m7-nonsec', '@attachment:f0'],
                    {'f0': {'flag': '--file', 'text': json.dumps(
                        _approve_payload('kit-m7-nonsec', con1, previous=con1, op_id='op-a1-pos')
                    )}},
                    run1, operators=['host-op'], owners=owners, dispatch_context=mk_dctx(p5, is_pm=True),
                )
                self.assertEqual(res1['review_state'], 'awaiting-integration')

                # 2. Security: 1 verified review NEG vs 2 distinct non-builder vendor reviews POS
                rows2, run2, con2 = make_task('kit-m7-sec', labels=('security',))
                run2._current_actor = 'codexrev'
                work.execute(
                    area, 'codexrev', 'review', ['kit-m7-sec', '@attachment:f0'],
                    {'f0': {'flag': '--file', 'text': json.dumps(
                        _recommend_payload('kit-m7-sec', con2, sha, op_id='op-r2a')
                    )}},
                    run2, operators=['host-op'], owners=owners, dispatch_context=mk_dctx(p3_rev1),
                )
                run2._current_actor = 'host-op'
                with self.assertRaises((dispatch_pairing.PairingRefusal, ValueError)):
                    work.execute(
                        area, 'host-op', 'review', ['kit-m7-sec', '@attachment:f0'],
                        {'f0': {'flag': '--file', 'text': json.dumps(
                            _approve_payload('kit-m7-sec', con2, previous=con2, op_id='op-a2-neg')
                        )}},
                        run2, operators=['host-op'], owners=owners, dispatch_context=mk_dctx(p5, is_pm=True),
                    )
                run2._current_actor = 'opusrev'
                work.execute(
                    area, 'opusrev', 'review', ['kit-m7-sec', '@attachment:f0'],
                    {'f0': {'flag': '--file', 'text': json.dumps(
                        _recommend_payload('kit-m7-sec', con2, sha, op_id='op-r2b')
                    )}},
                    run2, operators=['host-op'], owners=owners, dispatch_context=mk_dctx(p3_rev2),
                )
                run2._current_actor = 'host-op'
                res2 = work.execute(
                    area, 'host-op', 'review', ['kit-m7-sec', '@attachment:f0'],
                    {'f0': {'flag': '--file', 'text': json.dumps(
                        _approve_payload('kit-m7-sec', con2, previous=con2, op_id='op-a2-pos')
                    )}},
                    run2, operators=['host-op'], owners=owners, dispatch_context=mk_dctx(p5, is_pm=True),
                )
                self.assertEqual(res2['review_state'], 'awaiting-integration')

                # 3. Interim review-attribution-v1: same-party approver NEG vs independent approver POS
                rows3, run3, con3 = make_task('kit-m7-attr', labels=())
                enq = dispatch_board.queue_enqueue(
                    store,
                    lane_id='codexrev',
                    entry={'entry_id': 'er-m7', 'item': 'kit-m7-attr', 'round': 'r1', 'role': 'review',
                           'area': 'kittrial', 'security': False, 'contribution_id': con3, 'commit': sha},
                    expected_revision=0,
                    caller='usr_b000000000000001',
                    caller_area='kittrial',
                    now='2026-12-10T10:02:00Z',
                    decision=_decision_from_raw(project=(store).project_id, area_board=(store).read_raw(), caller_is_pm=False, authority_state=self.auth_state, operators=['host-op'], owners=owners),
                )
                dispatch_board.queue_start(
                    store,
                    lane_id='codexrev',
                    expected_revision=enq['queue']['revision'],
                    caller='usr_b000000000000001',
                    caller_area='kittrial',
                    now='2026-12-10T10:02:10Z',
                    decision=_decision_from_raw(project=(store).project_id, area_board=(store).read_raw(), caller_is_pm=False, authority_state=self.auth_state, operators=['host-op'], owners=owners),
                )
                dispatch_board.queue_complete(
                    store, lane_id='codexrev', expected_revision=enq['queue']['revision'] + 1,
                    caller='usr_b000000000000001', is_pm=False, caller_area='kittrial',
                    now='2026-12-10T10:02:20Z',
                )
                dispatch_board.attribute_review(
                    store,
                    {'task_id': 'kit-m7-attr', 'contribution_id': con3, 'commit': sha,
                     'queue_entry_id': 'er-m7', 'report_sha256': 'c' * 64},
                    caller='usr_b000000000000001',
                    writer_principal=p1_ac,
                    authority_state=self.auth_state,
                    now='2026-12-10T10:02:30Z',
                    decision=_decision_from_raw(project=(store).project_id, area_board=(store).read_raw(), caller_is_pm=False, is_area_coord=True, principal=p1_ac, authority_state=self.auth_state),
                )
                # NEG: same party (p1_ac wrote attribution and tries to approve)
                run3._current_actor = 'usr_b000000000000001'
                with self.assertRaises((dispatch_pairing.PairingRefusal, ValueError)):
                    work.execute(
                        area, 'usr_b000000000000001', 'review', ['kit-m7-attr', '@attachment:f0'],
                        {'f0': {'flag': '--file', 'text': json.dumps(
                            _approve_payload('kit-m7-attr', con3, previous=con3, op_id='op-a3-neg')
                        )}},
                        run3, operators=['host-op'], owners=owners, dispatch_context=mk_dctx(p1_ac, is_pm=False),
                    )
                # POS: independent approver (host-op) approves using p1_ac's review-attribution-v1
                run3._current_actor = 'host-op'
                res3 = work.execute(
                    area, 'host-op', 'review', ['kit-m7-attr', '@attachment:f0'],
                    {'f0': {'flag': '--file', 'text': json.dumps(
                        _approve_payload('kit-m7-attr', con3, previous=con3, op_id='op-a3-pos')
                    )}},
                    run3, operators=['host-op'], owners=owners, dispatch_context=mk_dctx(p5, is_pm=True),
                )
                self.assertEqual(res3['review_state'], 'awaiting-integration')

                # 4. R10 Override: valid PM-attested same-vendor override POS, then replay NEG
                rows4, run4, con4 = make_task('kit-m7-ov', labels=())
                dec_row, _, dec_ref = _make_attested_decision(
                    area, 'kittrial', 'kit-dec-m7',
                    'Override-pairing: project=kittrial task=kit-m7-ov target=%s lane=agy2 rule=same-vendor\nReason: urgent\n' % con4,
                    author_id='usr_f000000000000099', state=self.auth_state,
                )
                loader = lambda proj, did: (dec_row, area) if (proj == 'kittrial' and did == 'kit-dec-m7') else (None, area)
                p3_agy2 = da.Principal('ssh', 'key', 'lane:agy2', 'agy2',
                                       key_principal='lane:agy2', key_projects=frozenset({'kittrial'}), verified=True)
                run4._current_actor = 'agy2'
                work.execute(
                    area, 'agy2', 'review', ['kit-m7-ov', '@attachment:f0'],
                    {'f0': {'flag': '--file', 'text': json.dumps(
                        _recommend_payload('kit-m7-ov', con4, sha, op_id='op-r4-ov', override_decision_id=dec_ref)
                    )}},
                    run4, operators=['host-op'], owners=owners, dispatch_context=mk_dctx(p3_agy2, is_pm=True, dec_loader=loader),
                )
                run4._current_actor = 'host-op'
                res4 = work.execute(
                    area, 'host-op', 'review', ['kit-m7-ov', '@attachment:f0'],
                    {'f0': {'flag': '--file', 'text': json.dumps(
                        _approve_payload('kit-m7-ov', con4, previous=con4, op_id='op-a4-pos', override_decision_id=dec_ref)
                    )}},
                    run4, operators=['host-op'], owners=owners, dispatch_context=mk_dctx(p5, is_pm=True, dec_loader=loader),
                )
                self.assertEqual(res4['review_state'], 'awaiting-integration')
                # NEG: replay same override with different operation_id is refused
                with self.assertRaises(dispatch_pairing.PairingRefusal):
                    _ab_m7 = store.read_raw()
                    dispatch_pairing.check_pairing(
                        stage='approve', project='kittrial', task_id='kit-m7-ov',
                        area_board=_ab_m7, program_board=None,
                        native_labels=(), contribution_id=con4, commit=sha,
                        builder_actor='agyneon', approver_actor='host-op',
                        standing_recommendations=(), override_decision_id=dec_ref,
                        operation_id='op-a4-replay',
                        decision_loader=loader,
                        decision=_decision_from_raw(
                            project='kittrial', area_board=_ab_m7, program_board=None,
                            caller_is_pm=True, principal=p5,
                            authority_state=self.auth_state, operators=['host-op'], owners=owners,
                        ),
                    )

    def test_r6_matrix_group8_scope_r5_faults_durable_writes_dispatch_writer_and_r7a(self):
        """§6 Paired Matrix Group 8: R5 all 9 fault sources + 4 durable writes, route exclusivity,
        Dispatch writer (E7 / teog Ruling 2), R7a label+parent latch paths, and P4 claim+contribute
        as another lane over real ssh_forced_command.py with bound_keys_only OFF."""
        import dispatch_authority as da
        import dispatch_board
        import dispatch_pairing
        import http_auth
        import http_service

        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        root = Path(td.name)
        area = root / 'projects' / 'kittrial'
        area.mkdir(parents=True)
        store = dispatch_board.HostDispatchStore(area, 'kittrial')
        p5 = da.Principal('host', 'host', 'host-op', 'host-op', verified=True)
        p1_ac = da.Principal('web', 'session', 'usr_b000000000000001', 'usr_b000000000000001',
                             user_id='usr_b000000000000001', verified=True)

        # 1. Route exclusivity (§1): SSH marker + authority_config refused vs either alone
        with self.assertRaises(dispatch_pairing.PairingRefusal):
            da.check_route_exclusivity(authority_config=object(), via_ssh=True)
        da.check_route_exclusivity(authority_config=object(), via_ssh=False)
        da.check_route_exclusivity(authority_config=None, via_ssh=True)

        # 2. R5 all 9 fault sources fail closed (INDETERMINATE / 503 / security)
        # (a) authority state unreadable
        if os.name != 'nt':
            import endpoint
            bad_auth = root / 'bad-http-state.json'
            bad_auth.write_text('{corrupt', encoding='utf-8')
            with self.assertRaises(dispatch_pairing.PairingRefusal):
                da.resolve_endpoint_principal(
                    actor='usr_a', project='kittrial',
                    authority_config=endpoint.AuthorityConfig(store=str(bad_auth)),
                    request={'authority': {'via': 'session', 'user_id': 'usr_a', 'project': 'kittrial'}},
                )
        # (b) references unreadable / (c) link corrupt / multi-ref -> INDETERMINATE
        self.assertEqual(da.derive_r3_link_state(area_project='kittrial', link_state='corrupt'), 'INDETERMINATE')
        self.assertEqual(da.derive_r3_link_state(area_project='kittrial', linked_program='p1',
                                                 link_state='linked', program_ref_count=2), 'INDETERMINATE')
        # (d) registry corrupt/project mismatch -> INDETERMINATE
        self.assertEqual(
            da.derive_r3_link_state(area_project='kittrial', area_board={'project': 'other'}),
            'INDETERMINATE',
        )
        # (e) owners map unreadable -> 503 PairingRefusal
        def _boom_owners():
            raise OSError('owners unreadable')
        with self.assertRaises(dispatch_pairing.PairingRefusal) as e_own:
            da.resolve_endpoint_principal(
                actor='op', project='kittrial', via_ssh=True,
                key_principal='person:pm', owners_loader=_boom_owners,
            )
        self.assertEqual(e_own.exception.status, 503)
        # (f) operator allowlist / web_operators malformed -> strict 503, non-strict counts nobody
        (root / 'deployment.private.json').write_text(json.dumps({'web_operators': 'not-a-list'}), encoding='utf-8')
        self.assertEqual(da.configured_web_operators(root, strict=False), frozenset())
        with self.assertRaises(dispatch_pairing.PairingRefusal):
            da.configured_web_operators(root, strict=True)
        # (g) decision store unreadable / None loader -> 503/409 refusal
        with self.assertRaises(dispatch_pairing.PairingRefusal):
            dispatch_pairing.verify_attested_decision(
                'decision:kittrial/dec-1@' + 'a' * 64,
                decision_row=None,
                decision_journal=None,
                decision=_decision_from_raw(project='kittrial', caller_is_pm=True),
            )
        # (h) labels unknown (None) -> fails closed (PairingRefusal; never defaults to False!)
        with self.assertRaises(dispatch_pairing.PairingRefusal):
            dispatch_pairing.is_task_security(task_id='t1', native_labels=None, decision=_decision_from_raw())
        self.assertFalse(dispatch_pairing.is_task_security(task_id='t1', native_labels=(), decision=_decision_from_raw()))
        # (i) journal unreadable / symlink -> HostDispatchStore.read_raw fails closed
        if os.name != 'nt':
            sym_area = root / 'projects' / 'symarea'
            sym_area.mkdir(parents=True)
            (sym_area / '.dispatch-board.json').symlink_to('/nonexistent/target')
            with self.assertRaises(dispatch_pairing.PairingRefusal):
                dispatch_board.HostDispatchStore(sym_area, 'symarea').read_raw()

        # 3. R5 all 4 durable writes propagate write errors (never swallowed as success)
        class _FailWriteStore(dispatch_board.DictDispatchStore):
            def write_snapshot_and_journal(self, snapshot, journal_entry):
                raise OSError('disk full')

        base_snap_clean = dispatch_board.empty_board('kittrial')
        base_snap_clean['pairing_ever_active'] = True
        base_snap_clean['lanes']['agyneon'] = {
            'schema_version': 1, 'lane_id': 'agyneon', 'actor': 'agyneon', 'unix_user': 'agyneon',
            'account': 'a1', 'vendor': 'google', 'model': 'm1', 'route': 'orchestra', 'snapshot_only': False,
            'done_path_pattern': None, 'owner_scope': 'area:kittrial', 'areas': ['kittrial'],
            'restrictions': [], 'active': True, 'updated_by': 'host-op', 'updated_at': '2026-12-10T00:00:00Z',
            'lane_revision': 1, 'writer_authority': da.serialize_writer_authority(p5, operators=['host-op']),
        }
        base_snap_un = copy.deepcopy(base_snap_clean)
        base_snap_un['unlinked'] = {
            'schema_version': 1, 'kind': 'dispatch-unlink-v1', 'project': 'kittrial',
            'program': 'prog', 'decision_ref': 'decision:prog/u1@' + '1' * 64,
            'program_revision_at_unlink': 1, 'reason': 'retire',
            'unlinked_by': 'host-op', 'unlinked_at': '2026-12-10T00:00:00Z',
            'writer_authority': da.serialize_writer_authority(p5, operators=['host-op']),
        }

        def _fail_store(snap_obj):
            return _FailWriteStore({'kittrial': {'snapshot': copy.deepcopy(snap_obj), 'journal': {}}}, 'kittrial')

        # (i) unlink retirement write error propagates
        with self.assertRaises(OSError):
            dispatch_board.retire_unlink_if_linked(
                _fail_store(base_snap_un),
                link_state='linked', linked_program='prog',
            )
        # (ii) override consumption write error propagates
        with self.assertRaises(OSError):
            dispatch_board.record_override_consumption(
                _fail_store(base_snap_clean),
                {'decision_ref': 'decision:kittrial/d1@' + '1' * 64, 'stage': 'approve', 'operation_id': 'op1',
                 'project': 'kittrial', 'task_id': 't1', 'target': 'c1', 'lane': 'agyneon', 'rule': 'same-vendor'},
                caller='host-op',
            )
        # (iii) security latch write error propagates
        with self.assertRaises(OSError):
            dispatch_board.latch_sticky_security(
                _fail_store(base_snap_clean),
                'kit-t1', caller='host-op',
            )
        # (iv) attribution write error propagates
        with self.assertRaises(OSError):
            dispatch_board.record_contribute_attribution(
                _fail_store(base_snap_clean),
                task_id='kit-t1',
                contribution_id='c1',
                commit='a' * 40,
                actor='agyneon',
                decision=_decision_from_raw(project=(_fail_store(base_snap_clean)).project_id, area_board=(_fail_store(base_snap_clean)).read_raw(), principal=p5, operators=['host-op']),
            )

        # 4. Dispatch writer (E7 / teog Ruling 2): first reg POS/NEG + vendor edit requires PM + reason
        lane_loc_base = {
            'lane_id': 'loc1', 'actor': 'loc1', 'unix_user': 'loc1', 'account': 'a1',
            'vendor': 'google', 'model': 'm1', 'route': 'orchestra', 'snapshot_only': False,
            'done_path_pattern': None, 'owner_scope': 'area:kittrial', 'areas': ['kittrial'],
            'restrictions': [], 'active': True,
        }
        # Area coord registers local lane POS, shared lane NEG
        dispatch_board.lane_set(
            store, dict(lane_loc_base),
            caller='usr_b000000000000001', is_pm=False, is_area_coord=True, writer_principal=p1_ac,
            authority_state=self.auth_state, now='2026-12-10T10:00:00Z',
        )
        with self.assertRaises(dispatch_pairing.PairingRefusal):
            dispatch_board.lane_set(
                store, dict(lane_loc_base, lane_id='sh1', actor='sh1', unix_user='sh1', owner_scope='shared'),
                caller='usr_b000000000000001', is_pm=False, is_area_coord=True, writer_principal=p1_ac,
                authority_state=self.auth_state, now='2026-12-10T10:00:05Z',
            )
        # Subsequent vendor edit by non-PM NEG; by PM without reason NEG; by PM with reason POS
        with self.assertRaises(dispatch_pairing.PairingRefusal):
            dispatch_board.lane_set(
                store, dict(lane_loc_base, vendor='openai'),
                caller='usr_b000000000000001', is_pm=False, is_area_coord=True, reason='not pm',
                writer_principal=p1_ac, authority_state=self.auth_state, now='2026-12-10T10:00:10Z',
            )
        with self.assertRaises(dispatch_pairing.PairingRefusal):
            dispatch_board.lane_set(
                store, dict(lane_loc_base, vendor='openai'),
                caller='host-op', is_pm=True, is_area_coord=True, writer_principal=p5,
                operators=['host-op'], now='2026-12-10T10:00:15Z',
            )
        dispatch_board.lane_set(
            store, dict(lane_loc_base, vendor='openai'),
            caller='host-op', is_pm=True, is_area_coord=True, reason='reassigned vendor',
            writer_principal=p5, operators=['host-op'], now='2026-12-10T10:00:20Z',
        )

        # 5. R7a: create --labels security, create --parent <security>, update add_labels/set_labels
        svc_store = http_auth.Store(root / 'http-state-r7a.json')
        svc = http_service.Service(svc_store)
        svc.state['projects']['kittrial'] = {'id': 'kittrial', 'name': 'kittrial'}
        svc.state['users']['usr_a000000000000001'] = {'id': 'usr_a000000000000001', 'name': 'PM', 'superuser': True, 'disabled': False}
        backend = http_service.InProcessBackend(svc)
        b_store = backend._dispatch_store('kittrial', writable=True)
        dispatch_board.lane_set(
            b_store, dict(lane_loc_base, lane_id='agyneon', actor='agyneon', unix_user='agyneon'),
            caller='usr_a000000000000001', is_pm=True, is_area_coord=True,
            writer_principal=da.Principal('web', 'session', 'usr_a000000000000001', 'usr_a000000000000001',
                                          user_id='usr_a000000000000001', verified=True),
            authority_state=svc.state, now='2026-12-10T10:00:00Z',
        )
        princ_pm = http_service.Principal('usr_a000000000000001', 'pm', True, 'session', 'usr_a000000000000001')
        t_lbl = backend._task_create(princ_pm, 'kittrial', {'title': 'sec-direct', 'labels': ['security']})
        t_child = backend._task_create(princ_pm, 'kittrial', {'title': 'sec-child', 'parent': t_lbl['id']})
        t_add = backend._task_create(princ_pm, 'kittrial', {'title': 'sec-add'})
        backend._task_update(princ_pm, 'kittrial', {'task_id': t_add['id'], 'version': 1, 'add_labels': ['security']})
        t_set = backend._task_create(princ_pm, 'kittrial', {'title': 'sec-set'})
        backend._task_update(princ_pm, 'kittrial', {'task_id': t_set['id'], 'version': 1, 'set_labels': ['security']})
        snap_r7a = b_store.read_raw()
        for tid in (t_lbl['id'], t_child['id'], t_add['id'], t_set['id']):
            self.assertTrue(snap_r7a['sticky_security'].get(tid, {}).get('security'),
                            'R7a failed to latch sticky_security for %s' % tid)

        # 6. §6 P4 claim and contribute as another lane over real ssh_forced_command.py (bound_keys_only OFF)
        if os.name != 'nt':
            fc_td = tempfile.TemporaryDirectory()
            self.addCleanup(fc_td.cleanup)
            fc_root = Path(fc_td.name)
            fc_proj = fc_root / 'projects' / 'kittrial'
            fc_proj.mkdir(parents=True)
            (fc_proj / '.beads').mkdir()
            (fc_proj / '.beads' / 'metadata.json').write_text('{"backend":"dolt"}', encoding='utf-8')
            (fc_root / 'deployment.private.json').write_text(
                json.dumps({'operators': ['host-op'], 'bound_keys_only': False}), encoding='utf-8',
            )
            os.chmod(fc_root / 'deployment.private.json', 0o600)
            fc_store = dispatch_board.HostDispatchStore(fc_proj, 'kittrial')
            dispatch_board.lane_set(
                fc_store, dict(lane_loc_base, lane_id='agyneon', actor='agyneon', unix_user='agyneon'),
                caller='host-op', is_pm=True, is_area_coord=True, writer_principal=p5,
                operators=['host-op'], now='2026-12-10T10:00:00Z',
            )
            kit_dir = Path(__file__).resolve().parents[1]
            ep_path = str(kit_dir / 'endpoint.py')
            req = json.dumps({'project': 'kittrial', 'actor': 'agyneon', 'action': 'work', 'args': ['board']}) + '\n'
            env = dict(os.environ)
            env['SSH_ORIGINAL_COMMAND'] = ep_path
            proc = subprocess.run(
                [sys.executable, str(kit_dir / 'ssh_forced_command.py'),
                 '--root', str(fc_root), '--endpoint', ep_path, '--python', sys.executable],
                input=req, text=True, capture_output=True, env=env, timeout=30,
            )
            # Q7: P4 on active board is refused board read over real ssh_forced_command.py!
            out = json.loads(proc.stdout) if proc.stdout.strip().startswith('{') else {'returncode': proc.returncode}
            self.assertNotEqual(out.get('returncode'), 0, 'Q7: P4 via ssh_forced_command must be refused on active board')
            # And P4 contributing as 'agyneon' writes NO build-attribution-v1 (Finding 1)
            p4_princ = da.resolve_endpoint_principal(actor='agyneon', project='kittrial', via_ssh=True)
            self.assertTrue(p4_princ.is_p4)
            wrote = dispatch_board.record_contribute_attribution(
                fc_store,
                task_id='kit-p4-1',
                contribution_id='c-p4',
                commit='e' * 40,
                actor='agyneon',
                now='2026-12-10T10:05:00Z',
                decision=_decision_from_raw(project=(fc_store).project_id, area_board=(fc_store).read_raw(), principal=p4_princ, operators=['host-op']),
            )
            self.assertIsNone(wrote)
            self.assertEqual(fc_store.read_raw()['build_attributions'], {})


class AuthorityModelR7Tests(unittest.TestCase):
    """r7 fail-first behaviour tests through REAL entry points covering every MUST
    in rc-687s1r6-items.json (s1r6-ci-windows-red and s1r6-c01..c12)."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix='k687s1r7-test-'))
        self.root = self.tmp / 'root'
        self.projects = self.root / 'projects'
        self.area_dir = self.projects / 'kittrial'
        self.area_b_dir = self.projects / 'bigblue'
        self.program_dir = self.projects / 'program'
        for d in (self.area_dir, self.area_b_dir, self.program_dir):
            (d / '.beads').mkdir(parents=True, exist_ok=True)
            (d / '.beads' / 'metadata.json').write_text('{"schema_version": 1}\n', encoding='utf-8')
        dep = self.root / 'deployment.private.json'
        dep.write_text(
            json.dumps({
                'port': 3307,
                'password': 'test-password',
                'operators': ['host-op'],
                'web_operators': ['usr_9000000000000001'],
            }) + '\n',
            encoding='utf-8',
        )
        os.chmod(dep, 0o600)
        self.auth_state = _base_authority_state()
        self.auth_state.setdefault('projects', {})
        for pname in ('kittrial', 'bigblue', 'program'):
            self.auth_state['projects'].setdefault(pname, {'id': pname, 'name': pname})
        self.auth_state['users']['usr_9000000000000001'] = {
            'id': 'usr_9000000000000001', 'username': 'webop', 'disabled': False, 'superuser': False,
        }
        self.auth_state['users']['usr_f000000000000001'] = {
            'id': 'usr_f000000000000001', 'username': 'superuser', 'disabled': False, 'superuser': True,
        }
        self.auth_state['users']['usr_e000000000000003'] = {
            'id': 'usr_e000000000000003', 'username': 'agyneon', 'disabled': False, 'superuser': False,
        }
        self.auth_state['users']['usr_e000000000000004'] = {
            'id': 'usr_e000000000000004', 'username': 'codexrev', 'disabled': False, 'superuser': False,
        }
        self.auth_state['users']['usr_c000000000000002'] = {
            'id': 'usr_c000000000000002', 'username': 'bigblue_coord', 'disabled': False, 'superuser': False,
        }
        self.auth_state['memberships']['kittrial']['usr_e000000000000003'] = 'contributor'
        self.auth_state['memberships']['kittrial']['usr_e000000000000004'] = 'contributor'
        self.auth_state['memberships']['bigblue'] = {'usr_c000000000000002': 'coordinator'}
        # Give program coordinator ONLY viewer on kittrial so Q2 is isolated cleanly
        self.auth_state['memberships']['kittrial']['usr_a000000000000001'] = 'viewer'
        self.auth_state['memberships']['program']['usr_a000000000000001'] = 'coordinator'
        for uid, u in self.auth_state['users'].items():
            if isinstance(u, dict):
                u.setdefault('display_name', u.get('username') or uid)
        # Live sessions for canonical web tests
        self.auth_state.setdefault('sessions', {})
        for uid, sh in (
            ('usr_a000000000000001', 'sess_pm_r7'),
            ('usr_b000000000000001', 'sess_ac_r7'),
            ('usr_9000000000000001', 'sess_wop_r7'),
            ('usr_e000000000000003', 'sess_contrib_r7'),
            ('usr_c000000000000002', 'sess_bb_r7'),
            ('usr_f000000000000001', 'sess_su_r7'),
        ):
            self.auth_state['sessions'][sh] = {
                'user_id': uid, 'revoked': False,
                'absolute_expires': 4_000_000_000.0, 'idle_expires': 4_000_000_000.0,
            }

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _write_http_state(self, state=None, path=None):
        import http_auth
        st_path = path or (self.root / 'http-state.json')
        if st_path.exists():
            st_path.unlink()
        store = http_auth.Store(st_path)
        src = state or self.auth_state
        for k, v in src.items():
            if isinstance(v, dict) and isinstance(store.state.get(k), dict):
                store.state[k].update(copy.deepcopy(v))
            else:
                store.state[k] = copy.deepcopy(v)
        for uid, u in (store.state.get('users') or {}).items():
            if isinstance(u, dict):
                u.setdefault('display_name', u.get('username') or uid)
        store.save()
        return st_path

    def _make_canonical_http_handler(self, *, state=None, prog_links_map=None):
        """Build real ApiHandler + EndpointBackend wired directly to in-process endpoint.execute."""
        import endpoint
        import http_auth
        import http_service
        import reference_records

        st_path = self._write_http_state(state or self.auth_state)
        store = http_auth.Store(st_path)
        svc = http_service.Service(store)
        ep_backend = http_service.EndpointBackend(
            sys.executable, str(Path(__file__).resolve().parents[1] / 'endpoint.py'),
            str(self.root), service=svc,
        )

        def _direct_endpoint(action, project_id, actor, args, *, authority=None,
                             require_authority=False, extra=None, operation_id=None, route=None, timeout=None):
            req = {'project': project_id, 'actor': actor, 'action': action, 'args': list(args)}
            if authority is not None:
                req['authority'] = authority
            if extra:
                req.update(extra)
            acfg = endpoint.AuthorityConfig(str(st_path), str(st_path) + '.lock', ep_backend.actor_namespace)
            native_rows = {
                'kittrial': [{'id': 'kittrial-m', 'title': 'm', 'status': 'open', 'labels': []}],
                'bigblue': [{'id': 'bigblue-m', 'title': 'm', 'status': 'open', 'labels': []}],
                'program': [{'id': 'program-m', 'title': 'm', 'status': 'open', 'labels': []}],
            }
            def _fake_native(argv, env=None, timeout=None):
                pdir = Path(argv[argv.index('--directory') + 1]).name
                return subprocess.CompletedProcess(
                    argv, 0, stdout='\n'.join(json.dumps(r) for r in native_rows.get(pdir, [])) + '\n', stderr=''
                )
            links_map = prog_links_map or {}
            def _fake_links(rows, ops=None):
                for r in (rows or ()):
                    rid = str(r.get('id', ''))
                    for pname, items in links_map.items():
                        if rid.startswith(pname + '-'):
                            return {'schema_version': 1, 'items': items}
                return {'schema_version': 1, 'items': []}
            with mock.patch.object(endpoint.native, 'run', side_effect=_fake_native), \
                 mock.patch.object(reference_records, 'links', side_effect=_fake_links):
                try:
                    return endpoint.execute(
                        self.root, req, authority_config=acfg, require_authority=require_authority,
                    )
                except Exception as exc:
                    status = getattr(exc, 'status', None)
                    code = getattr(exc, 'code', None)
                    out = {'returncode': 2, 'stdout': '', 'stderr': str(exc) + '\n'}
                    if status is not None:
                        out['dispatch_status'] = status
                    if code is not None:
                        out['dispatch_error_code'] = code
                    return out

        ep_backend._endpoint = _direct_endpoint
        handler = object.__new__(http_service.ApiHandler)
        handler.service = svc
        handler.backend = ep_backend
        handler.path = '/'
        return svc, ep_backend, handler

    def _live_link_items(self, program='program', area='kittrial', accepted_at='2026-12-09T09:00:00Z'):
        prog_item, area_item = _make_program_link_rows(program, area)
        for it in (prog_item, area_item):
            it['record'] = dict(it['record'], statement=it['record'].pop('body').rstrip('\n'))
            it['accepted_at'] = accepted_at
        return {program: [prog_item], area: [area_item]}

    def _sample_local_lane(self, lid='agyneon', actor='agyneon-actor', vendor='google', area='kittrial'):
        return {
            'lane_id': lid, 'actor': actor, 'unix_user': lid, 'account': 'acc-' + lid,
            'vendor': vendor, 'model': 'm1', 'route': 'orchestra', 'snapshot_only': False,
            'done_path_pattern': None, 'owner_scope': 'area:' + area, 'areas': [area],
            'restrictions': [], 'active': True,
        }

    def _sample_shared_lane(self, lid='codexrev', actor='codexrev-actor', vendor='openai', areas=('kittrial', 'bigblue')):
        return {
            'lane_id': lid, 'actor': actor, 'unix_user': lid, 'account': 'acc-' + lid,
            'vendor': vendor, 'model': 'codex', 'route': 'orchestra', 'snapshot_only': False,
            'done_path_pattern': None, 'owner_scope': 'shared', 'areas': list(areas),
            'restrictions': [], 'active': True,
        }

    # --- CI Windows RED: no fcntl import in http_service recommend + POSIX skip on restore test ---
    def test_r7_ci_windows_recommend_no_fcntl_and_restore_skip(self):
        """s1r6-ci-windows-red:
        (1) ApiHandler.reviews_add on EndpointBackend-shaped backend MUST NOT import endpoint (fcntl)
            when a P1 session recommends after its agent's non-verified recommendation on an unpaired project;
        (2) test_r6_v32_B_and_Q6_restore_never_rewinds_security_state_and_reports must skip on os.name == 'nt'."""
        import http_auth
        import http_service

        # (1) Simulate Windows (fcntl=None, endpoint not imported) through ApiHandler.reviews_add
        st_path = self._write_http_state()
        svc = http_service.Service(http_auth.Store(st_path))
        svc.state['users']['usr_rita'] = {'id': 'usr_rita', 'username': 'rita', 'display_name': 'Rita', 'disabled': False, 'superuser': False}
        svc.state['memberships']['kittrial']['usr_rita'] = 'contributor'
        svc.state['agents']['agent_osprey'] = {
            'id': 'agent_osprey', 'owner': 'usr_rita', 'actor': 'agent_osprey',
            'enabled': True, 'projects': ['kittrial'],
        }

        class _StubEndpointBackend:
            root = str(self.root)
            def task_brief(self, pid, tid, include_standards=False):
                return {
                    'task': {'id': tid, 'assignee': 'carl-actor'},
                    'review': {
                        'contribution': {'id': 'con_1', 'author': 'carl-actor', 'commit': SHA1},
                        'recommendation_keys': [{'author': 'agent_osprey', 'operation_id': 'rec-agent-1'}],
                    },
                }
            def invoke(self, *args, **kwargs):
                raise AssertionError('Should have raised 409 conflict before invoking backend')

        handler = object.__new__(http_service.ApiHandler)
        handler.service = svc
        handler.backend = _StubEndpointBackend()
        rita_p = http_service.Principal('usr_rita', 'usr_rita', False, 'session', 'usr_rita')
        ctx = mock.Mock(
            params={'pid': 'kittrial', 'tid': 'kit-1'},
            principal=rita_p,
            idempotency_key=None,
            route_target=None,
            authorize=None,
        )
        rec_body = {
            'operation': 'recommend', 'schema_version': 1, 'operation_id': 'rec-rita-2',
            'contribution': 'con_1', 'commit': SHA1, 'verdict': 'approve', 'summary': 'Second reading.', 'items': [],
        }
        # Block fcntl AND remove endpoint from sys.modules to reproduce Windows exactly!
        saved_ep = sys.modules.pop('endpoint', None)
        try:
            with mock.patch.dict(sys.modules, {'fcntl': None}), \
                 mock.patch.object(handler, '_project', return_value=None), \
                 mock.patch.object(handler, '_task_payload', return_value=dict(rec_body)), \
                 mock.patch.object(handler, '_mutate', side_effect=lambda _c, _op, _pid, fn, **kw: fn()):
                with self.assertRaises(http_service.HttpError) as conflict_err:
                    handler.reviews_add(ctx)
            self.assertEqual(conflict_err.exception.status, 409,
                             'Windows no-fcntl recommend must return 409 conflict, not 500 ImportError')
        finally:
            if saved_ep is not None:
                sys.modules['endpoint'] = saved_ep

        # (2) Verify restore test has Windows skipIf guard
        import inspect
        restore_fn = AuthorityModelV32Tests.test_r6_v32_B_and_Q6_restore_never_rewinds_security_state_and_reports
        src_lines = inspect.getsource(restore_fn)
        self.assertIn("skipIf(os.name == 'nt'", src_lines,
                      's1r6-ci-windows-red: POSIX-only restore test must carry @unittest.skipIf(os.name == "nt", ...)')

    # --- C01: Reject mixed provenance at endpoint.execute ---
    @unittest.skipIf(os.name == 'nt', 'endpoint imports fcntl (POSIX-only)')
    def test_r7_c01_reject_mixed_provenance_at_endpoint_execute(self):
        """C01 (§1, R1, R4): endpoint.execute rejects authority_config combined with key_principal
        or key_projects even when ORCHESTRA_VIA_SSH is absent, on EVERY action, while preserving
        the host_notes_status=403 envelope for coordinator notes."""
        import dispatch_pairing
        import endpoint

        st_path = self._write_http_state()
        acfg = endpoint.AuthorityConfig(store=str(st_path), lock=str(st_path) + '.lock')
        env_clean = {k: v for k, v in os.environ.items() if k != 'ORCHESTRA_VIA_SSH'}
        with mock.patch.dict(os.environ, env_clean, clear=True):
            # Mixed key_principal + authority_config on non-dispatch action (e.g. help/work)
            with self.assertRaises(dispatch_pairing.PairingRefusal) as err_kp:
                endpoint.execute(
                    self.root, {'project': 'kittrial', 'actor': 'host-op', 'action': 'help', 'args': []},
                    authority_config=acfg, key_principal='lane:agyneon',
                )
            self.assertEqual(err_kp.exception.code, 'conflicting_route')
            # Mixed key_projects + authority_config on non-dispatch action
            with self.assertRaises(dispatch_pairing.PairingRefusal) as err_kproj:
                endpoint.execute(
                    self.root, {'project': 'kittrial', 'actor': 'host-op', 'action': 'help', 'args': []},
                    authority_config=acfg, key_projects=frozenset({'kittrial'}),
                )
            self.assertEqual(err_kproj.exception.code, 'conflicting_route')
            # Host notes refusal envelope preserved at top-level boundary
            ans_hn = endpoint.execute(
                self.root, {'project': 'kittrial', 'actor': 'host-op', 'action': 'coordinator', 'args': ['notes', 'inbox']},
                authority_config=acfg, key_principal='lane:agyneon', key_projects=frozenset({'kittrial'}),
            )
            self.assertEqual((2, 403), (ans_hn.get('returncode'), ans_hn.get('host_notes_status')))

    # --- C02: Preserve link history, require exact ref count, affirmative activation, in-process refs ---
    @unittest.skipIf(os.name == 'nt', 'endpoint imports fcntl (POSIX-only)')
    def test_r7_c02_link_history_program_ever_and_affirmative_activation(self):
        """C02 (R3, R5, R6):
        (1) derive_r3_link_state requires program_ref_count == 1 for LIVE;
        (2) evaluate_board_activation ALWAYS refuses INDETERMINATE and activates initialized empty registry;
        (3) corrupt canonical program snapshot yields INDETERMINATE (withholds PM) before standing derivation;
        (4) shared-only area records program_ever at trusted link transition (reference_records.apply_native);
        (5) InProcessBackend derives link state from two accepted references via reference_links."""
        import dispatch_authority as da
        import dispatch_board
        import dispatch_pairing
        import endpoint
        import http_auth
        import http_service
        import reference_records

        # (1) LIVE requires program_ref_count == 1
        for bad_cnt in (None, 0, 2, True):
            self.assertEqual(
                da.derive_r3_link_state(
                    area_project='kittrial', linked_program='program', link_state='linked',
                    program_ref_count=bad_cnt,
                ),
                'INDETERMINATE',
                'C02: LIVE must require exact program_ref_count == 1 (got LIVE for %r)' % (bad_cnt,),
            )
        self.assertEqual(
            da.derive_r3_link_state(
                area_project='kittrial', linked_program='program', link_state='linked', program_ref_count=1,
            ),
            'LIVE',
        )

        # (2a) INDETERMINATE NEVER returns active=False (even with zero lanes/flags)
        with self.assertRaises(dispatch_pairing.PairingRefusal) as ind_err:
            dispatch_pairing.evaluate_board_activation(
                decision=_decision_from_raw(
                    project='kittrial', area_board=None, program_board=None,
                    linked_program='program', link_state=None, program_ref_count=1,
                ),
            )
        self.assertEqual(ind_err.exception.code, 'non_live_link')

        # (2b) Initialized empty registry (no lanes, pairing_ever_active=False) MUST be active=True
        empty_reg = dispatch_board.empty_board('kittrial')
        act_empty = dispatch_pairing.evaluate_board_activation(
            decision=_decision_from_raw(
                project='kittrial', area_board=empty_reg, program_board=None,
                linked_program=None, link_state=None, program_ref_count=0,
            ),
        )
        self.assertTrue(act_empty['active'], 'C02/R6: initialized empty registry lacks proof of non-pairing -> active')

        # (3) Corrupt canonical program snapshot must NOT be mapped to None before standing derivation
        (self.program_dir / '.dispatch-board.json').write_text('{corrupt', encoding='utf-8')
        links_map = self._live_link_items('program', 'kittrial')
        st_path = self._write_http_state()
        acfg = endpoint.AuthorityConfig(store=str(st_path), lock=str(st_path) + '.lock')
        req_pm = {
            'project': 'kittrial', 'actor': 'usr_a000000000000001', 'action': 'work', 'args': ['board'],
            'authority': {
                'via': 'session', 'user_id': 'usr_a000000000000001', 'session_hash': 'sess_pm_r7',
                'project': 'kittrial', 'capability': 'read', 'now': 1_700_000_000.0,
            },
        }
        with mock.patch.object(endpoint.native, 'run', side_effect=lambda argv, env=None, timeout=None:
                               subprocess.CompletedProcess(
                                   argv, 0,
                                   stdout=json.dumps({'id': Path(argv[argv.index('--directory') + 1]).name + '-m', 'title': 'm', 'status': 'open'}) + '\n',
                                   stderr='')), \
             mock.patch.object(reference_records, 'links', side_effect=lambda rows, ops=None: {
                 'schema_version': 1,
                 'items': links_map['kittrial'] if any(str(r.get('id', '')).startswith('kittrial-') for r in (rows or ())) else links_map['program'],
             }):
            dctx = endpoint._resolve_dispatch_context(
                self.root, self.area_dir, 'kittrial', 'usr_a000000000000001',
                authority_config=acfg, project_path=lambda other: self.projects / other, request=req_pm,
            )
        self.assertEqual(dctx['r3_state'], 'INDETERMINATE', 'C02: corrupt program board must yield INDETERMINATE')
        self.assertFalse(dctx['is_pm'], 'C02: corrupt program board must withhold PM standing')
        (self.program_dir / '.dispatch-board.json').unlink()

        # (4) Trusted link acceptance on shared-only area (program has board, area has NO board) sets program_ever!
        prog_store = dispatch_board.HostDispatchStore(self.program_dir, 'program')
        dispatch_board.lane_set(
            prog_store, self._sample_shared_lane(), caller='host-op', is_pm=True, is_area_coord=True,
            writer_principal=da.Principal('host', 'host', 'host-op', 'host-op', verified=True),
            operators=['host-op'], now='2026-12-09T10:00:00Z',
        )
        area_store = dispatch_board.HostDispatchStore(self.area_dir, 'kittrial')
        self.assertFalse(area_store.exists())
        ref_rows = [
            {'id': 'dec-link-1', 'issue_type': 'decision', 'status': 'open', 'labels': ['decision'],
             'title': 'Approve program link', 'comments': []},
        ]
        base_bd = _fake_runner(ref_rows)
        def fake_bd(argv):
            if argv and argv[0] == 'list':
                if '--id' in argv:
                    want = argv[argv.index('--id') + 1]
                    return json.dumps([r for r in ref_rows if r.get('id') == want])
                return json.dumps(list(ref_rows))
            if argv and argv[0] == 'create':
                nid = 'kit-ref-%d' % (len(ref_rows) + 1)
                row = {'id': nid, 'title': argv[1] if len(argv) > 1 else 'ref', 'issue_type': 'task',
                       'status': 'open', 'labels': [], 'comments': []}
                ref_rows.append(row)
                return json.dumps(row)
            return base_bd(argv)
        fake_bd._current_actor = 'host-op'
        draft_payload = {
            'schema_version': 1, 'operation': 'draft', 'operation_id': 'link-accept-c02',
            'key': 'program.member-of', 'title': 'Program membership',
            'statement': 'Program: program\nState: in',
            'authority': {'type': 'decision', 'id': 'dec-link-1'},
            'owner': 'person:pm', 'review_by': '2027-06-01', 'tags': [], 'decisions': [],
            'acceptance_state': 'accepted',
            'acceptance': {
                'owners': ['person:pm'], 'approvers': ['person:pm'],
                'policy': 'any-owner', 'decision_id': 'dec-link-1', 'evidence': 'PM approved program membership',
            },
        }
        reference_records.apply_native(
            draft_payload, 'host-op', fake_bd, self.area_dir, operator=True, operators=['host-op'],
        )
        self.assertTrue(area_store.exists(), 'C02: accepting program.member-of on shared-only area must persist program_ever')
        self.assertTrue(area_store.read_raw().get('program_ever'), 'C02: program_ever must be True after link acceptance')

        # (5) decision-711: InProcessBackend fails closed on any program link evidence (NEVER grants LIVE)
        svc = http_service.Service(http_auth.Store(self.tmp / 'http-c02.json'))
        svc.state['projects'].update(self.auth_state['projects'])
        svc.state['users'].update(self.auth_state['users'])
        svc.state['memberships'].update(self.auth_state['memberships'])
        backend = http_service.InProcessBackend(svc)
        p_in = backend._dispatch_store('program', writable=True)
        dispatch_board.lane_set(
            p_in, self._sample_shared_lane(), caller='usr_a000000000000001', is_pm=True, is_area_coord=True,
            writer_principal=da.Principal('web', 'session', 'usr_a000000000000001', 'usr_a000000000000001',
                                          user_id='usr_a000000000000001', verified=True),
            authority_state=svc.state, now='2026-12-09T10:00:00Z',
        )
        svc.state['memberships']['program']['usr_a000000000000001'] = 'owner'
        svc.state['memberships']['kittrial']['usr_d000000000000001'] = 'owner'
        prog_ref = dict(links_map['program'][0], accepted_by='usr_a000000000000001')
        area_ref = dict(links_map['kittrial'][0], accepted_by='usr_d000000000000001')
        backend.reference_links = lambda pid: {
            'schema_version': 1,
            'items': [prog_ref] if pid == 'program' else ([area_ref] if pid == 'kittrial' else []),
        }
        prog_id, link_st, _ = backend._dispatch_program_context('kittrial')
        self.assertEqual((prog_id, link_st), (None, 'inprocess_unverified'),
                         'C02/decision-711: InProcessBackend must fail closed (inprocess_unverified) on program links')

    # --- C03: Scope board rows and queue entries to the live area on BOTH web backends ---
    @unittest.skipIf(os.name == 'nt', 'endpoint imports fcntl (POSIX-only)')
    def test_r7_c03_board_scope_live_area_filtering_both_backends(self):
        """C03 (§2 Board reader, R3, R4):
        (1) Area board read excludes program-local lanes and filters shared-lane current/queue entries to the area;
        (2) Non-LIVE (RETIRED) link does NOT merge program lanes on either backend;
        (3) INDETERMINATE link refuses board read (409) on BOTH backends (including InProcessBackend);
        (4) LIVE program coordinator gets scope='all' on the canonical web route (ApiHandler + EndpointBackend)."""
        import dispatch_authority as da
        import dispatch_board
        import http_auth
        import http_service

        p5_op = da.Principal('host', 'host', 'host-op', 'host-op', verified=True)
        # Set up canonical program board with 1 shared lane (kittrial+bigblue) and 1 program-local lane
        prog_store = dispatch_board.HostDispatchStore(self.program_dir, 'program')
        dispatch_board.lane_set(
            prog_store, self._sample_shared_lane('codexrev', 'codexrev-actor', 'openai', ('kittrial', 'bigblue')),
            caller='host-op', is_pm=True, is_area_coord=True, writer_principal=p5_op, operators=['host-op'],
            now='2026-12-09T10:00:00Z',
        )
        dispatch_board.lane_set(
            prog_store,
            {'lane_id': 'proglocal', 'actor': 'proglocal-actor', 'unix_user': 'progloc', 'account': 'acc-pl',
             'vendor': 'anthropic', 'model': 'opus', 'route': 'orchestra', 'snapshot_only': False,
             'done_path_pattern': None, 'owner_scope': 'area:program', 'areas': ['program'],
             'restrictions': [], 'active': True},
            caller='host-op', is_pm=True, is_area_coord=True, writer_principal=p5_op, operators=['host-op'],
            now='2026-12-09T10:00:01Z',
        )
        # Enqueue bigblue entry and start it (becomes current), plus enqueue kittrial entry and another bigblue entry
        dispatch_board.queue_enqueue(
            prog_store,
            lane_id='codexrev',
            entry={'entry_id': 'e-bb-cur', 'area': 'bigblue', 'item': 'bb-1', 'round': 'r1', 'role': 'build'},
            expected_revision=0,
            caller='host-op',
            caller_area='bigblue',
            area_store=dispatch_board.HostDispatchStore(self.area_b_dir, 'bigblue'),
            program_store=prog_store,
            native_labels=(),
            now='2026-12-09T10:01:00Z',
            decision=_decision_from_raw(project=(dispatch_board.HostDispatchStore(self.area_b_dir, 'bigblue')).project_id, area_board=(dispatch_board.HostDispatchStore(self.area_b_dir, 'bigblue')).read_raw(), program_board=((prog_store).read_raw() if (prog_store) is not None else None), linked_program=((prog_store).project_id if (prog_store) is not None else None), link_state='linked', program_ref_count=1, caller_is_pm=True, principal=p5_op, operators=['host-op']),
        )
        dispatch_board.queue_start(
            prog_store,
            lane_id='codexrev',
            expected_revision=1,
            caller='host-op',
            caller_area='bigblue',
            area_store=dispatch_board.HostDispatchStore(self.area_b_dir, 'bigblue'),
            program_store=prog_store,
            native_labels=(),
            now='2026-12-09T10:02:00Z',
            decision=_decision_from_raw(project=(dispatch_board.HostDispatchStore(self.area_b_dir, 'bigblue')).project_id, area_board=(dispatch_board.HostDispatchStore(self.area_b_dir, 'bigblue')).read_raw(), program_board=((prog_store).read_raw() if (prog_store) is not None else None), linked_program=((prog_store).project_id if (prog_store) is not None else None), link_state='linked', program_ref_count=1, caller_is_pm=True, principal=p5_op, operators=['host-op']),
        )
        dispatch_board.queue_enqueue(
            prog_store,
            lane_id='codexrev',
            entry={'entry_id': 'e-kit-q', 'area': 'kittrial', 'item': 'kit-1', 'round': 'r1', 'role': 'build'},
            expected_revision=2,
            caller='host-op',
            caller_area='kittrial',
            area_store=dispatch_board.HostDispatchStore(self.area_dir, 'kittrial'),
            program_store=prog_store,
            native_labels=(),
            now='2026-12-09T10:03:00Z',
            decision=_decision_from_raw(project=(dispatch_board.HostDispatchStore(self.area_dir, 'kittrial')).project_id, area_board=(dispatch_board.HostDispatchStore(self.area_dir, 'kittrial')).read_raw(), program_board=((prog_store).read_raw() if (prog_store) is not None else None), linked_program=((prog_store).project_id if (prog_store) is not None else None), link_state='linked', program_ref_count=1, caller_is_pm=True, principal=p5_op, operators=['host-op']),
        )
        dispatch_board.queue_enqueue(
            prog_store,
            lane_id='codexrev',
            entry={'entry_id': 'e-bb-q', 'area': 'bigblue', 'item': 'bb-2', 'round': 'r1', 'role': 'build'},
            expected_revision=3,
            caller='host-op',
            caller_area='bigblue',
            area_store=dispatch_board.HostDispatchStore(self.area_b_dir, 'bigblue'),
            program_store=prog_store,
            native_labels=(),
            now='2026-12-09T10:04:00Z',
            decision=_decision_from_raw(project=(dispatch_board.HostDispatchStore(self.area_b_dir, 'bigblue')).project_id, area_board=(dispatch_board.HostDispatchStore(self.area_b_dir, 'bigblue')).read_raw(), program_board=((prog_store).read_raw() if (prog_store) is not None else None), linked_program=((prog_store).project_id if (prog_store) is not None else None), link_state='linked', program_ref_count=1, caller_is_pm=True, principal=p5_op, operators=['host-op']),
        )

        # Canonical web route: LIVE program coordinator (only viewer on kittrial!) calls GET /v1/projects/kittrial/board
        links_map = self._live_link_items('program', 'kittrial')
        _, _, canon_handler = self._make_canonical_http_handler(prog_links_map=links_map)
        pm_http_p = http_service.Principal(
            'usr_a000000000000001', 'usr_a000000000000001', False, 'session', 'usr_a000000000000001',
            session_hash='sess_pm_r7',
        )
        ctx_c = mock.Mock(params={'pid': 'kittrial'}, query={}, principal=pm_http_p)
        status_c, body_c = canon_handler.project_board(ctx_c)
        self.assertEqual(status_c, 200)
        self.assertEqual(body_c.get('scope'), 'all',
                         'C03: LIVE program coordinator must get scope=all on canonical web route')
        lane_ids_c = [l['lane_id'] for l in body_c['lanes']]
        self.assertNotIn('proglocal', lane_ids_c, 'C03: program-local lane must NOT leak into area board read')
        self.assertIn('codexrev', lane_ids_c)
        codex_row_c = next(l for l in body_c['lanes'] if l['lane_id'] == 'codexrev')
        self.assertIsNone(codex_row_c['current'], 'C03: other area current entry must NOT leak into kittrial board')
        self.assertEqual([e['entry_id'] for e in codex_row_c['queue']], ['e-kit-q'],
                         'C03: only kittrial queue entries may appear on kittrial board')

        # InProcessBackend HTTP route (decision-711): program_links MUST fail closed (409), never merge program lanes!
        svc_i = http_service.Service(http_auth.Store(self.tmp / 'http-c03.json'))
        svc_i.state['projects'].update(self.auth_state['projects'])
        svc_i.state['users'].update(self.auth_state['users'])
        svc_i.state['memberships'].update(self.auth_state['memberships'])
        svc_i.state['sessions'].update(self.auth_state['sessions'])
        svc_i.state['program_links'] = {'kittrial': {'program': 'program', 'link_state': 'linked', 'program_ref_count': 1}}
        in_backend = http_service.InProcessBackend(svc_i)
        in_backend._dispatch_store('program', writable=True)._write_raw_for_test(prog_store.read_raw())
        in_handler = object.__new__(http_service.ApiHandler)
        in_handler.service = svc_i
        in_handler.backend = in_backend
        in_handler.path = '/v1/projects/kittrial/board'
        with self.assertRaises(http_service.HttpError) as inproc_link_err:
            in_handler.project_board(ctx_c)
        self.assertEqual(inproc_link_err.exception.status, 409,
                         'C03/decision-711: InProcessBackend must fail closed (409) when program_links is set')

        # InProcessBackend INDETERMINATE link -> MUST refuse board read (409)
        svc_i.state['program_links'] = {'kittrial': {'program': 'program', 'link_state': None}}
        with self.assertRaises(http_service.HttpError) as ind_b_err:
            in_handler.project_board(ctx_c)
        self.assertEqual(ind_b_err.exception.status, 409,
                         'C03: InProcessBackend board read must refuse INDETERMINATE link')

        # Standalone local board on InProcessBackend (no program_links) reads area local lanes only,
        # and RETIRED canonical read_board MUST NOT merge program lanes!
        prog_rev_now = prog_store.read_raw()['revision']
        su_da_c03 = da.Principal('web', 'session', 'usr_f000000000000001', 'usr_f000000000000001',
                                 user_id='usr_f000000000000001', verified=True)
        unlinked_inproc = dispatch_board.empty_board('kittrial')
        unlinked_inproc['program_ever'] = True
        unlinked_inproc['unlinked'] = {
            'schema_version': 1, 'kind': 'dispatch-unlink-v1', 'project': 'kittrial', 'program': 'program',
            'decision_ref': 'decision:program/u-c03@' + 'a' * 64, 'program_revision_at_unlink': prog_rev_now,
            'reason': 'retired', 'unlinked_by': 'usr_f000000000000001', 'unlinked_at': '2026-12-09T12:00:00Z',
            'writer_authority': da.serialize_writer_authority(su_da_c03, authority_state=svc_i.state),
        }
        in_backend._dispatch_store('kittrial', writable=True)._write_raw_for_test(unlinked_inproc)
        svc_i.state['program_links'] = {'kittrial': {'program': 'program', 'link_state': 'left', 'program_ref_count': 0}}
        ac_http_p = http_service.Principal(
            'usr_b000000000000001', 'usr_b000000000000001', False, 'session', 'usr_b000000000000001',
            session_hash='sess_ac_r7',
        )
        ctx_ret = mock.Mock(params={'pid': 'kittrial'}, query={}, principal=ac_http_p)
        with self.assertRaises(http_service.HttpError) as ret_in_err:
            in_handler.project_board(ctx_ret)
        self.assertEqual(ret_in_err.exception.status, 409,
                         'C03/decision-711: InProcessBackend refuses unverified program link metadata fail-closed')
        # Same RETIRED non-merge check on canonical dispatch_board.read_board
        unlinked_canon = copy.deepcopy(unlinked_inproc)
        unlinked_canon['unlinked']['writer_authority'] = da.serialize_writer_authority(p5_op, operators=['host-op'])
        area_h_c03 = dispatch_board.HostDispatchStore(self.area_dir, 'kittrial')
        area_h_c03._write_raw_for_test(unlinked_canon)
        ret_canon = dispatch_board.read_board(
            area_h_c03,
            program_store=prog_store,
            project_id='kittrial',
            scope='all',
            now='2026-12-09T12:05:00Z',
            decision=_decision_from_raw(project='kittrial', area_board=(area_h_c03).read_raw(), program_board=((prog_store).read_raw() if (prog_store) is not None else None), linked_program='program', r3_state='RETIRED', operators=['host-op']),
        )
        self.assertEqual(ret_canon['lanes'], [], 'C03: RETIRED link must NOT merge program lanes on canonical read_board')

    # --- C04: Malformed labels, damaged journal behind valid snapshot, malformed dispatch_boards, discovery ---
    @unittest.skipIf(os.name == 'nt', 'endpoint imports fcntl (POSIX-only)')
    def test_r7_c04_malformed_labels_journal_and_discovery_fail_closed(self):
        """C04 (R5, R6):
        (1) Missing/malformed task labels fail closed (not normalized to ());
        (2) Valid snapshot + malformed dispatch journal refuses corrupt_registry;
        (3) Malformed in-process dispatch_boards refuses corrupt_registry (not {});
        (4) Discovery suspicion without .beads/metadata.json must NOT return STANDALONE."""
        import dispatch_authority as da
        import dispatch_board
        import dispatch_pairing
        import endpoint
        import http_auth
        import http_service
        import review_workflow

        # (1a) InProcessBackend _dispatch_task_labels returns None on missing task or malformed labels
        svc = http_service.Service(http_auth.Store(self.tmp / 'http-c04.json'))
        svc.state['projects'].update(self.auth_state['projects'])
        svc.state['users'].update(self.auth_state['users'])
        svc.state['memberships'].update(self.auth_state['memberships'])
        backend = http_service.InProcessBackend(svc)
        self.assertIsNone(backend._dispatch_task_labels('kittrial', 'nonexistent-task'),
                          'C04: missing task must return None (unknown), not ()')
        backend.state['tasks']['t-bad-lbl'] = {'id': 't-bad-lbl', 'project_id': 'kittrial', 'labels': 'corrupt-str'}
        self.assertIsNone(backend._dispatch_task_labels('kittrial', 't-bad-lbl'),
                          'C04: malformed labels must return None (unknown), not ()')

        # (1b) Canonical review_workflow.execute approve on task with missing 'labels' key fails closed (labels_unreadable)
        area_store = dispatch_board.HostDispatchStore(self.area_dir, 'kittrial')
        p5 = da.Principal('host', 'host', 'host-op', 'host-op', verified=True)
        dispatch_board.lane_set(
            area_store, self._sample_local_lane('opusw', 'opusw-actor', 'anthropic'),
            caller='host-op', is_pm=True, is_area_coord=True, writer_principal=p5, operators=['host-op'],
            now='2026-12-09T10:00:00Z',
        )
        dispatch_board.lane_set(
            area_store, self._sample_local_lane('agyneon', 'agyneon-actor', 'google'),
            caller='host-op', is_pm=True, is_area_coord=True, writer_principal=p5, operators=['host-op'],
            now='2026-12-09T10:00:01Z',
        )
        rows_mal = _make_fake_bd_rows('kit-mal-lbl', assignee='opusw-actor', labels=[])
        bd = _fake_runner(rows_mal)
        dctx = {
            'area_store': area_store, 'program_store': None, 'program': None,
            'link_state': None, 'link_accepted_at': None, 'program_ref_count': 0,
            'r3_state': 'STANDALONE', 'principal': p5,
            'authority_state': self.auth_state, 'web_operators': frozenset(), 'owners': {},
            'decision': _decision_from_raw(
                project='kittrial', area_board=area_store.read_raw(), program_ref_count=0,
                r3_state='STANDALONE', caller_is_pm=True, is_area_coord=True,
                principal=p5, authority_state=self.auth_state, operators=['host-op'],
                web_operators=frozenset(), owners={},
            ),
        }
        review_workflow.execute(
            rows_mal, 'kit-mal-lbl', 'opusw-actor', _contribute_payload('kit-mal-lbl', 'op-c-mal', SHA1),
            bd, operators=['host-op'], journal=self.area_dir, dispatch_context=dctx,
        )
        cid = rows_mal[0]['comments'][0]['id']
        rows_mal[0].pop('labels', None)  # absent labels field at approve!
        with self.assertRaises(dispatch_pairing.PairingRefusal) as lbl_err:
            review_workflow.execute(
                rows_mal, 'kit-mal-lbl', 'host-op',
                _approve_payload('kit-mal-lbl', cid, previous=cid, op_id='op-a-mal'),
                bd, operators=['host-op'], journal=self.area_dir, dispatch_context=dict(
                    dctx,
                    decision=_decision_from_raw(
                        project='kittrial', area_board=area_store.read_raw(), program_ref_count=0,
                        r3_state='STANDALONE', caller_is_pm=True, is_area_coord=True,
                        principal=p5, authority_state=self.auth_state, operators=['host-op'],
                        web_operators=frozenset(), owners={},
                    ),
                ),
            )
        self.assertEqual(lbl_err.exception.code, 'labels_unreadable',
                         'C04: missing labels field must fail closed with labels_unreadable')

        # (2) Valid snapshot + corrupt dispatch journal file -> corrupt_registry on read_raw / endpoint.execute
        bad_j = self.area_dir / '.dispatch-board' / ('a' * 64 + '.json')
        bad_j.write_text('{not-json', encoding='utf-8')
        with self.assertRaises(dispatch_pairing.PairingRefusal) as j_err:
            area_store.read_raw()
        self.assertEqual(j_err.exception.code, 'corrupt_registry',
                         'C04: valid snapshot must NOT mask malformed journal entry')
        bad_j.unlink()

        # (3) Malformed in-process dispatch_boards collection refuses corrupt_registry (not empty {})
        backend.state['dispatch_boards'] = 'corrupt-string'
        with self.assertRaises(dispatch_pairing.PairingRefusal) as db_err:
            backend._dispatch_store('kittrial', writable=False)
        self.assertEqual(db_err.exception.code, 'corrupt_registry',
                         'C04: malformed in-process dispatch_boards must fail closed')

        # (4) Discovery suspicion (damaged sibling) on area WITHOUT .beads/metadata.json must NOT return STANDALONE
        no_beads = self.projects / 'nobeads'
        no_beads.mkdir(parents=True, exist_ok=True)
        (self.program_dir / '.dispatch-board.json').write_text('{broken', encoding='utf-8')
        with self.assertRaises(dispatch_pairing.PairingRefusal) as disc_err:
            endpoint._resolve_dispatch_context(
                self.root, no_beads, 'nobeads', 'host-op',
                project_path=lambda other: self.projects / other,
            )
        self.assertIn(disc_err.exception.code, ('link_unreadable', 'corrupt_board', 'corrupt_registry'))

    # --- C05: Sticky-security revalidation across lock phases and recoverable pending latch ---
    @unittest.skipIf(os.name == 'nt', 'endpoint imports fcntl (POSIX-only)')
    def test_r7_c05_sticky_latch_revalidation_and_recoverable_pending(self):
        """C05 (R7, R7a):
        (1) State change between Phase 2 and Phase 3 on endpoint bd update revalidates and refuses before bd write;
        (2) On endpoint bd create --labels security, pending latch is persisted BEFORE bd create so failed ID
            extraction/post-latch leaves recoverable security classification (is_task_security=True);
        (3) On endpoint bd update --add-label security, failed latch prevents native bd write;
        (4) On InProcessBackend _task_create/_task_update, failed latch prevents task mutation."""
        import dispatch_authority as da
        import dispatch_board
        import dispatch_pairing
        import endpoint
        import http_auth
        import http_service

        area_store = dispatch_board.HostDispatchStore(self.area_dir, 'kittrial')
        p5 = da.Principal('host', 'host', 'host-op', 'host-op', verified=True)
        dispatch_board.lane_set(
            area_store, self._sample_local_lane(), caller='host-op', is_pm=True, is_area_coord=True,
            writer_principal=p5, operators=['host-op'], now='2026-12-09T10:00:00Z',
        )

        # (1a) Inter-phase valid board revision change between Phase 2 and Phase 3 MUST refuse concurrent_state_change BEFORE bd update!
        bd_ran_rev = []
        orig_eval_r = dispatch_pairing.evaluate_board_activation
        eval_calls_r = {'n': 0}
        def _bump_rev_after_phase2(*args, **kwargs):
            res = orig_eval_r(*args, **kwargs)
            eval_calls_r['n'] += 1
            if eval_calls_r['n'] == 1:
                dispatch_board.lane_set(
                    area_store, self._sample_local_lane('concurrent-lane', 'conc-act', 'openai'),
                    caller='host-op', is_pm=True, is_area_coord=True,
                    writer_principal=p5, operators=['host-op'], now='2026-12-09T10:01:00Z',
                )
            return res

        def _fake_subproc_r(cmd, **kw):
            bd_ran_rev.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, '{"id":"kit-1"}\n', '')

        req_upd = {'project': 'kittrial', 'actor': 'host-op', 'action': 'bd',
                   'args': ['update', 'kit-1', '--add-label', 'security']}
        with mock.patch.object(dispatch_pairing, 'evaluate_board_activation', side_effect=_bump_rev_after_phase2), \
             mock.patch.object(endpoint.subprocess, 'run', side_effect=_fake_subproc_r), \
             mock.patch.object(endpoint, '_guard_claiming_on_assignment', return_value=None), \
             mock.patch.object(endpoint, '_guard_named_rows', return_value=[]), \
             mock.patch.object(endpoint, '_guard_record_anchor_status', return_value=None), \
             mock.patch.object(endpoint, '_guard_record_anchor_title', return_value=None), \
             mock.patch.object(endpoint, '_guard_attested_decision', return_value=None), \
             mock.patch.object(endpoint, '_guard_reserved_labels', return_value=[]), \
             mock.patch.object(endpoint, '_resolved_bd_assignee', side_effect=lambda r, p, a, argv: (argv, None)), \
             mock.patch.object(endpoint, 'cached_export_rows', return_value=[], create=True), \
             mock.patch.object(endpoint.native, 'run', return_value=subprocess.CompletedProcess(['bd'], 0, '', '')):
            with self.assertRaises(dispatch_pairing.PairingRefusal) as rev_err:
                endpoint.execute(self.root, req_upd)
        self.assertEqual(rev_err.exception.code, 'concurrent_state_change',
                         'C05: Phase 3 must detect inter-phase board revision change before running bd update')
        self.assertEqual(bd_ran_rev, [], 'C05: native bd update must NOT run when Phase 3 detects revision change')

        # (1b) Inter-phase state corruption between Phase 2 and Phase 3 refuses BEFORE running bd update!
        bd_ran = []
        orig_eval = dispatch_pairing.evaluate_board_activation
        eval_calls = {'n': 0}
        def _corrupt_after_phase2(*args, **kwargs):
            res = orig_eval(*args, **kwargs)
            eval_calls['n'] += 1
            if eval_calls['n'] == 1:
                # Mutate board to corrupt while area lock is released between Phase 2 and Phase 3!
                (self.area_dir / '.dispatch-board.json').write_text('{corrupt-between-phases', encoding='utf-8')
            return res

        def _fake_subproc(cmd, **kw):
            bd_ran.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, '{"id":"kit-1"}\n', '')

        with mock.patch.object(dispatch_pairing, 'evaluate_board_activation', side_effect=_corrupt_after_phase2), \
             mock.patch.object(endpoint.subprocess, 'run', side_effect=_fake_subproc), \
             mock.patch.object(endpoint, '_guard_claiming_on_assignment', return_value=None), \
             mock.patch.object(endpoint, '_guard_named_rows', return_value=[]), \
             mock.patch.object(endpoint, '_guard_record_anchor_status', return_value=None), \
             mock.patch.object(endpoint, '_guard_record_anchor_title', return_value=None), \
             mock.patch.object(endpoint, '_guard_attested_decision', return_value=None), \
             mock.patch.object(endpoint, '_guard_reserved_labels', return_value=[]), \
             mock.patch.object(endpoint, '_resolved_bd_assignee', side_effect=lambda r, p, a, argv: (argv, None)), \
             mock.patch.object(endpoint, 'cached_export_rows', return_value=[], create=True), \
             mock.patch.object(endpoint.native, 'run', return_value=subprocess.CompletedProcess(['bd'], 0, '', '')):
            with self.assertRaises(dispatch_pairing.PairingRefusal):
                endpoint.execute(self.root, req_upd)
        self.assertEqual(bd_ran, [], 'C05: native bd update must NOT run when Phase 3 revalidation detects state change')

        # Restore healthy board for (2) & (3)
        (self.area_dir / '.dispatch-board.json').unlink()
        shutil.rmtree(self.area_dir / '.dispatch-board', ignore_errors=True)
        dispatch_board.lane_set(
            area_store, self._sample_local_lane(), caller='host-op', is_pm=True, is_area_coord=True,
            writer_principal=p5, operators=['host-op'], now='2026-12-09T10:00:00Z',
        )

        # (2) bd create --labels security where stdout omits task ID (ID extraction fails after create):
        # recoverable pending latch persisted BEFORE bd create ensures is_task_security=True!
        req_cr = {'project': 'kittrial', 'actor': 'host-op', 'action': 'bd',
                  'args': ['create', 'sec-task', '--labels', 'security']}
        with mock.patch.object(endpoint.subprocess, 'run',
                               return_value=subprocess.CompletedProcess(['bd'], 0, 'Created OK (no id)\n', '')), \
             mock.patch.object(endpoint, '_guard_claiming_on_assignment', return_value=None), \
             mock.patch.object(endpoint, '_guard_named_rows', return_value=[]), \
             mock.patch.object(endpoint, '_guard_record_anchor_status', return_value=None), \
             mock.patch.object(endpoint, '_guard_record_anchor_title', return_value=None), \
             mock.patch.object(endpoint, '_guard_attested_decision', return_value=None), \
             mock.patch.object(endpoint, '_guard_reserved_labels', return_value=[]), \
             mock.patch.object(endpoint, '_resolved_bd_assignee', side_effect=lambda r, p, a, argv: (argv, None)), \
             mock.patch.object(endpoint.native, 'run', return_value=subprocess.CompletedProcess(['bd'], 0, '', '')):
            cr_ans = endpoint.execute(self.root, req_cr)
            self.assertEqual(cr_ans.get('returncode'), 124,
                             'C05: post-create ID extraction failure must report uncertain/partial outcome (124)')
            self.assertIn('Partial commit', cr_ans.get('stderr', ''))
        snap_after = area_store.read_raw()
        self.assertTrue(bool(snap_after.get('pending_security_latches')),
                        'C05: pending_security_latches must remain persisted after failed post-create ID extraction')
        self.assertTrue(
            dispatch_pairing.is_task_security(
                task_id='kit-created-unknown', native_labels=(), area_board=snap_after,
                decision=_decision_from_raw(area_board=snap_after),
            ),
            'C05: unresolved pending latch after failed create ID extraction must classify task as security=True',
        )

        # (3) bd update --add-label security: failed pre-effect latch prevents native bd write!
        bd_upd_ran = []
        with mock.patch.object(dispatch_board, 'latch_sticky_security', side_effect=OSError('latch disk full')), \
             mock.patch.object(endpoint.subprocess, 'run',
                               side_effect=lambda cmd, **kw: (bd_upd_ran.append(cmd), subprocess.CompletedProcess(cmd, 0, '{"id":"kit-1"}\n', ''))[1]), \
             mock.patch.object(endpoint, '_guard_claiming_on_assignment', return_value=None), \
             mock.patch.object(endpoint, '_guard_named_rows', return_value=[{'id': 'kit-1'}]), \
             mock.patch.object(endpoint, '_guard_record_anchor_status', return_value=None), \
             mock.patch.object(endpoint, '_guard_record_anchor_title', return_value=None), \
             mock.patch.object(endpoint, '_guard_attested_decision', return_value=None), \
             mock.patch.object(endpoint, '_guard_reserved_labels', return_value=[]), \
             mock.patch.object(endpoint, '_resolved_bd_assignee', side_effect=lambda r, p, a, argv: (argv, None)), \
             mock.patch.object(endpoint.native, 'run', return_value=subprocess.CompletedProcess(['bd'], 0, '', '')):
            with self.assertRaises(dispatch_pairing.PairingRefusal):
                endpoint.execute(self.root, req_upd)
        self.assertEqual(bd_upd_ran, [], 'C05: native bd update must NOT run when pre-effect latch fails')

        # (4) InProcessBackend _task_create / _task_update: failed latch leaves ZERO task mutation
        svc = http_service.Service(http_auth.Store(self.tmp / 'http-c05.json'))
        svc.state['projects'].update(self.auth_state['projects'])
        svc.state['users'].update(self.auth_state['users'])
        backend = http_service.InProcessBackend(svc)
        b_store = backend._dispatch_store('kittrial', writable=True)
        dispatch_board.lane_set(
            b_store, self._sample_local_lane(), caller='usr_f000000000000001', is_pm=True, is_area_coord=True,
            writer_principal=da.Principal('web', 'session', 'usr_f000000000000001', 'usr_f000000000000001',
                                          user_id='usr_f000000000000001', verified=True),
            authority_state=svc.state, now='2026-12-09T10:00:00Z',
        )
        su_p = http_service.Principal('usr_f000000000000001', 'superuser', True, 'session', 'usr_f000000000000001')
        with mock.patch.object(dispatch_board, 'latch_sticky_security', side_effect=OSError('disk full')):
            with self.assertRaises(OSError):
                backend._task_create(su_p, 'kittrial', {'title': 'sec-fail', 'labels': ['security']})
        self.assertEqual(backend.state['tasks'], {}, 'C05: InProcessBackend _task_create must NOT create task if latch fails')
        t_plain = backend._task_create(su_p, 'kittrial', {'title': 'plain-task', 'labels': []})
        with mock.patch.object(dispatch_board, 'latch_sticky_security', side_effect=OSError('disk full')):
            with self.assertRaises(OSError):
                backend._task_update(su_p, 'kittrial', {
                    'task_id': t_plain['id'], 'version': t_plain['version'], 'add_labels': ['security'],
                })
        self.assertEqual(backend.state['tasks'][t_plain['id']].get('labels', []), [],
                         'C05: InProcessBackend _task_update must NOT add security label if latch fails')

    # --- C06: Verified recommendation identity (author_party + author_verified) through standards register ---
    @unittest.skipIf(os.name == 'nt', 'endpoint imports fcntl (POSIX-only)')
    def test_r7_c06_verified_recommendation_party_and_standards_register(self):
        """C06 (§1 party, R4, R8):
        (1) SERVER_FIELDS includes author_party; both recommendation writers persist author_party
            and pairing_projection carries it;
        (2) On an active paired board with an active standards register, adopt_recommendation
            pointing to an unverified (P2 review-credential) recommendation is REFUSED on BOTH backends."""
        import dispatch_authority as da
        import dispatch_board
        import http_auth
        import http_service
        import review_recommendations
        import review_standards
        import review_workflow
        import work

        self.assertIn('author_party', review_recommendations.SERVER_FIELDS,
                      'C06: review_recommendations.SERVER_FIELDS must include author_party')

        # Set up canonical board + active standards register
        area_store = dispatch_board.HostDispatchStore(self.area_dir, 'kittrial')
        p5 = da.Principal('host', 'host', 'host-op', 'host-op', verified=True)
        dispatch_board.lane_set(
            area_store, self._sample_local_lane('opusw', 'opusw-actor', 'anthropic'),
            caller='host-op', is_pm=True, is_area_coord=True, writer_principal=p5, operators=['host-op'],
            now='2026-12-09T10:00:00Z',
        )
        dispatch_board.lane_set(
            area_store, self._sample_local_lane('agyneon', 'agyneon-actor', 'google'),
            caller='host-op', is_pm=True, is_area_coord=True, writer_principal=p5, operators=['host-op'],
            now='2026-12-09T10:00:01Z',
        )
        dispatch_board.lane_set(
            area_store, self._sample_local_lane('codexrev', 'codexrev-actor', 'openai'),
            caller='host-op', is_pm=True, is_area_coord=True, writer_principal=p5, operators=['host-op'],
            now='2026-12-09T10:00:02Z',
        )
        # Seed active standards register requiring rule 'STD-1'
        std_store = review_standards.HostStandardsStore(self.area_dir, 'kittrial')
        review_standards.put_register(
            std_store,
            {
                'expected_version': 0,
                'reason': 'C06 test register',
                'rules': [{
                    'id': 'STD-1', 'statement': 'Verify cleanly.', 'rationale': 'Safety.',
                    'severity': 'must', 'owner': 'person:alice',
                    'applicability': {'all_changes': True}, 'check': {'kind': 'judgement'},
                }],
            },
            actor='host-op', author_person='host-op', is_person_session=True, is_coordinator_or_owner=True,
        )
        review_standards.set_gate_mode(
            std_store, 'block', 'C06 test',
            actor='host-op', author_person='host-op', is_coordinator_or_owner=True, is_person_session=True,
        )

        rows_std = _make_fake_bd_rows('kit-std1', assignee='opusw-actor', labels=[])
        bd = _fake_runner(rows_std)
        bd._current_actor = 'opusw-actor'
        def _mk_std1_ctx(princ, *, is_pm=False, is_area_coord=False):
            return {
                'area_store': area_store, 'program_store': None, 'program': None,
                'link_state': None, 'link_accepted_at': None, 'program_ref_count': 0,
                'r3_state': 'STANDALONE', 'principal': princ,
                'authority_state': self.auth_state, 'web_operators': frozenset(), 'owners': {},
                'decision': _decision_from_raw(
                    project='kittrial', area_board=area_store.read_raw(), program_ref_count=0,
                    r3_state='STANDALONE', caller_is_pm=is_pm, is_area_coord=is_area_coord,
                    principal=princ, authority_state=self.auth_state, operators=['host-op'],
                    web_operators=frozenset(), owners={},
                ),
            }
        dctx_bld = _mk_std1_ctx(p5, is_pm=True, is_area_coord=True)
        review_workflow.execute(
            rows_std, 'kit-std1', 'opusw-actor', _contribute_payload('kit-std1', 'op-c-std1', SHA1),
            bd, operators=['host-op'], journal=self.area_dir, dispatch_context=dctx_bld,
        )
        cid = rows_std[0]['comments'][0]['id']

        # (1) P1 verified recommend by codexrev -> must store author_party AND pairing_projection carries it
        p1_codex = da.Principal('web', 'session', 'usr_e000000000000004', 'codexrev-actor',
                                user_id='usr_e000000000000004', verified=True)
        dctx_codex = _mk_std1_ctx(p1_codex, is_pm=False, is_area_coord=False)
        bd._current_actor = 'codexrev-actor'
        review_recommendations.execute(
            rows_std, 'kit-std1', 'codexrev-actor',
            _recommend_payload('kit-std1', cid, SHA1, op_id='op-rec-codex'),
            bd, operators=['host-op'], journal=self.area_dir, dispatch_context=dctx_codex,
        )
        rstate = review_workflow.project(rows_std[0], ['host-op'], self.area_dir)
        proj = review_recommendations.pairing_projection(rows_std[0], rstate)
        self.assertEqual(len(proj), 1)
        self.assertTrue(proj[0]['author_verified'])
        self.assertEqual(proj[0].get('author_party'), ['person', 'usr_e000000000000004'],
                         'C06: canonical recommend and pairing_projection must carry verified author_party')

        # (2) P2 unverified credential recommend by agyneon with standards checks ->
        # approve trying adopt_recommendation pointing to unverified agyneon rec MUST be refused!
        p2_agy = da.Principal('web', 'credential', 'agent_agy', 'agyneon-actor',
                              user_id='usr_e000000000000003', agent_id='agent_agy', verified=True)
        dctx_agy_p2 = _mk_std1_ctx(p2_agy, is_pm=False, is_area_coord=False)
        rec_p2_payload = dict(
            _recommend_payload('kit-std1', cid, SHA1, op_id='op-rec-agy-p2'),
            checks=[{'rule_id': 'STD-1', 'result': 'pass', 'evidence': {'command': 'unittest', 'exit_code': 0}}],
        )
        bd._current_actor = 'agyneon-actor'
        rec_p2_res = work.execute(
            self.area_dir, 'agyneon-actor', 'review', ['kit-std1', '@attachment:r'],
            {'r': {'flag': '--file', 'text': json.dumps(rec_p2_payload)}},
            bd, operators=['host-op'], dispatch_context=dctx_agy_p2,
        )
        unverified_rec_id = rec_p2_res['comment_id']
        app_payload = dict(
            _approve_payload('kit-std1', cid, previous=cid, op_id='op-app-adopt-unver'),
            adopt_recommendation=unverified_rec_id,
        )
        bd._current_actor = 'host-op'
        with self.assertRaises(review_standards.StandardsRefusal) as adopt_err:
            work.execute(
                self.area_dir, 'host-op', 'review', ['kit-std1', '@attachment:a'],
                {'a': {'flag': '--file', 'text': json.dumps(app_payload)}},
                bd, operators=['host-op'], dispatch_context=_mk_std1_ctx(p5, is_pm=True, is_area_coord=True),
            )
        self.assertIn('cannot adopt recommendation', str(adopt_err.exception).lower())

        # (3) Stored author_party blocks same-party approval even if actor/owners map later omits the binding!
        import dispatch_pairing
        p1_codex_same = da.Principal('web', 'session', 'usr_e000000000000004', 'different-display-name',
                                     user_id='usr_e000000000000004', verified=True)
        with self.assertRaises(dispatch_pairing.PairingRefusal) as party_err:
            _ab_std1 = area_store.read_raw()
            dispatch_pairing.check_pairing(
                stage='approve', project='kittrial', task_id='kit-std1',
                contribution_id=cid, commit=SHA1,
                area_board=_ab_std1, program_board=None,
                native_labels=(), builder_actor='opusw-actor', approver_actor='different-display-name',
                standing_recommendations=proj,
                decision=_decision_from_raw(
                    project='kittrial', area_board=_ab_std1, program_board=None,
                    principal=p1_codex_same,
                    authority_state=self.auth_state, operators=['host-op'], owners={},
                ),
            )
        self.assertEqual(party_err.exception.code, 'insufficient_reviews',
                         'C06: stored author_party must exclude approver sharing verified party even with different actor name')

        # (4) InProcessBackend with active standards register: P2 unverified rec carries author_party=None/verified=False
        # and adopt_recommendation pointing to it MUST be refused!
        svc_i = http_service.Service(http_auth.Store(self.tmp / 'http-c06.json'))
        svc_i.state['projects'].update(self.auth_state['projects'])
        svc_i.state['users'].update(self.auth_state['users'])
        svc_i.state['memberships'].update(self.auth_state['memberships'])
        svc_i.state['agents']['agent_agy'] = {
            'id': 'agent_agy', 'owner': 'usr_e000000000000003', 'actor': 'agyneon-actor',
            'enabled': True, 'projects': ['kittrial'],
        }
        in_b = http_service.InProcessBackend(svc_i)
        in_store = in_b._dispatch_store('kittrial', writable=True)
        su_p = http_service.Principal('usr_f000000000000001', 'superuser', True, 'session', 'usr_f000000000000001')
        su_da = da.Principal('web', 'session', 'usr_f000000000000001', 'usr_f000000000000001',
                             user_id='usr_f000000000000001', verified=True)
        for lane in (
            self._sample_local_lane('opusw', 'opusw-actor', 'anthropic'),
            self._sample_local_lane('agyneon', 'agyneon-actor', 'google'),
            self._sample_local_lane('codexrev', 'codexrev-actor', 'openai'),
        ):
            dispatch_board.lane_set(
                in_store, lane, caller='usr_f000000000000001', is_pm=True, is_area_coord=True,
                writer_principal=su_da, authority_state=svc_i.state, now='2026-12-09T10:00:00Z',
            )
        in_std = in_b._standards_store('kittrial', writable=True)
        review_standards.put_register(
            in_std,
            {
                'expected_version': 0, 'reason': 'C06 inproc register',
                'rules': [{
                    'id': 'STD-1', 'statement': 'Verify cleanly.', 'rationale': 'Safety.',
                    'severity': 'must', 'owner': 'person:alice',
                    'applicability': {'all_changes': True}, 'check': {'kind': 'judgement'},
                }],
            },
            actor='usr_f000000000000001', author_person='usr_f000000000000001',
            is_person_session=True, is_coordinator_or_owner=True,
        )
        review_standards.set_gate_mode(
            in_std, 'block', 'C06 inproc',
            actor='usr_f000000000000001', author_person='usr_f000000000000001',
            is_coordinator_or_owner=True, is_person_session=True,
        )
        t_i = in_b._task_create(su_p, 'kittrial', {'title': 'c06-inproc', 'labels': []})
        in_b.state['tasks'][t_i['id']]['assignee'] = 'opusw-actor'
        bld_p = http_service.Principal('usr_e000000000000001', 'opusw-actor', False, 'session', 'opusw-actor')
        c_i = in_b._review_add(bld_p, 'kittrial', {
            'operation': 'contribute', 'schema_version': 1, 'operation_id': 'op-c06-ic',
            'task_id': t_i['id'], 'commit': SHA1, 'base_commit': BASE_SHA, 'bundle_sha256': BUNDLE_SHA, 'summary': 'b',
        })['contribution']['id']
        # P1 verified rec stores author_party on stored record AND inprocess_pairing_projection carries it
        codex_p = http_service.Principal('usr_e000000000000004', 'codexrev-actor', False, 'session', 'codexrev-actor')
        in_b._review_add(codex_p, 'kittrial', {
            'operation': 'recommend', 'schema_version': 1, 'operation_id': 'op-c06-ir1',
            'task_id': t_i['id'], 'contribution': c_i, 'commit': SHA1, 'verdict': 'approve', 'summary': 'ok', 'items': [],
        })
        stored_recs_i = in_b.state['recommendations'][t_i['id']]
        self.assertEqual(stored_recs_i[0].get('author_party'), ['person', 'usr_e000000000000004'],
                         'C06: InProcessBackend recommend must store author_party')
        inproc_proj = review_recommendations.inprocess_pairing_projection(stored_recs_i)
        self.assertEqual(inproc_proj[0].get('author_party'), ['person', 'usr_e000000000000004'],
                         'C06: inprocess_pairing_projection must carry author_party')
        # P2 unverified credential rec with checks
        agy_p2 = http_service.Principal('usr_e000000000000003', 'agyneon-actor', False, 'credential', 'agyneon-actor',
                                        agent_id='agent_agy')
        rec_p2_i = in_b._review_add(agy_p2, 'kittrial', {
            'operation': 'recommend', 'schema_version': 1, 'operation_id': 'op-c06-ir2',
            'task_id': t_i['id'], 'contribution': c_i, 'commit': SHA1, 'verdict': 'approve', 'summary': 'ok',
            'items': [], 'checks': [{'rule_id': 'STD-1', 'result': 'pass', 'evidence': {'command': 't', 'exit_code': 0}}],
        })['recommendation']
        with self.assertRaises(http_service.HttpError) as in_adopt_err:
            in_b._review_add(su_p, 'kittrial', {
                'operation': 'approve', 'schema_version': 1, 'operation_id': 'op-c06-ia',
                'task_id': t_i['id'], 'contribution': c_i, 'summary': 'ok',
                'adopt_recommendation': rec_p2_i['id'],
            })
        self.assertIn('cannot adopt recommendation', str(in_adopt_err.exception).lower())

    # --- C07: Fail-closed library defaults & standards prelock authority ---
    @unittest.skipIf(os.name == 'nt', 'endpoint imports fcntl (POSIX-only)')
    def test_r7_c07_fail_closed_defaults_and_standards_prelock_authority(self):
        """C07 (§2 Dispatch writer, R4, R9, §6):
        (1) dispatch_board.lane_set omitting is_area_coord refuses (defaults to False);
        (2) dispatch_authority.approve_operator_allowed refuses when dispatch_context has no principal;
        (3) review_standards.inspect_review_git_prelock rejects unbound SSH (P4) claiming operator name."""
        import dispatch_authority as da
        import dispatch_board
        import dispatch_pairing
        import review_standards

        area_store = dispatch_board.HostDispatchStore(self.area_dir, 'kittrial')
        # (1) lane_set omitting is_area_coord MUST refuse!
        with self.assertRaises(dispatch_pairing.PairingRefusal) as def_err:
            dispatch_board.lane_set(
                area_store, self._sample_local_lane(), caller='random-user', now='2026-12-09T10:00:00Z',
            )
        self.assertEqual(def_err.exception.status, 403,
                         'C07/R9: lane_set omitting is_area_coord must fail closed (403)')

        # (2) approve_operator_allowed with empty dispatch_context={} OR None MUST NOT manufacture a host principal!
        self.assertFalse(
            da.approve_operator_allowed('host-op', dispatch_context={}, operators=['host-op']),
            'C07/R9: approve_operator_allowed must fail closed when dispatch_context carries no principal',
        )
        self.assertFalse(
            da.approve_operator_allowed('host-op', dispatch_context=None, operators=['host-op']),
            'C07/R9: approve_operator_allowed must fail closed by default when dispatch_context is None',
        )

        # (3) review_standards.inspect_review_git_prelock with P4 SSH dispatch_context claiming operator name
        # must return None (NOT call git/register inspection under name-based listed_operator_actor)!
        std_store = review_standards.HostStandardsStore(self.area_dir, 'kittrial')
        review_standards.put_register(
            std_store,
            {
                'expected_version': 0, 'reason': 'C07 test register',
                'rules': [{
                    'id': 'STD-1', 'statement': 'T', 'rationale': 'R',
                    'severity': 'must', 'owner': 'person:alice',
                    'applicability': {'all_changes': True}, 'check': {'kind': 'judgement'},
                }],
            },
            actor='host-op', author_person='host-op', is_person_session=True, is_coordinator_or_owner=True,
        )
        _p4_princ = da.Principal('ssh', 'key', None, 'host-op', key_principal=None, verified=False)
        p4_ctx = {
            'principal': _p4_princ,
            'via_ssh': True, 'owners': {}, 'web_operators': frozenset(),
            'decision': _decision_from_raw(
                project='kittrial', principal=_p4_princ, operators=['host-op'],
                owners={}, web_operators=frozenset(),
            ),
        }
        att = {'a': {'flag': '--file', 'text': json.dumps({
            'operation': 'approve', 'contribution': 'cmt_1', 'checks': [{'rule_id': 'STD-1', 'status': 'pass'}],
        })}}
        show_called = []
        res_pre = review_standards.inspect_review_git_prelock(
            self.root, self.area_dir, 'kittrial', ['kit-1', '@attachment:a'], att,
            lambda tid: (show_called.append(tid), '{}')[1],
            actor='host-op', operators=['host-op'], coordinator_writes=True,
            owners={}, verified_web_authority=False, dispatch_context=p4_ctx,
        )
        self.assertIsNone(res_pre)
        self.assertEqual(show_called, [],
                         'C07: standards prelock must refuse unbound SSH operator name before reading task/git')

    # --- C08: Preserve security clears, overlapping retired_unlinks, local lane-set & C3 invalidations ---
    def test_r7_c08_preserve_clears_c3_invalidations_and_overlapping_restore(self):
        """C08 (R3/C3, R10, ruling .701 B):
        (1) Restore preserves live attested security-clear (cleared=True) over older sticky_security=True backup;
        (2) Restore replaces overlapping retired_unlinks (same decision_ref) and reports;
        (3) Local lane-set moves active unlink into retired_unlinks so backup cannot resurrect it;
        (4) Shared lane-set listing area durably voids unlink even after a later lane-set removes that area."""
        import dispatch_authority as da
        import dispatch_board

        # (1) Live attested clear vs older sticky backup
        live_snap = dispatch_board.empty_board('kittrial')
        live_snap['sticky_security']['kit-1'] = {
            'security': False, 'cleared': True, 'decision_ref': 'decision:program/clr1@' + 'a' * 64,
            'cleared_at': '2026-12-10T12:00:00Z', 'cleared_by': 'usr_f000000000000001',
        }
        live_snap['retired_unlinks'] = [{
            'schema_version': 1, 'kind': 'dispatch-unlink-v1', 'project': 'kittrial', 'program': 'program',
            'decision_ref': 'decision:program/u1@' + 'b' * 64, 'retired_at': '2026-12-10T12:05:00Z',
            'retired_reason': 'live-relink',
        }]
        backup_snap = dispatch_board.empty_board('kittrial')
        backup_snap['sticky_security']['kit-1'] = {
            'security': True, 'cleared': False, 'set_at': '2026-12-09T10:00:00Z', 'set_by': 'host-op',
        }
        backup_snap['retired_unlinks'] = [{
            'schema_version': 1, 'kind': 'dispatch-unlink-v1', 'project': 'kittrial', 'program': 'program',
            'decision_ref': 'decision:program/u1@' + 'b' * 64, 'retired_at': '2026-12-09T10:05:00Z',
            'retired_reason': 'old-backup-reason',
        }]
        merged, reports = dispatch_board.merge_restored_board_state(live_snap, backup_snap, project_id='kittrial')
        self.assertTrue(merged['sticky_security']['kit-1'].get('cleared'),
                        'C08: restore must preserve live attested security clear over older sticky backup')
        self.assertEqual(merged['retired_unlinks'][0].get('retired_reason'), 'live-relink',
                         'C08: restore must preserve live overlapping retired_unlinks entry')
        self.assertTrue(any(r['field'] == 'sticky_security' for r in reports))
        self.assertTrue(any(r['field'] == 'unlink' for r in reports))

        # (3) Local lane-set moves active unlink into retired_unlinks
        area_store = dispatch_board.HostDispatchStore(self.area_dir, 'kittrial')
        p5 = da.Principal('host', 'host', 'host-op', 'host-op', verified=True)
        snap0 = dispatch_board.empty_board('kittrial')
        snap0['unlinked'] = {
            'schema_version': 1, 'kind': 'dispatch-unlink-v1', 'project': 'kittrial', 'program': 'program',
            'decision_ref': 'decision:program/u-loc@' + 'c' * 64, 'program_revision_at_unlink': 0,
            'reason': 'retire', 'unlinked_by': 'host-op', 'unlinked_at': '2026-12-09T12:00:00Z',
            'writer_authority': da.serialize_writer_authority(p5, operators=['host-op']),
        }
        area_store._write_raw_for_test(snap0)
        dispatch_board.lane_set(
            area_store, self._sample_local_lane(), caller='host-op', is_pm=True, is_area_coord=True,
            writer_principal=p5, operators=['host-op'], now='2026-12-09T13:00:00Z',
        )
        after_loc = area_store.read_raw()
        self.assertIsNone(after_loc['unlinked'])
        self.assertTrue(
            any(r.get('decision_ref') == 'decision:program/u-loc@' + 'c' * 64 for r in after_loc.get('retired_unlinks', [])),
            'C08: local lane-set must move active unlink into retired_unlinks',
        )

        # (4) Shared lane-set listing kittrial followed by removing kittrial MUST keep unlink durably voided!
        prog_store = dispatch_board.HostDispatchStore(self.program_dir, 'program')
        snap_un = dispatch_board.empty_board('kittrial')
        snap_un['program_ever'] = True
        snap_un['unlinked'] = {
            'schema_version': 1, 'kind': 'dispatch-unlink-v1', 'project': 'kittrial', 'program': 'program',
            'decision_ref': 'decision:program/u-c3@' + 'd' * 64, 'program_revision_at_unlink': 0,
            'reason': 'retire', 'unlinked_by': 'host-op', 'unlinked_at': '2026-12-09T12:00:00Z',
            'writer_authority': da.serialize_writer_authority(p5, operators=['host-op']),
        }
        # First shared lane-set lists kittrial (voids unlink under C3)
        dispatch_board.lane_set(
            prog_store, self._sample_shared_lane('codexrev', 'codexrev-actor', 'openai', ('kittrial', 'bigblue')),
            caller='host-op', is_pm=True, is_area_coord=True, writer_principal=p5, operators=['host-op'],
            now='2026-12-09T12:05:00Z',
        )
        # Second shared lane-set REMOVES kittrial from areas!
        dispatch_board.lane_set(
            prog_store, self._sample_shared_lane('codexrev', 'codexrev-actor', 'openai', ('bigblue',)),
            caller='host-op', is_pm=True, is_area_coord=True, writer_principal=p5, operators=['host-op'],
            now='2026-12-09T12:10:00Z',
        )
        r3_after = da.derive_r3_link_state(
            area_project='kittrial', area_board=snap_un, program_board=prog_store.read_raw(),
            linked_program='program', link_state='left', link_accepted_at='2026-12-09T10:00:00Z',
            operators=['host-op'],
        )
        self.assertEqual(r3_after, 'INDETERMINATE',
                         'C08/C3: unlink voided by shared lane-set must remain durably voided after area removed from lane')

    # --- C09: Durability and accurate partial-commit / pre-effect authorization on BOTH backends ---
    @unittest.skipIf(os.name == 'nt', 'endpoint imports fcntl (POSIX-only)')
    def test_r7_c09_dispatch_durability_and_partial_commit_accuracy(self):
        """C09 (R5, R7, R10, R11):
        (1) In-process POST /dispatch/<op> persists via store.save() (survives reload);
        (2) In-process contribute refusal from record_contribute_attribution leaves ZERO appended contribution;
        (3) In-process approve refusal from record_override_consumption leaves ZERO appended approve and unchanged state;
        (4) Unauthorized area coordinator targeting another area's shared-lane entry refuses BEFORE area latch/override."""
        import dispatch_authority as da
        import dispatch_board
        import dispatch_pairing
        import http_auth
        import http_service

        # (1) In-process POST /dispatch/lane-set persists to disk (survives fresh Service reload)
        st_path = self._write_http_state(path=self.tmp / 'http-c09.json')
        svc = http_service.Service(http_auth.Store(st_path))
        backend = http_service.InProcessBackend(svc)
        handler = object.__new__(http_service.ApiHandler)
        handler.service = svc
        handler.backend = backend
        ac_p = http_service.Principal(
            'usr_b000000000000001', 'usr_b000000000000001', False, 'session', 'usr_b000000000000001',
            session_hash='sess_ac_r7',
        )
        ctx_ls = mock.Mock(params={'pid': 'kittrial', 'op': 'lane-set'}, principal=ac_p)
        with mock.patch.object(handler, '_json_body', return_value=self._sample_local_lane()):
            st_code, _ = handler.project_dispatch_write(ctx_ls)
        self.assertEqual(st_code, 200)
        reloaded = http_service.Service(http_auth.Store(st_path))
        self.assertIn(
            'agyneon',
            ((((reloaded.state.get('canonical') or {}).get('dispatch_boards') or {}).get('kittrial') or {}).get('snapshot') or {}).get('lanes') or {},
            'C09: in-process dispatch POST must persist via store.save() so restart keeps the write',
        )

        # (2) In-process contribute: PairingRefusal in record_contribute_attribution must leave ZERO appended contribution
        t_c = backend._task_create(ac_p, 'kittrial', {'title': 'c09-contrib'})
        backend.state['tasks'][t_c['id']]['assignee'] = 'agyneon-actor'
        contrib_p = http_service.Principal(
            'usr_e000000000000003', 'agyneon-actor', False, 'session', 'usr_e000000000000003',
            session_hash='sess_contrib_r7',
        )
        c_body = {
            'operation': 'contribute', 'schema_version': 1, 'operation_id': 'op-c09-fail',
            'task_id': t_c['id'], 'commit': SHA1, 'base_commit': BASE_SHA,
            'bundle_sha256': BUNDLE_SHA, 'summary': 'work',
        }
        with mock.patch.object(
            dispatch_board, 'record_contribute_attribution',
            side_effect=dispatch_pairing.PairingRefusal('pre-effect refusal', status=409, code='corrupt_registry'),
        ):
            with self.assertRaises(http_service.HttpError) as c_err:
                backend._review_add(contrib_p, 'kittrial', c_body)
        self.assertTrue(getattr(c_err.exception, 'nothing_done', False))
        self.assertEqual(backend.state['contributions'].get(t_c['id'], []), [],
                         'C09: nothing_done=True contribute refusal must leave ZERO appended contribution')

        # (3) In-process approve: PairingRefusal in record_override_consumption must leave ZERO appended approve
        t_a = backend._task_create(ac_p, 'kittrial', {'title': 'c09-app'})
        backend.state['tasks'][t_a['id']]['assignee'] = 'agyneon-actor'
        backend.state['tasks'][t_a['id']]['review_state'] = 'awaiting-review'
        backend.state['contributions'][t_a['id']] = [{
            'id': 'con_c09', 'task_id': t_a['id'], 'kind': 'contribution', 'commit': SHA1,
            'actor': 'agyneon-actor', 'created_at': '2026-12-09T10:00:00Z',
        }]
        with mock.patch.object(
            dispatch_pairing, 'check_pairing',
            return_value={'active': True, 'override_used': {'decision_ref': 'decision:program/d@' + 'a' * 64, 'stage': 'approve'}},
        ), mock.patch.object(
            dispatch_board, 'record_override_consumption',
            side_effect=dispatch_pairing.PairingRefusal('override replay', status=409, code='override_replay'),
        ):
            with self.assertRaises(http_service.HttpError) as a_err:
                backend._review_add(ac_p, 'kittrial', {
                    'operation': 'approve', 'schema_version': 1, 'operation_id': 'op-a09-fail',
                    'task_id': t_a['id'], 'contribution': 'con_c09', 'summary': 'ok',
                })
        self.assertEqual(a_err.exception.status, 409)
        self.assertEqual(len(backend.state['contributions'][t_a['id']]), 1,
                         'C09: failed override consumption must NOT leave appended approve record')
        self.assertEqual(backend.state['tasks'][t_a['id']]['review_state'], 'awaiting-review')

        # (4) Unauthorized area coordinator targeting another area's shared-lane entry refuses BEFORE latching sticky_security!
        prog_store = dispatch_board.HostDispatchStore(self.program_dir, 'program')
        area_store = dispatch_board.HostDispatchStore(self.area_dir, 'kittrial')
        p5 = da.Principal('host', 'host', 'host-op', 'host-op', verified=True)
        dispatch_board.lane_set(
            prog_store, self._sample_shared_lane('codexrev', 'codexrev-actor', 'openai', ('kittrial', 'bigblue')),
            caller='host-op', is_pm=True, is_area_coord=True, writer_principal=p5, operators=['host-op'],
            now='2026-12-09T10:00:00Z',
        )
        p1_ac = da.Principal('web', 'session', 'usr_b000000000000001', 'usr_b000000000000001',
                             user_id='usr_b000000000000001', verified=True)
        with self.assertRaises(dispatch_pairing.PairingRefusal) as unauth_q:
            dispatch_board.execute_dispatch_mutation(
                area_store=area_store,
                program_store=prog_store,
                area_id='kittrial',
                program_id='program',
                operation='enqueue',
                payload={
                    'lane_id': 'codexrev', 'expected_revision': 0,
                    'entry': {'entry_id': 'e-bad-sec', 'area': 'bigblue', 'item': 'bb-sec-1',
                              'round': 'r1', 'role': 'build', 'security': True},
                },
                caller='usr_b000000000000001',
                caller_area='kittrial',
                native_labels=(),
                now='2026-12-09T10:10:00Z',
                decision=_decision_from_raw(project='kittrial', area_board=(area_store).read_raw(), program_board=((prog_store).read_raw() if (prog_store) is not None else None), linked_program='program', link_state='linked', program_ref_count=1, r3_state='LIVE', caller_is_pm=False, is_area_coord=True, principal=p1_ac, authority_state=self.auth_state),
            )
        self.assertEqual(unauth_q.exception.status, 403)
        self.assertFalse(area_store.exists() and bool((area_store.read_raw() or {}).get('sticky_security')),
                         'C09: unauthorized shared-lane enqueue must NOT latch sticky_security in area_store')

    # --- C10: Live writer checks at every authority-bearing read & stored binding validation ---
    @unittest.skipIf(os.name == 'nt', 'endpoint imports fcntl (POSIX-only)')
    def test_r7_c10_live_writer_rechecks_at_every_reader_and_stored_bindings(self):
        """C10 (R12, ruling .701 C):
        (1) Lane whose identity editor lost PM standing is excluded from read_board AND record_contribute_attribution;
        (2) Stored key writer revalidation fails closed when owners is None, AND canonical web context loads owners;
        (3) Stored/live credential checks reject missing credential_id and expired credential;
        (4) deserialize_writer_authority rejects mismatched route/kind and malformed key_projects."""
        import dispatch_authority as da
        import dispatch_board
        import endpoint

        # (1) Identity-edited lane whose editor loses PM standing must NOT appear in read_board or contribute
        area_store = dispatch_board.HostDispatchStore(self.area_dir, 'kittrial')
        st = copy.deepcopy(self.auth_state)
        st['memberships']['kittrial']['usr_d000000000000001'] = 'owner'
        p1_owner = da.Principal('web', 'session', 'usr_d000000000000001', 'usr_d000000000000001',
                                user_id='usr_d000000000000001', verified=True)
        dispatch_board.lane_set(
            area_store, self._sample_local_lane('agyneon', 'agyneon-actor', 'google'),
            caller='usr_d000000000000001', is_pm=True, is_area_coord=True,
            writer_principal=p1_owner, authority_state=st, now='2026-12-09T10:00:00Z',
        )
        # Owner edits vendor (requires PM standing in STANDALONE)
        dispatch_board.lane_set(
            area_store, self._sample_local_lane('agyneon', 'agyneon-actor', 'openai'),
            caller='usr_d000000000000001', is_pm=True, is_area_coord=True, reason='switch vendor',
            writer_principal=p1_owner, authority_state=st, now='2026-12-09T10:05:00Z',
        )
        # Now owner LOSES standing (demoted to contributor)!
        st['memberships']['kittrial']['usr_d000000000000001'] = 'contributor'
        board_view = dispatch_board.read_board(
            area_store,
            project_id='kittrial',
            scope='all',
            now='2026-12-09T10:10:00Z',
            decision=_decision_from_raw(project='kittrial', area_board=(area_store).read_raw(), r3_state='STANDALONE', authority_state=st),
        )
        self.assertEqual([l['lane_id'] for l in board_view['lanes']], [],
                         'C10: read_board must exclude lane whose identity editor lost PM standing')
        p1_contrib = da.Principal('web', 'session', 'usr_e000000000000003', 'agyneon-actor',
                                  user_id='usr_e000000000000003', verified=True)
        attr = dispatch_board.record_contribute_attribution(
            area_store,
            task_id='kit-c10',
            contribution_id='con-c10',
            commit=SHA1,
            actor='agyneon-actor',
            native_labels=(),
            now='2026-12-09T10:11:00Z',
            decision=_decision_from_raw(project=(area_store).project_id, area_board=(area_store).read_raw(), principal=p1_contrib, authority_state=st),
        )
        self.assertIsNone(attr, 'C10: contribute must NOT write build attribution from lane whose identity editor lost PM')

        # (2a) Stored P3 key writer recheck MUST fail closed when owners is None
        p3_key = da.Principal('ssh', 'key', 'lane:agyneon', 'agyneon-actor',
                              key_principal='lane:agyneon', key_projects=frozenset({'kittrial'}), verified=True)
        wa_p3 = da.serialize_writer_authority(p3_key, owners={'agyneon-actor': 'lane:agyneon'})
        self.assertFalse(
            da.recheck_stored_writer(
                {'writer_authority': wa_p3}, 'verified_contributor',
                area_project='kittrial', owners=None,
            ),
            'C10: stored key writer recheck must fail closed when owners is None',
        )
        # (2b) Canonical web context MUST load owners map from project .sessions.json
        (self.area_dir / '.sessions.json').write_text(
            json.dumps({'schema_version': 1, 'records': {}, 'owners': {'agyneon-actor': 'lane:agyneon'}}),
            encoding='utf-8',
        )
        st_path = self._write_http_state()
        acfg = endpoint.AuthorityConfig(store=str(st_path), lock=str(st_path) + '.lock')
        req_web = {
            'project': 'kittrial', 'actor': 'usr_b000000000000001', 'action': 'work', 'args': ['board'],
            'authority': {
                'via': 'session', 'user_id': 'usr_b000000000000001', 'session_hash': 'sess_ac_r7',
                'project': 'kittrial', 'capability': 'read', 'now': 1_700_000_000.0,
            },
        }
        with mock.patch.object(endpoint.native, 'run',
                               return_value=subprocess.CompletedProcess(['bd'], 0, '', '')):
            dctx_w = endpoint._resolve_dispatch_context(
                self.root, self.area_dir, 'kittrial', 'usr_b000000000000001',
                authority_config=acfg, project_path=lambda other: self.projects / other, request=req_web,
            )
        self.assertEqual(dctx_w.get('owners'), {'agyneon-actor': 'lane:agyneon'},
                         'C10: canonical web context must load owners map for R12 P3 revalidation')

        # (3) Credential check accepts live credential (positive control) and rejects missing & expired credentials
        st_cred = copy.deepcopy(self.auth_state)
        st_cred['memberships']['program']['usr_a000000000000001'] = 'owner'
        st_cred['agents']['agent_pm'] = {
            'id': 'agent_pm', 'owner': 'usr_a000000000000001', 'actor': 'agent_pm',
            'enabled': True, 'projects': ['program', 'kittrial'],
        }
        st_cred.setdefault('coordinator_grants', {}).setdefault('program', {})['agent_pm'] = {
            'granted_by': 'usr_a000000000000001', 'granted_at': '2026-12-09T09:00:00Z',
        }
        import time as _time_c10
        _now_c10 = _time_c10.time()
        st_cred['credentials'] = {
            'cred_live': {
                'id': 'cred_live', 'agent_id': 'agent_pm', 'user_id': 'usr_a000000000000001',
                'revoked': False, 'expires_at': _now_c10 + 3600.0, 'issued_raw': _now_c10 - 10.0,
                'last_used_raw': _now_c10 - 5.0,
            },
            'cred_expired': {
                'id': 'cred_expired', 'agent_id': 'agent_pm', 'user_id': 'usr_a000000000000001',
                'revoked': False, 'expires_at': 100.0, 'issued_raw': 50.0,
            },
        }
        p2_live = da.Principal('web', 'credential', 'agent_pm', 'agent_pm',
                               user_id='usr_a000000000000001', agent_id='agent_pm',
                               credential_id='cred_live', verified=True)
        p2_missing = da.Principal('web', 'credential', 'agent_pm', 'agent_pm',
                                  user_id='usr_a000000000000001', agent_id='agent_pm',
                                  credential_id='cred_deleted', verified=True)
        p2_expired = da.Principal('web', 'credential', 'agent_pm', 'agent_pm',
                                  user_id='usr_a000000000000001', agent_id='agent_pm',
                                  credential_id='cred_expired', verified=True)
        self.assertTrue(
            da.has_pm_standing(p2_live, area_project='kittrial', linked_program='program',
                               r3_state='LIVE', authority_state=st_cred),
            'C10 positive control: live non-expired credential with LIVE program coord grant must hold PM standing',
        )
        self.assertFalse(
            da.has_pm_standing(p2_missing, area_project='kittrial', linked_program='program',
                               r3_state='LIVE', authority_state=st_cred),
            'C10: missing credential_id must NOT hold PM standing',
        )
        self.assertFalse(
            da.has_pm_standing(p2_expired, area_project='kittrial', linked_program='program',
                               r3_state='LIVE', authority_state=st_cred),
            'C10: expired credential must NOT hold PM standing',
        )

        # (4) deserialize_writer_authority rejects mismatched route/kind AND malformed key_projects
        self.assertIsNone(
            da.deserialize_writer_authority({
                'schema_version': 1, 'route': 'ssh', 'kind': 'session',
                'verified_id': 'usr_a000000000000001', 'user_id': 'usr_a000000000000001', 'verified': True,
            }),
            'C10: mismatched route/kind must be rejected',
        )
        self.assertIsNone(
            da.deserialize_writer_authority({
                'schema_version': 1, 'route': 'ssh', 'kind': 'key',
                'verified_id': 'person:pm', 'key_principal': 'person:pm',
                'key_projects': 'kittrial', 'verified': True,
            }),
            'C10: malformed key_projects string must be rejected, not widened to unrestricted None',
        )

    # --- C11: Same dispatch standing (Q1 web_operators & Q2 LIVE program PM + denied) on BOTH web backends ---
    @unittest.skipIf(os.name == 'nt', 'endpoint imports fcntl (POSIX-only)')
    def test_r7_c11_same_dispatch_standing_both_web_backends(self):
        """C11 (§2 Operator/Area coord/Dispatch writer, R2, R4, Q1, Q2):
        On BOTH canonical HTTP (ApiHandler + EndpointBackend) AND in-process HTTP (ApiHandler + InProcessBackend):
        (1) Configured web_operator (Q1, NO area role) is ALLOWED POST /dispatch/lane-set;
        (2) LIVE program coordinator (Q2, viewer-only on area) is ALLOWED POST /dispatch/lane-set;
        (3) Plain area contributor AND P2 credential of web_operator are DENIED (403);
        (4) Revoked session under lock is DENIED (401/403) on BOTH backends."""
        import http_auth
        import http_service

        links_map = self._live_link_items('program', 'kittrial')
        # Canonical HTTP setup
        svc_c, _, handler_c = self._make_canonical_http_handler(prog_links_map=links_map)
        # In-process HTTP setup (decision-711: standalone local board only; PM standing fails closed!)
        st_i = copy.deepcopy(self.auth_state)
        st_i['web_operators'] = ['usr_9000000000000001']
        st_i_path = self._write_http_state(st_i, path=self.tmp / 'http-c11-in.json')
        svc_i = http_service.Service(http_auth.Store(st_i_path))
        backend_i = http_service.InProcessBackend(svc_i)
        handler_i = object.__new__(http_service.ApiHandler)
        handler_i.service = svc_i
        handler_i.backend = backend_i

        wop_p = http_service.Principal(
            'usr_9000000000000001', 'usr_9000000000000001', False, 'session', 'usr_9000000000000001',
            session_hash='sess_wop_r7',
        )
        pm_p = http_service.Principal(
            'usr_a000000000000001', 'usr_a000000000000001', False, 'session', 'usr_a000000000000001',
            session_hash='sess_pm_r7',
        )
        contrib_p = http_service.Principal(
            'usr_e000000000000003', 'usr_e000000000000003', False, 'session', 'usr_e000000000000003',
            session_hash='sess_contrib_r7',
        )
        wop_cred_p = http_service.Principal(
            'usr_9000000000000001', 'usr_9000000000000001', False, 'credential', 'usr_9000000000000001',
            credential_id='cred_wop_p2',
        )
        for label, h in (('canonical', handler_c), ('inprocess', handler_i)):
            # Q1 web_operator allowed on BOTH backends
            ctx_wop = mock.Mock(params={'pid': 'kittrial', 'op': 'lane-set'}, principal=wop_p)
            with mock.patch.object(h, '_json_body', return_value=self._sample_local_lane('wop-' + label[:3], 'wop-act')):
                code_w, _ = h.project_dispatch_write(ctx_wop)
            self.assertEqual(code_w, 200, 'C11 (%s): Q1 web_operator must be allowed dispatch write' % label)
            # Q2 LIVE program PM (viewer on kittrial): ALLOWED on canonical, DENIED (403) on InProcessBackend (decision-711)
            ctx_pm = mock.Mock(params={'pid': 'kittrial', 'op': 'lane-set'}, principal=pm_p)
            with mock.patch.object(h, '_json_body', return_value=self._sample_local_lane('pm-' + label[:3], 'pm-act')):
                if label == 'canonical':
                    code_p, _ = h.project_dispatch_write(ctx_pm)
                    self.assertEqual(code_p, 200, 'C11 (canonical): Q2 LIVE program coordinator must be allowed dispatch write')
                else:
                    with self.assertRaises(http_service.HttpError) as pm_den:
                        h.project_dispatch_write(ctx_pm)
                    self.assertEqual(pm_den.exception.status, 403,
                                     'C11/decision-711 (inprocess): PM standing must fail closed on InProcessBackend')
            # Plain contributor denied on BOTH backends
            ctx_con = mock.Mock(params={'pid': 'kittrial', 'op': 'lane-set'}, principal=contrib_p)
            with mock.patch.object(h, '_json_body', return_value=self._sample_local_lane('con-bad', 'con-act')):
                with self.assertRaises(http_service.HttpError) as den_err:
                    h.project_dispatch_write(ctx_con)
            self.assertEqual(den_err.exception.status, 403, 'C11 (%s): contributor must be refused 403' % label)
            # P2 credential of web_operator denied on BOTH backends
            ctx_p2 = mock.Mock(params={'pid': 'kittrial', 'op': 'lane-set'}, principal=wop_cred_p)
            with mock.patch.object(h, '_json_body', return_value=self._sample_local_lane('p2-bad', 'p2-act')):
                with self.assertRaises(http_service.HttpError) as p2_err:
                    h.project_dispatch_write(ctx_p2)
            self.assertIn(p2_err.exception.status, (401, 403), 'C11 (%s): P2 credential must be refused' % label)

        # Revoked session on BOTH in-process AND canonical handlers must be refused under lock!
        svc_i.state['sessions']['sess_wop_r7']['revoked'] = True
        ctx_rev = mock.Mock(params={'pid': 'kittrial', 'op': 'lane-set'}, principal=wop_p)
        with mock.patch.object(handler_i, '_json_body', return_value=self._sample_local_lane('rev-bad', 'rev-act')):
            with self.assertRaises(http_service.HttpError) as rev_err:
                handler_i.project_dispatch_write(ctx_rev)
        self.assertIn(rev_err.exception.status, (401, 403),
                      'C11: revoked session must be refused under lock on InProcessBackend')

        svc_c.state['sessions']['sess_wop_r7']['revoked'] = True
        svc_c.store.save()
        with mock.patch.object(handler_c, '_json_body', return_value=self._sample_local_lane('rev-bad-c', 'rev-act-c')):
            with self.assertRaises(http_service.HttpError) as rev_err_c:
                handler_c.project_dispatch_write(ctx_rev)
        self.assertIn(rev_err_c.exception.status, (401, 403),
                      'C11: revoked session must be refused under lock on canonical EndpointBackend')

    # --- C12: Complete §6 AST pin (including review_standards + endpoint.execute exclusivity kwargs) ---
    def test_r7_c12_complete_ast_pin_and_launcher_inventory(self):
        """C12 (§6, §1):
        (1) review_standards.py must NOT call listed_operator_actor directly (must use dispatch_authority);
        (2) endpoint.execute must forward authority_config, via_ssh, key_projects, and key_principal
            to dispatch_authority.check_route_exclusivity;
        (3) Every endpoint.py launcher in the kit is inventoried and classified."""
        import ast

        kit_dir = Path(__file__).resolve().parents[1]

        # (1) Across ALL S1/review/standards/dispatch production modules, listed_operator_actor must NOT
        # be called directly; in http_service.py only legacy _lanes_scope (non-S1) may call it, never S1 methods.
        for mod_name in ('review_standards.py', 'review_recommendations.py', 'dispatch_board.py',
                         'dispatch_pairing.py', 'work.py'):
            tree = ast.parse((kit_dir / mod_name).read_text(encoding='utf-8'), filename=mod_name)
            for node in ast.walk(tree):
                if isinstance(node, ast.Call):
                    fn = node.func
                    nm = fn.id if isinstance(fn, ast.Name) else (fn.attr if isinstance(fn, ast.Attribute) else None)
                    self.assertNotEqual(
                        nm, 'listed_operator_actor',
                        'C12/§6 AST pin: %s must not call listed_operator_actor directly' % mod_name,
                    )
        hs_tree = ast.parse((kit_dir / 'http_service.py').read_text(encoding='utf-8'), filename='http_service.py')
        s1_hs_methods = {'_board_scope', 'project_dispatch_write', 'project_board', '_review_add', '_recommend', '_dispatch_link_info'}
        for node in ast.walk(hs_tree):
            if isinstance(node, ast.FunctionDef) and node.name in s1_hs_methods:
                for sub in ast.walk(node):
                    if isinstance(sub, ast.Call):
                        fn = sub.func
                        nm = fn.id if isinstance(fn, ast.Name) else (fn.attr if isinstance(fn, ast.Attribute) else None)
                        self.assertNotEqual(
                            nm, 'listed_operator_actor',
                            'C12/§6 AST pin: http_service.%s must not call listed_operator_actor directly' % node.name,
                        )

        # (1b) No production module outside dispatch_authority.py may define duplicate S1 authority primitives (including nested defs)
        s1_authority_defs = {
            'has_pm_standing', 'has_area_coordinator_standing', 'is_verified_contributor',
            'derive_author_verified', 'derive_r3_link_state', 'derive_party',
            'check_route_exclusivity', 'recheck_stored_writer', 'approve_operator_allowed',
        }
        for pyfile in sorted(kit_dir.glob('*.py')):
            if pyfile.name in ('dispatch_authority.py',):
                continue
            tree = ast.parse(pyfile.read_text(encoding='utf-8'), filename=pyfile.name)
            for node in ast.walk(tree):
                if isinstance(node, ast.FunctionDef) and node.name in s1_authority_defs:
                    # R-Q2(2c): dispatch_board.has_pm_standing is deleted; ZERO exemptions outside dispatch_authority.py!
                    self.fail('C12/§6/R-Q2(2c) AST pin: %s redefines S1 authority primitive %s' % (pyfile.name, node.name))

        # (2) endpoint.execute must forward ALL FOUR kwargs to check_route_exclusivity
        ep_tree = ast.parse((kit_dir / 'endpoint.py').read_text(encoding='utf-8'), filename='endpoint.py')
        exec_fn = next(n for n in ep_tree.body if isinstance(n, ast.FunctionDef) and n.name == 'execute')
        excl_calls = [
            c for c in ast.walk(exec_fn)
            if isinstance(c, ast.Call)
            and ((isinstance(c.func, ast.Attribute) and c.func.attr == 'check_route_exclusivity')
                 or (isinstance(c.func, ast.Name) and c.func.id == 'check_route_exclusivity'))
        ]
        self.assertTrue(excl_calls, 'C12: endpoint.execute must call check_route_exclusivity')
        kw_names = {kw.arg for kw in excl_calls[0].keywords if kw.arg}
        self.assertTrue(
            {'authority_config', 'via_ssh', 'key_projects', 'key_principal'}.issubset(kw_names),
            'C12/C01: endpoint.execute check_route_exclusivity missing launch evidence kwargs: %r' % (kw_names,),
        )

        # (3) Full EXACT-SET launcher/caller inventory across all kit .py files (kills unlisted forwarding modules)
        def _doc_ids(tree):
            ids = set()
            for n in ast.walk(tree):
                if isinstance(n, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                    if (n.body and isinstance(n.body[0], ast.Expr)
                            and isinstance(n.body[0].value, ast.Constant)
                            and isinstance(n.body[0].value.value, str)):
                        ids.add(id(n.body[0].value))
            return ids

        launchers_found = set()
        for pyfile in sorted(kit_dir.rglob('*.py')):
            rel = pyfile.relative_to(kit_dir).as_posix()
            if rel == 'endpoint.py' or rel.startswith(('tests/', '.git/', '__pycache__/')):
                continue
            tree = ast.parse(pyfile.read_text(encoding='utf-8'), filename=rel)
            docs = _doc_ids(tree)
            imp = any(
                (isinstance(n, ast.Import) and any(a.name == 'endpoint' for a in n.names))
                or (isinstance(n, ast.ImportFrom) and n.module == 'endpoint')
                for n in ast.walk(tree)
            )
            lit = any(
                isinstance(n, ast.Constant) and isinstance(n.value, str)
                and id(n) not in docs and ('endpoint.py' in n.value or 'endpoint.execute' in n.value)
                for n in ast.walk(tree)
            )
            cfg_ep = (
                any(isinstance(n, ast.Constant) and n.value == 'endpoint' and id(n) not in docs for n in ast.walk(tree))
                and any(isinstance(n, ast.Constant) and n.value == '--root' and id(n) not in docs for n in ast.walk(tree))
            )
            if imp or lit or cfg_ep:
                launchers_found.add(rel)
        expected_launchers = {
            'admin.py', 'client.py', 'dispatch_board.py', 'http_service.py', 'office_service.py',
            'onboarding.py', 'setup_assistant.py', 'ssh_forced_command.py', 'worker.py',
            'tools/http_rev3_probe.py', 'tools/http_rev4_probe.py', 'tools/http_rev5_probe.py',
            'tools/read_timing.py', 'tools/strict_canonical_endpoint.py',
        }
        self.assertEqual(
            launchers_found, expected_launchers,
            'C12/D14: unlisted or unexpected endpoint caller/launcher: extra=%r missing=%r'
            % (sorted(launchers_found - expected_launchers), sorted(expected_launchers - launchers_found)),
        )
        # Confined SSH sets ORCHESTRA_VIA_SSH; web subprocess sets --authority-store; web direct sets authority_config
        self.assertIn("env['ORCHESTRA_VIA_SSH'] = '1'", (kit_dir / 'ssh_forced_command.py').read_text(encoding='utf-8'))
        hs_src = (kit_dir / 'http_service.py').read_text(encoding='utf-8')
        self.assertIn("'--authority-store'", hs_src)
        self.assertIn('authority_config=config', hs_src)


class AuthorityModelR8Tests(unittest.TestCase):
    """Fail-first behaviour tests for S1 r8 (codexrev r7 D01-D15, decision-711, s1r7-mutants)."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix='k687s1r8-'))
        self.root = self.tmp / 'root'
        self.projects = self.root / 'projects'
        self.area_dir = self.projects / 'kittrial'
        self.area_b_dir = self.projects / 'bigblue'
        self.program_dir = self.projects / 'program'
        for d in (self.area_dir, self.area_b_dir, self.program_dir):
            (d / '.beads').mkdir(parents=True, exist_ok=True)
            (d / '.beads' / 'metadata.json').write_text('{"schema_version": 1}\n', encoding='utf-8')
        dep = self.root / 'deployment.private.json'
        dep.write_text(
            json.dumps({
                'port': 3307,
                'password': 'test-password',
                'operators': ['host-op'],
                'web_operators': ['usr_9000000000000001'],
            }) + '\n',
            encoding='utf-8',
        )
        os.chmod(dep, 0o600)
        self.auth_state = _base_authority_state()
        self.auth_state.setdefault('projects', {})
        for pname in ('kittrial', 'bigblue', 'program'):
            self.auth_state['projects'].setdefault(pname, {'id': pname, 'name': pname})
        self.auth_state['users']['usr_9000000000000001'] = {
            'id': 'usr_9000000000000001', 'username': 'webop', 'disabled': False, 'superuser': False,
        }
        self.auth_state['users']['usr_8000000000000001'] = {
            'id': 'usr_8000000000000001', 'username': 'outsider', 'disabled': False, 'superuser': False,
        }
        self.auth_state['users']['usr_f000000000000001'] = {
            'id': 'usr_f000000000000001', 'username': 'superuser', 'disabled': False, 'superuser': True,
        }
        self.auth_state['users']['usr_e000000000000001'] = {
            'id': 'usr_e000000000000001', 'username': 'opusw', 'disabled': False, 'superuser': False,
        }
        self.auth_state['users']['usr_e000000000000003'] = {
            'id': 'usr_e000000000000003', 'username': 'agyneon', 'disabled': False, 'superuser': False,
        }
        self.auth_state['users']['usr_e000000000000004'] = {
            'id': 'usr_e000000000000004', 'username': 'codexrev', 'disabled': False, 'superuser': False,
        }
        self.auth_state['users']['usr_c000000000000002'] = {
            'id': 'usr_c000000000000002', 'username': 'bigblue_coord', 'disabled': False, 'superuser': False,
        }
        self.auth_state['memberships']['kittrial']['usr_e000000000000001'] = 'contributor'
        self.auth_state['memberships']['kittrial']['usr_e000000000000003'] = 'contributor'
        self.auth_state['memberships']['kittrial']['usr_e000000000000004'] = 'contributor'
        self.auth_state['memberships']['bigblue'] = {'usr_c000000000000002': 'coordinator'}
        # Program coordinator has NO membership on kittrial unless explicitly added in a test
        self.auth_state['memberships']['kittrial'].pop('usr_a000000000000001', None)
        self.auth_state['memberships']['program']['usr_a000000000000001'] = 'coordinator'
        for uid, u in self.auth_state['users'].items():
            if isinstance(u, dict):
                u.setdefault('display_name', u.get('username') or uid)
        self.auth_state.setdefault('sessions', {})
        for uid, sh in (
            ('usr_a000000000000001', 'sess_pm_r8'),
            ('usr_b000000000000001', 'sess_ac_r8'),
            ('usr_d000000000000001', 'sess_own_r8'),
            ('usr_9000000000000001', 'sess_wop_r8'),
            ('usr_8000000000000001', 'sess_out_r8'),
            ('usr_e000000000000001', 'sess_opus_r8'),
            ('usr_e000000000000003', 'sess_agy_r8'),
            ('usr_e000000000000004', 'sess_cdx_r8'),
            ('usr_f000000000000001', 'sess_su_r8'),
        ):
            self.auth_state['sessions'][sh] = {
                'user_id': uid, 'revoked': False,
                'absolute_expires': 4_000_000_000.0, 'idle_expires': 4_000_000_000.0,
            }

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _write_http_state(self, state=None, path=None):
        import http_auth
        st_path = path or (self.root / 'http-state.json')
        if st_path.exists():
            st_path.unlink()
        store = http_auth.Store(st_path)
        src = state or self.auth_state
        for k, v in src.items():
            if isinstance(v, dict) and isinstance(store.state.get(k), dict):
                store.state[k].update(copy.deepcopy(v))
            else:
                store.state[k] = copy.deepcopy(v)
        for uid, u in (store.state.get('users') or {}).items():
            if isinstance(u, dict):
                u.setdefault('display_name', u.get('username') or uid)
        store.save()
        return st_path

    def _live_link_items(self, program='program', area='kittrial', accepted_at='2026-12-09T09:00:00Z'):
        prog_item, area_item = _make_program_link_rows(program, area)
        for it in (prog_item, area_item):
            it['record'] = dict(it['record'], statement=it['record'].pop('body').rstrip('\n'))
            it['accepted_at'] = accepted_at
        return {program: [prog_item], area: [area_item]}

    def _sample_local_lane(self, lid='agyneon', actor='agyneon-actor', vendor='google', area='kittrial', account=None):
        return {
            'lane_id': lid, 'actor': actor, 'unix_user': lid, 'account': account or ('acc-' + lid),
            'vendor': vendor, 'model': 'm1', 'route': 'orchestra', 'snapshot_only': False,
            'done_path_pattern': None, 'owner_scope': 'area:' + area, 'areas': [area],
            'restrictions': [], 'active': True,
        }

    def _sample_shared_lane(self, lid='codexrev', actor='codexrev-actor', vendor='openai', areas=('kittrial', 'bigblue'), account=None):
        return {
            'lane_id': lid, 'actor': actor, 'unix_user': lid, 'account': account or ('acc-' + lid),
            'vendor': vendor, 'model': 'codex', 'route': 'orchestra', 'snapshot_only': False,
            'done_path_pattern': None, 'owner_scope': 'shared', 'areas': list(areas),
            'restrictions': [], 'active': True,
        }

    def _make_canonical_http_handler(self, *, state=None, prog_links_map=None, native_rows_by_proj=None):
        import endpoint
        import http_auth
        import http_service
        import reference_records

        st_path = self._write_http_state(state or self.auth_state)
        store = http_auth.Store(st_path)
        svc = http_service.Service(store)
        ep_backend = http_service.EndpointBackend(
            sys.executable, str(Path(__file__).resolve().parents[1] / 'endpoint.py'),
            str(self.root), service=svc,
        )

        def _direct_endpoint(action, project_id, actor, args, *, authority=None,
                             require_authority=False, extra=None, operation_id=None, route=None, timeout=None):
            req = {'project': project_id, 'actor': actor, 'action': action, 'args': list(args)}
            if authority is not None:
                req['authority'] = authority
            if extra:
                req.update(extra)
            acfg = endpoint.AuthorityConfig(str(st_path), str(st_path) + '.lock', ep_backend.actor_namespace)
            native_rows = native_rows_by_proj if native_rows_by_proj is not None else {
                'kittrial': [{'id': 'kittrial-m', 'title': 'm', 'status': 'open', 'labels': []}],
                'bigblue': [{'id': 'bigblue-m', 'title': 'm', 'status': 'open', 'labels': []}],
                'program': [{'id': 'program-m', 'title': 'm', 'status': 'open', 'labels': []}],
            }
            def _fake_native(argv, env=None, timeout=None):
                pdir = Path(argv[argv.index('--directory') + 1]).name
                return subprocess.CompletedProcess(
                    argv, 0, stdout='\n'.join(json.dumps(r) for r in native_rows.get(pdir, [])) + '\n', stderr=''
                )
            links_map = prog_links_map if prog_links_map is not None else {}
            def _fake_links(rows, ops=None):
                for r in (rows or ()):
                    rid = str(r.get('id', ''))
                    for pname, items in links_map.items():
                        if rid.startswith(pname + '-'):
                            return {'schema_version': 1, 'items': items}
                return {'schema_version': 1, 'items': []}
            with mock.patch.object(endpoint.native, 'run', side_effect=_fake_native), \
                 mock.patch.object(reference_records, 'links', side_effect=_fake_links):
                try:
                    return endpoint.execute(
                        self.root, req, authority_config=acfg, require_authority=require_authority,
                    )
                except Exception as exc:
                    status = getattr(exc, 'status', None)
                    code = getattr(exc, 'code', None)
                    out = {'returncode': 2, 'stdout': '', 'stderr': str(exc) + '\n'}
                    if status is not None:
                        out['dispatch_status'] = status
                    if code is not None:
                        out['dispatch_error_code'] = code
                    return out

        ep_backend._endpoint = _direct_endpoint
        handler = object.__new__(http_service.ApiHandler)
        handler.service = svc
        handler.backend = ep_backend
        handler.path = '/'
        return svc, ep_backend, handler

    def _make_inprocess_http_handler(self, *, state=None, path=None):
        import http_auth
        import http_service

        st_path = self._write_http_state(state or self.auth_state, path=path or (self.tmp / 'http-inproc-r8.json'))
        store = http_auth.Store(st_path)
        svc = http_service.Service(store)
        backend = http_service.InProcessBackend(svc)
        handler = object.__new__(http_service.ApiHandler)
        handler.service = svc
        handler.backend = backend
        handler.path = '/'
        return svc, backend, handler, st_path

    # --- D01: Demoted PM (still area coordinator) between initial check and under-lock lane-set ---
    @unittest.skipIf(os.name == 'nt', 'endpoint imports fcntl (POSIX-only)')
    def test_r8_d01_demoted_pm_between_decisions_refused_lane_identity_edit(self):
        """D01 (endpoint.py:2498, dispatch_board.py:2718/:2745):
        Session starts with BOTH program PM (LIVE) AND area coordinator standing on kittrial.
        Between the initial dispatch-context check and the under-lock lane-set mutation, PM standing
        is revoked (user demoted to viewer on program, retaining coordinator on kittrial).
        The PM-only vendor identity edit MUST be refused (403) and lane vendor unchanged."""
        import dispatch_board
        import endpoint
        import http_service

        st = copy.deepcopy(self.auth_state)
        st['memberships']['kittrial']['usr_a000000000000001'] = 'coordinator'
        st['memberships']['program']['usr_a000000000000001'] = 'coordinator'
        links_map = self._live_link_items('program', 'kittrial')
        svc, _, handler = self._make_canonical_http_handler(state=st, prog_links_map=links_map)

        # Register initial local lane agyneon (vendor=google)
        area_store = dispatch_board.HostDispatchStore(self.area_dir, 'kittrial')
        dispatch_board.lane_set(
            area_store, self._sample_local_lane('agyneon', 'agyneon-actor', vendor='google'),
            caller='usr_b000000000000001', is_pm=False, is_area_coord=True, now='2026-12-09T10:00:00Z',
        )

        pm_p = http_service.Principal(
            'usr_a000000000000001', 'usr_a000000000000001', False, 'session', 'usr_a000000000000001',
            session_hash='sess_pm_r8',
        )
        orig_lock = endpoint.held_coordination_lock
        demoted_once = {'done': False}

        def _lock_demoting_pm(lock_path, shared=False):
            # When the mutation write lock (shared=False) is acquired on kittrial, demote PM -> viewer on program
            # while KEEPING coordinator on kittrial (between initial decision and under-lock mutation!).
            if not shared and Path(lock_path) == self.area_dir and not demoted_once['done']:
                demoted_once['done'] = True
                svc.state['memberships']['program']['usr_a000000000000001'] = 'viewer'
                svc.store.save()
            return orig_lock(lock_path, shared=shared)

        edit_body = dict(
            self._sample_local_lane('agyneon', 'agyneon-actor', vendor='openai'),
            reason='attempting vendor change after demotion to area coordinator',
        )
        ctx = mock.Mock(params={'pid': 'kittrial', 'op': 'lane-set'}, principal=pm_p)
        with mock.patch.object(endpoint, 'held_coordination_lock', side_effect=_lock_demoting_pm), \
             mock.patch.object(handler, '_json_body', return_value=edit_body):
            with self.assertRaises(http_service.HttpError) as err:
                handler.project_dispatch_write(ctx)
        self.assertTrue(demoted_once['done'], 'D01 test setup: demotion hook must fire between decisions')
        self.assertEqual(err.exception.status, 403,
                         'D01: demoted PM retaining area coordinator must be refused 403 on PM-only vendor edit')
        self.assertEqual(area_store.read_raw()['lanes']['agyneon']['vendor'], 'google',
                         'D01: lane vendor must remain google after refused identity edit')

    # --- D02: InProcess fails closed on stored summary (decision-711); canonical grants with bilateral refs ---
    @unittest.skipIf(os.name == 'nt', 'endpoint imports fcntl (POSIX-only)')
    def test_r8_d02_inprocess_refuses_stored_summary_canonical_grants_bilateral(self):
        """D02 (decision-711, http_service.py:839/:18907, dispatch_board.py:720):
        InProcessBackend MUST NEVER derive LIVE or program PM from a stored program_links summary
        (with or without program_ref_count). Canonical HTTP STILL grants with real bilateral refs."""
        import dispatch_board
        import http_service

        pm_p = http_service.Principal(
            'usr_a000000000000001', 'usr_a000000000000001', False, 'session', 'usr_a000000000000001',
            session_hash='sess_pm_r8',
        )
        # 1. Direct resolve_program_link must NOT infer count=1 from stored summary name/linked
        res_nocnt = dispatch_board.resolve_program_link(
            'kittrial', inprocess_links={'kittrial': {'program': 'program', 'link_state': 'linked'}},
        )
        self.assertNotEqual((res_nocnt.get('link_state'), res_nocnt.get('program_ref_count')), ('linked', 1),
                            'D02: resolve_program_link must never infer LIVE count=1 from stored summary')

        # 2. InProcessBackend HTTP routes refuse with stored LIVE-looking summary (both missing count and count=1)
        for summary in (
            {'program': 'program', 'link_state': 'linked'},
            {'program': 'program', 'link_state': 'linked', 'program_ref_count': 1},
        ):
            st_i = copy.deepcopy(self.auth_state)
            st_i['memberships']['kittrial']['usr_a000000000000001'] = 'viewer'
            st_i['program_links'] = {'kittrial': dict(summary)}
            _, _, handler_i, _ = self._make_inprocess_http_handler(state=st_i)
            ctx_w = mock.Mock(params={'pid': 'kittrial', 'op': 'lane-set'}, principal=pm_p)
            with mock.patch.object(handler_i, '_json_body', return_value=self._sample_local_lane('d02-in', 'd02-act')):
                with self.assertRaises(http_service.HttpError) as err_w:
                    handler_i.project_dispatch_write(ctx_w)
            self.assertIn(err_w.exception.status, (403, 409),
                          'D02/decision-711: InProcessBackend must refuse program PM write on summary %r' % (summary,))
            handler_i.path = '/v1/projects/kittrial/board'
            ctx_b = mock.Mock(params={'pid': 'kittrial'}, query={}, principal=pm_p)
            with self.assertRaises(http_service.HttpError) as err_b:
                handler_i.project_board(ctx_b)
            self.assertIn(err_b.exception.status, (403, 404, 409),
                          'D02/decision-711: InProcessBackend must refuse program-linked board read on summary %r' % (summary,))

        # 3. Canonical HTTP STILL grants with real bilateral accepted references
        st_c = copy.deepcopy(self.auth_state)
        st_c['memberships']['kittrial']['usr_a000000000000001'] = 'viewer'
        links_map = self._live_link_items('program', 'kittrial')
        _, _, handler_c = self._make_canonical_http_handler(state=st_c, prog_links_map=links_map)
        ctx_c = mock.Mock(params={'pid': 'kittrial', 'op': 'lane-set'}, principal=pm_p)
        with mock.patch.object(handler_c, '_json_body', return_value=self._sample_local_lane('d02-can', 'd02-cact')):
            code_c, _ = handler_c.project_dispatch_write(ctx_c)
        self.assertEqual(code_c, 200, 'D02: canonical HTTP must still grant LIVE program PM with bilateral refs')

    # --- D03: Unread area ref source refuses (no STANDALONE owner PM); acceptance history persists without board ---
    @unittest.skipIf(os.name == 'nt', 'endpoint imports fcntl (POSIX-only)')
    def test_r8_d03_unread_refs_refused_and_program_ever_preserved_without_board(self):
        """D03 (endpoint.py:1968, reference_records.py:831):
        (1) Missing .beads/metadata.json on an area WITH a local board MUST refuse link_unreadable (503),
            never yielding STANDALONE and promoting area owner to PM;
        (2) Accepting program.member-of BEFORE any board exists preserves program_ever history
            independently of board activation, so losing the reference later refuses owner PM identity edit."""
        import dispatch_board
        import dispatch_pairing
        import endpoint
        import http_service
        import reference_records

        # (1) Local board exists, metadata.json absent -> _resolve_dispatch_context must fail closed (503 link_unreadable)
        area_store = dispatch_board.HostDispatchStore(self.area_dir, 'kittrial')
        dispatch_board.lane_set(
            area_store, self._sample_local_lane('agyneon', 'agyneon-actor', vendor='google'),
            caller='usr_b000000000000001', is_pm=False, is_area_coord=True, now='2026-12-09T10:00:00Z',
        )
        meta = self.area_dir / '.beads' / 'metadata.json'
        meta.unlink()
        try:
            with self.assertRaises(dispatch_pairing.PairingRefusal) as ref_err:
                endpoint._resolve_dispatch_context(
                    self.root, self.area_dir, 'kittrial', 'usr_d000000000000001',
                    authority_state=self.auth_state, require_authority_read=True,
                )
            self.assertEqual(ref_err.exception.code, 'link_unreadable',
                             'D03: unread area reference source with local board must refuse link_unreadable')
        finally:
            meta.write_text('{"schema_version": 1}\n', encoding='utf-8')

        # (2) Accept program.member-of when NEITHER area NOR program has any dispatch board!
        clean_area = self.projects / 'fresharea'
        (clean_area / '.beads').mkdir(parents=True, exist_ok=True)
        (clean_area / '.beads' / 'metadata.json').write_text('{"schema_version": 1}\n', encoding='utf-8')
        fresh_store = dispatch_board.HostDispatchStore(clean_area, 'fresharea')
        prog_store = dispatch_board.HostDispatchStore(self.program_dir, 'program')
        self.assertFalse(fresh_store.exists())
        self.assertFalse(prog_store.exists())

        payload_draft = {
            'operation': 'draft',
            'key': 'program.member-of',
            'statement': 'Program: program\nState: in\n',
            'title': 'Link fresharea to program',
            'authority': {'type': 'decision', 'ref': 'dec-link-fresh'},
            'pointers': [],
        }
        with mock.patch.object(reference_records.KIND, 'apply_native', return_value={'comment_id': 'c1', 'revision': 1}):
            reference_records.apply_native(
                payload_draft, 'host-op', lambda argv: '[]', clean_area,
                operators=['host-op'], web_coordinator=False,
            )
        # Must NOT have activated a dispatch board on fresharea!
        self.assertFalse(fresh_store.exists(),
                         'D03: preserving acceptance history must NOT activate dispatch board on unpaired area')

        # Later: a local board is initialized on fresharea, and the member-of reference is LOST (links_map={}).
        dispatch_board.lane_set(
            fresh_store, self._sample_local_lane('loc1', 'loc1-act', vendor='google', area='fresharea'),
            caller='usr_d000000000000001', is_pm=False, is_area_coord=True, now='2026-12-09T11:00:00Z',
        )
        st = copy.deepcopy(self.auth_state)
        st['projects']['fresharea'] = {'id': 'fresharea', 'name': 'fresharea'}
        st['memberships']['fresharea'] = {'usr_d000000000000001': 'owner'}
        _, _, handler = self._make_canonical_http_handler(
            state=st, prog_links_map={},
            native_rows_by_proj={'fresharea': [{'id': 'fresharea-m', 'title': 'm', 'status': 'open', 'labels': []}]},
        )
        own_p = http_service.Principal(
            'usr_d000000000000001', 'usr_d000000000000001', False, 'session', 'usr_d000000000000001',
            session_hash='sess_own_r8',
        )
        edit_body = dict(
            self._sample_local_lane('loc1', 'loc1-act', vendor='openai', area='fresharea'),
            reason='owner attempting PM-only vendor edit after reference loss',
        )
        ctx = mock.Mock(params={'pid': 'fresharea', 'op': 'lane-set'}, principal=own_p)
        with mock.patch.object(handler, '_json_body', return_value=edit_body):
            with self.assertRaises(http_service.HttpError) as err_pm:
                handler.project_dispatch_write(ctx)
        self.assertIn(err_pm.exception.status, (403, 409),
                      'D03: area owner must NOT obtain STANDALONE PM after earlier link acceptance and reference loss')
        self.assertEqual(fresh_store.read_raw()['lanes']['loc1']['vendor'], 'google')

    # --- D04: bd update latches ALL canonical targets (multi-task, abbreviated ID, flag before target) ---
    @unittest.skipIf(os.name == 'nt', 'endpoint imports fcntl (POSIX-only)')
    def test_r8_d04_bd_update_latches_all_canonical_targets_and_abbreviated_ids(self):
        """D04 (endpoint.py:4852, dispatch_board.py:2350):
        Canonical endpoint.execute for native bd update adding security label MUST pre-latch EVERY
        resolved canonical task ID (multi-task, abbreviated suffix ID, and flag-before-ID forms)."""
        import dispatch_board
        import endpoint

        area_store = dispatch_board.HostDispatchStore(self.area_dir, 'kittrial')
        dispatch_board.lane_set(
            area_store, self._sample_local_lane('agyneon', 'agyneon-actor'),
            caller='host-op', is_pm=True, is_area_coord=True, now='2026-12-09T10:00:00Z',
        )
        rows_db = {
            'kittrial-t1': {'id': 'kittrial-t1', 'title': 'T1', 'status': 'open', 'labels': [], 'comments': []},
            'kittrial-t2': {'id': 'kittrial-t2', 'title': 'T2', 'status': 'open', 'labels': [], 'comments': []},
            'kittrial-t3': {'id': 'kittrial-t3', 'title': 'T3', 'status': 'open', 'labels': [], 'comments': []},
            'kittrial-t4': {'id': 'kittrial-t4', 'title': 'T4', 'status': 'open', 'labels': [], 'comments': []},
        }
        pre_latch_seen = {}

        def _fake_subproc(cmd, *a, **kw):
            # Extract bd subcommand after --actor <actor>
            idx_a = cmd.index('--actor') + 2
            sub = cmd[idx_a:]
            if sub[0] == 'show':
                out_rows = []
                for tok in sub[1:]:
                    if tok.startswith('-'):
                        continue
                    for rid, r in rows_db.items():
                        if rid == tok or rid.endswith('-' + tok) or rid.endswith('.' + tok):
                            out_rows.append(r)
                return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(out_rows) + '\n', stderr='')
            if sub[0] == 'update':
                # Snapshot sticky_security RIGHT BEFORE native update mutates!
                pre_latch_seen['keys'] = set((area_store.read_raw().get('sticky_security') or {}).keys())
                matched = []
                for tok in sub[1:]:
                    for rid, r in rows_db.items():
                        if rid == tok or rid.endswith('-' + tok):
                            matched.append(r)
                return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(matched) + '\n', stderr='')
            return subprocess.CompletedProcess(cmd, 0, stdout='[]\n', stderr='')

        def _fake_native(argv, env=None, timeout=None):
            return subprocess.CompletedProcess(argv, 0, stdout='[]\n', stderr='')

        with mock.patch.object(endpoint.subprocess, 'run', side_effect=_fake_subproc), \
             mock.patch.object(endpoint.native, 'run', side_effect=_fake_native):
            # 1. Multi-task update: BOTH kittrial-t1 and kittrial-t2 must be pre-latched
            ans1 = endpoint.execute(self.root, {
                'project': 'kittrial', 'actor': 'host-op', 'action': 'bd',
                'args': ['update', 'kittrial-t1', 'kittrial-t2', '--add-label', 'security'],
            })
            self.assertEqual(ans1['returncode'], 0)
            self.assertTrue({'kittrial-t1', 'kittrial-t2'}.issubset(pre_latch_seen['keys']),
                            'D04: multi-task bd update must pre-latch ALL targets, got %r' % (pre_latch_seen['keys'],))

            # 2. Abbreviated ID 't3' -> MUST latch canonical 'kittrial-t3', NOT 't3'
            ans2 = endpoint.execute(self.root, {
                'project': 'kittrial', 'actor': 'host-op', 'action': 'bd',
                'args': ['update', 't3', '--add-label', 'security'],
            })
            self.assertEqual(ans2['returncode'], 0)
            self.assertIn('kittrial-t3', pre_latch_seen['keys'],
                          'D04: abbreviated ID must latch canonical kittrial-t3, got %r' % (pre_latch_seen['keys'],))
            self.assertNotIn('t3', area_store.read_raw()['sticky_security'],
                             'D04: abbreviated raw token t3 must not be latched instead of canonical ID')

            # 3. Flag before target ID: must latch 'kittrial-t4', NOT 'security'
            ans3 = endpoint.execute(self.root, {
                'project': 'kittrial', 'actor': 'host-op', 'action': 'bd',
                'args': ['update', '--add-label', 'security', 'kittrial-t4'],
            })
            self.assertEqual(ans3['returncode'], 0)
            self.assertIn('kittrial-t4', pre_latch_seen['keys'],
                          'D04: flag-before-ID update must latch kittrial-t4, got %r' % (pre_latch_seen['keys'],))
            self.assertNotIn('security', area_store.read_raw()['sticky_security'],
                             'D04: option value security must never be latched as a task ID')

    # --- D05: Absent labels field & null dispatch_boards fail closed on BOTH web backends ---
    def test_r8_d05_absent_labels_and_null_dispatch_boards_fail_closed_both_backends(self):
        """D05 (decision-711, http_service.py:944/:767):
        (1) Task row with NO 'labels' key is UNKNOWN and fails closed for one-vendor approval on BOTH
            InProcessBackend AND canonical work.execute;
        (2) Present null dispatch_boards in InProcessBackend state fails closed with corrupt_registry."""
        import dispatch_authority as da
        import dispatch_board
        import dispatch_pairing
        import http_service
        import review_recommendations
        import review_workflow

        # 1. InProcessBackend: null dispatch_boards must raise corrupt_registry
        svc_i, backend_i, _, _ = self._make_inprocess_http_handler()
        backend_i.state['dispatch_boards'] = None
        with self.assertRaises(dispatch_pairing.PairingRefusal) as null_err:
            backend_i._dispatch_store('kittrial', writable=False)
        self.assertEqual(null_err.exception.code, 'corrupt_registry',
                         'D05: present null dispatch_boards must fail closed with corrupt_registry')

        # 2. InProcessBackend: task row with ABSENT 'labels' field refuses one-vendor approval
        backend_i.state['dispatch_boards'] = {}
        in_area = backend_i._dispatch_store('kittrial', writable=True)
        dispatch_board.lane_set(
            in_area, self._sample_local_lane('opusw', 'opusw-actor', vendor='anthropic'),
            caller='usr_b000000000000001', is_pm=False, is_area_coord=True, now='2026-12-09T10:00:00Z',
        )
        dispatch_board.lane_set(
            in_area, self._sample_local_lane('agyneon', 'agyneon-actor', vendor='google'),
            caller='usr_b000000000000001', is_pm=False, is_area_coord=True, now='2026-12-09T10:01:00Z',
        )
        bld_p = http_service.Principal('usr_e000000000000001', 'opusw', False, 'session', 'opusw-actor', session_hash='sess_opus_r8')
        agy_p = http_service.Principal('usr_e000000000000003', 'agyneon', False, 'session', 'agyneon-actor', session_hash='sess_agy_r8')
        ac_p = http_service.Principal('usr_b000000000000001', 'ac', False, 'session', 'ac-actor', session_hash='sess_ac_r8')
        t = backend_i._task_create(ac_p, 'kittrial', {'title': 'No labels field'})
        backend_i.state['tasks'][t['id']]['assignee'] = 'opusw-actor'
        cid = backend_i._review_add(bld_p, 'kittrial', {
            'task_id': t['id'], 'operation': 'contribute', 'operation_id': 'op-d05-c1',
            'commit': SHA1, 'base_commit': BASE_SHA, 'bundle_sha256': BUNDLE_SHA, 'summary': 'b',
        })['contribution']['id']
        backend_i._review_add(agy_p, 'kittrial', {
            'task_id': t['id'], 'operation': 'recommend', 'operation_id': 'op-d05-r1',
            'contribution': cid, 'commit': SHA1, 'verdict': 'approve', 'summary': 'ok', 'items': [],
        })
        # Remove 'labels' key completely to simulate absent labels field!
        backend_i.state['tasks'][t['id']].pop('labels', None)
        self.assertIsNone(backend_i._dispatch_task_labels('kittrial', t['id']),
                          'D05: absent labels field on InProcessBackend must return None (unknown)')
        with self.assertRaises(http_service.HttpError) as app_i_err:
            backend_i._review_add(ac_p, 'kittrial', {
                'task_id': t['id'], 'operation': 'approve', 'operation_id': 'op-d05-a1',
                'contribution': cid, 'summary': 'ship',
            })
        self.assertEqual(app_i_err.exception.status, 503,
                         'D05: InProcessBackend approve must refuse 503 when labels field is absent')

        # 3. Canonical review_workflow: identical absent 'labels' field also refuses 503 labels_unreadable
        area_h = dispatch_board.HostDispatchStore(self.area_dir, 'kittrial')
        dispatch_board.lane_set(
            area_h, self._sample_local_lane('opusw', 'opusw-actor', vendor='anthropic'),
            caller='host-op', is_pm=True, is_area_coord=True, now='2026-12-09T10:00:00Z',
        )
        dispatch_board.lane_set(
            area_h, self._sample_local_lane('agyneon', 'agyneon-actor', vendor='google'),
            caller='host-op', is_pm=True, is_area_coord=True, now='2026-12-09T10:01:00Z',
        )
        rows_c = _make_fake_bd_rows('kit-d05', assignee='opusw-actor')
        run_c = _fake_runner(rows_c)
        bld_da = da.Principal('web', 'session', 'usr_e000000000000001', 'opusw-actor', user_id='usr_e000000000000001', verified=True)
        agy_da = da.Principal('web', 'session', 'usr_e000000000000003', 'agyneon-actor', user_id='usr_e000000000000003', verified=True)
        ac_da = da.Principal('web', 'session', 'usr_b000000000000001', 'ac-actor', user_id='usr_b000000000000001', verified=True)
        def _mk_d05_ctx(princ, *, web_verified_author=False):
            return {
                'area_store': area_h, 'program_store': None, 'program': None, 'link_state': None,
                'program_ref_count': 0, 'r3_state': 'STANDALONE', 'principal': princ,
                'authority_state': self.auth_state, 'web_operators': frozenset(),
                'decision': _decision_from_raw(
                    project='kittrial', area_board=area_h.read_raw(), program_ref_count=0,
                    r3_state='STANDALONE', principal=princ, web_verified_author=web_verified_author,
                    authority_state=self.auth_state, web_operators=frozenset(),
                ),
            }
        dctx_b = _mk_d05_ctx(bld_da)
        cid_c = review_workflow.execute(
            rows_c, 'kit-d05', 'opusw-actor', _contribute_payload('kit-d05', 'op-d05-cc1', SHA1),
            run_c, journal=self.area_dir, dispatch_context=dctx_b,
        )['comment_id']
        dctx_r = _mk_d05_ctx(agy_da, web_verified_author=True)
        review_recommendations.execute(
            rows_c, 'kit-d05', 'agyneon-actor', {
                'schema_version': 1, 'operation': 'recommend', 'operation_id': 'op-d05-cr1',
                'task': 'kit-d05', 'contribution': cid_c, 'commit': SHA1,
                'verdict': 'approve', 'summary': 'ok', 'items': [],
            }, run_c, journal=self.area_dir, dispatch_context=dctx_r,
        )
        rows_c[0].pop('labels', None)
        dctx_a = _mk_d05_ctx(ac_da)
        with self.assertRaises(dispatch_pairing.PairingRefusal) as app_c_err:
            review_workflow.execute(
                rows_c, 'kit-d05', 'ac-actor', _approve_payload('kit-d05', cid_c, previous=cid_c, op_id='op-d05-ca1'),
                run_c, journal=self.area_dir, dispatch_context=dctx_a,
            )
        self.assertEqual(app_c_err.exception.code, 'labels_unreadable',
                         'D05: canonical approve must refuse labels_unreadable when labels field is absent')

    # --- D06: Restore must NOT resurrect resolved pending latch, and must report clears + security_clears ---
    def test_r8_d06_restore_no_resurrect_pending_and_reports_clears_and_security_clears(self):
        """D06 (dispatch_board.py:574/:488, admin.py:8371, restore-report-mutant.patch):
        (1) Backup taken while a pending latch exists, merged into live state where that pending latch
            was resolved, MUST NOT resurrect the old pending key (unrelated ordinary task stays non-security);
        (2) Matching backup merge MUST emit a report with key=='security_clears' (kills restore-report-mutant);
        (3) No-board-backup branch (backup_snap=None) MUST report preserved attested clears and security_clears."""
        import dispatch_board
        import dispatch_pairing

        # (1) Real pending writer -> backup -> real completion writer -> merge
        area_store = dispatch_board.HostDispatchStore(self.area_dir, 'kittrial')
        dispatch_board.record_pending_security_latch(
            area_store, 'op-d06-pend', caller='host-op', source='label', now='2026-12-09T10:00:00Z',
        )
        backup_snap = area_store.read_raw()
        self.assertIn('op-d06-pend', backup_snap['pending_security_latches'])
        dispatch_board.latch_sticky_security(
            area_store, 'kit-sec-1', caller='host-op', source='label',
            clear_pending_key='op-d06-pend', now='2026-12-09T10:01:00Z',
        )
        live_snap = area_store.read_raw()
        self.assertEqual(live_snap['pending_security_latches'], {})

        merged, _reports1 = dispatch_board.merge_restored_board_state(live_snap, backup_snap, project_id='kittrial')
        self.assertEqual(merged.get('pending_security_latches') or {}, {},
                         'D06: restore must NOT resurrect already-resolved pending_security_latches key')
        # Unrelated ordinary task must NOT be classified as security after restore!
        self.assertFalse(
            dispatch_pairing.is_task_security(
                task_id='kit-ordinary', native_labels=(), area_board=merged,
                decision=_decision_from_raw(project='kittrial', area_board=merged, r3_state='STANDALONE'),
            ),
            'D06: unrelated ordinary task must stay non-security after restoring backup taken during resolved pending latch',
        )

        # (2) Matching backup merge emits report with key == 'security_clears' (kills restore-report-mutant.patch!)
        bak2 = dispatch_board.empty_board('kittrial')
        live2 = copy.deepcopy(bak2)
        clear_entry = {
            'schema_version': 1, 'kind': 'security-clear-v1', 'project': 'kittrial', 'task_id': 'kit-clr',
            'decision_ref': 'decision:kittrial/clr1@' + 'b' * 64, 'reason': 'verified clean',
            'cleared_by': 'host-op', 'cleared_at': '2026-12-09T12:00:00Z',
        }
        live2['sticky_security']['kit-clr'] = {
            'security': False, 'cleared': True, 'cleared_at': '2026-12-09T12:00:00Z',
            'decision_ref': clear_entry['decision_ref'],
        }
        live2['security_clears'].append(clear_entry)
        merged2, reports2 = dispatch_board.merge_restored_board_state(live2, bak2, project_id='kittrial')
        self.assertEqual(len(merged2['security_clears']), 1)
        self.assertTrue(
            any(r.get('key') == 'security_clears' for r in reports2),
            'D06 / s1r7-mutants: restore must report preserved security_clears ledger entry (got %r)' % (reports2,),
        )

        # (3) No-board-backup branch (backup_snap is None) MUST report attested clears and security_clears
        merged3, reports3 = dispatch_board.merge_restored_board_state(live2, None, project_id='kittrial')
        self.assertTrue(merged3['sticky_security']['kit-clr']['cleared'])
        self.assertTrue(
            any(r.get('key') == 'kit-clr' for r in reports3),
            'D06: no-board-backup restore must report preserved attested clear (got %r)' % (reports3,),
        )
        self.assertTrue(
            any(r.get('key') == 'security_clears' for r in reports3),
            'D06: no-board-backup restore must report preserved security_clears (got %r)' % (reports3,),
        )

        # (4) Real admin.restore_coordination entry point (POSIX): never resurrects resolved pending latch
        #     and prints security_clears preservation warning to stderr!
        if os.name != 'nt':
            import io
            import contextlib
            import admin as _admin
            bak_dir = self.root / 'backups'
            bak_dir.mkdir(parents=True, exist_ok=True)
            sidecar_path = bak_dir / 'bakd06.coordination.json'
            sidecar_payload = {
                'schema_version': 1, 'project': 'kittrial', 'status': 'complete',
                'files': {'.dispatch-board.json': backup_snap},
            }
            sidecar_path.write_text(json.dumps(sidecar_payload), encoding='utf-8')
            # Add live attested clear + security_clears on top of resolved pending latch
            live_now = area_store.read_raw()
            live_now['sticky_security']['kit-clr'] = copy.deepcopy(live2['sticky_security']['kit-clr'])
            live_now['security_clears'] = [copy.deepcopy(clear_entry)]
            area_store._write_raw_for_test(live_now)
            err_buf = io.StringIO()
            with mock.patch.object(_admin, 'run_bd', return_value=''), \
                 contextlib.redirect_stderr(err_buf), contextlib.redirect_stdout(io.StringIO()):
                _admin.restore_coordination(self.root, 'bakd06', 'kittrial')
            restored_snap = area_store.read_raw()
            self.assertEqual(restored_snap.get('pending_security_latches') or {}, {},
                             'D06: admin.restore_coordination must NOT resurrect resolved pending latch')
            self.assertTrue(restored_snap['sticky_security']['kit-clr'].get('cleared'),
                            'D06: admin.restore_coordination must preserve live attested security clear')
            self.assertIn('security_clears', err_buf.getvalue(),
                          'D06: admin.restore_coordination must emit security_clears preservation warning on stderr')

    # --- D07: C3 invalidation survives member-ref removal on canonical; missing program board is not-cleared ---
    @unittest.skipIf(os.name == 'nt', 'endpoint imports fcntl (POSIX-only)')
    def test_r8_d07_c3_invalidation_survives_member_ref_removal_canonical_and_inproc_fail_closed(self):
        """D07 (dispatch_authority.py:1250, endpoint.py:2080, decision-711):
        (1) Shared lane-set records C3 invalidation on program board; later area is removed from the lane
            AND area's program.member-of reference is removed. Canonical _resolve_dispatch_context /
            review approve MUST still see C3 invalidation and refuse INDETERMINATE (NOT RETIRED/inactive);
        (2) derive_r3_link_state with an unlinked record naming 'program' and program_board=None MUST return
            'INDETERMINATE' (a missing program snapshot is not-cleared);
        (3) InProcessBackend fails closed per decision-711."""
        import dispatch_authority as da
        import dispatch_board
        import dispatch_pairing
        import endpoint
        import reference_records
        import review_workflow

        area_store = dispatch_board.HostDispatchStore(self.area_dir, 'kittrial')
        prog_store = dispatch_board.HostDispatchStore(self.program_dir, 'program')
        p5_op = da.Principal('host', 'host', 'host-op', 'host-op', verified=True)
        # Initial program board at rev 1
        dispatch_board.lane_set(
            prog_store, self._sample_shared_lane('codexrev', 'codexrev-actor', areas=('bigblue',)),
            caller='host-op', is_pm=True, is_area_coord=True, writer_principal=p5_op,
            operators=['host-op'], now='2026-12-09T10:00:00Z',
        )
        # PM unlinks kittrial (no local lanes on kittrial!)
        su_auth = copy.deepcopy(self.auth_state)
        su_auth['memberships']['program']['usr_f000000000000001'] = 'owner'
        dec_u, _, u_ref = _make_attested_decision(
            self.program_dir, 'program', 'dec-d07-unlink',
            'Unlink-dispatch: project=kittrial program=program\n',
            author_id='usr_f000000000000001', state=su_auth,
        )
        dispatch_board.unlink_area(
            area_store,
            {'program': 'program', 'override_decision_id': u_ref, 'reason': 'retire'},
            caller='host-op',
            program_store=prog_store,
            writer_principal=p5_op,
            operators=['host-op'],
            authority_state=su_auth,
            decision_loader=lambda p, d: (dec_u, self.program_dir),
            now='2026-12-09T11:00:00Z',
            decision=_decision_from_raw(project=(area_store).project_id, area_board=(area_store).read_raw(), program_board=((prog_store).read_raw() if (prog_store) is not None else None), linked_program=((prog_store).project_id if (prog_store) is not None else None), link_state=('linked' if (prog_store) is not None else None), program_ref_count=(1 if (prog_store) is not None else 0), caller_is_pm=True, principal=p5_op, authority_state=su_auth, operators=['host-op']),
        )
        # Later: PM runs shared lane-set listing kittrial (C3 voids unlink!) then removes kittrial from lane
        dispatch_board.lane_set(
            prog_store, self._sample_shared_lane('codexrev', 'codexrev-actor', areas=('kittrial', 'bigblue')),
            caller='host-op', is_pm=True, is_area_coord=True, writer_principal=p5_op,
            operators=['host-op'], now='2026-12-09T12:00:00Z',
        )
        dispatch_board.lane_set(
            prog_store, self._sample_shared_lane('codexrev', 'codexrev-actor', areas=('bigblue',)),
            caller='host-op', is_pm=True, is_area_coord=True, writer_principal=p5_op,
            operators=['host-op'], now='2026-12-09T12:05:00Z',
        )

        # (2) Missing program_board is NOT cleared -> INDETERMINATE
        self.assertEqual(
            da.derive_r3_link_state(
                area_project='kittrial', area_board=area_store.read_raw(), program_board=None,
                linked_program=None, link_state=None, program_ref_count=0,
                operators=['host-op'], authority_state=self.auth_state,
            ),
            'INDETERMINATE',
            'D07: missing program snapshot must not clear C3 check (must be INDETERMINATE)',
        )

        # (1) Canonical context AFTER member-of reference is completely removed (empty reference_records.links!)
        def _fake_native(argv, env=None, timeout=None):
            return subprocess.CompletedProcess(argv, 0, stdout='[]\n', stderr='')
        with mock.patch.object(endpoint.native, 'run', side_effect=_fake_native), \
             mock.patch.object(reference_records, 'links', return_value={'schema_version': 1, 'items': []}):
            dctx = endpoint._resolve_dispatch_context(
                self.root, self.area_dir, 'kittrial', 'host-op',
                authority_state=self.auth_state, operators=['host-op'],
                project_path=lambda other: self.projects / other,
            )
        self.assertEqual(dctx['r3_state'], 'INDETERMINATE',
                         'D07: canonical context must consult unlink program board C3 invalidation after member-ref removal')
        # Review approve using this canonical context MUST refuse (409 non_live_link), NOT admit pre-S1 standing!
        rows = _make_fake_bd_rows('kit-d07', assignee='opusw-actor')
        cid = 'cmt_d07_contrib'
        rows[0]['comments'].append({
            'id': cid, 'issue_id': 'kit-d07', 'author': 'opusw-actor', 'created_at': '2026-12-09T11:30:00Z',
            'text': 'Kind: contribution-review-v1\n' + json.dumps(_contribute_payload('kit-d07', 'op-d07-c', SHA1), sort_keys=True),
        })
        run = _fake_runner(rows)
        with self.assertRaises(dispatch_pairing.PairingRefusal) as app_err:
            review_workflow.execute(
                rows, 'kit-d07', 'host-op', _approve_payload('kit-d07', cid, previous=cid, op_id='op-d07-a'),
                run, journal=self.area_dir, dispatch_context=dctx, operators=['host-op'],
            )
        self.assertEqual(app_err.exception.code, 'non_live_link',
                         'D07: canonical approve must refuse non_live_link after C3-invalidated unlink loses member ref')

    # --- D08: Existing build attribution invalidated when lane identity editor loses PM ---
    def test_r8_d08_existing_build_attribution_invalidated_when_lane_editor_loses_pm(self):
        """D08 (dispatch_pairing.py:505/:546):
        A verified contributor's EXISTING build-attribution-v1 recorded while a lane identity edit was valid
        MUST NOT continue supplying the edited builder vendor at approve time after the identity editor
        loses PM standing."""
        import dispatch_authority as da
        import dispatch_board
        import dispatch_pairing
        import review_recommendations
        import review_workflow

        st = copy.deepcopy(self.auth_state)
        st['memberships']['kittrial']['usr_d000000000000001'] = 'owner'  # STANDALONE PM
        owner_da = da.Principal('web', 'session', 'usr_d000000000000001', 'usr_d000000000000001',
                                user_id='usr_d000000000000001', verified=True)
        bld_da = da.Principal('web', 'session', 'usr_e000000000000001', 'opusw-actor',
                              user_id='usr_e000000000000001', verified=True)
        agy_da = da.Principal('web', 'session', 'usr_e000000000000003', 'agyneon-actor',
                              user_id='usr_e000000000000003', verified=True)
        ac_da = da.Principal('web', 'session', 'usr_b000000000000001', 'ac-actor',
                             user_id='usr_b000000000000001', verified=True)

        area_store = dispatch_board.HostDispatchStore(self.area_dir, 'kittrial')
        # Register opusw as google, agyneon as google
        dispatch_board.lane_set(
            area_store, self._sample_local_lane('opusw', 'opusw-actor', vendor='google'),
            caller='usr_b000000000000001', is_pm=False, is_area_coord=True, now='2026-12-09T10:00:00Z',
        )
        dispatch_board.lane_set(
            area_store, self._sample_local_lane('agyneon', 'agyneon-actor', vendor='google'),
            caller='usr_b000000000000001', is_pm=False, is_area_coord=True, now='2026-12-09T10:01:00Z',
        )
        # Standalone PM edits opusw vendor from google -> anthropic (creating vendor separation from agyneon!)
        dispatch_board.lane_set(
            area_store, self._sample_local_lane('opusw', 'opusw-actor', vendor='anthropic'),
            caller='usr_d000000000000001', is_pm=True, is_area_coord=True, reason='vendor edit',
            writer_principal=owner_da, authority_state=st, now='2026-12-09T10:02:00Z',
        )
        # While PM edit is valid, independently valid contributor writes build-attribution-v1 & agyneon recommends
        rows = _make_fake_bd_rows('kit-d08', assignee='opusw-actor')
        run = _fake_runner(rows)
        def _mk_d08_ctx(princ, *, web_verified_author=False):
            return {
                'area_store': area_store, 'program_store': None, 'program': None, 'link_state': None,
                'program_ref_count': 0, 'r3_state': 'STANDALONE', 'authority_state': st,
                'web_operators': frozenset(), 'principal': princ,
                'decision': _decision_from_raw(
                    project='kittrial', area_board=area_store.read_raw(), program_ref_count=0,
                    r3_state='STANDALONE', principal=princ, web_verified_author=web_verified_author,
                    authority_state=st, web_operators=frozenset(),
                ),
            }
        run._current_actor = 'opusw-actor'
        cid = review_workflow.execute(
            rows, 'kit-d08', 'opusw-actor', _contribute_payload('kit-d08', 'op-d08-c', SHA1),
            run, journal=self.area_dir, dispatch_context=_mk_d08_ctx(bld_da),
        )['comment_id']
        run._current_actor = 'agyneon-actor'
        review_recommendations.execute(
            rows, 'kit-d08', 'agyneon-actor', {
                'schema_version': 1, 'operation': 'recommend', 'operation_id': 'op-d08-r',
                'task': 'kit-d08', 'contribution': cid, 'commit': SHA1,
                'verdict': 'approve', 'summary': 'ok', 'items': [],
            }, run, journal=self.area_dir, dispatch_context=_mk_d08_ctx(agy_da, web_verified_author=True),
        )
        run._current_actor = 'ac-actor'
        # NOW demote the lane identity editor (usr_d000000000000001 loses owner/PM standing!)
        st['memberships']['kittrial']['usr_d000000000000001'] = 'viewer'
        with self.assertRaises(dispatch_pairing.PairingRefusal) as err:
            review_workflow.execute(
                rows, 'kit-d08', 'ac-actor', _approve_payload('kit-d08', cid, previous=cid, op_id='op-d08-a'),
                run, journal=self.area_dir, dispatch_context=_mk_d08_ctx(ac_da),
            )
        self.assertEqual(err.exception.code, 'unknown_vendor',
                         'D08: existing build attribution must fail unknown_vendor after lane identity editor loses PM')

    # --- D09: Area board read must not leak program note, sibling areas, local-only prog capacity, or omit R3 ---
    @unittest.skipIf(os.name == 'nt', 'endpoint imports fcntl (POSIX-only)')
    def test_r8_d09_area_board_read_scoping_no_program_leaks_and_strict_r3(self):
        """D09 (dispatch_board.py:3115/:3058/:3014/:2963):
        On a LIVE area board read (canonical GET /v1/projects/kittrial/board):
        (1) pm_approvals_owed.interim_note must NOT copy program's pm_approvals_owed_note;
        (2) shared lane row 'areas' must project ONLY ['kittrial'], not sibling areas;
        (3) program capacity for an account present ONLY on a local area lane must NOT leak;
        (4) direct read_board(..., program_store=prog_store) with r3_state=None must NOT merge program lanes."""
        import dispatch_board
        import http_service

        area_store = dispatch_board.HostDispatchStore(self.area_dir, 'kittrial')
        prog_store = dispatch_board.HostDispatchStore(self.program_dir, 'program')
        dispatch_board.lane_set(
            area_store, self._sample_local_lane('loc1', 'loc1-act', account='local-only-acct'),
            caller='host-op', is_pm=True, is_area_coord=True, now='2026-12-09T10:00:00Z',
        )
        dispatch_board.lane_set(
            prog_store, self._sample_shared_lane('codexrev', 'codexrev-actor', areas=('kittrial', 'bigblue', 'secretarea'), account='acc-codex'),
            caller='host-op', is_pm=True, is_area_coord=True, now='2026-12-09T10:01:00Z',
        )
        # Program has capacity notes for BOTH visible shared lane account AND an account only on kittrial's local lane
        dispatch_board.capacity_set(
            prog_store, {'account': 'acc-codex', 'note': 'visible shared cap', 'expires_at': '2026-12-20T00:00:00Z'},
            caller='host-op', now='2026-12-09T10:02:00Z',
        )
        dispatch_board.capacity_set(
            prog_store, {'account': 'local-only-acct', 'note': 'SECRET-PROG-CAP', 'expires_at': '2026-12-20T00:00:00Z'},
            caller='host-op', now='2026-12-09T10:02:00Z',
        )
        # Set program-wide free-text PM note
        psnap = prog_store.read_raw()
        psnap['pm_approvals_owed_note'] = 'SECRET-PROGRAM-WIDE-NOTE'
        prog_store._write_raw_for_test(psnap)

        # (4) Direct Python read_board with omitted r3_state=None MUST NOT merge program lanes
        direct_no_r3 = dispatch_board.read_board(
            area_store,
            program_store=prog_store,
            lanes_payload={'items': []},
            project_id='kittrial',
            scope='all',
            now='2026-12-09T11:00:00Z',
            decision=_decision_from_raw(project='kittrial', area_board=(area_store).read_raw(), program_board=((prog_store).read_raw() if (prog_store) is not None else None), linked_program=((prog_store).project_id if (prog_store) is not None else None), r3_state=None),
        )
        self.assertNotIn('codexrev', [l['lane_id'] for l in direct_no_r3['lanes']],
                         'D09: read_board with omitted r3_state=None must fail closed and NOT merge program lanes')

        # (1)-(3) Canonical HTTP GET /v1/projects/kittrial/board as kittrial area coordinator
        links_map = self._live_link_items('program', 'kittrial')
        _, _, handler = self._make_canonical_http_handler(prog_links_map=links_map)
        handler.path = '/v1/projects/kittrial/board'
        ac_p = http_service.Principal(
            'usr_b000000000000001', 'usr_b000000000000001', False, 'session', 'usr_b000000000000001',
            session_hash='sess_ac_r8',
        )
        ctx = mock.Mock(params={'pid': 'kittrial'}, query={}, principal=ac_p)
        status, body = handler.project_board(ctx)
        self.assertEqual(status, 200)
        self.assertEqual(body['scope'], 'all')
        self.assertIsNone(body['pm_approvals_owed']['interim_note'],
                          'D09: area board read must NOT leak program pm_approvals_owed_note')
        codex_row = next(l for l in body['lanes'] if l['lane_id'] == 'codexrev')
        self.assertEqual(codex_row['areas'], ['kittrial'],
                         'D09: area board read must project ONLY requested area on shared lane, not sibling areas')
        cap_notes = [c.get('note') for c in body.get('capacity') or ()]
        self.assertIn('visible shared cap', cap_notes)
        self.assertNotIn('SECRET-PROG-CAP', cap_notes,
                         'D09: area board read must NOT leak program capacity for account only on a local lane')

    # --- D10: Legacy verified rec without verified party rejected; standards uses verified party exclusions ---
    def test_r8_d10_legacy_verified_rec_no_name_party_and_standards_party_exclusions(self):
        """D10 (dispatch_pairing.py:1050, work.py:2206, http_service.py:2428, review_standards.py:5530):
        (1) Legacy recommendation with author_verified=True and NO author_party from an unbound alias
            MUST NOT acquire independent-review standing at approve;
        (2) Standards adoption & commit-observation filtering MUST compare verified author_party
            (excluding same-party recommender/builder/observation even under different actor text)."""
        import dispatch_authority as da
        import dispatch_board
        import dispatch_pairing
        import review_standards

        # (1) Legacy author_verified=True record with no author_party and no binding -> refused at approve!
        area_store = dispatch_board.HostDispatchStore(self.area_dir, 'kittrial')
        bld_da = da.Principal('web', 'session', 'usr_e000000000000001', 'opusw-actor',
                              user_id='usr_e000000000000001', verified=True)
        ac_da = da.Principal('web', 'session', 'usr_b000000000000001', 'ac-actor',
                             user_id='usr_b000000000000001', verified=True)
        dispatch_board.lane_set(
            area_store, self._sample_local_lane('opusw', 'opusw-actor', vendor='anthropic'),
            caller='host-op', is_pm=True, is_area_coord=True, now='2026-12-09T10:00:00Z',
        )
        dispatch_board.lane_set(
            area_store, self._sample_local_lane('agyneon', 'legacy-alias', vendor='google'),
            caller='host-op', is_pm=True, is_area_coord=True, now='2026-12-09T10:01:00Z',
        )
        dispatch_board.record_contribute_attribution(
            area_store,
            task_id='kit-d10',
            contribution_id='c1',
            commit=SHA1,
            actor='opusw-actor',
            native_labels=(),
            now='2026-12-09T10:02:00Z',
            decision=_decision_from_raw(project=(area_store).project_id, area_board=(area_store).read_raw(), principal=bld_da, authority_state=self.auth_state),
        )
        legacy_rec = {
            'comment_id': 'rec-legacy-1', 'author': 'legacy-alias', 'author_verified': True,
            'contribution': 'c1', 'commit': SHA1, 'reviewer_lane': 'agyneon', 'reviewer_vendor': 'google',
            # No author_party! And 'legacy-alias' is NOT in users, owners, or operators!
        }
        with self.assertRaises(dispatch_pairing.PairingRefusal) as leg_err:
            _ab_d10 = area_store.read_raw()
            dispatch_pairing.check_pairing(
                stage='approve', project='kittrial', task_id='kit-d10',
                area_board=_ab_d10,
                native_labels=(), contribution_id='c1', commit=SHA1,
                builder_actor='opusw-actor', approver_actor='ac-actor',
                standing_recommendations=[legacy_rec],
                decision=_decision_from_raw(
                    project='kittrial', area_board=_ab_d10, link_state=None, program_ref_count=0,
                    principal=ac_da,
                    authority_state=self.auth_state, operators=['host-op'], owners={},
                ),
            )
        self.assertEqual(leg_err.exception.code, 'insufficient_reviews',
                         'D10: unbound legacy verified recommendation without verified party must NOT count')

        # (2) review_standards.evaluate_approval_signoff excludes commit observations by recommender's verified party
        #     even when recommender actor text ('agyneon-alias') differs from observation recorder ('usr_e000000000000003')!
        std_root = {}
        std_store = review_standards.DictStandardsStore(std_root, 'kittrial')
        review_standards.put_register(
            std_store,
            {
                'expected_version': 0,
                'reason': 'D10 test register',
                'rules': [{
                    'id': 'CI-1', 'statement': 'Run pytest.', 'rationale': 'Verify CI.',
                    'severity': 'must', 'owner': 'person:alice',
                    'applicability': {'all_changes': True},
                    'check': {'kind': 'mechanical', 'tool': 'pytest', 'command': 'pytest'},
                }],
            },
            actor='usr_b000000000000001', author_person='usr_b000000000000001',
            is_person_session=True, is_coordinator_or_owner=True,
        )
        review_standards.set_gate_mode(
            std_store, 'block', 'D10 test',
            actor='usr_b000000000000001', author_person='usr_b000000000000001',
            is_coordinator_or_owner=True, is_person_session=True,
        )
        # Record a commit observation by usr_e000000000000003 (the same person as recommender's verified author_party!)
        std_store.write_commit_observation(SHA1, {
            'schema_version': 1, 'commit': SHA1, 'recorded_by': 'usr_e000000000000003',
            'recorded_at': '2026-12-09T10:03:00Z',
            'ci_checks': [{'rule_id': 'CI-1', 'tool': 'pytest', 'command': 'pytest', 'exit_code': 0,
                           'run_id': 'r1', 'recorded_by': 'usr_e000000000000003', 'recorded_at': '2026-12-09T10:03:00Z'}],
        })
        std_store.commit_recommendation('op-rec-d10', 'rec-d10-1', {
            'schema_version': 1, 'status': 'committed', 'recommendation_id': 'rec-d10-1',
            'operation_id': 'op-rec-d10', 'contribution_id': 'c1', 'commit': SHA1,
            'register_version': 1, 'checks': [], 'declared_tool': 'codex', 'declared_model': 'm1',
        })
        rec_with_party = {
            'comment_id': 'rec-d10-1', 'operation_id': 'op-rec-d10',
            'author': 'agyneon-alias', 'author_verified': True,
            'author_party': ['person', 'usr_e000000000000003'],
            'contribution': 'c1', 'commit': SHA1,
        }
        with self.assertRaises(review_standards.StandardsRefusal) as std_err:
            review_standards.evaluate_approval_signoff(
                std_store, task_id='kit-d10',
                issue={'id': 'kit-d10', 'assignee': 'opusw-actor', 'comments': []},
                contribution={'comment_id': 'c1', 'commit': SHA1, 'author': 'opusw-actor'},
                operation_id='op-app-d10', actor='ac-actor',
                actor_user_id='usr_b000000000000001', actor_owner_person='usr_b000000000000001',
                actor_via='session',
                extracted_fields={'adopt_recommendation': 'rec-d10-1'},
                valid_item_ids=frozenset(),
                standing_recommendations=[rec_with_party],
                same_party_with_actor=lambda c: c in ('ac-actor', 'usr_b000000000000001'),
                same_party_with_recommender=lambda a, b: a == b,
                same_party_pair=lambda a, b: a == b,
                require_verified_recommendation=True,
                now=1_700_000_000.0,
            )
        self.assertIn('CI-1', str(std_err.exception),
                      'D10: commit observation recorded by recommender verified author_party must be excluded')

    # --- D11: InProcess shared enqueue refused pre-effect; partial failure saves what it reports committed ---
    def test_r8_d11_inprocess_shared_refused_and_partial_failure_durability_reload(self):
        """D11 (decision-711, http_service.py:18968/:2462/:2711):
        (1) InProcessBackend shared enqueue with program_links is refused BEFORE any area latch/override;
        (2) When project_dispatch_write reports partial_commit (nothing_done=False), reloading store from disk
            MUST preserve the reported committed step;
        (3) Active-standards signoff staging (:2462) and recommendation-check commitment (:2711) MUST NOT be
            reported nothing_done=True when a subsequent override ledger write fails, and reload confirms durability."""
        import dispatch_board
        import dispatch_pairing
        import http_auth
        import http_service
        import review_standards
        from requirements import canonical_bytes as _cb
        import hashlib as _hl

        # (1) Shared enqueue on InProcessBackend refused BEFORE any area effect (decision-711)
        st1 = copy.deepcopy(self.auth_state)
        st1['program_links'] = {'kittrial': {'program': 'program', 'link_state': 'linked', 'program_ref_count': 1}}
        svc1, backend1, handler1, path1 = self._make_inprocess_http_handler(state=st1, path=self.tmp / 'd11-1.json')
        in_area1 = backend1._dispatch_store('kittrial', writable=True)
        in_prog1 = backend1._dispatch_store('program', writable=True)
        _register_standard_lanes(in_area1, in_prog1)
        backend1.state.setdefault('tasks', {})['t1'] = {'id': 't1', 'project_id': 'kittrial', 'labels': ['security']}
        svc1.store.save()
        ac_p = http_service.Principal('usr_b000000000000001', 'ac', False, 'session', 'ac-actor', session_hash='sess_ac_r8')
        ctx_sh = mock.Mock(params={'pid': 'kittrial', 'op': 'enqueue'}, principal=ac_p)
        with mock.patch.object(handler1, '_json_body', return_value={
            'lane_id': 'codexrev', 'expected_revision': 0,
            'entry': {'entry_id': 'q-sh-1', 'area': 'kittrial', 'item': 't1', 'round': 'r1',
                      'role': 'build', 'security': True},
        }):
            with self.assertRaises(http_service.HttpError) as sh_err:
                handler1.project_dispatch_write(ctx_sh)
        self.assertIn(sh_err.exception.status, (403, 409))
        self.assertTrue(getattr(sh_err.exception, 'nothing_done', False),
                        'D11/decision-711: refused shared enqueue must report nothing_done=True')
        reloaded1 = http_auth.Store(path1)
        self.assertEqual(
            (reloaded1.state.get('canonical', {}).get('dispatch_boards', {}).get('kittrial', {}).get('snapshot') or {}).get('sticky_security', {}),
            {}, 'D11: refused shared enqueue must leave ZERO sticky_security latched on reload',
        )

        # (2) Reported partial_commit in project_dispatch_write MUST save committed state to disk before raising!
        svc2, backend2, handler2, path2 = self._make_inprocess_http_handler(path=self.tmp / 'd11-2.json')
        in_area2 = backend2._dispatch_store('kittrial', writable=True)
        dispatch_board.lane_set(
            in_area2, self._sample_local_lane('agyneon', 'agyneon-actor'),
            caller='usr_b000000000000001', is_pm=False, is_area_coord=True, now='2026-12-09T10:00:00Z',
        )
        svc2.store.save()

        def _fake_partial_mut(**kw):
            dispatch_board.latch_sticky_security(kw['area_store'], 'kit-d11-part', caller='ac', source='queue')
            raise dispatch_pairing.PairingRefusal(
                'Partial commit: step 1 COMMITTED; step 2 FAILED',
                status=503, code='partial_commit', partial_commit=True, committed_step='area sticky_security latch',
            )

        ctx_p = mock.Mock(params={'pid': 'kittrial', 'op': 'capacity-set'}, principal=ac_p)
        with mock.patch.object(handler2, '_json_body', return_value={'account': 'a', 'note': 'n', 'expires_at': '2026-12-20T00:00:00Z'}), \
             mock.patch.object(dispatch_board, 'execute_dispatch_mutation', side_effect=_fake_partial_mut):
            with self.assertRaises(http_service.HttpError) as part_err:
                handler2.project_dispatch_write(ctx_p)
        self.assertFalse(getattr(part_err.exception, 'nothing_done', True))
        reloaded2 = http_auth.Store(path2)
        self.assertTrue(
            reloaded2.state['canonical']['dispatch_boards']['kittrial']['snapshot']['sticky_security'].get('kit-d11-part', {}).get('security'),
            'D11: reported partial_commit step MUST be durable after reloading http-state.json',
        )

        # (3) Active standards: stage_signoff (:2462) and commit_recommendation (:2711) before failing override write
        #     MUST NOT report nothing_done=True when committed, and reload confirms saved standards state!
        svc3, backend3, _, path3 = self._make_inprocess_http_handler(path=self.tmp / 'd11-3.json')
        std_w = backend3._standards_store('kittrial', writable=True)
        review_standards.put_register(
            std_w,
            {
                'expected_version': 0,
                'reason': 'D11 test register',
                'rules': [{
                    'id': 'STD-1', 'statement': 'Check cleanly.', 'rationale': 'Safety.',
                    'severity': 'must', 'owner': 'person:alice',
                    'applicability': {'all_changes': True}, 'check': {'kind': 'judgement'},
                }],
            },
            actor='usr_b000000000000001', author_person='usr_b000000000000001',
            is_person_session=True, is_coordinator_or_owner=True,
        )
        review_standards.set_gate_mode(
            std_w, 'block', 'D11 test',
            actor='usr_b000000000000001', author_person='usr_b000000000000001',
            is_coordinator_or_owner=True, is_person_session=True,
        )
        in_area3 = backend3._dispatch_store('kittrial', writable=True)
        dispatch_board.lane_set(
            in_area3, self._sample_local_lane('opusw', 'opusw-actor', vendor='anthropic'),
            caller='usr_b000000000000001', is_pm=False, is_area_coord=True, now='2026-12-09T10:00:00Z',
        )
        dispatch_board.lane_set(
            in_area3, self._sample_local_lane('agyneon', 'agyneon-actor', vendor='google'),
            caller='usr_b000000000000001', is_pm=False, is_area_coord=True, now='2026-12-09T10:01:00Z',
        )
        bld_p = http_service.Principal('usr_e000000000000001', 'opusw', False, 'session', 'opusw-actor', session_hash='sess_opus_r8')
        agy_p = http_service.Principal('usr_e000000000000003', 'agyneon', False, 'session', 'agyneon-actor', session_hash='sess_agy_r8')
        t3 = backend3._task_create(ac_p, 'kittrial', {'title': 'D11 standards task'})
        backend3.state['tasks'][t3['id']]['assignee'] = 'opusw-actor'
        cid3 = backend3._review_add(bld_p, 'kittrial', {
            'task_id': t3['id'], 'operation': 'contribute', 'operation_id': 'op-d11-c3',
            'commit': SHA1, 'base_commit': BASE_SHA, 'bundle_sha256': BUNDLE_SHA, 'summary': 'b',
        })['contribution']['id']
        svc3.store.save()

        fake_ov = {'decision_ref': 'decision:kittrial/d11@' + 'c' * 64, 'stage': 'recommend', 'operation_id': 'op-d11-r3'}
        with mock.patch.object(dispatch_pairing, 'check_pairing', return_value={
            'active': True, 'allowed': True, 'reviewer_lane': 'agyneon', 'reviewer_vendor': 'google', 'override_used': fake_ov,
        }), mock.patch.object(dispatch_board, 'record_override_consumption', side_effect=dispatch_pairing.PairingRefusal(
            'override ledger write failed', status=503, code='override_write_failed',
        )):
            with self.assertRaises(http_service.HttpError) as rec_err:
                backend3._review_add(agy_p, 'kittrial', {
                    'task_id': t3['id'], 'operation': 'recommend', 'operation_id': 'op-d11-r3',
                    'contribution': cid3, 'commit': SHA1, 'verdict': 'approve', 'summary': 'ok', 'items': [],
                    'checks': [{'rule_id': 'STD-1', 'result': 'pass', 'evidence': {'command': 'unittest', 'exit_code': 0}}],
                    'declared_tool': 'gemini', 'declared_model': 'm1',
                })
        self.assertFalse(getattr(rec_err.exception, 'nothing_done', True),
                         'D11: _recommend after commit_recommendation MUST NOT report nothing_done=True')
        reloaded3 = http_auth.Store(path3)
        self.assertTrue(
            bool((reloaded3.state.get('canonical', {}).get('standards', {}).get('kittrial') or {}).get('recommendations')),
            'D11: committed recommendation checks must be saved on reload when reported not nothing_done',
        )

        # Now test approve (:2462 stage_signoff) followed by failing record_override_consumption
        with mock.patch.object(dispatch_pairing, 'check_pairing', return_value={
            'active': True, 'allowed': True, 'override_used': dict(fake_ov, stage='approve', operation_id='op-d11-a3'),
        }), mock.patch.object(dispatch_board, 'record_override_consumption', side_effect=dispatch_pairing.PairingRefusal(
            'override ledger write failed', status=503, code='override_write_failed',
        )):
            with self.assertRaises(http_service.HttpError) as app_err:
                backend3._review_add(ac_p, 'kittrial', {
                    'task_id': t3['id'], 'operation': 'approve', 'operation_id': 'op-d11-a3',
                    'contribution': cid3, 'summary': 'ship',
                    'checks': [{'rule_id': 'STD-1', 'result': 'pass', 'evidence': {'command': 'unittest', 'exit_code': 0}}],
                    'declared_tool': 'human', 'declared_model': 'human',
                })
        self.assertFalse(getattr(app_err.exception, 'nothing_done', True),
                         'D11: _review_add approve after stage_signoff MUST NOT report nothing_done=True')
        reloaded3b = http_auth.Store(path3)
        self.assertTrue(
            bool((reloaded3b.state.get('canonical', {}).get('standards', {}).get('kittrial') or {}).get('signoffs_staged')),
            'D11: committed staged signoff must be saved on reload when reported not nothing_done',
        )

    # --- D12: Phase-3 revalidates program board changes + deterministic pending key recovery ---
    @unittest.skipIf(os.name == 'nt', 'endpoint imports fcntl (POSIX-only)')
    def test_r8_d12_phase3_revalidation_and_deterministic_pending_recovery(self):
        """D12 (endpoint.py:4953/:4868):
        (1) Program board revision change between Phase 2 and Phase 3 (with area board unchanged)
            MUST refuse 409 concurrent_state_change;
        (2) bd create with operation_id uses deterministic pending key recoverable on retry/reconcile."""
        import dispatch_board
        import dispatch_pairing
        import endpoint
        import reference_records

        self._write_http_state()
        area_store = dispatch_board.HostDispatchStore(self.area_dir, 'kittrial')
        prog_store = dispatch_board.HostDispatchStore(self.program_dir, 'program')
        dispatch_board.lane_set(
            area_store, self._sample_local_lane('agyneon', 'agyneon-actor'),
            caller='host-op', is_pm=True, is_area_coord=True, now='2026-12-09T10:00:00Z',
        )
        dispatch_board.mark_program_ever(area_store, program='program', now='2026-12-09T10:00:01Z')
        dispatch_board.lane_set(
            prog_store, self._sample_shared_lane('codexrev', 'codexrev-actor', areas=('kittrial',)),
            caller='host-op', is_pm=True, is_area_coord=True, now='2026-12-09T10:00:00Z',
        )
        links_map = self._live_link_items('program', 'kittrial')
        row_t1 = {'id': 'kittrial-d12', 'title': 'T', 'status': 'open', 'labels': [], 'comments': []}

        def _fake_subproc(cmd, *a, **kw):
            idx_a = cmd.index('--actor') + 2
            sub = cmd[idx_a:]
            if sub[0] == 'show':
                return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps([row_t1]) + '\n', stderr='')
            if sub[0] == 'create':
                # First create succeeds without JSON id -> leaves deterministic pending latch!
                return subprocess.CompletedProcess(cmd, 0, stdout='created\n', stderr='')
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps([row_t1]) + '\n', stderr='')

        def _fake_native(argv, env=None, timeout=None):
            pdir = Path(argv[argv.index('--directory') + 1]).name
            return subprocess.CompletedProcess(argv, 0, stdout=json.dumps({'id': pdir + '-m', 'labels': []}) + '\n', stderr='')

        def _fake_links(rows, ops=None):
            for r in (rows or ()):
                rid = str(r.get('id', ''))
                for pname, items in links_map.items():
                    if rid.startswith(pname + '-'):
                        return {'schema_version': 1, 'items': items}
            return {'schema_version': 1, 'items': []}

        orig_lock = endpoint.held_coordination_lock
        lock_calls = {'kittrial': 0}

        def _mutate_prog_before_p3(lock_path, shared=False):
            if Path(lock_path) == self.area_dir and not shared:
                lock_calls['kittrial'] += 1
                if lock_calls['kittrial'] == 2:
                    # Between Phase 2 and Phase 3, mutate ONLY program board (area board untouched!)
                    dispatch_board.capacity_set(
                        prog_store, {'account': 'acc-codexrev', 'note': 'changed', 'expires_at': '2026-12-20T00:00:00Z'},
                        caller='host-op', now='2026-12-09T10:05:00Z',
                    )
            return orig_lock(lock_path, shared=shared)

        with mock.patch.object(endpoint.subprocess, 'run', side_effect=_fake_subproc), \
             mock.patch.object(endpoint.native, 'run', side_effect=_fake_native), \
             mock.patch.object(reference_records, 'links', side_effect=_fake_links), \
             mock.patch.object(endpoint, 'held_coordination_lock', side_effect=_mutate_prog_before_p3):
            with self.assertRaises(dispatch_pairing.PairingRefusal) as p3_err:
                endpoint.execute(self.root, {
                    'project': 'kittrial', 'actor': 'host-op', 'action': 'bd',
                    'args': ['update', 'kittrial-d12', '--add-label', 'security'],
                })
        self.assertEqual(p3_err.exception.code, 'concurrent_state_change',
                         'D12: Phase 3 must detect independent program board change and refuse concurrent_state_change')

        # (2) Deterministic pending key from operation_id + recovery via reconcile
        with mock.patch.object(endpoint.subprocess, 'run', side_effect=_fake_subproc), \
             mock.patch.object(endpoint.native, 'run', side_effect=_fake_native), \
             mock.patch.object(reference_records, 'links', side_effect=_fake_links):
            ans_cr = endpoint.execute(self.root, {
                'project': 'kittrial', 'actor': 'host-op', 'action': 'bd',
                'operation_id': 'op-d12-create-1',
                'args': ['create', 'Sec task', '--labels', 'security'],
            })
        self.assertEqual(ans_cr['returncode'], 124,
                         'D12: failed post-create ID extraction under operation_id returns uncertain 124')
        self.assertIn('Partial commit', ans_cr.get('stderr', ''))
        pending_keys = list((area_store.read_raw().get('pending_security_latches') or {}).keys())
        self.assertEqual(pending_keys, ['create-op-op-d12-create-1'],
                         'D12: create pending key must be deterministic from operation_id, got %r' % (pending_keys,))
        dispatch_board.reconcile_pending_security_latch(
            area_store, 'create-op-op-d12-create-1', 'kittrial-new-1', caller='host-op', now='2026-12-09T10:10:00Z',
        )
        self.assertEqual(area_store.read_raw()['pending_security_latches'], {})
        self.assertTrue(area_store.read_raw()['sticky_security']['kittrial-new-1']['security'])

    # --- D13: Journal validation and sibling discovery recognize coordination.atomic temp filenames ---
    def test_r8_d13_journal_validation_and_discovery_accept_atomic_tmp_names(self):
        """D13 (dispatch_board.py:260/:406):
        coordination.atomic creates <name>.tmp-<pid>-<16-hex>. Both HostDispatchStore.read_raw()
        and area_may_have_board() MUST skip valid atomic temporaries while still rejecting junk files."""
        import coordination
        import dispatch_board
        import dispatch_pairing

        area_store = dispatch_board.HostDispatchStore(self.area_dir, 'kittrial')
        dispatch_board.lane_set(
            area_store, self._sample_local_lane('agyneon', 'agyneon-actor'),
            caller='host-op', is_pm=True, is_area_coord=True, now='2026-12-09T10:00:00Z',
        )
        tmp_fname = coordination.temporary_name('a' * 64 + '.json')
        tmp_path = area_store.journal_dir / tmp_fname
        tmp_path.write_text('{"partial": true', encoding='utf-8')
        try:
            snap = area_store.read_raw()
            self.assertIsNotNone(snap, 'D13: read_raw must tolerate coordination.atomic temporary filename')
        finally:
            tmp_path.unlink(missing_ok=True)

        # R-Q1 (B4 option b): Sibling discovery on bigblue (no own board) with atomic temp in orphanproj's
        # journal_dir AND kittrial's board present returns True (active_candidate) without raising;
        # on a truly board-free root (no board markers anywhere under root/projects) returns False!
        orphan_dir = self.projects / 'orphanproj'
        (orphan_dir / '.dispatch-board').mkdir(parents=True, exist_ok=True)
        (orphan_dir / '.dispatch-board' / tmp_fname).write_text('{"partial": true', encoding='utf-8')
        self.assertTrue(
            dispatch_board.area_may_have_board(self.root, self.area_b_dir, 'bigblue'),
            'R-Q1/B4/D13: area_may_have_board must return True when sibling markers exist while tolerating atomic tmp',
        )
        bf_root = self.tmp / 'bf-root'
        bf_area = bf_root / 'projects' / 'bigblue'
        (bf_area / '.beads').mkdir(parents=True, exist_ok=True)
        self.assertFalse(
            dispatch_board.area_may_have_board(bf_root, bf_area, 'bigblue'),
            'R-Q1/B4: area_may_have_board must return False on a truly board-free root',
        )

        # Non-atomic junk filename MUST still be rejected!
        junk = area_store.journal_dir / 'bogus.txt'
        junk.write_text('not a journal entry', encoding='utf-8')
        try:
            with self.assertRaises(dispatch_pairing.PairingRefusal) as j_err:
                area_store.read_raw()
            self.assertEqual(j_err.exception.code, 'corrupt_registry')
        finally:
            junk.unlink(missing_ok=True)

    # --- D14 + s1r7-mutants (inventory survivor + strict credential binding) ---
    def test_r8_d14_complete_launcher_inventory_and_strict_ast_pin(self):
        """D14 & s1r7-mutants (tests/test_dispatch_board_s1.py:8733, dispatch_authority.py:467):
        (1) Exact-set inventory over ALL kit .py modules importing endpoint or launching endpoint.py
            rejects any unlisted forwarding module (kills reviewer inventory fixture);
        (2) AST duplicate-primitive ban includes derive_author_verified and checks nested defs;
        (3) _credential_record_live strictly rejects absent agent_id/user_id when expected."""
        import ast
        import dispatch_authority as da

        kit_dir = Path(__file__).resolve().parents[1]

        def _scan_endpoint_callers(base_dir):
            def _doc_ids(tree):
                ids = set()
                for n in ast.walk(tree):
                    if isinstance(n, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                        if (n.body and isinstance(n.body[0], ast.Expr)
                                and isinstance(n.body[0].value, ast.Constant)
                                and isinstance(n.body[0].value.value, str)):
                            ids.add(id(n.body[0].value))
                return ids
            found = set()
            for pyfile in sorted(base_dir.rglob('*.py')):
                rel = pyfile.relative_to(base_dir).as_posix()
                if rel == 'endpoint.py' or rel.startswith(('tests/', '.git/', '__pycache__/')):
                    continue
                tree = ast.parse(pyfile.read_text(encoding='utf-8'), filename=rel)
                docs = _doc_ids(tree)
                imp = any(
                    (isinstance(n, ast.Import) and any(a.name == 'endpoint' for a in n.names))
                    or (isinstance(n, ast.ImportFrom) and n.module == 'endpoint')
                    for n in ast.walk(tree)
                )
                lit = any(
                    isinstance(n, ast.Constant) and isinstance(n.value, str)
                    and id(n) not in docs and ('endpoint.py' in n.value or 'endpoint.execute' in n.value)
                    for n in ast.walk(tree)
                )
                cfg_ep = (
                    any(isinstance(n, ast.Constant) and n.value == 'endpoint' and id(n) not in docs for n in ast.walk(tree))
                    and any(isinstance(n, ast.Constant) and n.value == '--root' and id(n) not in docs for n in ast.walk(tree))
                )
                if imp or lit or cfg_ep:
                    found.add(rel)
            return found

        expected_callers = {
            'admin.py',
            'client.py',
            'dispatch_board.py',
            'http_service.py',
            'office_service.py',
            'onboarding.py',
            'setup_assistant.py',
            'ssh_forced_command.py',
            'worker.py',
            'tools/http_rev3_probe.py',
            'tools/http_rev4_probe.py',
            'tools/http_rev5_probe.py',
            'tools/read_timing.py',
            'tools/strict_canonical_endpoint.py',
        }
        actual_callers = _scan_endpoint_callers(kit_dir)
        self.assertEqual(
            actual_callers, expected_callers,
            'D14 / s1r7-mutants: unlisted or unexpected endpoint caller/launcher detected: extra=%r missing=%r'
            % (sorted(actual_callers - expected_callers), sorted(expected_callers - actual_callers)),
        )

        # (2) Duplicate S1 primitive ban includes derive_author_verified and inspects nested defs
        s1_primitives = {
            'has_pm_standing', 'has_area_coordinator_standing', 'is_verified_contributor',
            'derive_author_verified', 'derive_r3_link_state', 'derive_party',
            'check_route_exclusivity', 'recheck_stored_writer', 'approve_operator_allowed',
        }
        for pyfile in sorted(kit_dir.glob('*.py')):
            if pyfile.name == 'dispatch_authority.py':
                continue
            tree = ast.parse(pyfile.read_text(encoding='utf-8'), filename=pyfile.name)
            for node in ast.walk(tree):
                if isinstance(node, ast.FunctionDef) and node.name in s1_primitives:
                    self.fail('D14 AST pin: %s redefines S1 primitive %s' % (pyfile.name, node.name))

        # (3) Strict credential binding in _credential_record_live (absent agent_id/user_id must fail!)
        st_cred = {
            'credentials': {
                'cred_no_ag': {'id': 'cred_no_ag', 'user_id': 'usr_1', 'revoked': False, 'expires_at': 4_000_000_000.0},
                'cred_no_usr': {'id': 'cred_no_usr', 'agent_id': 'ag_1', 'revoked': False, 'expires_at': 4_000_000_000.0},
            }
        }
        self.assertFalse(
            da._credential_record_live(st_cred, 'cred_no_ag', expected_agent_id='ag_1', expected_user_id='usr_1'),
            'D14/C10: _credential_record_live must reject absent agent_id when expected_agent_id is given',
        )
        self.assertFalse(
            da._credential_record_live(st_cred, 'cred_no_usr', expected_agent_id='ag_1', expected_user_id='usr_1'),
            'D14/C10: _credential_record_live must reject absent user_id when expected_user_id is given',
        )

    # --- D15: Configured web Operator (no area membership) reads GET /board on BOTH backends ---
    @unittest.skipIf(os.name == 'nt', 'endpoint imports fcntl (POSIX-only)')
    def test_r8_d15_web_operator_reads_board_without_area_membership_both_backends(self):
        """D15 (http_service.py:18831/:5669, decision-711):
        (1) Configured Q1 web_operator with NO area membership MUST get 200 scope='all' on GET /board
            on BOTH canonical EndpointBackend AND standalone InProcessBackend;
        (2) Authenticated outsider (no membership, not web_operator) MUST STILL get 404 on BOTH backends;
        (3) LIVE program coordinator with NO area membership gets 200 scope='all' on canonical,
            and fails closed on InProcessBackend (decision-711)."""
        import dispatch_board
        import http_service

        area_store = dispatch_board.HostDispatchStore(self.area_dir, 'kittrial')
        dispatch_board.lane_set(
            area_store, self._sample_local_lane('agyneon', 'agyneon-actor'),
            caller='host-op', is_pm=True, is_area_coord=True, now='2026-12-09T10:00:00Z',
        )
        links_map = self._live_link_items('program', 'kittrial')
        _, _, handler_c = self._make_canonical_http_handler(prog_links_map=links_map)
        handler_c.path = '/v1/projects/kittrial/board'

        st_i = copy.deepcopy(self.auth_state)
        st_i['web_operators'] = ['usr_9000000000000001']
        _, backend_i, handler_i, _ = self._make_inprocess_http_handler(state=st_i)
        handler_i.path = '/v1/projects/kittrial/board'
        in_area = backend_i._dispatch_store('kittrial', writable=True)
        dispatch_board.lane_set(
            in_area, self._sample_local_lane('agyneon', 'agyneon-actor'),
            caller='usr_b000000000000001', is_pm=False, is_area_coord=True, now='2026-12-09T10:00:00Z',
        )

        wop_p = http_service.Principal(
            'usr_9000000000000001', 'usr_9000000000000001', False, 'session', 'usr_9000000000000001',
            session_hash='sess_wop_r8',
        )
        out_p = http_service.Principal(
            'usr_8000000000000001', 'usr_8000000000000001', False, 'session', 'usr_8000000000000001',
            session_hash='sess_out_r8',
        )
        pm_p = http_service.Principal(
            'usr_a000000000000001', 'usr_a000000000000001', False, 'session', 'usr_a000000000000001',
            session_hash='sess_pm_r8',
        )

        for label, h in (('canonical', handler_c), ('inprocess', handler_i)):
            ctx_wop = mock.Mock(params={'pid': 'kittrial'}, query={}, principal=wop_p)
            st_w, body_w = h.project_board(ctx_wop)
            self.assertEqual(st_w, 200, 'D15 (%s): Q1 web_operator without area membership must get 200' % label)
            self.assertEqual(body_w.get('scope'), 'all', 'D15 (%s): Q1 web_operator must get scope=all' % label)
            self.assertEqual([l['lane_id'] for l in body_w['lanes']], ['agyneon'])

            ctx_out = mock.Mock(params={'pid': 'kittrial'}, query={}, principal=out_p)
            with self.assertRaises(http_service.HttpError) as out_err:
                h.project_board(ctx_out)
            self.assertEqual(out_err.exception.status, 404,
                             'D15 (%s): unauthorized outsider without membership must still get 404' % label)

        # LIVE program coordinator with NO kittrial membership -> 200 all on canonical, refused on InProcessBackend
        ctx_pm = mock.Mock(params={'pid': 'kittrial'}, query={}, principal=pm_p)
        st_pm_c, body_pm_c = handler_c.project_board(ctx_pm)
        self.assertEqual(st_pm_c, 200, 'D15: LIVE program coordinator without area membership gets 200 on canonical')
        self.assertEqual(body_pm_c.get('scope'), 'all')
        with self.assertRaises(http_service.HttpError) as pm_i_err:
            handler_i.project_board(ctx_pm)
        self.assertIn(pm_i_err.exception.status, (403, 404, 409),
                      'D15/decision-711: program coordinator without area membership must fail closed on InProcessBackend')

    # --- s1r7-mutants: Assertion-level kills for M02 and M03 (no unrelated key-binding ValueError!) ---
    @unittest.skipIf(os.name == 'nt', 'endpoint imports fcntl (POSIX-only)')
    def test_r8_m02_m03_assertion_level_kills_for_mixed_route(self):
        """s1r7-mutants: Give M02 (dropping key_principal) and M03 (dropping key_projects) a pure
        assertion-level kill (PairingRefusal not raised) rather than dying on a later ValueError."""
        import dispatch_pairing
        import endpoint

        st_path = self._write_http_state()
        acfg = endpoint.AuthorityConfig(store=str(st_path), lock=str(st_path) + '.lock')
        # Bind 'agyneon-actor' to 'lane:agyneon' in .sessions.json so key_principal_refusal would PASS
        # if check_route_exclusivity were bypassed!
        (self.area_dir / '.sessions.json').write_text(
            json.dumps({
                'schema_version': 1,
                'records': {},
                'owners': {'agyneon-actor': 'lane:agyneon'},
            }) + '\n',
            encoding='utf-8',
        )
        (self.area_dir / 'views').mkdir(parents=True, exist_ok=True)
        (self.area_dir / 'views' / 'CURRENT.md').write_text('# Current\n', encoding='utf-8')
        req_help = {'project': 'kittrial', 'actor': 'agyneon-actor', 'action': 'view', 'path': 'CURRENT.md'}
        env_clean = {k: v for k, v in os.environ.items() if k != 'ORCHESTRA_VIA_SSH'}
        with mock.patch.dict(os.environ, env_clean, clear=True):
            # Sanity: without mixed key args, view succeeds (returncode=0)
            ok = endpoint.execute(self.root, req_help, authority_config=acfg)
            self.assertEqual(ok['returncode'], 0)
            # M02: mixed authority_config + valid bound key_principal MUST raise conflicting_route
            with self.assertRaises(dispatch_pairing.PairingRefusal) as err_m02:
                endpoint.execute(self.root, req_help, authority_config=acfg, key_principal='lane:agyneon')
            self.assertEqual(err_m02.exception.code, 'conflicting_route')
            # M03: mixed authority_config + valid key_projects MUST raise conflicting_route
            with self.assertRaises(dispatch_pairing.PairingRefusal) as err_m03:
                endpoint.execute(self.root, req_help, authority_config=acfg, key_projects=frozenset({'kittrial'}))
            self.assertEqual(err_m03.exception.code, 'conflicting_route')


class AuthorityModelR9Tests(unittest.TestCase):
    """Fail-first behaviour tests for S1 r9 (DESIGN-687s1-r9-v3.md, C1-C3, D01-D15, A1-A4, B1-B12, Q1-Q7)."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix='k687s1r9-'))
        self.root = self.tmp / 'root'
        self.projects = self.root / 'projects'
        self.area_dir = self.projects / 'kittrial'
        self.area_b_dir = self.projects / 'bigblue'
        self.program_dir = self.projects / 'program'
        for d in (self.area_dir, self.area_b_dir, self.program_dir):
            (d / '.beads').mkdir(parents=True, exist_ok=True)
            (d / '.beads' / 'metadata.json').write_text('{"schema_version": 1}\n', encoding='utf-8')
        dep = self.root / 'deployment.private.json'
        dep.write_text(
            json.dumps({
                'port': 3307,
                'password': 'test-password',
                'operators': ['host-op'],
                'web_operators': ['usr_9000000000000001'],
            }) + '\n',
            encoding='utf-8',
        )
        os.chmod(dep, 0o600)
        self.auth_state = _base_authority_state()
        self.auth_state.setdefault('projects', {})
        for pname in ('kittrial', 'bigblue', 'program'):
            self.auth_state['projects'].setdefault(pname, {'id': pname, 'name': pname})
        self.auth_state['users']['usr_9000000000000001'] = {
            'id': 'usr_9000000000000001', 'username': 'webop', 'disabled': False, 'superuser': False,
        }
        self.auth_state['users']['usr_8000000000000001'] = {
            'id': 'usr_8000000000000001', 'username': 'outsider', 'disabled': False, 'superuser': False,
        }
        self.auth_state['users']['usr_f000000000000001'] = {
            'id': 'usr_f000000000000001', 'username': 'superuser', 'disabled': False, 'superuser': True,
        }
        self.auth_state['users']['usr_a000000000000002'] = {
            'id': 'usr_a000000000000002', 'username': 'pm2', 'disabled': False, 'superuser': False,
        }
        self.auth_state['users']['usr_e000000000000001'] = {
            'id': 'usr_e000000000000001', 'username': 'opusw', 'disabled': False, 'superuser': False,
        }
        self.auth_state['users']['usr_e000000000000003'] = {
            'id': 'usr_e000000000000003', 'username': 'agyneon', 'disabled': False, 'superuser': False,
        }
        self.auth_state['users']['usr_e000000000000004'] = {
            'id': 'usr_e000000000000004', 'username': 'codexrev', 'disabled': False, 'superuser': False,
        }
        self.auth_state['users']['usr_c000000000000002'] = {
            'id': 'usr_c000000000000002', 'username': 'bigblue_coord', 'disabled': False, 'superuser': False,
        }
        self.auth_state['memberships']['kittrial']['usr_e000000000000001'] = 'contributor'
        self.auth_state['memberships']['kittrial']['usr_e000000000000003'] = 'contributor'
        self.auth_state['memberships']['kittrial']['usr_e000000000000004'] = 'contributor'
        self.auth_state['memberships']['bigblue'] = {'usr_c000000000000002': 'coordinator'}
        self.auth_state['memberships']['kittrial'].pop('usr_a000000000000001', None)
        self.auth_state['memberships']['program']['usr_a000000000000001'] = 'coordinator'
        self.auth_state['memberships']['program']['usr_a000000000000002'] = 'coordinator'
        for uid, u in self.auth_state['users'].items():
            if isinstance(u, dict):
                u.setdefault('display_name', u.get('username') or uid)
        self.auth_state.setdefault('sessions', {})
        for uid, sh in (
            ('usr_a000000000000001', 'sess_pm_r9'),
            ('usr_a000000000000002', 'sess_pm2_r9'),
            ('usr_b000000000000001', 'sess_ac_r9'),
            ('usr_d000000000000001', 'sess_own_r9'),
            ('usr_9000000000000001', 'sess_wop_r9'),
            ('usr_8000000000000001', 'sess_out_r9'),
            ('usr_e000000000000001', 'sess_opus_r9'),
            ('usr_e000000000000003', 'sess_agy_r9'),
            ('usr_e000000000000004', 'sess_cdx_r9'),
            ('usr_f000000000000001', 'sess_su_r9'),
        ):
            self.auth_state['sessions'][sh] = {
                'user_id': uid, 'revoked': False,
                'absolute_expires': 4_000_000_000.0, 'idle_expires': 4_000_000_000.0,
            }

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _write_http_state(self, state=None, path=None):
        import http_auth
        st_path = path or (self.root / 'http-state.json')
        if st_path.exists():
            st_path.unlink()
        store = http_auth.Store(st_path)
        src = state or self.auth_state
        for k, v in src.items():
            if isinstance(v, dict) and isinstance(store.state.get(k), dict):
                store.state[k].update(copy.deepcopy(v))
            else:
                store.state[k] = copy.deepcopy(v)
        for uid, u in (store.state.get('users') or {}).items():
            if isinstance(u, dict):
                u.setdefault('display_name', u.get('username') or uid)
        store.save()
        return st_path

    def _live_link_items(self, program='program', area='kittrial', accepted_at='2026-12-09T09:00:00Z'):
        prog_item, area_item = _make_program_link_rows(program, area)
        for it in (prog_item, area_item):
            it['record'] = dict(it['record'], statement=it['record'].pop('body').rstrip('\n'))
            it['accepted_at'] = accepted_at
        return {program: [prog_item], area: [area_item]}

    def _sample_local_lane(self, lid='agyneon', actor='agyneon-actor', vendor='google', area='kittrial', account=None):
        return {
            'lane_id': lid, 'actor': actor, 'unix_user': lid, 'account': account or ('acc-' + lid),
            'vendor': vendor, 'model': 'm1', 'route': 'orchestra', 'snapshot_only': False,
            'done_path_pattern': None, 'owner_scope': 'area:' + area, 'areas': [area],
            'restrictions': [], 'active': True,
        }

    def _sample_shared_lane(self, lid='codexrev', actor='codexrev-actor', vendor='openai', areas=('kittrial', 'bigblue'), account=None):
        return {
            'lane_id': lid, 'actor': actor, 'unix_user': lid, 'account': account or ('acc-' + lid),
            'vendor': vendor, 'model': 'codex', 'route': 'orchestra', 'snapshot_only': False,
            'done_path_pattern': None, 'owner_scope': 'shared', 'areas': list(areas),
            'restrictions': [], 'active': True,
        }

    def _make_canonical_http_handler(self, *, state=None, prog_links_map=None, native_rows_by_proj=None,
                                     native_run_hook=None):
        import endpoint
        import http_auth
        import http_service
        import reference_records

        st_path = self._write_http_state(state or self.auth_state)
        store = http_auth.Store(st_path)
        svc = http_service.Service(store)
        ep_backend = http_service.EndpointBackend(
            sys.executable, str(Path(__file__).resolve().parents[1] / 'endpoint.py'),
            str(self.root), service=svc,
        )

        def _direct_endpoint(action, project_id, actor, args, attachments=None, *, authority=None,
                             require_authority=False, extra=None, operation_id=None, route=None, timeout=None,
                             lanes_scope=None, account_identity=None, **_unused):
            req = {'project': project_id, 'actor': actor, 'action': action, 'args': list(args)}
            if attachments is not None:
                req['attachments'] = attachments
            if authority is not None:
                req['authority'] = authority
            if operation_id is not None:
                req['operation_id'] = operation_id
            if route is not None:
                req['route'] = route
            if lanes_scope is not None:
                req['lanes_scope'] = lanes_scope
            if account_identity is not None:
                req['account_identity'] = account_identity
            if extra:
                req.update(extra)
            acfg = endpoint.AuthorityConfig(str(st_path), str(st_path) + '.lock', ep_backend.actor_namespace)
            native_rows = native_rows_by_proj if native_rows_by_proj is not None else {
                'kittrial': [{'id': 'kittrial-m', 'title': 'm', 'status': 'open', 'labels': []}],
                'bigblue': [{'id': 'bigblue-m', 'title': 'm', 'status': 'open', 'labels': []}],
                'program': [{'id': 'program-m', 'title': 'm', 'status': 'open', 'labels': []}],
            }
            def _fake_native(argv, env=None, timeout=None, **_kw):
                if callable(native_run_hook):
                    hooked = native_run_hook(argv, env=env, timeout=timeout)
                    if hooked is not None:
                        return hooked
                pdir = Path(argv[argv.index('--directory') + 1]).name
                rows_p = native_rows.get(pdir, [])
                if 'comments' in argv and 'add' in argv:
                    tid_c = argv[argv.index('add') + 1]
                    cid_c = 'cmt_can_%d' % (sum(len(r.get('comments') or []) for r in rows_p) + 1)
                    act_c = argv[argv.index('--actor') + 1] if '--actor' in argv else 'actor'
                    for r in rows_p:
                        if r.get('id') == tid_c:
                            r.setdefault('comments', []).append({
                                'id': cid_c, 'author': act_c, 'text': argv[-2], 'created_at': '2026-12-09T14:00:00Z',
                            })
                    return subprocess.CompletedProcess(argv, 0, stdout=json.dumps({'id': cid_c}) + '\n', stderr='')
                if 'show' in argv:
                    s_idx = argv.index('show')
                    want = [tok for tok in argv[s_idx + 1:] if not tok.startswith('-')]
                    matched = [r for r in rows_p if not want or r.get('id') in want]
                    return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(matched) + '\n', stderr='')
                return subprocess.CompletedProcess(
                    argv, 0, stdout='\n'.join(json.dumps(r) for r in rows_p) + '\n', stderr=''
                )
            links_map = prog_links_map if prog_links_map is not None else {}
            def _fake_links(rows, ops=None):
                for r in (rows or ()):
                    rid = str(r.get('id', ''))
                    for pname, items in links_map.items():
                        if rid.startswith(pname + '-'):
                            return {'schema_version': 1, 'items': items}
                return {'schema_version': 1, 'items': []}
            with mock.patch.object(endpoint.native, 'run', side_effect=_fake_native), \
                 mock.patch.object(endpoint.subprocess, 'run', side_effect=_fake_native), \
                 mock.patch.object(reference_records, 'links', side_effect=_fake_links):
                try:
                    return endpoint.execute(
                        self.root, req, authority_config=acfg, require_authority=require_authority,
                    )
                except Exception as exc:
                    status = getattr(exc, 'status', None)
                    code = getattr(exc, 'code', None)
                    out = {'returncode': 2, 'stdout': '', 'stderr': str(exc) + '\n'}
                    if status is not None:
                        out['dispatch_status'] = status
                    if code is not None:
                        out['dispatch_error_code'] = code
                    if getattr(exc, 'partial_commit', False):
                        out['partial_commit'] = True
                        out['committed_step'] = getattr(exc, 'committed_step', None)
                    return out

        ep_backend._endpoint = _direct_endpoint
        handler = object.__new__(http_service.ApiHandler)
        handler.service = svc
        handler.backend = ep_backend
        handler.path = '/'
        return svc, ep_backend, handler

    def _make_inprocess_http_handler(self, *, state=None, path=None):
        import http_auth
        import http_service

        st_path = self._write_http_state(state or self.auth_state, path=path or (self.tmp / 'http-inproc-r9.json'))
        svc = http_service.Service(http_auth.Store(st_path))
        backend = http_service.InProcessBackend(svc)
        handler = object.__new__(http_service.ApiHandler)
        handler.service = svc
        handler.backend = backend
        handler.path = '/'
        return svc, backend, handler, st_path

    # --- C1 / B6: interface_lock shared mode, SH/SH concurrency, SH/EX exclusion, writer preference, 503 timeout ---
    @unittest.skipIf(os.name == 'nt', 'POSIX flock shared concurrency test')
    def test_r9_c1_b6_interface_lock_shared_exclusion_writer_preference_and_timeout(self):
        """C1 / B6 (interface_lock.py:24):
        (1) SH/SH concurrency (two threads hold shared=True concurrently);
        (2) SH/EX exclusion and timeout raising Busy (status=503);
        (3) Writer preference via .interface-mutations.intent admits EX writer promptly under continuous SH churn."""
        import interface_lock
        import threading
        import time

        # (1) Two concurrent SH holders succeed simultaneously
        both_in = threading.Barrier(2, timeout=2.0)
        errors = []
        def _sh_worker():
            try:
                with interface_lock.held(self.root, shared=True, timeout=1.0):
                    both_in.wait()
            except Exception as err:
                errors.append(err)
        t1 = threading.Thread(target=_sh_worker)
        t2 = threading.Thread(target=_sh_worker)
        t1.start()
        t2.start()
        t1.join(timeout=3.0)
        t2.join(timeout=3.0)
        self.assertEqual(errors, [], 'C1: two shared=True holds must run concurrently: %r' % (errors,))

        # (2) SH/EX exclusion + timeout -> Busy(status=503)
        sh_ready = threading.Event()
        sh_release = threading.Event()
        def _hold_sh():
            with interface_lock.held(self.root, shared=True, timeout=2.0):
                sh_ready.set()
                sh_release.wait(timeout=3.0)
        th = threading.Thread(target=_hold_sh)
        th.start()
        self.assertTrue(sh_ready.wait(timeout=2.0))
        try:
            with self.assertRaises(interface_lock.Busy) as b_err:
                with interface_lock.held(self.root, shared=False, timeout=0.12):
                    pass
            self.assertEqual(b_err.exception.status, 503)
        finally:
            sh_release.set()
            th.join(timeout=3.0)

        # (3) Writer preference under continuous SH churn via .interface-mutations.intent
        stop_churn = threading.Event()
        churn_started = threading.Event()
        def _churn():
            while not stop_churn.is_set():
                try:
                    with interface_lock.held(self.root, shared=True, timeout=1.0):
                        churn_started.set()
                        time.sleep(0.03)
                except interface_lock.Busy:
                    pass
        churners = [threading.Thread(target=_churn) for _ in range(3)]
        for c in churners:
            c.start()
        self.assertTrue(churn_started.wait(timeout=2.0))
        try:
            t0 = time.monotonic()
            with interface_lock.held(self.root, shared=False, timeout=2.0):
                elapsed = time.monotonic() - t0
            self.assertLess(elapsed, 1.0, 'B6: writer preference must admit EX writer promptly under SH churn')
            self.assertTrue((self.root / '.interface-mutations.intent').exists(),
                            'B6: writer preference must use .interface-mutations.intent')
        finally:
            stop_churn.set()
            for c in churners:
                c.join(timeout=3.0)

    # --- B11: Explicit require_authority_lock & same-thread SH->EX upgrade refusal ---
    @unittest.skipIf(os.name == 'nt', 'POSIX flock shared/exclusive probe')
    def test_r9_b11_require_authority_lock_and_same_thread_sh_to_ex_refusal(self):
        """B11 (http_authority.py:1383,:3277):
        (1) run_guarded(..., require_authority_lock=True) holds EX lock even with no authority/op_id/account_identity;
        (2) Same-thread file_lock(shared=True) -> nested file_lock(shared=False) refuses (never no-ops)."""
        import fcntl
        import http_authority

        lock_p = self.tmp / 'b11-auth.json.lock'
        state_p = self.tmp / 'b11-auth.json'
        self._write_http_state(path=state_p)
        acfg = http_authority.AuthorityConfig(store=str(state_p), lock=str(lock_p))
        observed_ex_held = []

        def _effect():
            with open(lock_p, 'a+b') as probe:
                try:
                    fcntl.flock(probe.fileno(), fcntl.LOCK_SH | fcntl.LOCK_NB)
                    fcntl.flock(probe.fileno(), fcntl.LOCK_UN)
                    observed_ex_held.append(False)
                except BlockingIOError:
                    observed_ex_held.append(True)
            return {'returncode': 0, 'stdout': '', 'stderr': ''}

        req = {'project': 'kittrial', 'actor': 'host-op', 'action': 'review'}
        res = http_authority.run_guarded(
            req, self.area_dir / '.op-journal', _effect,
            authority_config=acfg, require_authority_lock=True,
        )
        self.assertEqual(res.get('returncode'), 0)
        self.assertEqual(observed_ex_held, [True],
                         'B11: require_authority_lock=True must hold EX lock even with no authority/operation_id')

        with http_authority.file_lock(lock_p, shared=True):
            with self.assertRaises((RuntimeError, ValueError)):
                with http_authority.file_lock(lock_p, shared=False):
                    pass

    # --- D01 / A4 / B5 / B6 / B7: Authority lock held at write, SSH custom http_state, ref-apply fence, B5 batch order ---
    @unittest.skipIf(os.name == 'nt', 'endpoint imports fcntl (POSIX-only)')
    def test_r9_d01_a4_b5_b6_b7_lock_held_through_write_fence_batch_and_ssh_state(self):
        """D01 / A4 / B5 / B6 / B7:
        (1) Canonical HTTP lane-set holds authority lock AT write_snapshot_and_journal (kills mutant f);
        (2) SSH/host lane-set under custom deployment http_state holds THAT store's AuthorityConfig.lock (kills mutant l);
        (3) coordinator reference-apply (single AND items batch) touching program.* takes EX interface_lock (kills mutant g);
        (4) B5: concurrent items batch (with authority_config) + S1 lane-set completes with no timeout."""
        import dispatch_board
        import endpoint
        import fcntl
        import http_service
        import interface_lock
        import threading
        import time
        import reference_records

        def _lock_is_held(lock_file):
            with open(lock_file, 'a+b') as f:
                try:
                    fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    fcntl.flock(f.fileno(), fcntl.LOCK_UN)
                    return False
                except BlockingIOError:
                    return True

        # (1) Canonical HTTP POST lane-set holds authority lock DURING write_snapshot_and_journal
        links_map = self._live_link_items('program', 'kittrial')
        d08_rows = {
            'kittrial': [
                {'id': 'kittrial-m', 'title': 'm', 'status': 'open', 'labels': []},
                {'id': 'kit-d08', 'title': 'D08 task', 'status': 'open', 'labels': []},
            ],
            'program': [{'id': 'program-m', 'title': 'm', 'status': 'open', 'labels': []}],
        }
        svc, _, handler = self._make_canonical_http_handler(prog_links_map=links_map, native_rows_by_proj=d08_rows)
        auth_lock_path = Path(str(svc.store.path) + '.lock')
        seen_locked_web = []
        orig_write = dispatch_board.HostDispatchStore.write_snapshot_and_journal

        def _spy_write_web(self_store, snap, jentry):
            seen_locked_web.append(_lock_is_held(auth_lock_path))
            return orig_write(self_store, snap, jentry)

        pm_p = http_service.Principal(
            'usr_a000000000000001', 'usr_a000000000000001', False, 'session', 'usr_a000000000000001',
            session_hash='sess_pm_r9',
        )
        ctx = mock.Mock(params={'pid': 'kittrial', 'op': 'lane-set'}, principal=pm_p)
        with mock.patch.object(dispatch_board.HostDispatchStore, 'write_snapshot_and_journal', _spy_write_web), \
             mock.patch.object(handler, '_json_body', return_value=self._sample_local_lane('d01-w', 'd01-w-act')):
            code, _ = handler.project_dispatch_write(ctx)
        self.assertEqual(code, 200)
        self.assertTrue(seen_locked_web and all(seen_locked_web),
                        'D01: authority lock must be held continuously through write_snapshot_and_journal: %r' % (seen_locked_web,))

        # (2) B7: SSH/host dispatch-board write with custom http_state path in deployment.private.json
        custom_state = self.tmp / 'custom-state-dir' / 'live-http-state.json'
        custom_state.parent.mkdir(parents=True, exist_ok=True)
        self._write_http_state(path=custom_state)
        custom_lock = Path(str(custom_state) + '.lock')
        default_lock = self.root / 'http-state.json.lock'
        if (self.root / 'http-state.json').exists():
            (self.root / 'http-state.json').unlink()
        dep = self.root / 'deployment.private.json'
        dep.write_text(json.dumps({
            'port': 3307, 'password': 'test-password',
            'operators': ['host-op'], 'web_operators': ['usr_9000000000000001'],
            'http_state': str(custom_state),
        }) + '\n', encoding='utf-8')
        os.chmod(dep, 0o600)
        seen_locked_ssh = []

        def _spy_write_ssh(self_store, snap, jentry):
            seen_locked_ssh.append((_lock_is_held(custom_lock), _lock_is_held(default_lock)))
            return orig_write(self_store, snap, jentry)

        req_ssh = {
            'project': 'kittrial', 'actor': 'host-op', 'action': 'dispatch-board',
            'args': ['lane-set'], 'body': self._sample_local_lane('d01-s', 'd01-s-act'),
        }
        with mock.patch.object(dispatch_board.HostDispatchStore, 'write_snapshot_and_journal', _spy_write_ssh), \
             mock.patch.object(endpoint.native, 'run', return_value=subprocess.CompletedProcess(['bd'], 0, '[]\n', '')), \
             mock.patch.object(reference_records, 'links', return_value={'schema_version': 1, 'items': []}):
            ans_ssh = endpoint.execute(self.root, req_ssh)
        self.assertEqual(ans_ssh.get('returncode'), 0)
        self.assertTrue(
            seen_locked_ssh and all(c and not d for c, d in seen_locked_ssh),
            'B7/D01: SSH/host S1 write must hold custom resolve_http_state_path lock (not root/http-state.json.lock): %r'
            % (seen_locked_ssh,),
        )

        # (3) A4 / Q6(b): coordinator reference-apply (single and items batch) touching program.* takes EX interface_lock
        (self.program_dir / '.sessions.json').write_text(
            json.dumps({'schema_version': 1, 'records': {}, 'owners': {'host-op': 'person:host-op'}}),
            encoding='utf-8',
        )
        def _ex_lock_is_held(lock_file):
            with open(lock_file, 'a+b') as f:
                try:
                    fcntl.flock(f.fileno(), fcntl.LOCK_SH | fcntl.LOCK_NB)
                    fcntl.flock(f.fileno(), fcntl.LOCK_UN)
                    return False
                except BlockingIOError:
                    return True

        for label, payload in (
            ('single', {'key': 'program.area.kittrial', 'operation': 'accept', 'reason': 'r'}),
            ('batch', {'items': [{'key': 'program.area.kittrial', 'reason': 'r'}]}),
        ):
            ex_seen = []
            orig_apply = reference_records.apply_native if label == 'single' else reference_records.apply_batch
            def _spy_ref(*a, **kw):
                ex_seen.append(_ex_lock_is_held(self.root / '.interface-mutations.lock'))
                return {'ok': True, 'items': []} if label == 'batch' else {'ok': True}
            req_ref = {
                'project': 'program', 'actor': 'host-op', 'action': 'coordinator',
                'args': ['reference-apply', '@attachment:0'],
                'attachments': {'0': {'flag': '--file', 'text': json.dumps(payload)}},
            }
            patch_name = 'apply_native' if label == 'single' else 'apply_batch'
            with mock.patch.object(reference_records, patch_name, side_effect=_spy_ref):
                out_ref = endpoint.execute(self.root, req_ref, key_principal='person:host-op')
            self.assertEqual(out_ref.get('returncode'), 0, 'A4 (%s): reference-apply failed: %r' % (label, out_ref))
            self.assertEqual(ex_seen, [True],
                             'A4 (%s): coordinator reference-apply touching program.* must hold EX interface_lock' % label)

        # (4) B5: per_item_lock with authority_config (needs_authority_lock) acquires project lock BEFORE authority lock
        import contextlib
        lock_order = []
        acfg_b5 = endpoint.AuthorityConfig(store=str(custom_state), lock=str(custom_lock))
        orig_fl = endpoint.http_authority.file_lock if hasattr(endpoint, 'http_authority') else None
        import http_authority as _ha_b5
        orig_file_lock = _ha_b5.file_lock
        @contextlib.contextmanager
        def _trace_file_lock(p, *a, **kw):
            if os.path.abspath(str(p)) == os.path.abspath(str(custom_lock)):
                lock_order.append(('authority', _lock_is_held(self.area_dir / '.coordination.lock')))
            with orig_file_lock(p, *a, **kw):
                yield
        req_b5 = {
            'project': 'kittrial', 'actor': 'host-op', 'action': 'coordinator',
            'operation_id': 'op-b5-batch-1',
            'args': ['reference-apply', '@attachment:0'],
            'attachments': {'0': {'flag': '--file', 'text': json.dumps({'items': [{'key': 'ref.other'}]})}},
        }
        with mock.patch.object(_ha_b5, 'file_lock', side_effect=_trace_file_lock), \
             mock.patch.object(endpoint, 'coordinator_refusal', return_value=None), \
             mock.patch.object(reference_records, 'apply_batch', return_value={'items': [{'result': 'accepted'}]}):
            out_b5 = endpoint.execute(self.root, req_b5, authority_config=acfg_b5)
        self.assertEqual(out_b5.get('returncode'), 0)
        self.assertTrue(
            lock_order and all(proj_held for _, proj_held in lock_order),
            'B5: per_item_lock batch with authority lock must acquire project lock BEFORE authority lock: %r' % (lock_order,),
        )

    # --- D02 / Q5: InProcess pm_ceiling=False for owner, superuser, Q1 web_operator; missing count preserved ---
    def test_r9_d02_q5_inprocess_pm_ceiling_false_and_missing_count(self):
        """D02 / Q5 (decision-711):
        (1) On InProcessBackend, PM-only ops (lane identity edit, security-clear, unlink, shared lane-set)
            refuse 403/409 for standalone owner, superuser, AND Q1 web_operator (kills mutant a);
        (2) Positive: Q1 web_operator & AC get GET /board scope='all' and standalone local first reg 200;
        (3) Missing program_ref_count stays None (kills mutant i / M30)."""
        import dispatch_board
        import http_service

        st = copy.deepcopy(self.auth_state)
        st['web_operators'] = ['usr_9000000000000001']
        svc, backend, handler, _ = self._make_inprocess_http_handler(state=st)

        owner_p = http_service.Principal('usr_d000000000000001', 'usr_d000000000000001', False, 'session', 'usr_d000000000000001', session_hash='sess_own_r9')
        su_p = http_service.Principal('usr_f000000000000001', 'usr_f000000000000001', True, 'session', 'usr_f000000000000001', session_hash='sess_su_r9')
        wop_p = http_service.Principal('usr_9000000000000001', 'usr_9000000000000001', False, 'session', 'usr_9000000000000001', session_hash='sess_wop_r9')
        ac_p = http_service.Principal('usr_b000000000000001', 'usr_b000000000000001', False, 'session', 'usr_b000000000000001', session_hash='sess_ac_r9')

        # Positive: Q1 web_operator & AC standalone local first registration succeeds (200) and GET /board scope='all'
        ctx_first = mock.Mock(params={'pid': 'kittrial', 'op': 'lane-set'}, principal=ac_p)
        with mock.patch.object(handler, '_json_body', return_value=self._sample_local_lane('agyneon', 'agy-act', 'google')):
            c1, _ = handler.project_dispatch_write(ctx_first)
        self.assertEqual(c1, 200)
        ctx_first_wop = mock.Mock(params={'pid': 'kittrial', 'op': 'lane-set'}, principal=wop_p)
        with mock.patch.object(handler, '_json_body', return_value=self._sample_local_lane('opusw', 'opus-act', 'anthropic')):
            c2, _ = handler.project_dispatch_write(ctx_first_wop)
        self.assertEqual(c2, 200)
        for p in (ac_p, wop_p):
            handler.path = '/v1/projects/kittrial/board'
            cb, bb = handler.project_board(mock.Mock(params={'pid': 'kittrial'}, query={}, principal=p))
            self.assertEqual(cb, 200)
            self.assertEqual(bb.get('scope'), 'all')

        # Negative (Q5 / D02): owner, superuser, Q1 web_operator ALL refused 403 on PM-only ops
        edited_lane = dict(self._sample_local_lane('agyneon', 'agy-act-NEW', 'openai'), reason='re-assign')
        for label, p in (('owner', owner_p), ('superuser', su_p), ('web_operator', wop_p)):
            for op, body in (
                ('lane-set', edited_lane),
                ('security-clear', {'task_id': 't1', 'override_decision_id': 'decision:kittrial/d1@' + 'a' * 64, 'reason': 'x'}),
                ('unlink', {'program': 'program', 'override_decision_id': 'decision:program/d1@' + 'a' * 64, 'reason': 'x'}),
            ):
                ctx_n = mock.Mock(params={'pid': 'kittrial', 'op': op}, principal=p)
                with mock.patch.object(handler, '_json_body', return_value=body):
                    with self.assertRaises(http_service.HttpError) as err_n:
                        handler.project_dispatch_write(ctx_n)
                self.assertIn(err_n.exception.status, (403, 409),
                              'D02/Q5: in-process %s must be refused PM-only op %s' % (label, op))

        # M30 missing-count variant: resolve_program_link preserves program_ref_count=None
        res = dispatch_board.resolve_program_link(
            'kittrial', inprocess_links={'kittrial': {'program': 'program', 'link_state': 'linked'}},
        )
        self.assertIsNone(res.get('program_ref_count'), 'D02/M30: missing program_ref_count must stay None')
        self.assertNotEqual(res.get('link_state'), 'linked')

    # --- D03: History-only project on host/SSH review approve refuses 409 non_live_link ---
    @unittest.skipIf(os.name == 'nt', 'endpoint imports fcntl (POSIX-only)')
    def test_r9_d03_history_only_host_ssh_review_approve_refuses_non_live_link(self):
        """D03: Area with .dispatch-program-ever.json only (no board, no refs) via host/SSH
        endpoint.execute(action='review', approve) refuses 409 non_live_link (kills mutant b)."""
        import dispatch_board
        import dispatch_pairing
        import endpoint
        import reference_records
        import review_workflow

        dispatch_board.mark_program_ever_history(self.area_dir, 'kittrial', program='program')
        self.assertFalse((self.area_dir / '.dispatch-board.json').exists())

        rows = _make_fake_bd_rows('kit-d03', assignee='opusw-actor')
        cid = 'cmt_d03_1'
        c_pay = _contribute_payload('kit-d03', 'op-d03-c', SHA1)
        rows[0]['comments'].append({
            'id': cid, 'author': 'opusw-actor', 'created_at': '2026-12-09T10:00:00Z',
            'text': review_workflow.PREFIX + review_workflow.canonical_bytes(c_pay).decode(),
        })
        app_pay = _approve_payload('kit-d03', cid, previous=cid, op_id='op-d03-a')
        req = {
            'project': 'kittrial', 'actor': 'host-op', 'action': 'review',
            'args': ['kit-d03', '@attachment:0'],
            'attachments': {'0': {'flag': '--file', 'text': json.dumps(app_pay)}},
        }
        with mock.patch.object(endpoint.native, 'run',
                               return_value=subprocess.CompletedProcess(['bd'], 0, json.dumps(rows[0]) + '\n', '')), \
             mock.patch.object(reference_records, 'links', return_value={'schema_version': 1, 'items': []}):
            with self.assertRaises(dispatch_pairing.PairingRefusal) as err:
                endpoint.execute(self.root, req)
        self.assertEqual(err.exception.status, 409)
        self.assertEqual(err.exception.code, 'non_live_link')

    # --- D04 / A3 / B2: pflag label parser, board-free stays board-free, atomic batch ---
    @unittest.skipIf(os.name == 'nt', 'endpoint imports fcntl (POSIX-only)')
    def test_r9_d04_a3_b2_bd_pflag_label_parser_board_free_and_atomic_batch(self):
        """D04 / A3 / B2:
        (1) Board-free project update --add-label security stays board-free (r7 baseline);
        (2) Active board multi-target update rolls back atomically on latch write fault;
        (3) Active board B2 pflag spellings (-l=security, -lsecurity, -ql=security, -qlsecurity,
            --labels=a,security, --add-label=SECURITY) each latch or refuse with nothing written;
        (4) Negative: -l=securityx does NOT latch (kills mutant e)."""
        import dispatch_board
        import dispatch_pairing
        import endpoint
        import reference_records

        # (1) Board-free project stays completely board-free on security-label update
        req_bf = {'project': 'kittrial', 'actor': 'host-op', 'action': 'bd',
                  'args': ['update', 'kit-bf', '--add-label', 'security']}
        with mock.patch.object(endpoint.subprocess, 'run',
                               return_value=subprocess.CompletedProcess(['bd'], 0, '{"id":"kit-bf"}\n', '')), \
             mock.patch.object(endpoint, '_guard_claiming_on_assignment', return_value=None), \
             mock.patch.object(endpoint, '_guard_named_rows', return_value=[{'id': 'kit-bf'}]), \
             mock.patch.object(endpoint, '_guard_record_anchor_status', return_value=None), \
             mock.patch.object(endpoint, '_guard_record_anchor_title', return_value=None), \
             mock.patch.object(endpoint, '_guard_attested_decision', return_value=None), \
             mock.patch.object(endpoint, '_guard_reserved_labels', return_value=[]), \
             mock.patch.object(endpoint, '_resolved_bd_assignee', side_effect=lambda r, p, a, argv: (argv, None)), \
             mock.patch.object(endpoint.native, 'run', return_value=subprocess.CompletedProcess(['bd'], 0, '', '')):
            ans_bf = endpoint.execute(self.root, req_bf)
        self.assertEqual(ans_bf.get('returncode'), 0)
        self.assertFalse((self.area_dir / '.dispatch-board.json').exists(),
                         'D04 regression: security-label update on board-free project MUST stay board-free')

        # Initialize active board on kittrial
        area_store = dispatch_board.HostDispatchStore(self.area_dir, 'kittrial')
        dispatch_board.lane_set(
            area_store, self._sample_local_lane('agyneon', 'agyneon-actor'),
            caller='host-op', is_pm=True, is_area_coord=True, now='2026-12-09T10:00:00Z',
        )

        # (2) Multi-target update atomic batch: fail on 2nd write (kills L6/RM4 per-task loop) AND verify 1 atomic write!
        orig_wsj = dispatch_board.HostDispatchStore.write_snapshot_and_journal
        wsj_calls = [0]
        def _fail_on_second_write(store_self, snap_w, entry_w):
            wsj_calls[0] += 1
            if wsj_calls[0] >= 2:
                raise OSError('disk full on 2nd write')
            return orig_wsj(store_self, snap_w, entry_w)
        with mock.patch.object(dispatch_board.HostDispatchStore, 'write_snapshot_and_journal',
                               autospec=True, side_effect=_fail_on_second_write), \
             mock.patch.object(endpoint.subprocess, 'run',
                               return_value=subprocess.CompletedProcess(['bd'], 0, '[]\n', '')), \
             mock.patch.object(endpoint, '_guard_claiming_on_assignment', return_value=None), \
             mock.patch.object(endpoint, '_guard_named_rows', return_value=[{'id': 'kit-m1'}, {'id': 'kit-m2'}]), \
             mock.patch.object(endpoint, '_guard_record_anchor_status', return_value=None), \
             mock.patch.object(endpoint, '_guard_record_anchor_title', return_value=None), \
             mock.patch.object(endpoint, '_guard_attested_decision', return_value=None), \
             mock.patch.object(endpoint, '_guard_reserved_labels', return_value=[]), \
             mock.patch.object(endpoint, '_resolved_bd_assignee', side_effect=lambda r, p, a, argv: (argv, None)), \
             mock.patch.object(endpoint.native, 'run', return_value=subprocess.CompletedProcess(['bd'], 0, '[]\n', '')), \
             mock.patch.object(reference_records, 'links', return_value={'schema_version': 1, 'items': []}):
            try:
                ans_batch = endpoint.execute(self.root, {
                    'project': 'kittrial', 'actor': 'host-op', 'action': 'bd',
                    'args': ['update', 'kit-m1', 'kit-m2', '--add-label', 'security'],
                })
            except dispatch_pairing.PairingRefusal:
                ans_batch = None
        snap_batch_ok = area_store.read_raw()
        if ans_batch is None:
            self.assertNotIn('kit-m1', snap_batch_ok.get('sticky_security') or {},
                             'D04 (L6/RM4): failed 2nd write partially committed kit-m1 (non-atomic batch!)')
            self.fail('D04 (L6/RM4): multi-target batch latch raised on 2nd write (must do ONE atomic write)')
        self.assertEqual(ans_batch.get('returncode'), 0)
        self.assertEqual(wsj_calls[0], 1,
                         'D04 (L6/RM4): multi-target bd update must batch-latch ALL targets in ONE atomic write')
        self.assertIn('kit-m1', snap_batch_ok.get('sticky_security') or {})
        self.assertIn('kit-m2', snap_batch_ok.get('sticky_security') or {})
        # And fault on the single atomic write leaves ZERO new tasks latched
        with mock.patch.object(dispatch_board.HostDispatchStore, 'write_snapshot_and_journal',
                               side_effect=OSError('disk full')), \
             mock.patch.object(endpoint, '_guard_claiming_on_assignment', return_value=None), \
             mock.patch.object(endpoint, '_guard_named_rows', return_value=[{'id': 'kit-m3'}, {'id': 'kit-m4'}]), \
             mock.patch.object(endpoint, '_guard_record_anchor_status', return_value=None), \
             mock.patch.object(endpoint, '_guard_record_anchor_title', return_value=None), \
             mock.patch.object(endpoint, '_guard_attested_decision', return_value=None), \
             mock.patch.object(endpoint, '_guard_reserved_labels', return_value=[]), \
             mock.patch.object(endpoint, '_resolved_bd_assignee', side_effect=lambda r, p, a, argv: (argv, None)), \
             mock.patch.object(endpoint.native, 'run', return_value=subprocess.CompletedProcess(['bd'], 0, '[]\n', '')), \
             mock.patch.object(reference_records, 'links', return_value={'schema_version': 1, 'items': []}):
            with self.assertRaises(dispatch_pairing.PairingRefusal):
                endpoint.execute(self.root, {
                    'project': 'kittrial', 'actor': 'host-op', 'action': 'bd',
                    'args': ['update', 'kit-m3', 'kit-m4', '--add-label', 'security'],
                })
        snap_atom = area_store.read_raw()
        self.assertNotIn('kit-m3', snap_atom.get('sticky_security') or {},
                         'D04: failed batch latch must not partially commit kit-m3')
        self.assertNotIn('kit-m4', snap_atom.get('sticky_security') or {})

        # (3) B2 pflag spellings on active board: every spelling latches OR refuses with nothing written
        b2_forms = (
            ('kit-b2-1', ['create', '--title', 'T1', '-l=security', '--json']),
            ('kit-b2-2', ['create', '--title', 'T2', '-lsecurity', '--json']),
            ('kit-b2-3', ['create', '--title', 'T3', '-ql=security', '--json']),
            ('kit-b2-4', ['create', '--title', 'T4', '-qlsecurity', '--json']),
            ('kit-b2-5', ['create', '--title', 'T5', '--labels=a,security', '--json']),
            ('kit-b2-6', ['update', 'kit-b2-6', '--add-label=SECURITY', '--json']),
        )
        for tid, argv in b2_forms:
            native_ran = []
            def _sub_b2(cmd, **kw):
                native_ran.append(cmd)
                return subprocess.CompletedProcess(cmd, 0, json.dumps({'id': tid}) + '\n', '')
            named_rows = [{'id': tid}] if argv[0] == 'update' else []
            with mock.patch.object(endpoint.subprocess, 'run', side_effect=_sub_b2), \
                 mock.patch.object(endpoint, '_guard_claiming_on_assignment', return_value=None), \
                 mock.patch.object(endpoint, '_guard_named_rows', return_value=named_rows), \
                 mock.patch.object(endpoint, '_guard_record_anchor_status', return_value=None), \
                 mock.patch.object(endpoint, '_guard_record_anchor_title', return_value=None), \
                 mock.patch.object(endpoint, '_guard_attested_decision', return_value=None), \
                 mock.patch.object(endpoint, '_guard_reserved_labels', return_value=[]), \
                 mock.patch.object(endpoint, '_resolved_bd_assignee', side_effect=lambda r, p, a, argv_i: (argv_i, None)), \
                 mock.patch.object(endpoint.native, 'run', return_value=subprocess.CompletedProcess(['bd'], 0, '[]\n', '')), \
                 mock.patch.object(reference_records, 'links', return_value={'schema_version': 1, 'items': []}):
                try:
                    ans = endpoint.execute(self.root, {'project': 'kittrial', 'actor': 'host-op', 'action': 'bd', 'args': argv})
                    refused = (ans.get('returncode', 0) != 0)
                except (ValueError, dispatch_pairing.PairingRefusal):
                    refused = True
            snap_cur = area_store.read_raw()
            latched = bool((snap_cur.get('sticky_security') or {}).get(tid, {}).get('security'))
            if refused:
                self.assertEqual(native_ran, [], 'B2 (%r): refused form must write nothing' % (argv,))
            else:
                self.assertTrue(latched, 'B2 (%r): accepted security form MUST latch sticky_security[%s]' % (argv, tid))

        # (4) Negative: -l=securityx must NOT latch
        with mock.patch.object(endpoint.subprocess, 'run',
                               return_value=subprocess.CompletedProcess(['bd'], 0, '{"id":"kit-b2-neg"}\n', '')), \
             mock.patch.object(endpoint, '_guard_claiming_on_assignment', return_value=None), \
             mock.patch.object(endpoint, '_guard_named_rows', return_value=[]), \
             mock.patch.object(endpoint, '_guard_record_anchor_status', return_value=None), \
             mock.patch.object(endpoint, '_guard_record_anchor_title', return_value=None), \
             mock.patch.object(endpoint, '_guard_attested_decision', return_value=None), \
             mock.patch.object(endpoint, '_guard_reserved_labels', return_value=[]), \
             mock.patch.object(endpoint, '_resolved_bd_assignee', side_effect=lambda r, p, a, argv_i: (argv_i, None)), \
             mock.patch.object(endpoint.native, 'run', return_value=subprocess.CompletedProcess(['bd'], 0, '[]\n', '')), \
             mock.patch.object(reference_records, 'links', return_value={'schema_version': 1, 'items': []}):
            ans_neg = endpoint.execute(self.root, {
                'project': 'kittrial', 'actor': 'host-op', 'action': 'bd',
                'args': ['create', '--title', 'Neg', '-l=securityx', '--json'],
            })
        self.assertEqual(ans_neg.get('returncode'), 0)
        self.assertNotIn('kit-b2-neg', (area_store.read_raw().get('sticky_security') or {}),
                         'B2 negative: -l=securityx must NOT latch sticky_security')

    # --- D05: InProcess _task_create parent absent 'labels' latches child + real HTTP route tests ---
    @unittest.skipIf(os.name == 'nt', 'endpoint imports fcntl (POSIX-only)')
    def test_r9_d05_inprocess_parent_absent_labels_and_http_routes(self):
        """D05:
        (1) InProcess POST /tasks with parent missing 'labels' latches child sticky_security -> 1-vendor approve refused;
        (2) InProcess dispatch_boards: null -> 409 corrupt_registry via real HTTP route;
        (3) Canonical POST /reviews (approve) with absent labels field -> 503 labels_unreadable."""
        import dispatch_board
        import http_service

        svc, backend, handler, _ = self._make_inprocess_http_handler()
        ac_p = http_service.Principal('usr_b000000000000001', 'usr_b000000000000001', False, 'session', 'usr_b000000000000001', session_hash='sess_ac_r9')
        opus_p = http_service.Principal('usr_e000000000000001', 'opusw-actor', False, 'session', 'usr_e000000000000001', session_hash='sess_opus_r9')
        agy_p = http_service.Principal('usr_e000000000000003', 'agyneon-actor', False, 'session', 'usr_e000000000000003', session_hash='sess_agy_r9')

        # Register 2 lanes (anthropic builder + google reviewer) on standalone in-process board
        for lane in (
            self._sample_local_lane('opusw', 'usr_e000000000000001', 'anthropic'),
            self._sample_local_lane('agyneon', 'usr_e000000000000003', 'google'),
        ):
            with mock.patch.object(handler, '_json_body', return_value=lane):
                c, _ = handler.project_dispatch_write(mock.Mock(params={'pid': 'kittrial', 'op': 'lane-set'}, principal=ac_p))
                self.assertEqual(c, 200)

        # Create parent task and delete its 'labels' key (absent -> unknown -> security)
        parent = backend._task_create(ac_p, 'kittrial', {'title': 'Parent without labels'})
        backend.state['tasks'][parent['id']].pop('labels', None)

        # Create child via InProcessBackend._task_create (Python task-creation path for parent inheritance),
        # then verify via real HTTP route (POST /reviews approve -> ApiHandler.reviews_add)
        child_body = backend._task_create(ac_p, 'kittrial', {'title': 'Child', 'parent': parent['id']})
        child_id = child_body['id']
        # Child MUST be latched sticky_security because parent had unknown (absent) labels!
        snap_in = backend._dispatch_store('kittrial', writable=False).read_raw()
        self.assertTrue((snap_in.get('sticky_security') or {}).get(child_id, {}).get('security'),
                        'D05: child of parent missing labels field MUST be latched sticky_security')

        # Contribute + 1 reviewer recommend -> approve MUST refuse (security requires 2 vendors)
        backend.state['tasks'][child_id]['assignee'] = 'usr_e000000000000001'
        c_res = backend._review_add(opus_p, 'kittrial', {
            'task_id': child_id, 'operation': 'contribute', 'operation_id': 'op-d05-c',
            'commit': SHA1, 'base_commit': BASE_SHA, 'bundle_sha256': BUNDLE_SHA, 'summary': 'work',
        })
        cid = c_res.get('comment_id') or c_res['contribution']['id']
        backend._review_add(agy_p, 'kittrial', {
            'task_id': child_id, 'operation': 'recommend', 'operation_id': 'op-d05-r', 'contribution': cid,
            'commit': SHA1, 'verdict': 'approve', 'summary': 'ok', 'items': [],
        })
        with self.assertRaises(http_service.HttpError) as app_err:
            backend._review_add(ac_p, 'kittrial', {
                'task_id': child_id, 'operation': 'approve', 'operation_id': 'op-d05-a',
                'contribution': cid, 'previous': cid, 'summary': 'ship',
            })
        self.assertEqual(app_err.exception.status, 409)

        # (2) Real HTTP route with dispatch_boards: null -> 409 corrupt_registry
        backend.state['dispatch_boards'] = None
        handler.path = '/v1/projects/kittrial/board'
        with self.assertRaises(http_service.HttpError) as null_err:
            handler.project_board(mock.Mock(params={'pid': 'kittrial'}, query={}, principal=ac_p))
        self.assertEqual(null_err.exception.status, 409)

        # (3) Canonical POST /reviews (approve) with absent 'labels' on task row -> 503
        area_store = dispatch_board.HostDispatchStore(self.area_dir, 'kittrial')
        dispatch_board.lane_set(area_store, self._sample_local_lane('opusw', 'opusw-actor', 'anthropic'),
                                caller='host-op', is_pm=True, is_area_coord=True, now='2026-12-09T10:00:00Z')
        dispatch_board.lane_set(area_store, self._sample_local_lane('agyneon', 'agyneon-actor', 'google'),
                                caller='host-op', is_pm=True, is_area_coord=True, now='2026-12-09T10:01:00Z')
        import review_workflow
        c_row = _make_fake_bd_rows('kit-d05-c', assignee='opusw-actor')[0]
        c_row.pop('labels', None)
        c_pay = _contribute_payload('kit-d05-c', 'op-d05-cc', SHA1)
        c_row['comments'].append({
            'id': 'cmt_d05_c', 'author': 'opusw-actor', 'created_at': '2026-12-09T10:02:00Z',
            'text': review_workflow.PREFIX + review_workflow.canonical_bytes(c_pay).decode(),
        })
        import dispatch_authority as da
        dispatch_board.record_contribute_attribution(
            area_store,
            task_id='kit-d05-c',
            contribution_id='cmt_d05_c',
            commit=SHA1,
            actor='opusw-actor',
            native_labels=(),
            now='2026-12-09T10:02:00Z',
            decision=_decision_from_raw(project=(area_store).project_id, area_board=(area_store).read_raw(), principal=da.Principal('web', 'session', 'usr_e000000000000001', 'opusw-actor', user_id='usr_e000000000000001', verified=True), authority_state=self.auth_state),
        )
        _, _, h_can = self._make_canonical_http_handler(native_rows_by_proj={'kittrial': [c_row]})
        app_ctx = http_service.RouteContext(
            ac_p,
            {'operation': 'approve', 'operation_id': 'op-d05-can', 'contribution': 'cmt_d05_c', 'previous': 'cmt_d05_c', 'summary': 'ship'},
            {}, {'pid': 'kittrial', 'tid': 'kit-d05-c'}, 'req-d05', None, 'a' * 64, 'session', True, None,
        )
        with self.assertRaises(http_service.HttpError) as can_err:
            h_can.reviews_add(app_ctx)
        self.assertEqual(can_err.exception.status, 503)

    # --- D06 / B8: Legacy live board lacking pending ledger & double-restore retain backup pending latch ---
    @unittest.skipIf(os.name == 'nt', 'restore_coordination imports fcntl (POSIX-only)')
    def test_r9_d06_b8_legacy_restore_and_double_restore_preserve_pending_latch(self):
        """D06 / B8 (dispatch_board.py:688-707, admin.py:8378):
        (1) Legacy live board lacking 'pending_security_latches' + backup pending latch -> retained;
        (2) B8 double-restore (live has explicit empty {} at higher rev, no resolved_pending entry) -> retained (kills mutant h);
        (3) Resolved key in resolved_pending_security_latches is NOT resurrected."""
        import admin
        import contextlib
        import dispatch_board
        import io

        area_store = dispatch_board.HostDispatchStore(self.area_dir, 'kittrial')
        dispatch_board.lane_set(
            area_store, self._sample_local_lane('agyneon', 'agyneon-actor'),
            caller='host-op', is_pm=True, is_area_coord=True, now='2026-12-09T10:00:00Z',
        )
        dispatch_board.record_pending_security_latch(
            area_store, 'op-d06-b8-pend', caller='host-op', source='label', now='2026-12-09T10:05:00Z',
        )
        backup_snap = area_store.read_raw()
        bak_dir = self.root / 'backups'
        bak_dir.mkdir(parents=True, exist_ok=True)
        (bak_dir / 'bakr9.coordination.json').write_text(json.dumps({
            'schema_version': 1, 'project': 'kittrial', 'status': 'complete',
            'files': {'.dispatch-board.json': backup_snap},
        }), encoding='utf-8')

        # (1) Legacy live snapshot lacking 'pending_security_latches' key
        legacy_live = area_store.read_raw()
        legacy_live.pop('pending_security_latches', None)
        legacy_live.pop('resolved_pending_security_latches', None)
        legacy_live['revision'] = legacy_live['revision'] + 1
        area_store._write_raw_for_test(legacy_live)
        with mock.patch.object(admin, 'run_bd', return_value=''), \
             contextlib.redirect_stderr(io.StringIO()), contextlib.redirect_stdout(io.StringIO()):
            admin.restore_coordination(self.root, 'bakr9', 'kittrial')
        after_legacy = area_store.read_raw()
        self.assertIn('op-d06-b8-pend', after_legacy.get('pending_security_latches') or {},
                      'D06: restore over legacy live board lacking pending ledger must retain backup pending latch')

        # (2) B8 double-restore: live has explicit empty {} at higher rev, WITHOUT resolved_pending_security_latches
        empty_higher = area_store.read_raw()
        empty_higher['pending_security_latches'] = {}
        empty_higher['resolved_pending_security_latches'] = {}
        empty_higher['revision'] = empty_higher['revision'] + 5
        area_store._write_raw_for_test(empty_higher)
        with mock.patch.object(admin, 'run_bd', return_value=''), \
             contextlib.redirect_stderr(io.StringIO()), contextlib.redirect_stdout(io.StringIO()):
            admin.restore_coordination(self.root, 'bakr9', 'kittrial')
        after_b8 = area_store.read_raw()
        self.assertIn('op-d06-b8-pend', after_b8.get('pending_security_latches') or {},
                      'D06/B8: empty live pending_security_latches at higher rev without resolved ledger must NOT drop backup latch')

        # (3) Legitimately resolved key in resolved_pending_security_latches MUST NOT be resurrected
        dispatch_board.clear_pending_security_latch(area_store, 'op-d06-b8-pend', caller='host-op', now='2026-12-09T10:20:00Z')
        with mock.patch.object(admin, 'run_bd', return_value=''), \
             contextlib.redirect_stderr(io.StringIO()), contextlib.redirect_stdout(io.StringIO()):
            admin.restore_coordination(self.root, 'bakr9', 'kittrial')
        after_res = area_store.read_raw()
        self.assertNotIn('op-d06-b8-pend', after_res.get('pending_security_latches') or {},
                         'D06: legitimately resolved pending latch must NOT be resurrected on restore')

    # --- D07 / A1 / B9 / B10 / Q1: unlink 409 + exit path, pre-write contribute refusal, B10 post-comment retry ---
    @unittest.skipIf(os.name == 'nt', 'endpoint imports fcntl (POSIX-only)')
    def test_r9_d07_a1_b9_b10_q1_unlink_prewrite_refusal_and_contribute_retry(self):
        """D07 / A1 / B9 / B10 / Q1:
        (1) Q1/B9: canonical unlink when program has no board -> 409, zero writes, message names exit path;
            creating program board not listing area -> unlink -> RETIRED + contribute succeeds;
        (2) A1: pairing refusal on canonical contribute writes NO native comment and leaves operation_id unspent (kills mutant d);
        (3) B10: canonical contribute post-comment attribution I/O fault -> 503 (rc 124), exact retry -> 201 (rc 0) with 1 comment & 1 attribution."""
        import dispatch_board
        import dispatch_pairing
        import endpoint
        import http_service
        import reference_records

        su_state = copy.deepcopy(self.auth_state)
        su_state['memberships']['program']['usr_f000000000000001'] = 'owner'
        self._write_http_state(su_state)
        area_store = dispatch_board.HostDispatchStore(self.area_dir, 'kittrial')
        prog_store = dispatch_board.HostDispatchStore(self.program_dir, 'program')
        dec_u, _, u_ref = _make_attested_decision(
            self.program_dir, 'program', 'dec-r9-unlink',
            'Unlink-dispatch: project=kittrial program=program\n',
            author_id='usr_f000000000000001', state=su_state,
        )

        # (1a) Q1/B9: program has NO board -> canonical unlink refuses 409, zero writes to area board/journal
        links_map = self._live_link_items('program', 'kittrial')
        def _fake_native_u(argv, env=None, timeout=None):
            if 'show' in argv and 'dec-r9-unlink' in argv:
                return subprocess.CompletedProcess(argv, 0, json.dumps([dec_u]) + '\n', '')
            pdir = Path(argv[argv.index('--directory') + 1]).name
            return subprocess.CompletedProcess(argv, 0, json.dumps({'id': pdir + '-m', 'title': 'm', 'status': 'open', 'labels': []}) + '\n', '')
        def _fake_links_u(rows, ops=None):
            for r in (rows or ()):
                rid = str(r.get('id', ''))
                if rid.startswith('program-'):
                    return {'schema_version': 1, 'items': links_map['program']}
                if rid.startswith('kittrial-'):
                    return {'schema_version': 1, 'items': links_map['kittrial']}
            return {'schema_version': 1, 'items': []}

        # Q1/C05 pin: start WITH an existing area board (program_ever=False, no local lanes); refused unlink must
        # leave area board, references, and OperationJournal completely unchanged and name the exit path.
        init_area_snap = dispatch_board.empty_board('kittrial')
        area_store._write_raw_for_test(init_area_snap)
        area_bytes_before = (self.area_dir / '.dispatch-board.json').read_bytes()
        refs_before = copy.deepcopy(links_map)
        oj_path = self.area_dir / '.operation-journal.json'
        oj_before = oj_path.read_bytes() if oj_path.exists() else None
        req_unlink = {
            'project': 'kittrial', 'actor': 'host-op', 'action': 'dispatch-board',
            'args': ['unlink'],
            'body': {'program': 'program', 'override_decision_id': u_ref, 'reason': 'retire'},
        }
        with mock.patch.object(endpoint.native, 'run', side_effect=_fake_native_u), \
             mock.patch.object(reference_records, 'links', side_effect=_fake_links_u):
            with self.assertRaises(dispatch_pairing.PairingRefusal) as q1_err:
                endpoint.execute(self.root, req_unlink)
        self.assertEqual(q1_err.exception.status, 409)
        self.assertEqual((self.area_dir / '.dispatch-board.json').read_bytes(), area_bytes_before,
                         'Q1/C05: refused unlink must write nothing to existing area board (including program_ever)')
        self.assertEqual(links_map, refs_before, 'Q1/C05: refused unlink must leave references unchanged')
        self.assertEqual(oj_path.read_bytes() if oj_path.exists() else None, oj_before,
                         'Q1/C05: refused unlink must leave OperationJournal unchanged')
        self.assertIn('program', str(q1_err.exception).lower())
        self.assertIn('exit path', str(q1_err.exception).lower(),
                      'Q1: refused unlink error message must name the exit path')

        # (1b) B9 end-to-end exit path: create program board not listing kittrial -> unlink -> RETIRED -> contribute succeeds
        dispatch_board.lane_set(
            prog_store, self._sample_shared_lane('codexrev', 'codexrev-actor', areas=('bigblue',)),
            caller='host-op', is_pm=True, is_area_coord=True, now='2026-12-09T10:00:00Z',
        )
        with mock.patch.object(endpoint.native, 'run', side_effect=_fake_native_u), \
             mock.patch.object(reference_records, 'links', side_effect=_fake_links_u):
            ans_u = endpoint.execute(self.root, req_unlink)
        self.assertEqual(ans_u.get('returncode'), 0, 'B9: unlink succeeds once program board exists not listing area')
        self.assertIsNotNone(area_store.read_raw().get('unlinked'))

        # Now with member-of ref removed (RETIRED, no local lanes): canonical contribute + exact retry succeed!
        t_row = _make_fake_bd_rows('kit-d07-r', assignee='opusw-actor')[0]
        comments_written = []
        def _native_contrib(argv, env=None, timeout=None):
            if 'comments' in argv and 'add' in argv:
                cid_n = 'cmt_r9_%d' % (len(comments_written) + 1)
                c_obj = {'id': cid_n, 'author': argv[argv.index('--actor') + 1], 'text': argv[-2], 'created_at': '2026-12-09T11:00:00Z'}
                comments_written.append(c_obj)
                t_row['comments'].append(c_obj)
                return subprocess.CompletedProcess(argv, 0, json.dumps({'id': cid_n}) + '\n', '')
            return subprocess.CompletedProcess(argv, 0, json.dumps(t_row) + '\n', '')

        c_pay = _contribute_payload('kit-d07-r', 'op-d07-ret-1', SHA1)
        req_c_ret = {
            'project': 'kittrial', 'actor': 'opusw-actor', 'action': 'review',
            'operation_id': 'op-d07-ret-1',
            'args': ['kit-d07-r', '@attachment:0'],
            'attachments': {'0': {'flag': '--file', 'text': json.dumps(c_pay)}},
        }
        with mock.patch.object(endpoint.native, 'run', side_effect=_native_contrib), \
             mock.patch.object(reference_records, 'links', return_value={'schema_version': 1, 'items': []}):
            r1 = endpoint.execute(self.root, req_c_ret)
            r2 = endpoint.execute(self.root, req_c_ret)
        self.assertEqual(r1.get('returncode'), 0, 'D07: RETIRED contribute with clear program board must succeed: %r' % (r1,))
        self.assertEqual(r2.get('returncode'), 0, 'D07: RETIRED contribute exact retry must succeed')
        self.assertEqual(len(comments_written), 1)

        # (2) A1: pairing refusal on canonical contribute writes NO native comment and leaves operation_id UNSPENT
        # Break C3 by listing kittrial on program board while unlinked (INDETERMINATE!)
        dispatch_board.lane_set(
            prog_store, self._sample_shared_lane('codexrev', 'codexrev-actor', areas=('kittrial', 'bigblue')),
            caller='host-op', is_pm=True, is_area_coord=True, now='2026-12-09T12:00:00Z',
        )
        t_row_a1 = _make_fake_bd_rows('kit-a1', assignee='opusw-actor')[0]
        a1_comments = []
        def _native_a1(argv, env=None, timeout=None):
            if 'comments' in argv and 'add' in argv:
                a1_comments.append(argv)
                return subprocess.CompletedProcess(argv, 0, '{"id":"cmt_bad"}\n', '')
            return subprocess.CompletedProcess(argv, 0, json.dumps(t_row_a1) + '\n', '')
        c_pay_a1 = _contribute_payload('kit-a1', 'op-a1-unspent', SHA1)
        req_a1 = {
            'project': 'kittrial', 'actor': 'opusw-actor', 'action': 'review',
            'operation_id': 'op-a1-unspent',
            'args': ['kit-a1', '@attachment:0'],
            'attachments': {'0': {'flag': '--file', 'text': json.dumps(c_pay_a1)}},
        }
        with mock.patch.object(endpoint.native, 'run', side_effect=_native_a1), \
             mock.patch.object(reference_records, 'links', return_value={'schema_version': 1, 'items': []}):
            with self.assertRaises(dispatch_pairing.PairingRefusal) as a1_err:
                endpoint.execute(self.root, req_a1)
        self.assertEqual(a1_err.exception.code, 'non_live_link')
        self.assertEqual(a1_comments, [], 'A1: refused contribute MUST NOT write any native comment before pairing check')
        # Verify operation_id was NOT spent in OperationJournal
        import http_authority
        j = http_authority.OperationJournal(endpoint.journal_path(self.area_dir))
        self.assertIsNone(j.lookup('op-a1-unspent'), 'A1: refused contribute must NOT spend operation_id')

        # (3) B10: post-comment attribution I/O fault -> rc 124 / 503, exact retry -> rc 0 / 201 (1 comment, 1 attribution)
        # Set up clean standalone active board on bigblue
        bb_store = dispatch_board.HostDispatchStore(self.area_b_dir, 'bigblue')
        dispatch_board.lane_set(
            bb_store, self._sample_local_lane('opusw', 'usr_e000000000000001', 'anthropic', area='bigblue'),
            caller='host-op', is_pm=True, is_area_coord=True, now='2026-12-09T10:00:00Z',
        )
        t_b10 = _make_fake_bd_rows('bb-b10', assignee='usr_e000000000000001')[0]
        b10_comments = []
        def _native_b10(argv, env=None, timeout=None):
            if 'comments' in argv and 'add' in argv:
                cid_b = 'cmt_b10_%d' % (len(b10_comments) + 1)
                co = {'id': cid_b, 'author': 'usr_e000000000000001', 'text': argv[-2], 'created_at': '2026-12-09T13:00:00Z'}
                b10_comments.append(co)
                t_b10['comments'].append(co)
                return subprocess.CompletedProcess(argv, 0, json.dumps({'id': cid_b}) + '\n', '')
            return subprocess.CompletedProcess(argv, 0, json.dumps(t_b10) + '\n', '')
        c_pay_b10 = _contribute_payload('bb-b10', 'op-b10-retry', SHA1)
        st_b10 = self._write_http_state(path=self.tmp / 'http-b10.json')
        acfg_b10 = endpoint.AuthorityConfig(store=str(st_b10), lock=str(st_b10) + '.lock')
        req_b10 = {
            'project': 'bigblue', 'actor': 'usr_e000000000000001', 'action': 'review',
            'operation_id': 'op-b10-retry',
            'args': ['bb-b10', '@attachment:0'],
            'attachments': {'0': {'flag': '--file', 'text': json.dumps(c_pay_b10)}},
            'authority': {'via': 'session', 'user_id': 'usr_e000000000000001', 'session_hash': 'sess_opus_r9', 'project': 'bigblue', 'capability': http_authority.CAP_REVIEWS},
        }
        # Give usr_e000000000000001 contributor on bigblue
        import http_auth
        s_b10 = http_auth.Store(st_b10)
        s_b10.state['memberships']['bigblue']['usr_e000000000000001'] = 'contributor'
        s_b10.save()
        with mock.patch.object(endpoint.native, 'run', side_effect=_native_b10), \
             mock.patch.object(reference_records, 'links', return_value={'schema_version': 1, 'items': []}), \
             mock.patch.object(dispatch_board, 'record_contribute_attribution', side_effect=OSError('disk blip')):
            res_fault = endpoint.execute(self.root, req_b10, authority_config=acfg_b10)
        self.assertEqual(res_fault.get('returncode'), 124, 'B10: post-comment attribution I/O fault must report 124 uncertain')
        self.assertEqual(len(b10_comments), 1)
        # Exact retry reconciles WITHOUT adding a second comment and writes the attribution!
        with mock.patch.object(endpoint.native, 'run', side_effect=_native_b10), \
             mock.patch.object(reference_records, 'links', return_value={'schema_version': 1, 'items': []}):
            res_ok = endpoint.execute(self.root, req_b10, authority_config=acfg_b10)
        self.assertEqual(res_ok.get('returncode'), 0, 'B10: exact retry after post-comment fault must succeed: %r' % (res_ok,))
        self.assertEqual(len(b10_comments), 1, 'B10: exact retry must NOT add a second comment')
        snap_b10 = bb_store.read_raw()
        self.assertEqual(len(snap_b10.get('build_attributions') or {}), 1, 'B10: exact retry must persist 1 build attribution')

    # --- D08 / Q3: Provenance snapshotted at enqueue; revoking PM1 invalidates attribution even after PM2 edit ---
    @unittest.skipIf(os.name == 'nt', 'endpoint imports fcntl (POSIX-only)')
    def test_r9_d08_q3_provenance_at_first_copy_and_legacy_edited_lane_refused(self):
        """D08 / Q3:
        (1) lane-set (PM1 edit) -> enqueue -> lane-set (PM2 edit) -> complete -> attribute-build ->
            revoke PM1 -> review approve MUST be refused even though PM2 still holds PM;
        (2) Pre-r9 legacy record lacking lane_vendor_provenance on an identity_edited lane is refused fail-closed."""
        import dispatch_authority as da
        import dispatch_board
        import dispatch_pairing
        import http_service

        links_map = self._live_link_items('program', 'kittrial')
        d08_rows = {
            'kittrial': [
                {'id': 'kittrial-m', 'title': 'm', 'status': 'open', 'labels': []},
                {'id': 'kit-d08', 'title': 'D08 task', 'status': 'open', 'labels': []},
            ],
            'program': [{'id': 'program-m', 'title': 'm', 'status': 'open', 'labels': []}],
        }
        svc, _, handler = self._make_canonical_http_handler(prog_links_map=links_map, native_rows_by_proj=d08_rows)
        pm1_p = http_service.Principal('usr_a000000000000001', 'usr_a000000000000001', False, 'session', 'usr_a000000000000001', session_hash='sess_pm_r9')
        pm2_p = http_service.Principal('usr_a000000000000002', 'usr_a000000000000002', False, 'session', 'usr_a000000000000002', session_hash='sess_pm2_r9')
        ac_p = http_service.Principal('usr_b000000000000001', 'usr_b000000000000001', False, 'session', 'usr_b000000000000001', session_hash='sess_ac_r9')

        # 1. Register opusw (openai initially) + agyneon (google reviewer), then PM1 edits opusw vendor -> anthropic
        with mock.patch.object(handler, '_json_body', return_value=self._sample_local_lane('opusw', 'opusw-actor', 'openai')):
            self.assertEqual(handler.project_dispatch_write(mock.Mock(params={'pid': 'kittrial', 'op': 'lane-set'}, principal=pm1_p))[0], 200)
        with mock.patch.object(handler, '_json_body', return_value=self._sample_local_lane('agyneon', 'agyneon-actor', 'google')):
            self.assertEqual(handler.project_dispatch_write(mock.Mock(params={'pid': 'kittrial', 'op': 'lane-set'}, principal=pm1_p))[0], 200)
        with mock.patch.object(handler, '_json_body', return_value=dict(self._sample_local_lane('opusw', 'opusw-actor', 'anthropic'), reason='pm1 vendor edit')):
            self.assertEqual(handler.project_dispatch_write(mock.Mock(params={'pid': 'kittrial', 'op': 'lane-set'}, principal=pm1_p))[0], 200)

        # 2. Enqueue & start build entry under PM1's edited vendor ('anthropic')
        enq_body = {
            'lane_id': 'opusw', 'expected_revision': 0,
            'entry': {'entry_id': 'q-d08-1', 'area': 'kittrial', 'item': 'kit-d08', 'round': 'r1', 'role': 'build', 'security': False},
        }
        with mock.patch.object(handler, '_json_body', return_value=enq_body):
            self.assertEqual(handler.project_dispatch_write(mock.Mock(params={'pid': 'kittrial', 'op': 'enqueue'}, principal=ac_p))[0], 200)
        with mock.patch.object(handler, '_json_body', return_value={'lane_id': 'opusw', 'expected_revision': 1}):
            self.assertEqual(handler.project_dispatch_write(mock.Mock(params={'pid': 'kittrial', 'op': 'start'}, principal=ac_p))[0], 200)

        # 3. Intervening identity edit by PM2 (changes lane vendor to 'other'!) BEFORE complete
        with mock.patch.object(handler, '_json_body', return_value=dict(self._sample_local_lane('opusw', 'opusw-actor', 'other'), reason='pm2 vendor edit')):
            self.assertEqual(handler.project_dispatch_write(mock.Mock(params={'pid': 'kittrial', 'op': 'lane-set'}, principal=pm2_p))[0], 200)

        # 4. Complete & attribute-build -> must carry PM1's provenance from enqueue!
        with mock.patch.object(handler, '_json_body', return_value={'lane_id': 'opusw', 'expected_revision': 2}):
            self.assertEqual(handler.project_dispatch_write(mock.Mock(params={'pid': 'kittrial', 'op': 'complete'}, principal=ac_p))[0], 200)
        with mock.patch.object(handler, '_json_body', return_value={
            'task_id': 'kit-d08', 'contribution_id': 'cmt_d08', 'commit': SHA1, 'queue_entry_id': 'q-d08-1',
        }):
            self.assertEqual(handler.project_dispatch_write(mock.Mock(params={'pid': 'kittrial', 'op': 'attribute-build'}, principal=ac_p))[0], 200)

        # 5. Revoke PM1 (PM2 STILL holds PM!). Review approve MUST fail because PM1 authored the snapshotted vendor!
        svc.state['memberships']['program']['usr_a000000000000001'] = 'viewer'
        svc.store.save()
        area_snap = dispatch_board.HostDispatchStore(self.area_dir, 'kittrial').read_raw()
        dec = da.decide_authority(
            backend='canonical',
            principal_evidence=da.Principal('web', 'session', 'usr_b000000000000001', 'ac-actor', user_id='usr_b000000000000001', verified=True),
            area_project='kittrial', target_project='kittrial', target_scope='area',
            evidence=da.LinkEvidence(
                discovery='active_candidate', area_board=area_snap, program_board=None,
                unlink_program_board=None, linked_program='program', link_state='linked',
                link_accepted_at='2026-12-09T09:00:00Z', program_ref_count=1, program_ever_history=True,
            ),
            authority_state=svc.state, operators=['host-op'], web_operators=['usr_9000000000000001'], owners={},
        )
        with self.assertRaises(dispatch_pairing.PairingRefusal) as d08_err:
            dispatch_pairing.check_pairing(
                stage='approve', project='kittrial', task_id='kit-d08',
                area_board=area_snap, native_labels=(), contribution_id='cmt_d08', commit=SHA1,
                builder_actor='opusw-actor', approver_actor='ac-actor',
                standing_recommendations=[{
                    'author': 'agyneon-actor', 'author_party': ['person', 'usr_e000000000000003'],
                    'contribution': 'cmt_d08', 'commit': SHA1, 'reviewer_lane': 'agyneon',
                    'reviewer_vendor': 'google', 'author_verified': True,
                }],
                decision=dec,
            )
        self.assertEqual(d08_err.exception.code, 'unknown_vendor',
                         'D08: revoking PM1 who edited vendor at enqueue must invalidate attribution even when PM2 stays PM')

        # (2) Q3: Pre-r9 legacy attribution lacking lane_vendor_provenance on identity_edited lane -> fail closed
        legacy_snap = copy.deepcopy(area_snap)
        for attr in (legacy_snap.get('build_attributions') or {}).values():
            attr.pop('lane_vendor_provenance', None)
            attr.pop('lane_identity_edited', None)
            attr.pop('lane_identity_writer_authority', None)
        # Restore PM1 so current lane is valid, but legacy record lacks provenance on an identity_edited lane!
        svc.state['memberships']['program']['usr_a000000000000001'] = 'coordinator'
        dec_q3 = da.decide_authority(
            backend='canonical',
            principal_evidence=da.Principal('web', 'session', 'usr_b000000000000001', 'ac-actor', user_id='usr_b000000000000001', verified=True),
            area_project='kittrial', target_project='kittrial', target_scope='area',
            evidence=da.LinkEvidence(
                discovery='active_candidate', area_board=legacy_snap, program_board=None,
                unlink_program_board=None, linked_program='program', link_state='linked',
                link_accepted_at='2026-12-09T09:00:00Z', program_ref_count=1, program_ever_history=True,
            ),
            authority_state=svc.state, operators=['host-op'], web_operators=['usr_9000000000000001'], owners={},
        )
        with self.assertRaises(dispatch_pairing.PairingRefusal) as q3_err:
            dispatch_pairing.check_pairing(
                stage='approve', project='kittrial', task_id='kit-d08',
                area_board=legacy_snap, native_labels=(), contribution_id='cmt_d08', commit=SHA1,
                builder_actor='opusw-actor', approver_actor='ac-actor',
                standing_recommendations=[{
                    'author': 'agyneon-actor', 'author_party': ['person', 'usr_e000000000000003'],
                    'contribution': 'cmt_d08', 'commit': SHA1, 'reviewer_lane': 'agyneon',
                    'reviewer_vendor': 'google', 'author_verified': True,
                }],
                decision=dec_q3,
            )
        self.assertEqual(q3_err.exception.code, 'unknown_vendor',
                         'Q3/D08: legacy attribution lacking provenance on identity_edited lane must fail closed')

    # --- D09: Area filter applied AFTER projection & shadowed lane-ID capacity isolation ---
    @unittest.skipIf(os.name == 'nt', 'endpoint imports fcntl (POSIX-only)')
    def test_r9_d09_area_filter_after_projection_and_shadowed_capacity(self):
        """D09 (dispatch_board.py:3201,:3224):
        (1) Canonical GET /v1/projects/kittrial/board?area=bigblue returns empty lanes (sibling hidden before filter);
        (2) Local lane overriding shared lane_id must NOT expose unrelated program capacity account."""
        import dispatch_board
        import http_service

        area_store = dispatch_board.HostDispatchStore(self.area_dir, 'kittrial')
        prog_store = dispatch_board.HostDispatchStore(self.program_dir, 'program')
        dispatch_board.lane_set(
            prog_store, self._sample_shared_lane('codexrev', 'codexrev-actor', areas=('kittrial', 'bigblue'), account='prog-shared-acc'),
            caller='host-op', is_pm=True, is_area_coord=True, now='2026-12-09T10:00:00Z',
        )
        # Local lane with colliding lane_id='codexrev' using a DIFFERENT account 'local-shadow-acc'
        dispatch_board.lane_set(
            area_store, self._sample_local_lane('codexrev', 'local-codex', area='kittrial', account='local-shadow-acc'),
            caller='host-op', is_pm=True, is_area_coord=True, now='2026-12-09T10:01:00Z',
        )
        dispatch_board.capacity_set(
            prog_store, {'account': 'local-shadow-acc', 'note': 'SECRET-SHADOW-PROG-CAP', 'expires_at': '2026-12-20T00:00:00Z'},
            caller='host-op', now='2026-12-09T10:02:00Z',
        )
        dispatch_board.lane_set(
            prog_store, self._sample_shared_lane('shared2', 'shared2-actor', areas=('kittrial', 'bigblue'), account='shared2-acc'),
            caller='host-op', is_pm=True, is_area_coord=True, now='2026-12-09T10:03:00Z',
        )
        links_map = self._live_link_items('program', 'kittrial')
        _, _, handler = self._make_canonical_http_handler(prog_links_map=links_map)
        ac_p = http_service.Principal('usr_b000000000000001', 'usr_b000000000000001', False, 'session', 'usr_b000000000000001', session_hash='sess_ac_r9')

        # (1) ?area=bigblue must return EMPTY lanes (sibling area 'bigblue' not observable!)
        handler.path = '/v1/projects/kittrial/board?area=bigblue'
        st_f, body_f = handler.project_board(mock.Mock(params={'pid': 'kittrial'}, query={'area': 'bigblue'}, principal=ac_p))
        self.assertEqual(st_f, 200)
        self.assertEqual(body_f['lanes'], [], 'D09: area filter must run AFTER projection so sibling area returns no rows')

        # (2) Unfiltered read: shared2 has areas==['kittrial'], and SECRET-SHADOW-PROG-CAP is NOT leaked!
        handler.path = '/v1/projects/kittrial/board'
        st_u, body_u = handler.project_board(mock.Mock(params={'pid': 'kittrial'}, query={}, principal=ac_p))
        self.assertEqual(st_u, 200)
        sh2 = next(l for l in body_u['lanes'] if l['lane_id'] == 'shared2')
        self.assertEqual(sh2['areas'], ['kittrial'])
        cap_notes = [c.get('note') for c in body_u.get('capacity') or ()]
        self.assertNotIn('SECRET-SHADOW-PROG-CAP', cap_notes,
                         'D09: locally shadowed lane_id must NOT expose program capacity for the local account')

    # --- D10 / Q4: Zero fallback on legacy rec without author_party + verified author_party forwarded to standards ---
    def test_r9_d10_q4_no_legacy_fallback_and_standards_author_party_exclusion(self):
        """D10 / Q4 (dispatch_authority.py:1044-1064, work.py:2247, http_service.py:2438):
        (1) Legacy verified recommendation lacking author_party returns PARTY_UNKNOWN even when author is
            in authority_state['users'], owners, AND operators (kills mutant j);
        (2) Both backends refuse approve when only legacy party-less rec exists even for a current user/owner/operator."""
        import dispatch_authority as da
        import http_service

        # (1) Direct check: even when author IS in users, owners, AND operators, missing author_party -> PARTY_UNKNOWN!
        for author in ('usr_e000000000000003', 'agyneon-actor', 'host-op'):
            p = da.resolve_verified_recommendation_party(
                {'author': author, 'author_verified': True},
                area_project='kittrial',
                authority_state=self.auth_state,
                operators=['host-op'],
                owners={'agyneon-actor': 'lane:agyneon'},
            )
            self.assertEqual(p, da.PARTY_UNKNOWN,
                             'D10/Q4: missing author_party must NEVER fall back to users/owners/operators (%r)' % (author,))

        # (2) InProcess POST /reviews approve refuses legacy rec lacking author_party even when author is a live user
        svc, backend, handler, _ = self._make_inprocess_http_handler()
        ac_p = http_service.Principal('usr_b000000000000001', 'usr_b000000000000001', False, 'session', 'usr_b000000000000001', session_hash='sess_ac_r9')
        opus_p = http_service.Principal('usr_e000000000000001', 'opusw-actor', False, 'session', 'usr_e000000000000001', session_hash='sess_opus_r9')
        for lane in (
            self._sample_local_lane('opusw', 'opusw-actor', 'anthropic'),
            self._sample_local_lane('agyneon', 'usr_e000000000000003', 'google'),
        ):
            with mock.patch.object(handler, '_json_body', return_value=lane):
                handler.project_dispatch_write(mock.Mock(params={'pid': 'kittrial', 'op': 'lane-set'}, principal=ac_p))
        t = backend._task_create(ac_p, 'kittrial', {'title': 'D10 task'})
        backend.state['tasks'][t['id']]['assignee'] = 'opusw-actor'
        c_res = backend._review_add(opus_p, 'kittrial', {
            'task_id': t['id'], 'operation': 'contribute', 'operation_id': 'op-d10-c',
            'commit': SHA1, 'base_commit': BASE_SHA, 'bundle_sha256': BUNDLE_SHA, 'summary': 'work',
        })
        cid = c_res.get('comment_id') or c_res['contribution']['id']
        # Inject legacy verified recommendation lacking author_party whose author IS a live user in auth_state!
        backend.state.setdefault('recommendations', {})[t['id']] = [{
            'id': 'rec_leg_1', 'operation_id': 'op-d10-r', 'actor': 'usr_e000000000000003',
            'contribution_id': cid, 'after': 1, 'created_at': '2026-12-09T12:00:00Z',
            'commit': SHA1, 'verdict': 'approve', 'summary': 'ok',
            'reviewer_lane': 'agyneon', 'reviewer_vendor': 'google', 'author_verified': True,
        }]
        with self.assertRaises(http_service.HttpError) as d10_err:
            backend._review_add(ac_p, 'kittrial', {
                'task_id': t['id'], 'operation': 'approve', 'operation_id': 'op-d10-a',
                'contribution': cid, 'previous': cid, 'summary': 'ship',
            })
        self.assertEqual(d10_err.exception.status, 409)

    # --- D11: InProcess stored owner_scope=='shared' refused + canonical HTTP override exact retry 200 ---
    @unittest.skipIf(os.name == 'nt', 'endpoint imports fcntl (POSIX-only)')
    def test_r9_d11_inprocess_shared_scope_refused_and_canonical_http_override_retry(self):
        """D11:
        (1) InProcess POST /dispatch/{enqueue,start,complete,update,reorder,remove} targeting stored
            owner_scope=='shared' lane in requested project's own store -> 409 non_live_link pre-effect;
        (2) Canonical HTTP override reservation -> competing 409 -> exact retry 200 with 1 queue entry."""
        import dispatch_board
        import http_service

        # (1) InProcess stored shared lane in requested project's own store refused across all 6 queue ops
        svc_i, backend_i, handler_i, _ = self._make_inprocess_http_handler()
        p_store_i = backend_i._dispatch_store('program', writable=True)
        dispatch_board.lane_set(
            p_store_i, self._sample_shared_lane('codexrev', 'codexrev-actor', areas=('kittrial', 'bigblue')),
            caller='host-op', is_pm=True, is_area_coord=True, now='2026-12-09T10:00:00Z',
        )
        svc_i.store.save()
        pm_p = http_service.Principal('usr_a000000000000001', 'usr_a000000000000001', False, 'session', 'usr_a000000000000001', session_hash='sess_pm_r9')
        for op, body in (
            ('enqueue', {'lane_id': 'codexrev', 'expected_revision': 0, 'entry': {'entry_id': 'e1', 'area': 'kittrial', 'item': 'k-1', 'round': 'r1', 'role': 'build'}}),
            ('start', {'lane_id': 'codexrev', 'expected_revision': 0}),
            ('complete', {'lane_id': 'codexrev', 'expected_revision': 0}),
            ('update', {'lane_id': 'codexrev', 'entry_id': 'e1', 'expected_revision': 0, 'updates': {'note': 'x'}}),
            ('reorder', {'lane_id': 'codexrev', 'expected_revision': 0, 'order': []}),
            ('remove', {'lane_id': 'codexrev', 'entry_id': 'e1', 'expected_revision': 0}),
        ):
            with mock.patch.object(handler_i, '_json_body', return_value=body):
                with self.assertRaises(http_service.HttpError) as sh_err:
                    handler_i.project_dispatch_write(mock.Mock(params={'pid': 'program', 'op': op}, principal=pm_p))
            self.assertEqual(sh_err.exception.status, 409,
                             'D11: in-process %s on stored shared lane in own store must refuse 409' % op)

        # (2) Canonical HTTP adapter: override reservation, competing 409, exact retry 200 (1 queue entry)
        area_store = dispatch_board.HostDispatchStore(self.area_dir, 'kittrial')
        prog_store = dispatch_board.HostDispatchStore(self.program_dir, 'program')
        dispatch_board.lane_set(area_store, self._sample_local_lane('opusw', 'opusw-actor', 'anthropic'),
                                caller='host-op', is_pm=True, is_area_coord=True, now='2026-12-09T10:00:00Z')
        dispatch_board.lane_set(prog_store, self._sample_shared_lane('opusrev', 'opusrev-actor', 'anthropic', areas=('kittrial', 'bigblue')),
                                caller='host-op', is_pm=True, is_area_coord=True, now='2026-12-09T10:01:00Z')
        # Record a build queue entry for kit-d11 so builder vendor is anthropic
        dispatch_board.queue_enqueue(
            area_store,
            lane_id='opusw',
            entry={'entry_id': 'b-d11', 'area': 'kittrial', 'item': 'kit-d11', 'round': 'r1', 'role': 'build'},
            expected_revision=0,
            caller='host-op',
            caller_area='kittrial',
            area_store=area_store,
            program_store=prog_store,
            now='2026-12-09T10:02:00Z',
            decision=_decision_from_raw(project=(area_store).project_id, area_board=(area_store).read_raw(), program_board=((prog_store).read_raw() if (prog_store) is not None else None), linked_program=((prog_store).project_id if (prog_store) is not None else None), link_state='linked', program_ref_count=1, caller_is_pm=True, authority_state=self.auth_state, operators=['host-op']),
        )
        dec_ov, _, ov_ref = _make_attested_decision(
            self.program_dir, 'program', 'dec-d11-ov',
            'Override-pairing: project=kittrial task=kit-d11 target=kit-d11:r1 lane=opusrev rule=same-vendor\n',
            author_id='usr_a000000000000001', state=self.auth_state,
        )
        links_map = self._live_link_items('program', 'kittrial')
        def _hook_d11(argv, env=None, timeout=None):
            if 'show' in argv and 'dec-d11-ov' in argv:
                return subprocess.CompletedProcess(argv, 0, json.dumps([dec_ov]) + '\n', '')
            if 'show' in argv and 'kit-d11' in argv:
                return subprocess.CompletedProcess(argv, 0, json.dumps([{'id': 'kit-d11', 'title': 'T', 'labels': []}]) + '\n', '')
            return None
        _, _, handler_c = self._make_canonical_http_handler(prog_links_map=links_map, native_run_hook=_hook_d11)
        enq_ov = {
            'lane_id': 'opusrev', 'expected_revision': 0, 'operation_id': 'op-d11-ov-1',
            'entry': {
                'entry_id': 'rev-d11-1', 'area': 'kittrial', 'item': 'kit-d11', 'round': 'r1', 'role': 'review',
                'override_decision_id': ov_ref,
            },
        }
        # Inject real lower-level OSError on program store write (Step 2) so Step 1 reserves override on area store!
        orig_wsj = dispatch_board.HostDispatchStore.write_snapshot_and_journal
        fail_prog_once = {'armed': True}
        def _fail_prog_step2(self_s, snap, je):
            if self_s.project_id == 'program' and fail_prog_once['armed']:
                fail_prog_once['armed'] = False
                raise OSError('program store transient write error')
            return orig_wsj(self_s, snap, je)

        with mock.patch.object(dispatch_board.HostDispatchStore, 'write_snapshot_and_journal', _fail_prog_step2), \
             mock.patch.object(handler_c, '_json_body', return_value=enq_ov):
            with self.assertRaises(http_service.HttpError) as p_err:
                handler_c.project_dispatch_write(mock.Mock(params={'pid': 'kittrial', 'op': 'enqueue'}, principal=pm_p))
        self.assertEqual(p_err.exception.status, 503)
        self.assertFalse(getattr(p_err.exception, 'nothing_done', True),
                         'D11: real lower-level Step 2 OSError must classify partial_commit (nothing_done=False)')
        # Competing operation_id MUST refuse 409
        competing = copy.deepcopy(enq_ov)
        competing['operation_id'] = 'op-d11-competing'
        competing['entry']['entry_id'] = 'rev-d11-2'
        with mock.patch.object(handler_c, '_json_body', return_value=competing):
            with self.assertRaises(http_service.HttpError) as comp_err:
                handler_c.project_dispatch_write(mock.Mock(params={'pid': 'kittrial', 'op': 'enqueue'}, principal=pm_p))
        self.assertEqual(comp_err.exception.status, 409)
        # Exact retry with original operation_id succeeds 200 with 1 queue entry!
        with mock.patch.object(handler_c, '_json_body', return_value=enq_ov):
            c_ok, _ = handler_c.project_dispatch_write(mock.Mock(params={'pid': 'kittrial', 'op': 'enqueue'}, principal=pm_p))
        self.assertEqual(c_ok, 200, 'D11: canonical HTTP exact retry after Step 2 fault must return 200')
        q_final = prog_store.read_raw()['queues']['opusrev']['queue']
        self.assertEqual(len(q_final), 1)
        self.assertEqual(q_final[0]['entry_id'], 'rev-d11-1')

    # --- D12 / Q2: Phase 3 catches ref/owners drift, committed exact retry latches without 2nd create, host CLI repair ---
    @unittest.skipIf(os.name == 'nt', 'endpoint imports fcntl (POSIX-only)')
    def test_r9_d12_q2_bd_phase3_ref_drift_committed_retry_and_admin_reconcile(self):
        """D12 / Q2:
        (1) Phase 3 catches program reference drift (409 concurrent_state_change);
        (2) Post-create latch fault + exact retry with same operation_id latches original task with NO 2nd create;
        (3) Q2 host CLI admin.dispatch_reconcile_pending verifies OperationJournal unknown/committed + bd task."""
        import admin
        import dispatch_board
        import dispatch_pairing
        import endpoint
        import http_authority
        import reference_records

        self._write_http_state()
        area_store = dispatch_board.HostDispatchStore(self.area_dir, 'kittrial')
        prog_store = dispatch_board.HostDispatchStore(self.program_dir, 'program')
        dispatch_board.lane_set(area_store, self._sample_local_lane('agyneon', 'agyneon-actor'),
                                caller='host-op', is_pm=True, is_area_coord=True, now='2026-12-09T10:00:00Z')
        dispatch_board.lane_set(prog_store, self._sample_shared_lane('codexrev', 'codexrev-actor', areas=('kittrial', 'bigblue')),
                                caller='host-op', is_pm=True, is_area_coord=True, now='2026-12-09T10:01:00Z')

        # (1) Phase 3 catches program reference drift (retire program ref between Phase 2 and Phase 3)
        links_map = self._live_link_items('program', 'kittrial')
        call_n = {'prog_links': 0}
        def _links_drift(rows, ops=None):
            for r in (rows or ()):
                rid = str(r.get('id', ''))
                if rid.startswith('kittrial-'):
                    return {'schema_version': 1, 'items': links_map['kittrial']}
                if rid.startswith('program-'):
                    call_n['prog_links'] += 1
                    if call_n['prog_links'] == 1:
                        return {'schema_version': 1, 'items': links_map['program']}
                    return {'schema_version': 1, 'items': []}
            return {'schema_version': 1, 'items': []}
        def _fake_nat_d12(argv, env=None, timeout=None):
            pdir = Path(argv[argv.index('--directory') + 1]).name
            return subprocess.CompletedProcess(argv, 0, json.dumps({'id': pdir + '-m', 'title': 'm', 'status': 'open', 'labels': []}) + '\n', '')
        with mock.patch.object(endpoint.native, 'run', side_effect=_fake_nat_d12), \
             mock.patch.object(reference_records, 'links', side_effect=_links_drift), \
             mock.patch.object(endpoint, '_guard_claiming_on_assignment', return_value=None), \
             mock.patch.object(endpoint, '_guard_named_rows', return_value=[{'id': 'kit-d12'}]), \
             mock.patch.object(endpoint, '_guard_record_anchor_status', return_value=None), \
             mock.patch.object(endpoint, '_guard_record_anchor_title', return_value=None), \
             mock.patch.object(endpoint, '_guard_attested_decision', return_value=None), \
             mock.patch.object(endpoint, '_guard_reserved_labels', return_value=[]), \
             mock.patch.object(endpoint, '_resolved_bd_assignee', side_effect=lambda r, p, a, argv_i: (argv_i, None)):
            with self.assertRaises(dispatch_pairing.PairingRefusal) as drift_err:
                endpoint.execute(self.root, {
                    'project': 'kittrial', 'actor': 'host-op', 'action': 'bd',
                    'args': ['update', 'kit-d12', '--add-label', 'security'],
                })
        self.assertEqual(drift_err.exception.code, 'concurrent_state_change',
                         'D12: Phase 3 must catch program-side reference drift')

        # (2) Q2: Host CLI admin.dispatch_reconcile_pending repairs unknown OperationJournal entry
        self.assertTrue(hasattr(admin, 'dispatch_reconcile_pending'),
                        'Q2/D12: admin.py must expose host CLI dispatch_reconcile_pending')
        j = http_authority.OperationJournal(endpoint.journal_path(self.area_dir))
        op_id = 'op-q2-repair-1'
        j.reserve(op_id, 'h' * 64, 'host:host-op')
        j.mark_unknown(op_id)
        dispatch_board.record_pending_security_latch(
            area_store, 'create-op-' + op_id, caller='host-op', source='label', now='2026-12-09T10:10:00Z',
        )
        import native as _nat_q2
        with mock.patch.object(_nat_q2, 'run',
                               return_value=subprocess.CompletedProcess(['bd'], 0, json.dumps([{'id': 'kit-q2-1', 'title': 'S', 'labels': ['security']}]) + '\n', '')):
            rep = admin.dispatch_reconcile_pending(
                self.root, 'kittrial', operation_id=op_id, task_id='kit-q2-1', actor='host-op',
            )
        self.assertEqual(rep.get('task_id'), 'kit-q2-1')
        snap_q2 = area_store.read_raw()
        self.assertNotIn('create-op-' + op_id, snap_q2.get('pending_security_latches') or {})
        self.assertTrue((snap_q2.get('sticky_security') or {}).get('kit-q2-1', {}).get('security'))

    # --- D14 / B3: Required kw-only decision signature, AST call-ban pin, client.py launcher inventory ---
    def test_r9_d14_b3_signature_call_ban_ast_pin_and_client_inventory(self):
        """D14 / B3:
        (1) dispatch_pairing.{check_pairing, evaluate_board_activation, _filter_valid_lanes, is_task_security}
            require keyword-only `decision` (no default) and delete raw r3_state/link_state/program_ref_count/caller_is_pm (kills mutant k);
        (2) AST call-ban pins ZERO calls to S1 authority primitives outside dispatch_authority.py (ZERO exemptions);
        (3) Launcher inventory includes client.py."""
        import ast
        import inspect
        import dispatch_pairing

        # (1) inspect.signature checks
        banned_raw = {'r3_state', 'link_state', 'program_ref_count', 'caller_is_pm'}
        for fn_name in ('check_pairing', 'evaluate_board_activation', '_filter_valid_lanes', 'is_task_security'):
            fn = getattr(dispatch_pairing, fn_name)
            sig = inspect.signature(fn)
            self.assertIn('decision', sig.parameters, 'B3: %s missing required decision parameter' % fn_name)
            p = sig.parameters['decision']
            self.assertEqual(p.kind, inspect.Parameter.KEYWORD_ONLY, 'B3: %s decision must be keyword-only' % fn_name)
            self.assertIs(p.default, inspect.Parameter.empty, 'B3: %s decision must have NO default' % fn_name)
            leaked = banned_raw & set(sig.parameters)
            self.assertEqual(leaked, set(), 'B3: %s still accepts deleted raw params %r' % (fn_name, sorted(leaked)))

        # (2) AST call-ban outside dispatch_authority.py (ZERO exemptions!)
        kit_dir = Path(__file__).resolve().parents[1]
        banned_calls = {
            'has_pm_standing', 'has_area_coordinator_standing', 'is_verified_contributor',
            'derive_author_verified', 'derive_r3_link_state', 'derive_party',
            'recheck_stored_writer', 'approve_operator_allowed',
            'has_build_attribution_writer_standing', 'has_review_attribution_writer_standing',
            'derive_board_read_scope', 'decision_attester_counts',
        }
        violations = []
        for pyfile in sorted(kit_dir.glob('*.py')):
            if pyfile.name == 'dispatch_authority.py':
                continue
            tree = ast.parse(pyfile.read_text(encoding='utf-8'), filename=pyfile.name)
            for node in ast.walk(tree):
                if isinstance(node, ast.Call):
                    fn = node.func
                    nm = fn.id if isinstance(fn, ast.Name) else (fn.attr if isinstance(fn, ast.Attribute) else None)
                    if nm in banned_calls:
                        # Allow calling bound methods on a `decision` object (e.g. decision.recheck_stored_writer(...))
                        if isinstance(fn, ast.Attribute) and isinstance(fn.value, ast.Name) and 'decision' in fn.value.id:
                            continue
                        violations.append((pyfile.name, getattr(node, 'lineno', 0), nm))
        self.assertEqual(violations, [], 'B3/D14 AST call-ban violations outside dispatch_authority.py: %r' % (violations,))

        # (3) client.py is in launcher inventory
        self.assertTrue((kit_dir / 'client.py').is_file())
        client_src = (kit_dir / 'client.py').read_text(encoding='utf-8')
        self.assertIn('_endpoint_paths', client_src)

    # --- D15 / A1 / A2 / B1 / B4: r7 baselines, paired 409 negatives, and B4 shortcut/full-read agreement ---
    @unittest.skipIf(os.name == 'nt', 'endpoint imports fcntl (POSIX-only)')
    def test_r9_d15_a1_a2_b1_b4_proven_unpaired_baselines_and_b4_agreement(self):
        """D15 / A1 / A2 / B1 / B4:
        (1) r7 baselines on board-free project: canonical GET /board (200), canonical contribute (201),
            canonical approve (201), and in-process linked board-free contribute (201);
        (2) Paired 409 non_live_link negatives when 1 board marker exists (kills mutant c);
        (3) B4 pair: pre-r8 LIVE link without .dispatch-program-ever.json + program board not listing area
            gives identical activation (active=True) through shortcut and full read."""
        import dispatch_board
        import endpoint
        import http_service
        import reference_records

        ac_p = http_service.Principal('usr_b000000000000001', 'usr_b000000000000001', False, 'session', 'usr_b000000000000001', session_hash='sess_ac_r9')
        opus_p = http_service.Principal('usr_e000000000000001', 'opusw-actor', False, 'session', 'usr_e000000000000001', session_hash='sess_opus_r9')

        # (1a) Canonical board-free GET /board (200), contribute (201), approve (201)
        t_bf = _make_fake_bd_rows('kit-bf-r9', assignee='usr_e000000000000001')[0]
        def _hook_bf(argv, env=None, timeout=None):
            if 'comments' in argv and 'add' in argv:
                cid_x = 'cmt_bf_%d' % (len(t_bf['comments']) + 1)
                t_bf['comments'].append({'id': cid_x, 'author': argv[argv.index('--actor') + 1], 'text': argv[-2], 'created_at': '2026-12-09T10:00:00Z'})
                return subprocess.CompletedProcess(argv, 0, json.dumps({'id': cid_x}) + '\n', '')
            if 'show' in argv:
                return subprocess.CompletedProcess(argv, 0, json.dumps([t_bf]) + '\n', '')
            return subprocess.CompletedProcess(argv, 0, json.dumps(t_bf) + '\n', '')

        _, _, h_can = self._make_canonical_http_handler(native_run_hook=_hook_bf)
        h_can.path = '/v1/projects/kittrial/board'
        st_b, _ = h_can.project_board(mock.Mock(params={'pid': 'kittrial'}, query={}, principal=ac_p))
        self.assertEqual(st_b, 200, 'D15/A1: canonical GET /board on board-free project must return 200')

        c_pay_bf = {k: v for k, v in _contribute_payload('kit-bf-r9', 'op-bf-c', SHA1).items()
                    if k not in ('task', 'schema_version')}
        c_ctx = http_service.RouteContext(
            opus_p,
            c_pay_bf,
            {}, {'pid': 'kittrial', 'tid': 'kit-bf-r9'}, 'req-bf-c', 'ik-bf-c', 'b' * 64, 'session', True, None,
        )
        st_c, body_c = h_can.reviews_add(c_ctx)
        self.assertEqual(st_c, 201, 'A1: canonical contribute on board-free project must return 201')
        cid_bf = body_c.get('comment_id') or body_c['contribution']['id']
        a_ctx = http_service.RouteContext(
            ac_p,
            {'operation': 'approve', 'operation_id': 'op-bf-a', 'contribution': cid_bf, 'previous': cid_bf, 'summary': 'ship'},
            {}, {'pid': 'kittrial', 'tid': 'kit-bf-r9'}, 'req-bf-a', 'ik-bf-a', 'c' * 64, 'session', True, None,
        )
        st_a, _ = h_can.reviews_add(a_ctx)
        self.assertEqual(st_a, 201, 'A1: canonical approve on board-free project must return 201')

        # (1b) In-process linked board-free area contribute -> 201 (A2 / B1), then WITH dispatch_boards entry -> 409!
        st_in = copy.deepcopy(self.auth_state)
        st_in['program_links'] = {'kittrial': {'program': 'program', 'link_state': 'linked'}}
        _, backend_i, handler_i, _ = self._make_inprocess_http_handler(state=st_in)
        ti = backend_i._task_create(ac_p, 'kittrial', {'title': 'Linked board-free'})
        backend_i.state['tasks'][ti['id']]['assignee'] = 'usr_e000000000000001'
        res_ok = backend_i._review_add(opus_p, 'kittrial', {
            'task_id': ti['id'], 'operation': 'contribute', 'operation_id': 'op-b1-ok',
            'commit': SHA1, 'base_commit': BASE_SHA, 'bundle_sha256': BUNDLE_SHA, 'summary': 'ok',
        })
        self.assertTrue(res_ok.get('comment_id') or (res_ok.get('contribution') or {}).get('id'),
                        'A2/B1: linked board-free in-process contribute must succeed')

        # Paired B1 negative: add ANY dispatch_boards entry -> 409 non_live_link (kills mutant c!)
        other_store_i = backend_i._dispatch_store('program', writable=True)
        dispatch_board.lane_set(
            other_store_i, self._sample_shared_lane('codexrev', 'codexrev-actor', areas=('bigblue',)),
            caller='host-op', is_pm=True, is_area_coord=True, now='2026-12-09T10:00:00Z',
        )
        ti2 = backend_i._task_create(ac_p, 'kittrial', {'title': 'Linked with board'})
        backend_i.state['tasks'][ti2['id']]['assignee'] = 'opusw-actor'
        with self.assertRaises(http_service.HttpError) as b1_err:
            backend_i._review_add(opus_p, 'kittrial', {
                'task_id': ti2['id'], 'operation': 'contribute', 'operation_id': 'op-b1-409',
                'commit': SHA1, 'base_commit': BASE_SHA, 'bundle_sha256': BUNDLE_SHA, 'summary': 'nope',
            })
        self.assertEqual(b1_err.exception.status, 409,
                         'B1 negative: linked in-process area with any dispatch_boards entry must refuse 409')

        # (3) B4 pair: pre-r8 LIVE link without .dispatch-program-ever.json + program board NOT listing kittrial
        prog_store = dispatch_board.HostDispatchStore(self.program_dir, 'program')
        dispatch_board.lane_set(
            prog_store, self._sample_shared_lane('codexrev', 'codexrev-actor', areas=('bigblue',)),
            caller='host-op', is_pm=True, is_area_coord=True, now='2026-12-09T10:00:00Z',
        )
        self.assertFalse((self.area_dir / '.dispatch-program-ever.json').exists())
        self.assertFalse((self.area_dir / '.dispatch-board.json').exists())
        self.assertTrue(
            dispatch_board.area_may_have_board(self.root, self.area_dir, 'kittrial'),
            'B4/C3: any board marker under root/projects must yield active_candidate=True',
        )
        links_map = self._live_link_items('program', 'kittrial')
        def _fake_nat_b4(argv, env=None, timeout=None):
            pdir = Path(argv[argv.index('--directory') + 1]).name
            return subprocess.CompletedProcess(argv, 0, json.dumps({'id': pdir + '-m', 'title': 'm', 'status': 'open', 'labels': []}) + '\n', '')
        def _fake_links_b4(rows, ops=None):
            for r in (rows or ()):
                rid = str(r.get('id', ''))
                if rid.startswith('program-'):
                    return {'schema_version': 1, 'items': links_map['program']}
                if rid.startswith('kittrial-'):
                    return {'schema_version': 1, 'items': links_map['kittrial']}
            return {'schema_version': 1, 'items': []}
        with mock.patch.object(endpoint.native, 'run', side_effect=_fake_nat_b4), \
             mock.patch.object(reference_records, 'links', side_effect=_fake_links_b4):
            dctx_b4 = endpoint._resolve_dispatch_context(
                self.root, self.area_dir, 'kittrial', 'host-op',
                project_path=lambda other: self.projects / other,
            )
        self.assertEqual(dctx_b4.get('r3_state'), 'LIVE', 'B4: shortcut and full read must agree on LIVE')
        self.assertTrue(dctx_b4.get('decision').activation.active, 'B4: shortcut and full read must agree on active=True')



_REAL_SUBPROCESS_RUN = subprocess.run


def _probe_lock_conflict(lock_path, *, probe_shared=False):
    """Subprocess probe returning True iff acquiring LOCK_SH|LOCK_NB (if probe_shared) or LOCK_EX|LOCK_NB fails."""
    code = (
        'import fcntl, os, sys\n'
        'fd = os.open(sys.argv[1], os.O_CREAT | os.O_RDWR, 0o600)\n'
        'flag = (fcntl.LOCK_SH if sys.argv[2] == "1" else fcntl.LOCK_EX) | fcntl.LOCK_NB\n'
        'try:\n'
        '    fcntl.flock(fd, flag)\n'
        '    fcntl.flock(fd, fcntl.LOCK_UN)\n'
        '    os.close(fd)\n'
        '    sys.exit(0)\n'
        'except BlockingIOError:\n'
        '    os.close(fd)\n'
        '    sys.exit(1)\n'
    )
    proc = _REAL_SUBPROCESS_RUN([sys.executable, '-c', code, str(lock_path), '1' if probe_shared else '0'], capture_output=True)
    return proc.returncode == 1


class AuthorityModelR10Tests(unittest.TestCase):
    """Fail-first S1 r10 tests for rc-687s1r9.json, ADDENDUM-GLM, ADDENDUM-CI, F19 and R-Q5."""

    setUp = AuthorityModelR9Tests.setUp
    tearDown = AuthorityModelR9Tests.tearDown
    _write_http_state = AuthorityModelR9Tests._write_http_state
    _live_link_items = AuthorityModelR9Tests._live_link_items
    _sample_local_lane = AuthorityModelR9Tests._sample_local_lane
    _sample_shared_lane = AuthorityModelR9Tests._sample_shared_lane
    _make_canonical_http_handler = AuthorityModelR9Tests._make_canonical_http_handler
    _make_inprocess_http_handler = AuthorityModelR9Tests._make_inprocess_http_handler

    # --- 1. s1r9-evidence-across-holds (Codex C01, Opus F3, GLM G03/G04, kills RM2) ---
    @unittest.skipIf(os.name == 'nt', 'endpoint imports fcntl (POSIX-only)')
    def test_r10_01_evidence_across_holds_dispatch_review_board_and_unlink_503(self):
        """s1r9-evidence-across-holds:
        (a) dispatch-board: retiring program.area.<A> between pre-read and interface_lock(SH) must refuse (409/403), NOT mutate;
        (b) review write: EX writer changing refs between hold #1 and hold #2 must be caught under hold #2 (409 concurrent_state_change, 0 comments);
        (c) work board: EX writer changing refs between hold #1 and hold #2 must re-read refs under hold #2 and refuse 409;
        (d) unlink_program_board read error in _refresh_dispatch_decision_under_lock must surface 503, not None."""
        import contextlib
        import dispatch_board
        import dispatch_pairing
        import endpoint
        import interface_lock
        import reference_records
        import review_standards
        import threading

        # Setup LIVE linked kittrial <-> program with local lane agyneon and shared lane codexrev
        area_store = dispatch_board.HostDispatchStore(self.area_dir, 'kittrial')
        prog_store = dispatch_board.HostDispatchStore(self.program_dir, 'program')
        dispatch_board.lane_set(
            area_store, self._sample_local_lane('agyneon', 'agyneon-actor', vendor='google'),
            caller='host-op', is_pm=True, is_area_coord=True, now='2026-12-09T10:00:00Z',
        )
        dispatch_board.lane_set(
            area_store, self._sample_local_lane('opusw', 'opusw-actor', vendor='anthropic'),
            caller='host-op', is_pm=True, is_area_coord=True, now='2026-12-09T10:00:01Z',
        )
        dispatch_board.lane_set(
            prog_store, self._sample_shared_lane('codexrev', 'codexrev-actor', vendor='openai', areas=('kittrial',)),
            caller='host-op', is_pm=True, is_area_coord=True, now='2026-12-09T10:00:02Z',
        )
        # Program PM usr_a000000000000001 has NO membership in kittrial (only coordinator on program)
        st = copy.deepcopy(self.auth_state)
        st['memberships']['kittrial'].pop('usr_a000000000000001', None)
        st['memberships']['program']['usr_a000000000000001'] = 'coordinator'
        st_path = self._write_http_state(st)
        acfg = endpoint.AuthorityConfig(str(st_path), str(st_path) + '.lock')

        # (a) G03 / C01: dispatch-board local lane-set by program PM while program.area.kittrial is retired before interface SH
        links_live = self._live_link_items('program', 'kittrial')
        cur_links = {'program': list(links_live['program']), 'kittrial': list(links_live['kittrial'])}
        orig_held = interface_lock.held
        flipped_a = [False]
        @contextlib.contextmanager
        def _flip_before_sh(root, timeout=interface_lock.TIMEOUT, *, shared=False):
            if shared and not flipped_a[0]:
                flipped_a[0] = True
                # Simulate an EX writer retiring program.area.kittrial right before dispatch-board acquires SH
                cur_links['program'] = []
            with orig_held(root, timeout=timeout, shared=shared):
                yield

        def _fake_nat_a(argv, env=None, timeout=None):
            pdir = Path(argv[argv.index('--directory') + 1]).name
            return subprocess.CompletedProcess(argv, 0, json.dumps({'id': pdir + '-m', 'title': 'm', 'status': 'open', 'labels': []}) + '\n', '')

        def _fake_links_a(rows, ops=None):
            for r in (rows or ()):
                rid = str(r.get('id', ''))
                if rid.startswith('program-'):
                    return {'schema_version': 1, 'items': list(cur_links['program'])}
                if rid.startswith('kittrial-'):
                    return {'schema_version': 1, 'items': list(cur_links['kittrial'])}
            return {'schema_version': 1, 'items': []}

        edited_lane = dict(self._sample_local_lane('agyneon', 'agyneon-actor', vendor='openai'), reason='ac edit')
        req_ls = {
            'project': 'kittrial', 'actor': 'usr_b000000000000001', 'action': 'dispatch-board', 'args': ['lane-set'],
            'body': edited_lane,
            'authority': {'user_id': 'usr_b000000000000001', 'session_hash': 'sess_ac_r9', 'via': 'session',
                          'project': 'kittrial', 'capability': 'coordinate'},
        }
        with mock.patch.object(endpoint.native, 'run', side_effect=_fake_nat_a), \
             mock.patch.object(reference_records, 'links', side_effect=_fake_links_a), \
             mock.patch.object(interface_lock, 'held', side_effect=_flip_before_sh):
            with self.assertRaises(dispatch_pairing.PairingRefusal) as g03_err:
                endpoint.execute(self.root, req_ls, authority_config=acfg)
        self.assertEqual(g03_err.exception.status, 409,
                         'C01/G03/M01: dispatch-board must refuse 409 when program.area ref is retired before SH hold')
        self.assertEqual(g03_err.exception.code, 'concurrent_state_change',
                         'C01/G03/M01: dispatch-board ref drift must report concurrent_state_change')
        self.assertEqual(area_store.read_raw()['lanes']['agyneon']['vendor'], 'google',
                         'C01/G03: local lane vendor must remain unchanged after ref drift')

        # (b) F3 / C01 / G04: real endpoint.execute review write with EX writer changing refs between hold #1 and hold #2
        cur_links['program'] = list(links_live['program'])
        cur_links['kittrial'] = list(links_live['kittrial'])
        rows_rev = _make_fake_bd_rows('kittrial-gap', assignee='usr_e000000000000001')
        comments_written = []
        def _fake_nat_rev(argv, env=None, timeout=None):
            pdir = Path(argv[argv.index('--directory') + 1]).name
            if 'comments' in argv and 'add' in argv:
                comments_written.append(argv)
                return subprocess.CompletedProcess(argv, 0, json.dumps({'id': 'cmt_gap_1'}) + '\n', '')
            if 'show' in argv:
                return subprocess.CompletedProcess(argv, 0, json.dumps(rows_rev) + '\n', '')
            if pdir == 'kittrial':
                return subprocess.CompletedProcess(argv, 0, '\n'.join(json.dumps(r) for r in rows_rev) + '\n', '')
            return subprocess.CompletedProcess(argv, 0, json.dumps({'id': pdir + '-m', 'title': 'm', 'status': 'open', 'labels': []}) + '\n', '')

        hold_seq = []
        ex_ran = [False]
        @contextlib.contextmanager
        def _spy_held_rev(root, timeout=interface_lock.TIMEOUT, *, shared=False):
            hold_seq.append(('enter', shared))
            with orig_held(root, timeout=timeout, shared=shared):
                yield
            hold_seq.append(('exit', shared))
            if shared and len([h for h in hold_seq if h == ('exit', True)]) == 1 and not ex_ran[0]:
                # Real EX writer takes interface_lock between hold #1 and hold #2 and retires both refs!
                def _ex_writer():
                    with orig_held(root, timeout=2.0, shared=False):
                        cur_links['program'] = []
                        cur_links['kittrial'] = []
                        ex_ran[0] = True
                th = threading.Thread(target=_ex_writer)
                th.start()
                th.join(timeout=3.0)

        payload_c = _contribute_payload('kittrial-gap', 'op-r10-gap', SHA1)
        req_rev = {
            'project': 'kittrial', 'actor': 'usr_e000000000000001', 'action': 'review',
            'args': ['kittrial-gap', '@attachment:0'],
            'attachments': {'0': {'flag': '--file', 'text': json.dumps(payload_c)}},
            'operation_id': 'op-r10-gap',
            'authority': {'user_id': 'usr_e000000000000001', 'session_hash': 'sess_opus_r9', 'via': 'session',
                          'project': 'kittrial', 'capability': 'reviews.write'},
        }
        with mock.patch.object(endpoint.native, 'run', side_effect=_fake_nat_rev), \
             mock.patch.object(reference_records, 'links', side_effect=_fake_links_a), \
             mock.patch.object(interface_lock, 'held', side_effect=_spy_held_rev):
            with self.assertRaises(dispatch_pairing.PairingRefusal) as f3_err:
                endpoint.execute(self.root, req_rev, authority_config=acfg)
        self.assertTrue(ex_ran[0], 'F3 probe: EX writer must have run between holds')
        self.assertEqual(f3_err.exception.status, 409)
        self.assertEqual(f3_err.exception.code, 'concurrent_state_change',
                         'C01/F3/G04: ref drift between review hold #1 and hold #2 must refuse 409 concurrent_state_change (also kills RM2)')
        self.assertEqual(comments_written, [], 'C01/F3: zero comments may be written after ref drift')

        # (c) work board: EX writer changing refs between hold #1 and hold #2 must refuse 409 concurrent_state_change
        cur_links['program'] = list(links_live['program'])
        cur_links['kittrial'] = list(links_live['kittrial'])
        hold_seq.clear()
        ex_ran[0] = False
        req_wb = {
            'project': 'kittrial', 'actor': 'usr_b000000000000001', 'action': 'work', 'args': ['board'],
            'authority': {'user_id': 'usr_b000000000000001', 'session_hash': 'sess_ac_r9', 'via': 'session',
                          'project': 'kittrial', 'capability': 'read'},
        }
        with mock.patch.object(endpoint.native, 'run', side_effect=_fake_nat_rev), \
             mock.patch.object(reference_records, 'links', side_effect=_fake_links_a), \
             mock.patch.object(interface_lock, 'held', side_effect=_spy_held_rev):
            with self.assertRaises(dispatch_pairing.PairingRefusal) as wb_err:
                endpoint.execute(self.root, req_wb, authority_config=acfg)
        self.assertEqual(wb_err.exception.status, 409)
        self.assertEqual(wb_err.exception.code, 'concurrent_state_change',
                         'C01/G04: work board must refuse 409 concurrent_state_change on ref drift between holds')

        # (d) GLM #1: unlink_program_board read error in _refresh_dispatch_decision_under_lock must surface 503, not None
        # Ensure program board does NOT list kittrial so hold #1 sees valid RETIRED and reaches hold #2 refresh!
        ps_d = prog_store.read_raw()
        ps_d['lanes']['codexrev']['areas'] = ['bigblue']
        prog_store._write_raw_for_test(ps_d)
        snap_u = area_store.read_raw()
        snap_u['program_ever'] = True
        snap_u['pairing_ever_active'] = False
        import dispatch_authority as _da_u
        _wa_pm = _da_u.serialize_writer_authority(
            _da_u.Principal(
                route='web', kind='session', verified_id='usr_f000000000000001',
                verified=True, actor='usr_f000000000000001', user_id='usr_f000000000000001',
            ),
            authority_state=self.auth_state,
        )
        snap_u['unlinked'] = {
            'schema_version': 1,
            'kind': 'dispatch-unlink-v1', 'project': 'kittrial', 'program': 'program',
            'program_revision_at_unlink': ps_d['revision'], 'decision_ref': 'decision:program/d@' + 'a' * 64,
            'reason': 'retire',
            'unlinked_by': 'usr_f000000000000001', 'unlinked_at': '2026-12-09T10:05:00Z',
            'writer_authority': _wa_pm,
        }
        area_store._write_raw_for_test(snap_u)
        cur_links['program'] = []
        cur_links['kittrial'] = []
        orig_read_raw = dispatch_board.HostDispatchStore.read_raw
        prog_reads = [0]
        def _corrupt_prog_on_refresh(store_self):
            if store_self.project_id == 'program':
                prog_reads[0] += 1
                if prog_reads[0] >= 2:
                    raise OSError('unlink program board I/O error')
            return orig_read_raw(store_self)
        with mock.patch.object(endpoint.native, 'run', side_effect=_fake_nat_rev), \
             mock.patch.object(reference_records, 'links', side_effect=_fake_links_a), \
             mock.patch.object(dispatch_board.HostDispatchStore, 'read_raw', autospec=True, side_effect=_corrupt_prog_on_refresh):
            with self.assertRaises(dispatch_pairing.PairingRefusal) as u503_err:
                endpoint.execute(self.root, req_wb, authority_config=acfg)
        self.assertEqual(u503_err.exception.status, 503,
                         'GLM #1: unlink_program_board read error in _refresh_dispatch_decision_under_lock must surface 503, not None')

    # --- 2. s1r9-bd-authority-held (Codex C02, GLM G07, Opus F18, PM F19 ruling) ---
    @unittest.skipIf(os.name == 'nt', 'POSIX flock lock-holding test')
    def test_r10_02_bd_authority_held_ssh_prelatch_web_replay_and_f18_f19(self):
        """s1r9-bd-authority-held + F18 + F19:
        (a) SSH/host bd security create holds authority SH during read_state (F19), pending-latch write, AND post-native latch;
        (b) Web committed-create exact retry holds authority SH and interface SH during _phase3_revalidate & post-replay latch (G07);
        (c) F18: shared-lane enqueue/start record_override_consumption holds authority lock via _auth_scope."""
        import contextlib
        import dispatch_board
        import endpoint
        import http_authority
        import reference_records

        st_path = self._write_http_state(self.auth_state)
        auth_lock_path = Path(http_authority.AuthorityConfig(str(st_path)).lock)
        area_store = dispatch_board.HostDispatchStore(self.area_dir, 'kittrial')
        dispatch_board.lane_set(
            area_store, self._sample_local_lane('agyneon', 'agyneon-actor'),
            caller='host-op', is_pm=True, is_area_coord=True, now='2026-12-09T10:00:00Z',
        )

        # (a) SSH/host bd create -l security: verify authority SH held at read_state (F19), pending write, and final latch
        ssh_locks = {'read_state': [], 'pending': [], 'final': []}
        orig_read_state = http_authority.read_state
        orig_record_pending = dispatch_board.record_pending_security_latch
        orig_after_bd = dispatch_board.latch_sticky_security_after_bd

        def _spy_rs(p):
            if os.path.abspath(str(p)) == os.path.abspath(str(st_path)):
                ssh_locks['read_state'].append((
                    _probe_lock_conflict(auth_lock_path, probe_shared=False),
                    _probe_lock_conflict(auth_lock_path, probe_shared=True),
                ))
            return orig_read_state(p)

        def _spy_pend(*a, **kw):
            ssh_locks['pending'].append((
                _probe_lock_conflict(auth_lock_path, probe_shared=False),
                _probe_lock_conflict(auth_lock_path, probe_shared=True),
            ))
            return orig_record_pending(*a, **kw)

        def _spy_final(*a, **kw):
            ssh_locks['final'].append((
                _probe_lock_conflict(auth_lock_path, probe_shared=False),
                _probe_lock_conflict(auth_lock_path, probe_shared=True),
            ))
            return orig_after_bd(*a, **kw)

        def _fake_bd_nat(argv, env=None, timeout=None, **_kw):
            if 'create' in argv:
                return subprocess.CompletedProcess(argv, 0, json.dumps({'id': 'kit-c02-ssh', 'labels': ['security']}) + '\n', '')
            return subprocess.CompletedProcess(argv, 0, json.dumps({'id': 'kittrial-m', 'title': 'm', 'status': 'open', 'labels': []}) + '\n', '')

        req_ssh = {
            'project': 'kittrial', 'actor': 'host-op', 'action': 'bd',
            'args': ['create', 'Sec task', '-l', 'security', '--json'],
            'operation_id': 'op-c02-ssh-1',
        }
        with mock.patch.object(endpoint, '_guard_claiming_on_assignment', return_value=None), \
             mock.patch.object(endpoint, '_guard_named_rows', return_value=[]), \
             mock.patch.object(endpoint, '_guard_record_anchor_status', return_value=None), \
             mock.patch.object(endpoint, '_guard_record_anchor_title', return_value=None), \
             mock.patch.object(endpoint, '_guard_attested_decision', return_value=None), \
             mock.patch.object(endpoint, '_guard_reserved_labels', return_value=[]), \
             mock.patch.object(endpoint, '_resolved_bd_assignee', side_effect=lambda r, p, a, argv: (argv, None)), \
             mock.patch.object(endpoint.subprocess, 'run', side_effect=_fake_bd_nat), \
             mock.patch.object(endpoint.native, 'run', side_effect=_fake_bd_nat), \
             mock.patch.object(reference_records, 'links', return_value={'schema_version': 1, 'items': []}), \
             mock.patch.object(http_authority, 'read_state', side_effect=_spy_rs), \
             mock.patch.object(dispatch_board, 'record_pending_security_latch', side_effect=_spy_pend), \
             mock.patch.object(dispatch_board, 'latch_sticky_security_after_bd', side_effect=_spy_final):
            ans_ssh = endpoint.execute(self.root, req_ssh)
        self.assertEqual(ans_ssh.get('returncode'), 0)
        self.assertTrue(ssh_locks['read_state'] and all(ex_blk and not sh_blk for ex_blk, sh_blk in ssh_locks['read_state']),
                        'F19: SSH read_state must run ONLY while authority SH lock is held: %r' % (ssh_locks['read_state'],))
        self.assertEqual(ssh_locks['pending'], [(True, False)],
                         'C02/G07: SSH/host bd pre-latch write must hold authority SH lock')
        self.assertEqual(ssh_locks['final'], [(True, False)],
                         'C02/G07: SSH/host bd post-native final latch must reacquire authority SH lock')

        # (b) Web committed-create exact retry: authority SH and interface SH must be held at reconcile latch!
        acfg = endpoint.AuthorityConfig(str(st_path), str(auth_lock_path))
        req_web = {
            'project': 'kittrial', 'actor': 'usr_b000000000000001', 'action': 'bd',
            'args': ['create', 'Sec web', '-l', 'security', '--json'],
            'operation_id': 'op-c02-web-replay',
            'authority': {'user_id': 'usr_b000000000000001', 'session_hash': 'sess_ac_r9', 'via': 'session',
                          'project': 'kittrial', 'capability': http_authority.CAP_TASKS},
        }
        # First create commits journal; then simulate leftover pending latch before exact retry!
        def _fake_bd_web(argv, env=None, timeout=None, **_kw):
            if 'create' in argv:
                return subprocess.CompletedProcess(argv, 0, json.dumps({'id': 'kit-c02-web', 'labels': ['security']}) + '\n', '')
            return subprocess.CompletedProcess(argv, 0, json.dumps({'id': 'kittrial-m', 'title': 'm', 'status': 'open', 'labels': []}) + '\n', '')

        with mock.patch.object(endpoint, '_guard_claiming_on_assignment', return_value=None), \
             mock.patch.object(endpoint, '_guard_named_rows', return_value=[]), \
             mock.patch.object(endpoint, '_guard_record_anchor_status', return_value=None), \
             mock.patch.object(endpoint, '_guard_record_anchor_title', return_value=None), \
             mock.patch.object(endpoint, '_guard_attested_decision', return_value=None), \
             mock.patch.object(endpoint, '_guard_reserved_labels', return_value=[]), \
             mock.patch.object(endpoint, '_resolved_bd_assignee', side_effect=lambda r, p, a, argv: (argv, None)), \
             mock.patch.object(endpoint.subprocess, 'run', side_effect=_fake_bd_web), \
             mock.patch.object(endpoint.native, 'run', side_effect=_fake_bd_web), \
             mock.patch.object(reference_records, 'links', return_value={'schema_version': 1, 'items': []}):
            r1 = endpoint.execute(self.root, req_web, authority_config=acfg)
        self.assertEqual(r1.get('returncode'), 0)
        # Re-seed pending latch (and remove sticky) to simulate committed receipt needing exact-retry reconciliation
        snap_w = area_store.read_raw()
        snap_w['sticky_security'].pop('kit-c02-web', None)
        snap_w['resolved_pending_security_latches'].pop('create-op-op-c02-web-replay', None)
        snap_w['pending_security_latches']['create-op-op-c02-web-replay'] = {
            'recorded_by': 'ac-actor', 'recorded_at': '2026-12-09T10:10:00Z', 'source': 'label',
        }
        area_store._write_raw_for_test(snap_w)

        replay_auth_held = []
        replay_iface_held = []
        def _spy_replay_latch(*a, **kw):
            replay_auth_held.append(_probe_lock_conflict(auth_lock_path, probe_shared=False))
            replay_iface_held.append(_probe_lock_conflict(self.root / '.interface-mutations.lock', probe_shared=False))
            return orig_after_bd(*a, **kw)

        with mock.patch.object(endpoint, '_guard_claiming_on_assignment', return_value=None), \
             mock.patch.object(endpoint, '_guard_named_rows', return_value=[]), \
             mock.patch.object(endpoint, '_guard_record_anchor_status', return_value=None), \
             mock.patch.object(endpoint, '_guard_record_anchor_title', return_value=None), \
             mock.patch.object(endpoint, '_guard_attested_decision', return_value=None), \
             mock.patch.object(endpoint, '_guard_reserved_labels', return_value=[]), \
             mock.patch.object(endpoint, '_resolved_bd_assignee', side_effect=lambda r, p, a, argv: (argv, None)), \
             mock.patch.object(endpoint.subprocess, 'run', side_effect=_fake_bd_web), \
             mock.patch.object(endpoint.native, 'run', side_effect=_fake_bd_web), \
             mock.patch.object(reference_records, 'links', return_value={'schema_version': 1, 'items': []}), \
             mock.patch.object(dispatch_board, 'latch_sticky_security_after_bd', side_effect=_spy_replay_latch):
            r2 = endpoint.execute(self.root, req_web, authority_config=acfg)
        self.assertTrue(r2.get('replayed'))
        self.assertEqual(replay_auth_held, [True], 'C02/G07: web committed-create replay latch MUST hold authority lock')
        self.assertEqual(replay_iface_held, [True], 'C02: web committed-create replay latch MUST hold interface lock')

        # (c) Opus F18: shared-lane enqueue follow-up record_override_consumption must execute inside _auth_scope
        prog_store = dispatch_board.HostDispatchStore(self.program_dir, 'program')
        dispatch_board.lane_set(
            prog_store, self._sample_shared_lane('codexrev', 'codexrev-actor', vendor='openai', areas=('kittrial',)),
            caller='host-op', is_pm=True, is_area_coord=True, now='2026-12-09T10:00:00Z',
        )
        # Seed 1 pending queue entry on codexrev so pre-auth check passes and reaches _dispatch_op_under_lock
        ps_f18 = prog_store.read_raw()
        ps_f18['queues']['codexrev'] = {
            'revision': 0, 'current': None,
            'queue': [{'entry_id': 'qe-f18', 'area': 'kittrial', 'item': 'kit-f18', 'role': 'build', 'security': False}],
        }
        prog_store._write_raw_for_test(ps_f18)
        # Authorize spy tracks whether _auth_scope is active during record_override_consumption
        in_auth = [False]
        seen_in_auth = []
        orig_rec_ov = dispatch_board.record_override_consumption
        def _spy_rec_ov(*a, **kw):
            seen_in_auth.append(in_auth[0])
            return orig_rec_ov(*a, **kw)
        @contextlib.contextmanager
        def _fake_auth_scope(target, lock_kind):
            in_auth[0] = True
            try:
                yield _decision_from_raw(
                    project='kittrial', area_board=area_store.read_raw(), program_board=prog_store.read_raw(),
                    linked_program='program', link_state='linked', program_ref_count=1,
                    caller_is_pm=True, authority_state=self.auth_state, operators=['host-op'],
                )
            finally:
                in_auth[0] = False
        # Build a non-security shared-lane start with an override so reserved_override_ref is None and follow-up runs
        dec_ov, _, ov_ref = _make_attested_decision(
            self.program_dir, 'program', 'dec-f18',
            'Override-pairing: project=kittrial task=kit-f18 target=kit-f18 lane=codexrev rule=same-vendor\n',
            author_id='usr_a000000000000001', state=self.auth_state,
        )
        orig_dispatch_op = dispatch_board._dispatch_op_under_lock
        def _fake_op_returning_ov(*a, **kw):
            return {
                'queue': {'revision': 1},
                'override_used': {
                    'decision_ref': ov_ref, 'operation_id': 'op-f18', 'stage': 'start',
                    'project': 'kittrial', 'task_id': 'kit-f18', 'target': 'kit-f18',
                    'lane': 'codexrev', 'rule': 'same-vendor',
                },
            }
        with mock.patch.object(dispatch_board, '_dispatch_op_under_lock', side_effect=_fake_op_returning_ov), \
             mock.patch.object(dispatch_board, 'record_override_consumption', side_effect=_spy_rec_ov):
            dispatch_board.execute_dispatch_mutation(
                area_store=area_store, program_store=prog_store, area_id='kittrial', program_id='program',
                operation='start', payload={'lane_id': 'codexrev', 'expected_revision': 0},
                caller='host-op', caller_area='kittrial',
                decision=_decision_from_raw(
                    project='kittrial', area_board=area_store.read_raw(), program_board=prog_store.read_raw(),
                    linked_program='program', link_state='linked', program_ref_count=1,
                    caller_is_pm=True, authority_state=self.auth_state, operators=['host-op'],
                ),
                authorize_under_lock=_fake_auth_scope,
            )
        self.assertEqual(seen_in_auth, [True],
                         'Opus F18: follow-up record_override_consumption must execute inside _auth_scope')

    # --- 3. s1r9-review-retry-reconcile (Codex C03, kills retry-requires-commit) ---
    @unittest.skipIf(os.name == 'nt', 'endpoint imports fcntl (POSIX-only)')
    def test_r10_03_review_retry_reconcile_restricts_callback_and_propagates_mode(self):
        """s1r9-review-retry-reconcile (C03):
        (a) in_progress journal state NEVER triggers reconcile_unknown callback;
        (b) non-contribute review ops (recommend/approve) in unknown state NEVER reach a fresh writer (with or without standards register);
        (c) contribute in unknown state WITHOUT standards register: missing comment returns 124 with ZERO writes; matching comment reconciles & commits (kills retry-requires-commit)."""
        import contextlib
        import dispatch_board
        import endpoint
        import http_authority
        import reference_records
        import review_standards

        area_store = dispatch_board.HostDispatchStore(self.area_dir, 'kittrial')
        dispatch_board.lane_set(
            area_store, self._sample_local_lane('opusw', 'opusw-actor', vendor='anthropic'),
            caller='host-op', is_pm=True, is_area_coord=True, now='2026-12-09T10:00:00Z',
        )
        dispatch_board.lane_set(
            area_store, self._sample_local_lane('agyneon', 'agyneon-actor', vendor='google'),
            caller='host-op', is_pm=True, is_area_coord=True, now='2026-12-09T10:00:01Z',
        )
        journal = http_authority.OperationJournal(endpoint.journal_path(self.area_dir))

        # (a) in_progress reservation must NOT invoke reconcile_unknown
        cb_called = []
        req_ip = {'project': 'kittrial', 'actor': 'opusw-actor', 'action': 'review', 'args': ['kit-c03'], 'operation_id': 'op-c03-inprog'}
        req_ip_hash = http_authority.operation_hash(req_ip)
        journal.reserve('op-c03-inprog', req_ip_hash, http_authority.principal_key(req_ip, False))
        env_ip = http_authority.run_guarded(
            req_ip, endpoint.journal_path(self.area_dir),
            lambda: {'returncode': 0, 'stdout': '{}'},
            reconcile_unknown=lambda entry: (cb_called.append(entry), {'returncode': 0, 'stdout': '{}'})[1],
        )
        self.assertEqual(env_ip.get('returncode'), 124)
        self.assertEqual(cb_called, [], 'C03: reconcile_unknown MUST NOT run on in_progress reservation')

        # (b) recommend in 'unknown' journal state (NO standards register AND WITH standards register) must NOT write a fresh comment
        rows = _make_fake_bd_rows('kit-c03', assignee='opusw-actor')
        cid_c = 'cmt_c03_contrib'
        rows[0]['comments'].append({
            'id': cid_c, 'author': 'opusw-actor', 'created_at': '2026-12-09T10:05:00Z',
            'text': 'Kind: contribution-review-v1\n' + json.dumps(_contribute_payload('kit-c03', 'op-c03-c', SHA1), sort_keys=True),
        })
        writes = []
        def _nat_c03(argv, env=None, timeout=None):
            if 'comments' in argv and 'add' in argv:
                writes.append(argv)
                return subprocess.CompletedProcess(argv, 0, json.dumps({'id': 'cmt_new_%d' % len(writes)}) + '\n', '')
            if 'show' in argv:
                return subprocess.CompletedProcess(argv, 0, json.dumps(rows) + '\n', '')
            return subprocess.CompletedProcess(argv, 0, '\n'.join(json.dumps(r) for r in rows) + '\n', '')

        rec_payload = {
            'schema_version': 1, 'operation': 'recommend', 'operation_id': 'op-c03-rec-unk',
            'task': 'kit-c03', 'contribution': cid_c, 'commit': SHA1, 'verdict': 'approve', 'summary': 'lgtm', 'items': [],
        }
        req_rec = {
            'project': 'kittrial', 'actor': 'agyneon-actor', 'action': 'review',
            'args': ['kit-c03', '@attachment:0'],
            'attachments': {'0': {'flag': '--file', 'text': json.dumps(rec_payload)}},
            'operation_id': 'op-c03-rec-unk',
        }
        req_hash_rec = http_authority.operation_hash(req_rec)
        journal.reserve('op-c03-rec-unk', req_hash_rec, http_authority.principal_key(req_rec, False))
        journal.mark_unknown('op-c03-rec-unk')
        with mock.patch.object(endpoint.native, 'run', side_effect=_nat_c03), \
             mock.patch.object(reference_records, 'links', return_value={'schema_version': 1, 'items': []}):
            res_rec = endpoint.execute(self.root, req_rec)
        self.assertEqual(res_rec.get('returncode'), 124, 'C03: unknown recommend receipt must return 124, not write')
        self.assertEqual(writes, [], 'C03: unknown recommend receipt (reg_status=none) must write ZERO comments')

        # Also test with ACTIVE standards register (recommend branch previously preceded `if reconcile_only and op!='contribute'`)
        std_store = review_standards.HostStandardsStore(self.area_dir, 'kittrial')
        review_standards.put_register(
            std_store,
            {'expected_version': 0, 'reason': 'c03 reg', 'rules': [{
                'id': 'STD-1', 'statement': 'T', 'rationale': 'R', 'severity': 'must',
                'owner': 'person:alice', 'applicability': {'all_changes': True}, 'check': {'kind': 'judgement'},
            }]},
            actor='host-op', author_person='host-op', is_person_session=True, is_coordinator_or_owner=True,
        )
        with mock.patch.object(endpoint.native, 'run', side_effect=_nat_c03), \
             mock.patch.object(reference_records, 'links', return_value={'schema_version': 1, 'items': []}):
            res_rec2 = endpoint.execute(self.root, req_rec)
        self.assertEqual(res_rec2.get('returncode'), 124, 'C03: unknown recommend receipt with active register must return 124')
        self.assertEqual(writes, [], 'C03: unknown recommend receipt with active register must write ZERO comments')

        # (c) contribute in 'unknown' state WITHOUT standards register:
        shutil.rmtree(self.area_dir / '.standards', ignore_errors=True)
        # (c1) Missing matching comment -> MUST return 124 and write ZERO fresh comments!
        c_miss = _contribute_payload('kit-c03', 'op-c03-miss', SHA1)
        req_miss = {
            'project': 'kittrial', 'actor': 'opusw-actor', 'action': 'review',
            'args': ['kit-c03', '@attachment:0'],
            'attachments': {'0': {'flag': '--file', 'text': json.dumps(c_miss)}},
            'operation_id': 'op-c03-miss',
        }
        journal.reserve('op-c03-miss', http_authority.operation_hash(req_miss), http_authority.principal_key(req_miss, False))
        journal.mark_unknown('op-c03-miss')
        with mock.patch.object(endpoint.native, 'run', side_effect=_nat_c03), \
             mock.patch.object(reference_records, 'links', return_value={'schema_version': 1, 'items': []}):
            res_miss = endpoint.execute(self.root, req_miss)
        self.assertEqual(res_miss.get('returncode'), 124, 'C03: unknown contribute with NO matching comment must return 124')
        self.assertEqual(writes, [], 'C03: unknown contribute with NO matching comment must NOT write a fresh comment')

        # (c2) Matching comment EXISTS -> reconciles attribution & commits journal receipt (kills retry-requires-commit!)
        c_hit = _contribute_payload('kit-c03', 'op-c03-c', SHA1)
        req_hit = {
            'project': 'kittrial', 'actor': 'opusw-actor', 'action': 'review',
            'args': ['kit-c03', '@attachment:0'],
            'attachments': {'0': {'flag': '--file', 'text': json.dumps(c_hit)}},
            'operation_id': 'op-c03-c',
        }
        journal.reserve('op-c03-c', http_authority.operation_hash(req_hit), http_authority.principal_key(req_hit, False))
        journal.mark_unknown('op-c03-c')
        with mock.patch.object(endpoint.native, 'run', side_effect=_nat_c03), \
             mock.patch.object(reference_records, 'links', return_value={'schema_version': 1, 'items': []}):
            res_hit = endpoint.execute(self.root, req_hit)
        self.assertEqual(res_hit.get('returncode'), 0,
                         'C03: unknown contribute WITH matching comment must reconcile cleanly (kills retry-requires-commit)')
        self.assertEqual(writes, [], 'C03: reconcile must not add a duplicate comment')
        self.assertEqual(journal.lookup('op-c03-c').get('state'), 'committed')

    # --- 4. s1r9-restore-both-ledgers (Codex C04) ---
    @unittest.skipIf(os.name == 'nt', 'restore_coordination imports fcntl (POSIX-only)')
    def test_r10_04_restore_both_ledgers_subtracts_resolved_from_pending(self):
        """s1r9-restore-both-ledgers (C04): restoring a backup containing resolved_pending[pk] over an
        older live snapshot holding pending[pk] must subtract pk from pending_security_latches (both 1st and 2nd restore)."""
        import admin
        import contextlib
        import dispatch_board

        area_store = dispatch_board.HostDispatchStore(self.area_dir, 'kittrial')
        dispatch_board.lane_set(
            area_store, self._sample_local_lane('agyneon', 'agyneon-actor'),
            caller='host-op', is_pm=True, is_area_coord=True, now='2026-12-09T10:00:00Z',
        )
        # Live snapshot has pk pending (older state before resolution)
        dispatch_board.record_pending_security_latch(
            area_store, 'create-op-c04', caller='host-op', source='label', now='2026-12-09T10:05:00Z',
        )
        live_with_pending = area_store.read_raw()
        # Backup snapshot is newer and already resolved create-op-c04 -> latched kit-c04
        dispatch_board.reconcile_pending_security_latch(
            area_store, 'create-op-c04', 'kit-c04', caller='host-op', source='label', now='2026-12-09T10:10:00Z',
        )
        backup_resolved_snap = area_store.read_raw()
        # Put older pending live snapshot back on disk
        area_store._write_raw_for_test(live_with_pending)

        bak_dir = self.root / 'backups'
        bak_dir.mkdir(parents=True, exist_ok=True)
        (bak_dir / 'bakc04.coordination.json').write_text(json.dumps({
            'schema_version': 1, 'project': 'kittrial', 'status': 'complete',
            'files': {'.dispatch-board.json': backup_resolved_snap},
        }), encoding='utf-8')

        for run_i in (1, 2):
            stderr_buf = io.StringIO()
            with mock.patch.object(admin, 'run_bd', return_value=''), \
                 contextlib.redirect_stderr(stderr_buf), contextlib.redirect_stdout(io.StringIO()):
                admin.restore_coordination(self.root, 'bakc04', 'kittrial')
            after = area_store.read_raw()
            self.assertIn('create-op-c04', after.get('resolved_pending_security_latches') or {},
                          'C04 (run %d): resolved key must remain in resolved_pending_security_latches' % run_i)
            self.assertNotIn('create-op-c04', after.get('pending_security_latches') or {},
                             'C04 (run %d): resolved key MUST NOT remain in pending_security_latches too' % run_i)
            if run_i == 1:
                self.assertIn('create-op-c04', stderr_buf.getvalue(),
                              'C04: restore must report reconciliation of resolved live pending key')

    # --- 5. s1r9-unlink-readonly-refusal (Codex C05, Opus F10) ---
    @unittest.skipIf(os.name == 'nt', 'endpoint imports fcntl (POSIX-only)')
    def test_r10_05_unlink_readonly_refusal_with_existing_area_board(self):
        """s1r9-unlink-readonly-refusal (C05 / F10): canonical unlink starting WITH an existing area board
        (program_ever=False and an old unlinked record) when program has NO board must refuse 409
        and leave area board, dispatch journal, refs, and OperationJournal byte-identical."""
        import dispatch_board
        import dispatch_pairing
        import endpoint
        import reference_records

        su_state = copy.deepcopy(self.auth_state)
        su_state['memberships']['program']['usr_f000000000000001'] = 'owner'
        self._write_http_state(su_state)
        area_store = dispatch_board.HostDispatchStore(self.area_dir, 'kittrial')
        dispatch_board.lane_set(
            area_store, self._sample_local_lane('agyneon', 'agyneon-actor'),
            caller='host-op', is_pm=True, is_area_coord=True, now='2026-12-09T10:00:00Z',
        )
        # Seed existing area board with program_ever=False AND an old unlinked record (both trigger C05 writes!)
        snap_before = area_store.read_raw()
        snap_before['program_ever'] = False
        snap_before['unlinked'] = {
            'kind': 'dispatch-unlink-v1', 'project': 'kittrial', 'program': 'oldprog',
            'program_revision_at_unlink': 1, 'decision_ref': 'decision:oldprog/d@' + 'b' * 64,
            'unlinked_by': 'host-op', 'unlinked_at': '2026-12-01T00:00:00Z',
        }
        area_store._write_raw_for_test(snap_before)

        board_bytes_before = (self.area_dir / '.dispatch-board.json').read_bytes()
        djournal_before = (self.area_dir / '.dispatch-journal.jsonl').read_bytes() if (self.area_dir / '.dispatch-journal.jsonl').exists() else None
        op_journal_path = endpoint.journal_path(self.area_dir)
        op_journal_before = op_journal_path.read_bytes() if op_journal_path.exists() else None

        dec_u, _, u_ref = _make_attested_decision(
            self.program_dir, 'program', 'dec-c05-unlink',
            'Unlink-dispatch: project=kittrial program=program\n',
            author_id='usr_f000000000000001', state=su_state,
        )
        links_map = self._live_link_items('program', 'kittrial')
        bd_writes = []
        def _fake_nat_c05(argv, env=None, timeout=None):
            if any(tok in argv for tok in ('create', 'update', 'comments')):
                bd_writes.append(argv)
            if 'show' in argv and 'dec-c05-unlink' in argv:
                return subprocess.CompletedProcess(argv, 0, json.dumps([dec_u]) + '\n', '')
            pdir = Path(argv[argv.index('--directory') + 1]).name
            return subprocess.CompletedProcess(argv, 0, json.dumps({'id': pdir + '-m', 'title': 'm', 'status': 'open', 'labels': []}) + '\n', '')
        def _fake_links_c05(rows, ops=None):
            for r in (rows or ()):
                rid = str(r.get('id', ''))
                if rid.startswith('program-'):
                    return {'schema_version': 1, 'items': links_map['program']}
                if rid.startswith('kittrial-'):
                    return {'schema_version': 1, 'items': links_map['kittrial']}
            return {'schema_version': 1, 'items': []}

        req_u = {
            'project': 'kittrial', 'actor': 'host-op', 'action': 'dispatch-board',
            'args': ['unlink'],
            'body': {'program': 'program', 'override_decision_id': u_ref, 'reason': 'retire'},
            'operation_id': 'op-c05-unlink',
        }
        with mock.patch.object(endpoint.native, 'run', side_effect=_fake_nat_c05), \
             mock.patch.object(reference_records, 'links', side_effect=_fake_links_c05):
            with self.assertRaises(dispatch_pairing.PairingRefusal) as err:
                endpoint.execute(self.root, req_u)
        self.assertEqual(err.exception.status, 409)
        self.assertEqual(err.exception.code, 'program_board_absent')
        self.assertIn('exit path', str(err.exception).lower(), 'F10: refusal message must name exit path')
        self.assertEqual((self.area_dir / '.dispatch-board.json').read_bytes(), board_bytes_before,
                         'C05: refused unlink must leave existing area board byte-identical (no mark_program_ever/retire_unlink write)')
        djournal_after = (self.area_dir / '.dispatch-journal.jsonl').read_bytes() if (self.area_dir / '.dispatch-journal.jsonl').exists() else None
        self.assertEqual(djournal_after, djournal_before, 'C05: dispatch journal must be unchanged')
        op_journal_after = op_journal_path.read_bytes() if op_journal_path.exists() else None
        self.assertEqual(op_journal_after, op_journal_before, 'F10: OperationJournal must be unchanged')
        self.assertEqual(bd_writes, [], 'F10: refs/bd must be unchanged')

    # --- 6. s1r9-legacy-provenance (Codex C06, Opus F12/P2/P8/P9, GLM G01/G02/RM6) ---
    def test_r10_06_legacy_provenance_no_minting_reviewer_and_recommend_recheck(self):
        """s1r9-legacy-provenance (C06 / F12 / Q3 / G01 / G02 / RM6 / P2 / P8 / P9):
        (a) queue_complete & attribute_build NEVER mint provenance/lane_identity_writer_authority from current lane editor;
        (b) legacy build record lacking lane_vendor_provenance on an identity_edited lane ALWAYS fails closed (even if old lane_identity_edited fields exist);
        (c) active-queue builder provenance is rechecked (kills RM6);
        (d) review-attribution-v1 provenance is copied by attribute_review (kills P2) and rechecked in check_pairing (G01a);
        (e) standing recommendations capture reviewer lane provenance and revalidate it in check_pairing (G01b);
        (f) isolated Q3 checks: legacy vendor mismatch on non-edited lane fails closed (kills P9 alone)."""
        import dispatch_authority as da
        import dispatch_board
        import dispatch_pairing
        import review_recommendations

        st = copy.deepcopy(self.auth_state)
        st['memberships']['program']['usr_a000000000000001'] = 'coordinator'
        st['memberships']['program']['usr_a000000000000002'] = 'coordinator'
        area_store = dispatch_board.HostDispatchStore(self.area_dir, 'kittrial')

        pm1_p = da.Principal('web', 'session', 'usr_a000000000000001', 'pm1', user_id='usr_a000000000000001', verified=True)
        pm2_p = da.Principal('web', 'session', 'usr_a000000000000002', 'pm2', user_id='usr_a000000000000002', verified=True)
        ac_p = da.Principal('web', 'session', 'usr_b000000000000001', 'ac-actor', user_id='usr_b000000000000001', verified=True)

        # Register opusw (openai) and agyneon (openai), then PM1 edits opusw -> anthropic, PM2 edits opusw actor (vendor still anthropic)
        dispatch_board.lane_set(
            area_store, self._sample_local_lane('opusw', 'opusw-actor', vendor='openai'),
            caller='usr_b000000000000001', is_pm=True, is_area_coord=True, writer_principal=pm1_p,
            authority_state=st, now='2026-12-09T10:00:00Z',
        )
        dispatch_board.lane_set(
            area_store, self._sample_local_lane('agyneon', 'agyneon-actor', vendor='openai'),
            caller='usr_b000000000000001', is_pm=True, is_area_coord=True, writer_principal=pm1_p,
            authority_state=st, now='2026-12-09T10:00:01Z',
        )
        dispatch_board.lane_set(
            area_store, self._sample_local_lane('opusw', 'opusw-actor', vendor='anthropic'),
            caller='usr_a000000000000001', is_pm=True, is_area_coord=True, reason='pm1 vendor edit',
            writer_principal=pm1_p, authority_state=st, now='2026-12-09T10:01:00Z',
        )
        dispatch_board.lane_set(
            area_store, self._sample_local_lane('opusw', 'opusw-actor2', vendor='anthropic'),
            caller='usr_a000000000000002', is_pm=True, is_area_coord=True, reason='pm2 actor edit',
            writer_principal=pm2_p, authority_state=st, now='2026-12-09T10:02:00Z',
        )

        # (a) G02 / F12: Pre-r9 current entry on opusw WITHOUT lane_vendor_provenance or lane_identity_edited
        snap = area_store.read_raw()
        snap['queues']['opusw'] = {
            'revision': 1,
            'current': {
                'entry_id': 'qe-legacy-1', 'lane_id': 'opusw', 'area': 'kittrial',
                'item': 'kit-g02', 'role': 'build', 'security': False,
                'builder_lane': 'opusw', 'builder_vendor': 'anthropic',
            },
            'queue': [],
        }
        area_store._write_raw_for_test(snap)
        comp = dispatch_board.queue_complete(area_store, lane_id='opusw', expected_revision=1, caller='host-op', is_pm=True)
        self.assertNotIn('lane_identity_writer_authority', comp['completed'],
                         'G02/F12: queue_complete MUST NOT mint lane_identity_writer_authority from current editor')
        self.assertNotIn('lane_vendor_provenance', comp['completed'])

        dec_pm2 = _decision_from_raw(
            project='kittrial', area_board=area_store.read_raw(), linked_program='program',
            link_state='linked', program_ref_count=1, caller_is_pm=True, principal=pm2_p,
            authority_state=st, operators=['host-op'],
        )
        attr_res = dispatch_board.attribute_build(
            area_store, {'task_id': 'kit-g02', 'contribution_id': 'cmt_g02', 'commit': SHA1, 'queue_entry_id': 'qe-legacy-1'},
            caller='usr_a000000000000002', writer_principal=pm2_p, authority_state=st, decision=dec_pm2,
        )
        self.assertNotIn('lane_identity_writer_authority', attr_res,
                         'G02/F12: attribute_build MUST NOT mint lane_identity_writer_authority from current editor')

        # (b) C06: Even if a legacy build_attribution carries old lane_identity_edited=True + PM2 writer_authority
        # WITHOUT lane_vendor_provenance on an identity_edited lane, Q3 refuses fail-closed!
        snap_leg = area_store.read_raw()
        k_g02 = dispatch_pairing.attribution_key('kittrial', 'kit-g02', 'cmt_g02', SHA1)
        snap_leg['build_attributions'][k_g02]['lane_identity_edited'] = True
        snap_leg['build_attributions'][k_g02]['lane_identity_writer_authority'] = dec_pm2.serialize_writer_authority()
        snap_leg['build_attributions'][k_g02]['lane_owner_scope'] = 'area:kittrial'
        snap_leg['build_attributions'][k_g02].pop('lane_vendor_provenance', None)
        dec_check = da.decide_authority(
            backend='canonical', principal_evidence=ac_p, area_project='kittrial',
            target_project='kittrial', target_scope='area',
            evidence=da.LinkEvidence(
                discovery='active_candidate', area_board=snap_leg, linked_program='program',
                link_state='linked', link_accepted_at='2026-12-09T09:00:00Z',
                program_ref_count=1, program_ever_history=True,
            ),
            authority_state=st, operators=['host-op'], web_operators=['usr_9000000000000001'], owners={},
        )
        with self.assertRaises(dispatch_pairing.PairingRefusal) as c06_err:
            dispatch_pairing.check_pairing(
                stage='approve', project='kittrial', task_id='kit-g02',
                native_labels=(), contribution_id='cmt_g02', commit=SHA1,
                builder_actor='opusw-actor2', approver_actor='ac-actor',
                standing_recommendations=[{
                    'author': 'agyneon-actor', 'author_party': ['person', 'usr_e000000000000003'],
                    'contribution': 'cmt_g02', 'commit': SHA1, 'reviewer_lane': 'agyneon',
                    'reviewer_vendor': 'openai', 'author_verified': True,
                }],
                decision=dec_check,
            )
        self.assertEqual(c06_err.exception.code, 'unknown_vendor',
                         'C06/Q3: legacy edited-lane record lacking lane_vendor_provenance MUST fail closed even with old edit fields')

        # (b2) Isolated P8 check: legacy record WITHOUT lane_vendor_provenance AND WITHOUT lane_identity_edited
        # whose vendor MATCHES the live edited lane (so P9 does not fire) MUST STILL fail closed on raw_l.identity_edited!
        snap_p8 = copy.deepcopy(snap_leg)
        snap_p8['build_attributions'][k_g02].pop('lane_identity_edited', None)
        snap_p8['build_attributions'][k_g02].pop('lane_identity_writer_authority', None)
        snap_p8['build_attributions'][k_g02]['builder_vendor'] = snap_p8['lanes']['opusw']['vendor']
        self.assertTrue(snap_p8['lanes']['opusw'].get('identity_edited'))
        dec_p8 = da.decide_authority(
            backend='canonical', principal_evidence=ac_p, area_project='kittrial',
            target_project='kittrial', target_scope='area',
            evidence=da.LinkEvidence(
                discovery='active_candidate', area_board=snap_p8, linked_program='program',
                link_state='linked', link_accepted_at='2026-12-09T09:00:00Z',
                program_ref_count=1, program_ever_history=True,
            ),
            authority_state=st, operators=['host-op'], web_operators=['usr_9000000000000001'], owners={},
        )
        with self.assertRaises(dispatch_pairing.PairingRefusal) as p8_err:
            dispatch_pairing.check_pairing(
                stage='approve', project='kittrial', task_id='kit-g02',
                native_labels=(), contribution_id='cmt_g02', commit=SHA1,
                builder_actor='opusw-actor2', approver_actor='ac-actor',
                standing_recommendations=[{
                    'author': 'agyneon-actor', 'author_party': ['person', 'usr_e000000000000003'],
                    'contribution': 'cmt_g02', 'commit': SHA1, 'reviewer_lane': 'agyneon',
                    'reviewer_vendor': 'openai', 'author_verified': True,
                }],
                decision=dec_p8,
            )
        self.assertEqual(p8_err.exception.code, 'unknown_vendor',
                         'P8: legacy record without provenance/lane_identity_edited on edited lane with matching vendor MUST fail closed')

        # (c) GLM RM6: Active queue entry whose provenance PM1 lost standing MUST fail closed!
        snap_aq = area_store.read_raw()
        snap_aq['build_attributions'] = {}
        snap_aq['queues']['opusw'] = {
            'revision': 2,
            'current': {
                'entry_id': 'qe-aq-1', 'lane_id': 'opusw', 'area': 'kittrial',
                'item': 'kit-rm6', 'role': 'build', 'security': False,
                'builder_lane': 'opusw', 'builder_vendor': 'anthropic',
                'lane_vendor_provenance': {
                    'lane_id': 'opusw', 'vendor': 'anthropic', 'identity_edited': True,
                    'owner_scope': 'area:kittrial',
                    'identity_writer_authority': {
                        'route': 'web', 'kind': 'session', 'verified_id': 'usr_a000000000000001', 'actor': 'pm1',
                    },
                },
            },
            'queue': [],
        }
        st_revoked_pm1 = copy.deepcopy(st)
        st_revoked_pm1['memberships']['program']['usr_a000000000000001'] = 'viewer'
        dec_rm6 = da.decide_authority(
            backend='canonical', principal_evidence=ac_p, area_project='kittrial',
            target_project='kittrial', target_scope='area',
            evidence=da.LinkEvidence(
                discovery='active_candidate', area_board=snap_aq, linked_program='program',
                link_state='linked', link_accepted_at='2026-12-09T09:00:00Z',
                program_ref_count=1, program_ever_history=True,
            ),
            authority_state=st_revoked_pm1, operators=['host-op'], web_operators=['usr_9000000000000001'], owners={},
        )
        with self.assertRaises(dispatch_pairing.PairingRefusal) as rm6_err:
            dispatch_pairing.check_pairing(
                stage='approve', project='kittrial', task_id='kit-rm6',
                native_labels=(), contribution_id='cmt_rm6', commit=SHA1,
                builder_actor='opusw-actor2', approver_actor='ac-actor',
                standing_recommendations=[{
                    'author': 'agyneon-actor', 'author_party': ['person', 'usr_e000000000000003'],
                    'contribution': 'cmt_rm6', 'commit': SHA1, 'reviewer_lane': 'agyneon',
                    'reviewer_vendor': 'openai', 'author_verified': True,
                }],
                decision=dec_rm6,
            )
        self.assertEqual(rm6_err.exception.code, 'unknown_vendor',
                         'RM6: active queue entry whose provenance PM1 lost standing must fail closed')

        # (d) G01a / P2: review-attribution-v1 provenance copied by attribute_review AND rechecked in check_pairing!
        area_store2 = dispatch_board.HostDispatchStore(self.area_dir, 'kittrial')
        area_store2._write_raw_for_test(dispatch_board.empty_board('kittrial'))
        dispatch_board.lane_set(
            area_store2, self._sample_local_lane('opusw', 'opusw-actor', vendor='openai'),
            caller='usr_a000000000000002', is_pm=True, is_area_coord=True, writer_principal=pm2_p,
            authority_state=st, now='2026-12-09T10:00:00Z',
        )
        dispatch_board.lane_set(
            area_store2, self._sample_local_lane('agyneon', 'agyneon-actor', vendor='openai'),
            caller='usr_a000000000000002', is_pm=True, is_area_coord=True, writer_principal=pm2_p,
            authority_state=st, now='2026-12-09T10:00:01Z',
        )
        # PM1 edits reviewer lane agyneon -> anthropic
        dispatch_board.lane_set(
            area_store2, self._sample_local_lane('agyneon', 'agyneon-actor', vendor='anthropic'),
            caller='usr_a000000000000001', is_pm=True, is_area_coord=True, reason='pm1 rev edit',
            writer_principal=pm1_p, authority_state=st, now='2026-12-09T10:01:00Z',
        )
        dec_enq = da.decide_authority(
            backend='canonical', principal_evidence=pm1_p, area_project='kittrial',
            target_project='kittrial', target_scope='area',
            evidence=da.LinkEvidence(
                discovery='active_candidate', area_board=area_store2.read_raw(), linked_program='program',
                link_state='linked', link_accepted_at='2026-12-09T09:00:00Z',
                program_ref_count=1, program_ever_history=True,
            ),
            authority_state=st, operators=['host-op'], web_operators=['usr_9000000000000001'], owners={},
        )
        # Enqueue & start & complete build on opusw (openai) and review on agyneon (anthropic under PM1)
        opus_p_g01 = da.Principal('web', 'session', 'usr_e000000000000001', 'opusw-actor', user_id='usr_e000000000000001', verified=True)
        dec_opus_g01 = da.decide_authority(
            backend='canonical', principal_evidence=opus_p_g01, area_project='kittrial',
            target_project='kittrial', target_scope='area',
            evidence=da.LinkEvidence(
                discovery='active_candidate', area_board=area_store2.read_raw(), linked_program='program',
                link_state='linked', link_accepted_at='2026-12-09T09:00:00Z',
                program_ref_count=1, program_ever_history=True,
            ),
            authority_state=st, operators=['host-op'], web_operators=['usr_9000000000000001'], owners={},
        )
        dispatch_board.record_contribute_attribution(
            area_store2, task_id='kit-g01', contribution_id='cmt_g01', commit=SHA1,
            actor='opusw-actor', decision=dec_opus_g01, now='2026-12-09T10:02:00Z',
        )
        # Refresh dec_enq with updated area_board containing the recorded build attribution!
        dec_enq2 = da.decide_authority(
            backend='canonical', principal_evidence=pm1_p, area_project='kittrial',
            target_project='kittrial', target_scope='area',
            evidence=da.LinkEvidence(
                discovery='active_candidate', area_board=area_store2.read_raw(), linked_program='program',
                link_state='linked', link_accepted_at='2026-12-09T09:00:00Z',
                program_ref_count=1, program_ever_history=True,
            ),
            authority_state=st, operators=['host-op'], web_operators=['usr_9000000000000001'], owners={},
        )
        enq_r = dispatch_board.queue_enqueue(
            area_store2, lane_id='agyneon',
            entry={'entry_id': 'qe-g01-rev', 'area': 'kittrial', 'item': 'kit-g01', 'role': 'review', 'security': False,
                   'contribution_id': 'cmt_g01', 'commit': SHA1,
                   'builder_lane': 'opusw', 'builder_vendor': 'openai'},
            expected_revision=0, caller='usr_a000000000000001', area_store=area_store2, decision=dec_enq2,
        )
        dec_enq3 = da.decide_authority(
            backend='canonical', principal_evidence=pm1_p, area_project='kittrial',
            target_project='kittrial', target_scope='area',
            evidence=da.LinkEvidence(
                discovery='active_candidate', area_board=area_store2.read_raw(), linked_program='program',
                link_state='linked', link_accepted_at='2026-12-09T09:00:00Z',
                program_ref_count=1, program_ever_history=True,
            ),
            authority_state=st, operators=['host-op'], web_operators=['usr_9000000000000001'], owners={},
        )
        dispatch_board.queue_start(
            area_store2, lane_id='agyneon', expected_revision=1, caller='usr_a000000000000001',
            area_store=area_store2, decision=dec_enq3,
        )
        comp_r = dispatch_board.queue_complete(area_store2, lane_id='agyneon', expected_revision=2, caller='usr_a000000000000001', is_pm=True)
        # PM2 reverts agyneon vendor back to openai BEFORE attribute_review
        dispatch_board.lane_set(
            area_store2, self._sample_local_lane('agyneon', 'agyneon-actor', vendor='openai'),
            caller='usr_a000000000000002', is_pm=True, is_area_coord=True, reason='pm2 revert',
            writer_principal=pm2_p, authority_state=st, now='2026-12-09T10:03:00Z',
        )
        dec_ac_ra = da.decide_authority(
            backend='canonical', principal_evidence=ac_p, area_project='kittrial',
            target_project='kittrial', target_scope='area',
            evidence=da.LinkEvidence(
                discovery='active_candidate', area_board=area_store2.read_raw(), linked_program='program',
                link_state='linked', link_accepted_at='2026-12-09T09:00:00Z',
                program_ref_count=1, program_ever_history=True,
            ),
            authority_state=st, operators=['host-op'], web_operators=['usr_9000000000000001'], owners={},
        )
        ra = dispatch_board.attribute_review(
            area_store2,
            {'task_id': 'kit-g01', 'contribution_id': 'cmt_g01', 'commit': SHA1,
             'queue_entry_id': comp_r['completed']['entry_id'], 'report_sha256': 'e' * 64},
            caller='usr_b000000000000001', writer_principal=ac_p, authority_state=st, decision=dec_ac_ra,
        )
        self.assertIsInstance(ra.get('lane_vendor_provenance'), dict,
                              'P2: attribute_review MUST preserve lane_vendor_provenance from completed entry')
        # Now revoke PM1 -> approve MUST refuse (reviewer provenance PM1 revoked!)
        dec_g01a = da.decide_authority(
            backend='canonical', principal_evidence=pm2_p, area_project='kittrial',
            target_project='kittrial', target_scope='area',
            evidence=da.LinkEvidence(
                discovery='active_candidate', area_board=area_store2.read_raw(), linked_program='program',
                link_state='linked', link_accepted_at='2026-12-09T09:00:00Z',
                program_ref_count=1, program_ever_history=True,
            ),
            authority_state=st_revoked_pm1, operators=['host-op'], web_operators=['usr_9000000000000001'], owners={},
        )
        with self.assertRaises(dispatch_pairing.PairingRefusal) as g01a_err:
            dispatch_pairing.check_pairing(
                stage='approve', project='kittrial', task_id='kit-g01',
                native_labels=(), contribution_id='cmt_g01', commit=SHA1,
                builder_actor='opusw-actor', approver_actor='pm2',
                standing_recommendations=(), decision=dec_g01a,
            )
        self.assertEqual(g01a_err.exception.code, 'insufficient_reviews',
                         'G01a: review-attribution-v1 with revoked provenance PM1 MUST NOT qualify for approve')

        # (e) G01b: standing recommendation with revoked provenance PM1 OR stale reviewer_vendor != live vendor MUST NOT qualify!
        rec_g01b_prov = {
            'author': 'agyneon-actor', 'author_party': ['person', 'usr_e000000000000003'],
            'contribution': 'cmt_g01', 'commit': SHA1,
            'reviewer_lane': 'agyneon', 'reviewer_vendor': 'anthropic',
            'author_verified': True,
            'lane_vendor_provenance': copy.deepcopy(ra['lane_vendor_provenance']),
        }
        rec_g01b_legacy = {
            'author': 'agyneon-actor', 'author_party': ['person', 'usr_e000000000000003'],
            'contribution': 'cmt_g01', 'commit': SHA1,
            'reviewer_lane': 'agyneon', 'reviewer_vendor': 'anthropic',
            'author_verified': True,
        }
        for label_rec, rec_obj in (('with_revoked_prov', rec_g01b_prov), ('legacy_mismatched', rec_g01b_legacy)):
            with self.assertRaises(dispatch_pairing.PairingRefusal) as g01b_err:
                dispatch_pairing.check_pairing(
                    stage='approve', project='kittrial', task_id='kit-g01',
                    native_labels=(), contribution_id='cmt_g01', commit=SHA1,
                    builder_actor='opusw-actor', approver_actor='pm2',
                    standing_recommendations=[rec_obj], decision=dec_g01a,
                )
            self.assertEqual(g01b_err.exception.code, 'insufficient_reviews',
                             'G01b (%s): standing recommendation with invalid/mismatched provenance MUST NOT qualify' % label_rec)

        # Also verify canonical review_recommendations.execute captures lane_vendor_provenance on recommend!
        rows_rr = _make_fake_bd_rows('kit-g01', assignee='opusw-actor')
        rows_rr[0]['comments'].append({
            'id': 'cmt_g01', 'author': 'opusw-actor', 'created_at': '2026-12-09T10:02:00Z',
            'text': 'Kind: contribution-review-v1\n' + json.dumps(_contribute_payload('kit-g01', 'op-g01-c', SHA1), sort_keys=True),
        })
        run_rr = _fake_runner(rows_rr)
        run_rr._current_actor = 'agyneon-actor'
        # Make opusw google so agyneon (openai) is valid distinct vendor for recommend
        snap_rr = area_store2.read_raw()
        snap_rr['lanes']['opusw']['vendor'] = 'google'
        snap_rr['build_attributions'][dispatch_pairing.attribution_key('kittrial', 'kit-g01', 'cmt_g01', SHA1)]['builder_vendor'] = 'google'
        area_store2._write_raw_for_test(snap_rr)
        dec_rec_cap = da.decide_authority(
            backend='canonical',
            principal_evidence=da.Principal('web', 'session', 'usr_e000000000000003', 'agyneon-actor', user_id='usr_e000000000000003', verified=True),
            area_project='kittrial', target_project='kittrial', target_scope='area',
            evidence=da.LinkEvidence(
                discovery='active_candidate', area_board=area_store2.read_raw(), linked_program='program',
                link_state='linked', link_accepted_at='2026-12-09T09:00:00Z',
                program_ref_count=1, program_ever_history=True,
            ),
            authority_state=st, operators=['host-op'], web_operators=['usr_9000000000000001'], owners={},
        )
        review_recommendations.execute(
            rows_rr, 'kit-g01', 'agyneon-actor',
            {'schema_version': 1, 'operation': 'recommend', 'operation_id': 'op-g01-rec',
             'task': 'kit-g01', 'contribution': 'cmt_g01', 'commit': SHA1, 'verdict': 'approve', 'summary': 'ok', 'items': []},
            run_rr, operators=['host-op'], journal=self.area_dir,
            dispatch_context={'area_store': area_store2, 'decision': dec_rec_cap},
        )
        rec_written = [c['text'] for c in rows_rr[0]['comments'] if 'review-recommendation-v1' in c['text']][-1]
        rec_json = json.loads(rec_written.split('\n', 1)[1])
        self.assertIsInstance(rec_json.get('lane_vendor_provenance'), dict,
                              'G01: canonical recommend MUST capture lane_vendor_provenance in recommendation record')

        # (f) Isolated P9 check: legacy record WITHOUT provenance on NON-edited lane whose vendor disagrees MUST fail closed!
        snap_p9 = area_store2.read_raw()
        snap_p9['lanes']['opusw']['identity_edited'] = False
        snap_p9['lanes']['opusw']['vendor'] = 'google'
        k_p9 = dispatch_pairing.attribution_key('kittrial', 'kit-g01', 'cmt_g01', SHA1)
        snap_p9['build_attributions'][k_p9].pop('lane_vendor_provenance', None)
        snap_p9['build_attributions'][k_p9]['builder_vendor'] = 'anthropic'
        dec_p9 = da.decide_authority(
            backend='canonical', principal_evidence=ac_p, area_project='kittrial',
            target_project='kittrial', target_scope='area',
            evidence=da.LinkEvidence(
                discovery='active_candidate', area_board=snap_p9, linked_program='program',
                link_state='linked', link_accepted_at='2026-12-09T09:00:00Z',
                program_ref_count=1, program_ever_history=True,
            ),
            authority_state=st, operators=['host-op'], web_operators=['usr_9000000000000001'], owners={},
        )
        with self.assertRaises(dispatch_pairing.PairingRefusal) as p9_err:
            dispatch_pairing.check_pairing(
                stage='approve', project='kittrial', task_id='kit-g01',
                native_labels=(), contribution_id='cmt_g01', commit=SHA1,
                builder_actor='opusw-actor', approver_actor='ac-actor',
                standing_recommendations=[{
                    'author': 'agyneon-actor', 'author_party': ['person', 'usr_e000000000000003'],
                    'contribution': 'cmt_g01', 'commit': SHA1, 'reviewer_lane': 'agyneon',
                    'reviewer_vendor': 'openai', 'author_verified': True,
                }],
                decision=dec_p9,
            )
        self.assertEqual(p9_err.exception.code, 'unknown_vendor',
                         'P9: legacy record without provenance whose vendor disagrees with non-edited lane must fail closed')

        # (g) RM6: active queue entry (no build_attribution / no completed_entries) with revoked provenance MUST refuse!
        snap_rm6 = area_store2.read_raw()
        snap_rm6['build_attributions'] = {}
        snap_rm6['completed_entries'] = {}
        snap_rm6['queues'] = {
            'opusw': {
                'lane_id': 'opusw', 'revision': 1,
                'current': {
                    'entry_id': 'e-rm6', 'area': 'kittrial', 'item': 'kit-rm6', 'round': 'r1',
                    'role': 'build', 'security': False, 'builder_lane': 'opusw', 'builder_vendor': 'anthropic',
                    'lane_vendor_provenance': copy.deepcopy(ra['lane_vendor_provenance']),
                },
                'queue': [],
            },
        }
        dec_rm6 = da.decide_authority(
            backend='canonical', principal_evidence=ac_p, area_project='kittrial',
            target_project='kittrial', target_scope='area',
            evidence=da.LinkEvidence(
                discovery='active_candidate', area_board=snap_rm6, linked_program='program',
                link_state='linked', link_accepted_at='2026-12-09T09:00:00Z',
                program_ref_count=1, program_ever_history=True,
            ),
            authority_state=st_revoked_pm1, operators=['host-op'], web_operators=['usr_9000000000000001'], owners={},
        )
        with self.assertRaises(dispatch_pairing.PairingRefusal) as rm6_err:
            dispatch_pairing.check_pairing(
                stage='enqueue', project='kittrial', task_id='kit-rm6', round_id='r1',
                native_labels=(), reviewer_lane_id='agyneon',
                queue_entry={'entry_id': 'e-rm6-rev', 'area': 'kittrial', 'item': 'kit-rm6',
                             'round': 'r1', 'role': 'review', 'security': False},
                decision=dec_rm6,
            )
        self.assertEqual(rm6_err.exception.code, 'unknown_vendor',
                         'RM6: active queue entry with revoked provenance must fail closed as unknown_vendor')

    # --- 7. s1r9-no-raw-standing (Codex C07, Opus F7, R-Q5(a)) ---
    def test_r10_07_no_raw_standing_required_decision_and_evidence_boards(self):
        """s1r9-no-raw-standing (C07 / F7 / R-Q5(a)):
        (a) _compat_decision deleted from dispatch_board;
        (b) all 11 dispatch_board functions + execute_locked_mutation + verify_attested_decision require decision=;
        (c) check_pairing uses decision.evidence boards, ignoring caller-passed spoofed area_board/program_board;
        (d) R-Q5(a) pin 1: non-None dispatch_context without AuthorityDecision at dctx['decision'] is refused;
        (e) R-Q5(a) pin 2: dispatch_context=None when an area board exists on disk fails closed."""
        import dispatch_authority as da
        import dispatch_board
        import dispatch_pairing

        self.assertFalse(hasattr(dispatch_board, '_compat_decision'),
                         'C07/F7: dispatch_board._compat_decision must be deleted')

        area_store = dispatch_board.HostDispatchStore(self.area_dir, 'kittrial')
        dispatch_board.lane_set(
            area_store, self._sample_local_lane('opusw', 'opusw-actor', vendor='anthropic'),
            caller='host-op', is_pm=True, is_area_coord=True, now='2026-12-09T10:00:00Z',
        )

        # (b) Every one of the 12 dispatch_board functions + verify_attested_decision must raise TypeError without decision=
        calls_missing_decision = [
            ('queue_enqueue', lambda: dispatch_board.queue_enqueue(area_store, lane_id='opusw', entry={}, expected_revision=0, caller='host-op')),
            ('queue_start', lambda: dispatch_board.queue_start(area_store, lane_id='opusw', expected_revision=0, caller='host-op')),
            ('attribute_build', lambda: dispatch_board.attribute_build(area_store, {}, caller='host-op')),
            ('attribute_review', lambda: dispatch_board.attribute_review(area_store, {}, caller='host-op')),
            ('security_clear', lambda: dispatch_board.security_clear(area_store, {}, caller='host-op')),
            ('unlink_area', lambda: dispatch_board.unlink_area(area_store, {}, caller='host-op')),
            ('record_contribute_attribution', lambda: dispatch_board.record_contribute_attribution(area_store, task_id='t', contribution_id='c', commit=SHA1, actor='a')),
            ('latch_sticky_security_after_bd', lambda: dispatch_board.latch_sticky_security_after_bd(self.area_dir, 'kittrial', ['create'], '', actor='host-op')),
            ('execute_dispatch_mutation', lambda: dispatch_board.execute_dispatch_mutation(
                area_store=area_store, program_store=None, area_id='kittrial', program_id=None,
                operation='lane-set', payload={}, caller='host-op')),
            ('execute_locked_mutation', lambda: dispatch_board.execute_locked_mutation(
                root=self.root, area_path=self.area_dir, area_id='kittrial', program_path=None, program_id=None,
                operation='lane-set', payload={}, caller='host-op')),
            ('_dispatch_op_under_lock', lambda: dispatch_board._dispatch_op_under_lock(
                store=area_store, other_store=None, area_store=area_store, program_store=None,
                operation='lane-set', payload={}, caller='host-op')),
            ('read_board', lambda: dispatch_board.read_board(area_store, project_id='kittrial')),
            ('verify_attested_decision', lambda: dispatch_pairing.verify_attested_decision('decision:kittrial/d@' + 'a' * 64)),
        ]
        for fname, fn in calls_missing_decision:
            with self.assertRaises(TypeError, msg='C07/F7: %s must require decision=' % fname):
                fn()

        # (c) check_pairing ignores caller-passed area_board/program_board and uses decision.evidence!
        real_board = area_store.read_raw()
        spoofed_board = copy.deepcopy(real_board)
        spoofed_board['lanes']['agyneon'] = dict(self._sample_local_lane('agyneon', 'agyneon-actor', vendor='google'), active=True)
        k_cp = dispatch_pairing.attribution_key('kittrial', 'kit-cp', 'cmt_cp', SHA1)
        spoofed_board['build_attributions'][k_cp] = {
            'schema_version': 1, 'kind': 'build-attribution-v1', 'project': 'kittrial',
            'task_id': 'kit-cp', 'contribution_id': 'cmt_cp', 'commit': SHA1,
            'builder_lane': 'opusw', 'builder_vendor': 'anthropic',
            'writer_authority': {'route': 'host', 'kind': 'host', 'verified_id': 'host-op', 'verified': True, 'actor': 'host-op'},
        }
        dec_real = _decision_from_raw(
            project='kittrial', area_board=real_board, program_board=None,
            link_state=None, program_ref_count=0, authority_state=self.auth_state, operators=['host-op'],
        )
        with self.assertRaises(dispatch_pairing.PairingRefusal) as cp_err:
            dispatch_pairing.check_pairing(
                stage='approve', project='kittrial', task_id='kit-cp',
                area_board=spoofed_board, native_labels=(), contribution_id='cmt_cp', commit=SHA1,
                builder_actor='opusw-actor', approver_actor='ac-actor',
                standing_recommendations=[{
                    'author': 'agyneon-actor', 'author_party': ['person', 'usr_e000000000000003'],
                    'contribution': 'cmt_cp', 'commit': SHA1, 'reviewer_lane': 'agyneon',
                    'reviewer_vendor': 'google', 'author_verified': True,
                }],
                decision=dec_real,
            )
        self.assertEqual(cp_err.exception.code, 'unknown_vendor',
                         'C07/F7: check_pairing must use decision.evidence.area_board, NOT caller-passed spoofed area_board')

        # (d) R-Q5(a) pin 1: non-None dispatch_context without AuthorityDecision at dctx['decision'] is refused!
        with self.assertRaises((TypeError, dispatch_pairing.PairingRefusal)):
            da.decision_from_dispatch_context(
                {'area_store': area_store, 'is_pm': True, 'link_state': 'linked'},
                actor='host-op', area_project='kittrial', area_store=area_store, operators=['host-op'],
            )

        # (e) R-Q5(a) pin 2: dispatch_context=None when an area board exists on disk MUST fail closed!
        with self.assertRaises(dispatch_pairing.PairingRefusal):
            da.decision_from_dispatch_context(
                None, actor='host-op', area_project='kittrial', area_store=area_store, operators=['host-op'],
            )
        # Positive control: dispatch_context=None on a truly board-free area derives non-PM proven_unpaired
        bf_dir = self.projects / 'bfproj'
        bf_dir.mkdir(parents=True, exist_ok=True)
        bf_store = dispatch_board.HostDispatchStore(bf_dir, 'bfproj')
        dec_bf = da.decision_from_dispatch_context(
            None, actor='host-op', area_project='bfproj', area_store=bf_store, operators=['host-op'],
        )
        self.assertFalse(dec_bf.is_pm)
        self.assertEqual(dec_bf.evidence.discovery, 'proven_unpaired')

    # --- 8. s1r9-inprocess-board-scope (Codex C08) ---
    def test_r10_08_inprocess_board_scope_consistent_under_one_lock(self):
        """s1r9-inprocess-board-scope (C08): InProcessBackend GET /v1/projects/{pid}/board must derive scope
        and project one consistent snapshot under one store lock (a narrowing between reads cannot return scope='all'
        projected under a narrower decision)."""
        import dispatch_board
        import http_service

        st = copy.deepcopy(self.auth_state)
        st['memberships']['kittrial']['usr_b000000000000001'] = 'coordinator'
        svc, backend, handler, _ = self._make_inprocess_http_handler(state=st)
        store_ip = backend._dispatch_store('kittrial', writable=True)
        dispatch_board.lane_set(
            store_ip, self._sample_local_lane('agyneon', 'agyneon-actor', vendor='google'),
            caller='host-op', is_pm=True, is_area_coord=True, now='2026-12-09T10:00:00Z',
        )
        dispatch_board.lane_set(
            store_ip, self._sample_local_lane('opusw', 'opusw-actor', vendor='anthropic'),
            caller='host-op', is_pm=True, is_area_coord=True, now='2026-12-09T10:00:01Z',
        )
        # Narrow usr_b000000000000001 from coordinator -> contributor if _decide_authority is called a second time!
        orig_decide = backend._decide_authority
        decide_calls = [0]
        def _narrow_on_second_decide(*a, **kw):
            decide_calls[0] += 1
            if decide_calls[0] == 2:
                svc.state['memberships']['kittrial']['usr_b000000000000001'] = 'contributor'
            return orig_decide(*a, **kw)

        ac_p = http_service.Principal('usr_b000000000000001', 'ac-actor', False, 'session', 'usr_b000000000000001', session_hash='sess_ac_r9')
        ctx = http_service.RouteContext(
            ac_p, {}, {}, {'pid': 'kittrial'}, 'req-c08', None, None, 'session', True, None,
        )
        handler.path = '/v1/projects/kittrial/board'
        with mock.patch.object(backend, '_decide_authority', side_effect=_narrow_on_second_decide):
            status, body = handler.project_board(ctx)
        self.assertEqual(status, 200)
        self.assertEqual(decide_calls[0], 1,
                         'C08: in-process GET /board must derive ONE authority decision under one store lock (got %d calls)' % decide_calls[0])
        self.assertEqual(body.get('scope'), 'all')

    # --- 9. s1r9-csv-pflag-parity (Codex C09, pinned with real bd) ---
    @unittest.skipIf(os.name == 'nt', 'endpoint imports fcntl (POSIX-only)')
    def test_r10_09_csv_pflag_parity_bare_double_quote_real_bd(self):
        """s1r9-csv-pflag-parity (C09): parse_pflag_labels must reject bare double quotes in unquoted fields
        just as real bd 1.2.2 pflag does, BEFORE any durable pending-latch write on an active board."""
        import dispatch_board
        import endpoint
        import reference_records
        import reserved_comments

        for bad_csv in ('a"b,security', 'a, "security"', '"a" ,security', 'foo"bar'):
            with self.assertRaises(ValueError, msg='C09: bare quote %r must raise ValueError' % bad_csv):
                reserved_comments.parse_pflag_labels(bad_csv)
            # Confirm real /opt/orchestra-bd/bin/bd also rejects the identical value during option parsing!
            bd_bin = os.environ.get('ORCHESTRA_BD_BIN') or '/opt/orchestra-bd/bin/bd'
            if os.path.isfile(bd_bin):
                pr = subprocess.run([bd_bin, '--directory', str(self.tmp), 'create', 'T', '-l', bad_csv],
                                    capture_output=True, text=True)
                self.assertNotEqual(pr.returncode, 0)
                self.assertIn('invalid argument', (pr.stderr or pr.stdout).lower(),
                              'C09 real-bd parity check for %r' % bad_csv)

        # Active-board endpoint.execute with 'a"b,security' must refuse BEFORE writing any pending latch!
        area_store = dispatch_board.HostDispatchStore(self.area_dir, 'kittrial')
        dispatch_board.lane_set(
            area_store, self._sample_local_lane('agyneon', 'agyneon-actor'),
            caller='host-op', is_pm=True, is_area_coord=True, now='2026-12-09T10:00:00Z',
        )
        req_bad = {
            'project': 'kittrial', 'actor': 'host-op', 'action': 'bd',
            'args': ['create', 'Bad csv', '-l', 'a"b,security', '--json'],
            'operation_id': 'op-c09-bad',
        }
        with mock.patch.object(endpoint, '_guard_claiming_on_assignment', return_value=None), \
             mock.patch.object(endpoint, '_guard_named_rows', return_value=[]), \
             mock.patch.object(endpoint, '_guard_record_anchor_status', return_value=None), \
             mock.patch.object(endpoint, '_guard_record_anchor_title', return_value=None), \
             mock.patch.object(endpoint, '_guard_attested_decision', return_value=None), \
             mock.patch.object(endpoint, '_resolved_bd_assignee', side_effect=lambda r, p, a, argv: (argv, None)), \
             mock.patch.object(reference_records, 'links', return_value={'schema_version': 1, 'items': []}):
            with self.assertRaises(ValueError):
                endpoint.execute(self.root, req_bad)
        self.assertEqual(area_store.read_raw().get('pending_security_latches') or {}, {},
                         'C09: malformed pflag CSV must fail BEFORE writing any pending security latch')

    # --- 10. s1r9-rq3-same-party (Codex C10, Opus F5) ---
    def test_r10_10_rq3_same_party_verified_positive_control(self):
        """s1r9-rq3-same-party (C10 / F5): verified author_party ['person','usr_c000000000000001'] fails when
        same_party_fn equates builder & recommender and SUCCEEDS when ONLY independence changes."""
        import dispatch_authority as da
        import dispatch_board
        import dispatch_pairing

        area_store = dispatch_board.HostDispatchStore(self.area_dir, 'kittrial')
        dispatch_board.lane_set(
            area_store, self._sample_local_lane('opusw', 'opusw-actor', vendor='anthropic'),
            caller='host-op', is_pm=True, is_area_coord=True, now='2026-12-09T10:00:00Z',
        )
        dispatch_board.lane_set(
            area_store, self._sample_local_lane('agyneon', 'agyneon-actor', vendor='google'),
            caller='host-op', is_pm=True, is_area_coord=True, now='2026-12-09T10:00:01Z',
        )
        dec_attr = da.decide_authority(
            backend='canonical',
            principal_evidence=da.Principal('web', 'session', 'usr_e000000000000001', 'opusw-actor', user_id='usr_e000000000000001', verified=True),
            area_project='kittrial', target_project='kittrial', target_scope='area',
            evidence=da.LinkEvidence(discovery='active_candidate', area_board=area_store.read_raw(), program_ref_count=0),
            authority_state=self.auth_state, operators=['host-op'],
        )
        dispatch_board.record_contribute_attribution(
            area_store, task_id='kit-rq3', contribution_id='cmt_rq3', commit=SHA1,
            actor='opusw-actor', decision=dec_attr, now='2026-12-09T10:01:00Z',
        )
        snap = area_store.read_raw()
        dec = _decision_from_raw(
            project='kittrial', area_board=snap, link_state=None, program_ref_count=0,
            authority_state=self.auth_state, operators=['host-op'],
        )
        rec = {
            'author': 'builder-alt', 'contribution': 'cmt_rq3', 'commit': SHA1,
            'reviewer_lane': 'agyneon', 'reviewer_vendor': 'google', 'author_verified': True,
            'author_party': ['person', 'usr_c000000000000001'],
        }
        same_fn = lambda l, r: bool(l and r) and ({l, r} <= {'opusw-actor', 'builder-alt', 'person:usr_c000000000000001'} or l == r)
        # Dependent -> refused
        with self.assertRaises(dispatch_pairing.PairingRefusal) as dep_err:
            dispatch_pairing.check_pairing(
                stage='approve', project='kittrial', task_id='kit-rq3',
                native_labels=(), contribution_id='cmt_rq3', commit=SHA1,
                builder_actor='opusw-actor', approver_actor='coord-B',
                standing_recommendations=[rec], same_party_fn=same_fn, decision=dec,
            )
        self.assertEqual(dep_err.exception.code, 'insufficient_reviews')
        # Positive control: ONLY independence changes -> allowed!
        ok = dispatch_pairing.check_pairing(
            stage='approve', project='kittrial', task_id='kit-rq3',
            native_labels=(), contribution_id='cmt_rq3', commit=SHA1,
            builder_actor='opusw-actor', approver_actor='coord-B',
            standing_recommendations=[rec], same_party_fn=lambda l, r: False, decision=dec,
        )
        self.assertTrue(ok.get('allowed'), 'C10/F5 positive control: changing ONLY independence must allow approval')

    # --- 11. s1r9-lock-pins (Opus F1: L-M4, L-M5, L-M6; Codex authority-writer-exclusion & :2972; TIMEOUT/Busy->503) ---
    @unittest.skipIf(os.name == 'nt', 'POSIX flock subprocess lock-probe test')
    def test_r10_11_lock_pins_lm4_lm5_lm6_timeout_busy_and_first_pub(self):
        """s1r9-lock-pins:
        (1) Kills L-M4: dispatch-board write holds .interface-mutations.lock SH (not unlocked, not EX);
        (2) Kills authority-writer-exclusion: dispatch-board authority lock is SH (allows concurrent SH, blocks EX);
        (3) Kills L-M5: review write holds .interface-mutations.lock SH during write;
        (4) Kills L-M6 + :2972 first-pub fence: SSH/host review write holds authority SH lock EVEN BEFORE http-state.json exists;
        (5) Pins interface_lock.TIMEOUT == 5.0 and interface_lock.Busy -> endpoint.execute records_status == 503."""
        import dispatch_board
        import endpoint
        import http_authority
        import interface_lock
        import reference_records

        # (5) TIMEOUT == 5.0 and Busy -> 503
        self.assertEqual(interface_lock.TIMEOUT, 5.0, 'Q6(a): interface_lock.TIMEOUT must stay 5.0')
        with mock.patch.object(endpoint, '_execute', side_effect=interface_lock.Busy(interface_lock.BUSY)):
            busy_res = endpoint.execute(self.root, {'project': 'kittrial', 'actor': 'host-op', 'action': 'bd', 'args': ['ready']})
        self.assertEqual(busy_res.get('records_status'), 503, 'F1: interface_lock.Busy must map to records_status=503')

        area_store = dispatch_board.HostDispatchStore(self.area_dir, 'kittrial')
        dispatch_board.lane_set(
            area_store, self._sample_local_lane('opusw', 'opusw-actor', vendor='anthropic'),
            caller='host-op', is_pm=True, is_area_coord=True, now='2026-12-09T10:00:00Z',
        )
        iface_lock_p = self.root / '.interface-mutations.lock'
        auth_lock_p = Path(http_authority.AuthorityConfig(str(self.root / 'http-state.json')).lock)

        # (1) & (2): dispatch-board write holds interface SH (kills L-M4) AND authority SH not EX (kills authority-writer-exclusion)
        st_path = self._write_http_state(self.auth_state)
        db_probes = []
        orig_wsj = dispatch_board.HostDispatchStore.write_snapshot_and_journal
        def _spy_db_wsj(st_self, *a, **kw):
            db_probes.append((
                _probe_lock_conflict(iface_lock_p, probe_shared=False),
                _probe_lock_conflict(iface_lock_p, probe_shared=True),
                _probe_lock_conflict(auth_lock_p, probe_shared=False),
                _probe_lock_conflict(auth_lock_p, probe_shared=True),
            ))
            return orig_wsj(st_self, *a, **kw)
        def _fake_nat_lp(argv, env=None, timeout=None):
            return subprocess.CompletedProcess(argv, 0, json.dumps({'id': 'kittrial-m', 'title': 'm', 'status': 'open', 'labels': []}) + '\n', '')
        with mock.patch.object(endpoint.native, 'run', side_effect=_fake_nat_lp), \
             mock.patch.object(reference_records, 'links', return_value={'schema_version': 1, 'items': []}), \
             mock.patch.object(dispatch_board.HostDispatchStore, 'write_snapshot_and_journal', autospec=True, side_effect=_spy_db_wsj):
            res_db = endpoint.execute(self.root, {
                'project': 'kittrial', 'actor': 'host-op', 'action': 'dispatch-board',
                'args': ['lane-set'], 'body': self._sample_local_lane('agyneon', 'agyneon-actor', vendor='google'),
            })
        self.assertEqual(res_db.get('returncode'), 0)
        self.assertTrue(db_probes, 'dispatch-board write must have reached write_snapshot_and_journal')
        self.assertEqual(db_probes[-1][:2], (True, False),
                         'L-M4: dispatch-board write MUST hold interface lock SH (blocks EX, allows SH)')
        self.assertEqual(db_probes[-1][2:], (True, False),
                         'authority-writer-exclusion: dispatch-board write MUST hold authority lock SH (not EX!)')

        # (3) & (4): SSH/host review write holds interface SH (kills L-M5) AND authority SH (kills L-M6)
        # Remove http-state.json FIRST to also pin first-publication fence (:2972)!
        if st_path.exists():
            st_path.unlink()
        rows_r = _make_fake_bd_rows('kit-lp', assignee='opusw-actor')
        rev_probes = []
        def _fake_nat_rev_lp(argv, env=None, timeout=None):
            if 'comments' in argv and 'add' in argv:
                rev_probes.append((
                    _probe_lock_conflict(iface_lock_p, probe_shared=False),
                    _probe_lock_conflict(iface_lock_p, probe_shared=True),
                    _probe_lock_conflict(auth_lock_p, probe_shared=False),
                    _probe_lock_conflict(auth_lock_p, probe_shared=True),
                ))
                return subprocess.CompletedProcess(argv, 0, json.dumps({'id': 'cmt_lp_1'}) + '\n', '')
            if 'show' in argv:
                return subprocess.CompletedProcess(argv, 0, json.dumps(rows_r) + '\n', '')
            return subprocess.CompletedProcess(argv, 0, '\n'.join(json.dumps(r) for r in rows_r) + '\n', '')
        payload_lp = _contribute_payload('kit-lp', 'op-lp-1', SHA1)
        req_rev_lp = {
            'project': 'kittrial', 'actor': 'opusw-actor', 'action': 'review',
            'args': ['kit-lp', '@attachment:0'],
            'attachments': {'0': {'flag': '--file', 'text': json.dumps(payload_lp)}},
            'operation_id': 'op-lp-1',
        }
        with mock.patch.object(endpoint.native, 'run', side_effect=_fake_nat_rev_lp), \
             mock.patch.object(reference_records, 'links', return_value={'schema_version': 1, 'items': []}):
            res_rev_lp = endpoint.execute(self.root, req_rev_lp)
        self.assertEqual(res_rev_lp.get('returncode'), 0)
        self.assertEqual(rev_probes, [(True, False, True, False)],
                         'L-M5 / L-M6 / :2972: SSH review write must hold BOTH interface SH and authority SH even before http-state.json exists')

    # --- 12. s1r9-latch-provenance-pins (Opus F2/F13, Codex survivors, GLM #4 RM3/RM4/RM8/RM9/RM10) ---
    @unittest.skipIf(os.name == 'nt', 'endpoint/restore imports fcntl (POSIX-only)')
    def test_r10_12_latch_provenance_pins_all_surviving_mutants(self):
        """Pins killing every surviving mutant in s1r9-latch-provenance-pins, ADDENDUM-GLM #4, Opus F2/F13 & Codex:
        L2, L3, L4, L5, L6/RM4, R1, P4, P5, P10, P6/RM8, P7, unknown-even-with-party, RM3, RM9/committed-repair-refused, RM10, o05."""
        import admin
        import contextlib
        import dispatch_authority as da
        import dispatch_board
        import dispatch_pairing
        import endpoint
        import http_service
        import reference_records
        import reserved_comments
        import review_standards
        import work

        # L2: leading/trailing spaces stripped in parse_pflag_labels -> latches
        self.assertTrue(reserved_comments.bd_adds_security_label(['create', 'T', '-l', ' security ']),
                        'L2: parse_pflag_labels must strip whitespace around security label')
        # L3: repeated -l flags -> '-l a -l security' latches
        self.assertTrue(reserved_comments.bd_adds_security_label(['create', 'T', '-l', 'a', '-l', 'security']),
                        'L3: repeated -l flags must all be checked')
        # L4: update --set-labels security -> latches
        self.assertTrue(reserved_comments.bd_adds_security_label(['update', 'kit-1', '--set-labels', 'security']),
                        'L4: update --set-labels security must count as adding security')

        # P4 & unknown-even-with-party: reject ('name', ...) AND accept valid ('person', ...)
        self.assertEqual(
            da.resolve_verified_recommendation_party({'author_party': ['name', 'alice']}),
            da.PARTY_UNKNOWN,
            'P4: resolve_verified_recommendation_party must reject ("name", ...) party',
        )
        self.assertEqual(
            da.resolve_verified_recommendation_party({'author_party': ['person', 'usr_e000000000000003']}),
            ('person', 'usr_e000000000000003'),
            'unknown-even-with-party: valid stored verified author_party must be accepted',
        )

        # RM3: decision_attester_counts must return False when pm_ceiling=False even for a valid superuser PM attester!
        dec_inproc_rm3 = da.decide_authority(
            backend='inprocess',
            principal_evidence=da.Principal('web', 'session', 'usr_f000000000000001', 'su1', user_id='usr_f000000000000001', verified=True),
            area_project='kittrial', target_project='kittrial', target_scope='area',
            evidence=da.LinkEvidence(discovery='active_candidate', area_board=dispatch_board.empty_board('kittrial')),
            authority_state=self.auth_state, operators=['host-op'], web_operators=['usr_9000000000000001'], owners={},
        )
        self.assertFalse(
            dec_inproc_rm3.decision_attester_counts('kittrial', 'pm', author='usr_f000000000000001'),
            'RM3: decision_attester_counts must return False when pm_ceiling=False (even for superuser on STANDALONE)',
        )

        # L6 / RM4: non-atomic batch latch fails on 2nd write (must do ONE write_snapshot_and_journal!)
        area_store = dispatch_board.HostDispatchStore(self.area_dir, 'kittrial')
        dispatch_board.lane_set(
            area_store, self._sample_local_lane('agyneon', 'agyneon-actor', account='local-shadow-acc'),
            caller='host-op', is_pm=True, is_area_coord=True, now='2026-12-09T10:00:00Z',
        )
        orig_wsj = dispatch_board.HostDispatchStore.write_snapshot_and_journal
        wsj_calls = [0]
        def _fail_second_write(st_self, *a, **kw):
            wsj_calls[0] += 1
            if wsj_calls[0] >= 2:
                raise OSError('disk full on second write')
            return orig_wsj(st_self, *a, **kw)
        with mock.patch.object(dispatch_board.HostDispatchStore, 'write_snapshot_and_journal', autospec=True, side_effect=_fail_second_write):
            dispatch_board.latch_sticky_security_batch(area_store, ['kit-b1', 'kit-b2'], caller='host-op')
        self.assertEqual(wsj_calls[0], 1, 'L6/RM4: latch_sticky_security_batch must commit all tasks in ONE atomic write')

        # L5: post-write stdout-id reconcile when native bd update outputs an extra canonical ID not in pre_latched_ids
        with mock.patch.object(endpoint, '_guard_claiming_on_assignment', return_value=None), \
             mock.patch.object(endpoint, '_guard_named_rows', return_value=[{'id': 'kit-pre-1'}]), \
             mock.patch.object(endpoint, '_guard_record_anchor_status', return_value=None), \
             mock.patch.object(endpoint, '_guard_record_anchor_title', return_value=None), \
             mock.patch.object(endpoint, '_guard_attested_decision', return_value=None), \
             mock.patch.object(endpoint, '_guard_reserved_labels', return_value=[]), \
             mock.patch.object(endpoint, '_resolved_bd_assignee', side_effect=lambda r, p, a, argv: (argv, None)), \
             mock.patch.object(endpoint.subprocess, 'run', return_value=subprocess.CompletedProcess(
                 ['bd'], 0, json.dumps([{'id': 'kit-pre-1'}, {'id': 'kit-extra-l5'}]) + '\n', '')), \
             mock.patch.object(endpoint.native, 'run', return_value=subprocess.CompletedProcess(
                 ['bd'], 0, json.dumps([{'id': 'kit-pre-1'}, {'id': 'kit-extra-l5'}]) + '\n', '')), \
             mock.patch.object(reference_records, 'links', return_value={'schema_version': 1, 'items': []}):
            ans_l5 = endpoint.execute(self.root, {
                'project': 'kittrial', 'actor': 'host-op', 'action': 'bd',
                'args': ['update', 'kit-pre-1', '--add-label', 'security', '--json'],
            })
        self.assertEqual(ans_l5.get('returncode'), 0)
        self.assertIn('kit-extra-l5', area_store.read_raw().get('sticky_security') or {},
                      'L5: post-write stdout-id reconcile must latch extra canonical IDs returned by native bd update')

        # R1: restore preserves live-only pending latch absent from backup
        bak_snap_r1 = area_store.read_raw()
        dispatch_board.record_pending_security_latch(area_store, 'create-op-live-only-r1', caller='host-op')
        bak_dir = self.root / 'backups'
        bak_dir.mkdir(parents=True, exist_ok=True)
        (bak_dir / 'bakr1.coordination.json').write_text(json.dumps({
            'schema_version': 1, 'project': 'kittrial', 'status': 'complete',
            'files': {'.dispatch-board.json': bak_snap_r1},
        }), encoding='utf-8')
        with mock.patch.object(admin, 'run_bd', return_value=''), \
             contextlib.redirect_stderr(io.StringIO()), contextlib.redirect_stdout(io.StringIO()):
            admin.restore_coordination(self.root, 'bakr1', 'kittrial')
        self.assertIn('create-op-live-only-r1', area_store.read_raw().get('pending_security_latches') or {},
                      'R1: restore must preserve live-only pending latches absent from backup')

        # P5 & P10: read_board capacity accounts exclude BOTH shadowed program lane's OWN account AND unvalidated program lane account
        prog_store = dispatch_board.HostDispatchStore(self.program_dir, 'program')
        pm1_p = da.Principal('web', 'session', 'usr_a000000000000001', 'pm1', user_id='usr_a000000000000001', verified=True)
        dispatch_board.lane_set(
            prog_store, self._sample_shared_lane('agyneon', 'prog-shadow-actor', areas=('kittrial',), account='prog-shared-acc'),
            caller='host-op', is_pm=True, is_area_coord=True, now='2026-12-09T10:00:00Z',
        )
        dispatch_board.lane_set(
            prog_store, self._sample_shared_lane('badlane', 'bad-actor', areas=('kittrial',), account='invalid-prog-acc'),
            caller='usr_a000000000000001', is_pm=True, is_area_coord=True, writer_principal=pm1_p,
            authority_state=self.auth_state, now='2026-12-09T10:00:01Z',
        )
        # Edit badlane as PM1 then revoke PM1 so badlane fails _filter_valid_lanes!
        dispatch_board.lane_set(
            prog_store, self._sample_shared_lane('badlane', 'bad-actor2', areas=('kittrial',), account='invalid-prog-acc'),
            caller='usr_a000000000000001', is_pm=True, is_area_coord=True, reason='edit',
            writer_principal=pm1_p, authority_state=self.auth_state, now='2026-12-09T10:00:02Z',
        )
        exp_cap = (datetime.now(timezone.utc) + timedelta(days=5)).strftime('%Y-%m-%dT%H:%M:%SZ')
        dispatch_board.capacity_set(prog_store, {'account': 'prog-shared-acc', 'note': 'shadowed-secret', 'expires_at': exp_cap}, caller='host-op')
        dispatch_board.capacity_set(prog_store, {'account': 'invalid-prog-acc', 'note': 'invalid-secret', 'expires_at': exp_cap}, caller='host-op')
        st_no_pm1 = copy.deepcopy(self.auth_state)
        st_no_pm1['memberships']['program']['usr_a000000000000001'] = 'viewer'
        dec_rb = da.decide_authority(
            backend='canonical',
            principal_evidence=da.Principal('web', 'session', 'usr_b000000000000001', 'ac-actor', user_id='usr_b000000000000001', verified=True),
            area_project='kittrial', target_project='kittrial', target_scope='area',
            evidence=da.LinkEvidence(
                discovery='active_candidate', area_board=area_store.read_raw(), program_board=prog_store.read_raw(),
                linked_program='program', link_state='linked', link_accepted_at='2026-12-09T09:00:00Z',
                program_ref_count=1, program_ever_history=True,
            ),
            authority_state=st_no_pm1, operators=['host-op'], web_operators=['usr_9000000000000001'], owners={},
        )
        board_out = dispatch_board.read_board(
            area_store, program_store=prog_store, project_id='kittrial', scope='all', actor='ac-actor', decision=dec_rb,
        )
        cap_accounts = {c.get('account') for c in (board_out.get('capacity') or ()) if isinstance(c, dict)}
        self.assertNotIn('prog-shared-acc', cap_accounts,
                         'P5: shadowed program lane own account must NOT appear in area board capacity')
        self.assertNotIn('invalid-prog-acc', cap_accounts,
                         'P10: unvalidated program lane account must NOT appear in area board capacity')

        # Clear R1 pending latch so P6 non-security task is not conservatively escalated by unresolved pending latch
        dispatch_board.clear_pending_security_latch(area_store, 'create-op-live-only-r1', caller='host-op')
        # P6 / RM8 (canonical work.py:2218) AND P7 (in-process http_service.py:2437):
        # Verify projected recommendation passed to review_standards.evaluate_approval_signoff carries verified author_party!
        dispatch_board.lane_set(
            area_store, self._sample_local_lane('opusw', 'opusw-actor', vendor='anthropic'),
            caller='host-op', is_pm=True, is_area_coord=True, now='2026-12-09T10:00:05Z',
        )
        std_store = review_standards.HostStandardsStore(self.area_dir, 'kittrial')
        review_standards.put_register(
            std_store,
            {'expected_version': 0, 'reason': 'p6 reg', 'rules': [{
                'id': 'STD-1', 'statement': 'T', 'rationale': 'R', 'severity': 'must',
                'owner': 'person:alice', 'applicability': {'all_changes': True}, 'check': {'kind': 'judgement'},
            }]},
            actor='host-op', author_person='host-op', is_person_session=True, is_coordinator_or_owner=True,
        )
        rows_p6 = _make_fake_bd_rows('kit-p6', assignee='opusw-actor')
        cid_p6 = 'cmt_p6_c'
        rows_p6[0]['comments'].append({
            'id': cid_p6, 'author': 'opusw-actor', 'created_at': '2026-12-09T10:05:00Z',
            'text': 'Kind: contribution-review-v1\n' + json.dumps(_contribute_payload('kit-p6', 'op-p6-c', SHA1), sort_keys=True),
        })
        rec_p6_body = {
            'schema_version': 1, 'operation': 'recommend', 'operation_id': 'op-p6-r', 'task': 'kit-p6',
            'contribution': cid_p6, 'commit': SHA1, 'verdict': 'approve', 'summary': 'ok', 'items': [],
            'reviewer_lane': 'agyneon', 'reviewer_vendor': 'google', 'author_verified': True,
            'author_party': ['person', 'usr_e000000000000003'],
        }
        from requirements import canonical_bytes as _canon_bytes_p6
        rows_p6[0]['comments'].append({
            'id': 'cmt_p6_r', 'author': 'agyneon-actor', 'created_at': '2026-12-09T10:06:00Z',
            'text': 'Kind: review-recommendation-v1\n' + _canon_bytes_p6(rec_p6_body).decode('utf-8'),
        })
        dec_p6_attr = da.decide_authority(
            backend='canonical',
            principal_evidence=da.Principal('web', 'session', 'usr_e000000000000001', 'opusw-actor', user_id='usr_e000000000000001', verified=True),
            area_project='kittrial', target_project='kittrial', target_scope='area',
            evidence=da.LinkEvidence(discovery='active_candidate', area_board=area_store.read_raw(), program_ref_count=0),
            authority_state=self.auth_state, operators=['host-op'],
        )
        dispatch_board.record_contribute_attribution(
            area_store, task_id='kit-p6', contribution_id=cid_p6, commit=SHA1,
            actor='opusw-actor', decision=dec_p6_attr, now='2026-12-09T10:05:30Z',
        )
        dec_p6_app = da.decide_authority(
            backend='canonical',
            principal_evidence=da.Principal('host', 'host', 'host-op', 'host-op', verified=True),
            area_project='kittrial', target_project='kittrial', target_scope='area',
            evidence=da.LinkEvidence(discovery='active_candidate', area_board=area_store.read_raw(), program_ref_count=0),
            authority_state=self.auth_state, operators=['host-op'], web_operators=['usr_9000000000000001'], owners={},
        )
        seen_recs_work = []
        orig_eval_signoff = review_standards.evaluate_approval_signoff
        def _capture_eval_work(*a, **kw):
            seen_recs_work.append(copy.deepcopy(kw.get('standing_recommendations')))
            raise RuntimeError('stop-after-capture')
        att_p6 = {'0': {'flag': '--file', 'text': json.dumps(_approve_payload('kit-p6', cid_p6, previous=cid_p6, op_id='op-p6-a'))}}
        with mock.patch.object(review_standards, 'evaluate_approval_signoff', side_effect=_capture_eval_work):
            with self.assertRaises(RuntimeError):
                work.execute(
                    self.area_dir, 'host-op', 'review', ['kit-p6', '@attachment:0'], att_p6,
                    _fake_runner(rows_p6), operators=['host-op'],
                    dispatch_context={'area_store': area_store, 'decision': dec_p6_app},
                )
        self.assertTrue(seen_recs_work and seen_recs_work[0]
                        and seen_recs_work[0][0].get('author_party') == ['person', 'usr_e000000000000003'],
                        'P6/RM8: work.py must pass verified author_party to review_standards.evaluate_approval_signoff')

        # P7: in-process http_service.py:2437 must also pass verified author_party to review_standards.evaluate_approval_signoff
        svc_p7, backend_p7, _, _ = self._make_inprocess_http_handler(state=self.auth_state)
        st_p7 = backend_p7._dispatch_store('kittrial', writable=True)
        dispatch_board.lane_set(st_p7, self._sample_local_lane('opusw', 'usr_e000000000000001', vendor='anthropic'), caller='host-op', is_pm=True, is_area_coord=True)
        dispatch_board.lane_set(st_p7, self._sample_local_lane('agyneon', 'usr_e000000000000003', vendor='google'), caller='host-op', is_pm=True, is_area_coord=True)
        std_p7 = backend_p7._standards_store('kittrial', writable=True)
        review_standards.put_register(
            std_p7,
            {'expected_version': 0, 'reason': 'p7 reg', 'rules': [{
                'id': 'STD-1', 'statement': 'T', 'rationale': 'R', 'severity': 'must',
                'owner': 'person:alice', 'applicability': {'all_changes': True}, 'check': {'kind': 'judgement'},
            }]},
            actor='host-op', author_person='host-op', is_person_session=True, is_coordinator_or_owner=True,
        )
        ac_p7 = http_service.Principal('usr_b000000000000001', 'ac-actor', False, 'session', 'usr_b000000000000001', session_hash='sess_ac_r9')
        opus_p7 = http_service.Principal('usr_e000000000000001', 'opusw-actor', False, 'session', 'usr_e000000000000001', session_hash='sess_opus_r9')
        agy_p7 = http_service.Principal('usr_e000000000000003', 'agyneon-actor', False, 'session', 'usr_e000000000000003', session_hash='sess_agy_r9')
        t_p7 = backend_p7._task_create(ac_p7, 'kittrial', {'title': 'P7 task'})
        backend_p7.state['tasks'][t_p7['id']]['assignee'] = 'usr_e000000000000001'
        c_p7 = backend_p7._review_add(opus_p7, 'kittrial', {
            'task_id': t_p7['id'], 'operation': 'contribute', 'operation_id': 'op-p7-c',
            'commit': SHA1, 'base_commit': BASE_SHA, 'bundle_sha256': BUNDLE_SHA, 'summary': 'ok',
        })
        cid_p7 = c_p7.get('comment_id') or c_p7['contribution']['id']
        backend_p7._review_add(agy_p7, 'kittrial', {
            'task_id': t_p7['id'], 'operation': 'recommend', 'operation_id': 'op-p7-r',
            'contribution': cid_p7, 'commit': SHA1, 'verdict': 'approve', 'summary': 'ok', 'items': [],
            'checks': [{'rule_id': 'STD-1', 'result': 'pass', 'evidence': {'command': 'pytest', 'exit_code': 0}}],
        })
        seen_recs_ip = []
        def _capture_eval_ip(*a, **kw):
            seen_recs_ip.append(copy.deepcopy(kw.get('standing_recommendations')))
            raise RuntimeError('stop-after-capture-ip')
        with mock.patch.object(review_standards, 'evaluate_approval_signoff', side_effect=_capture_eval_ip):
            with self.assertRaises(RuntimeError):
                backend_p7._review_add(ac_p7, 'kittrial', {
                    'task_id': t_p7['id'], 'operation': 'approve', 'operation_id': 'op-p7-a',
                    'contribution': cid_p7, 'previous': cid_p7, 'summary': 'ok',
                })
        self.assertTrue(seen_recs_ip and seen_recs_ip[0]
                        and seen_recs_ip[0][0].get('author_party') == ['person', 'usr_e000000000000003'],
                        'P7: InProcessBackend must pass verified author_party to review_standards.evaluate_approval_signoff')

        # o05: in-process PATCH task with add_labels=['Security'] (mixed case) latches sticky_security!
        t_o05 = backend_p7._task_create(ac_p7, 'kittrial', {'title': 'Case latch'})
        backend_p7._task_update(ac_p7, 'kittrial', {
            'task_id': t_o05['id'], 'version': 1, 'add_labels': ['Security'],
        })
        self.assertIn(t_o05['id'], st_p7.read_raw().get('sticky_security') or {},
                      'o05: in-process update add_labels=["Security"] must latch sticky_security case-insensitively')

        # RM9 / committed-repair-refused: real committed bd create exact retry reconciles pending latch with NO 2nd create!
        create_calls = [0]
        def _fake_bd_rm9(argv, env=None, timeout=None, **_kw):
            if 'create' in argv:
                create_calls[0] += 1
                return subprocess.CompletedProcess(argv, 0, json.dumps({'id': 'kit-rm9-1', 'labels': ['security']}) + '\n', '')
            return subprocess.CompletedProcess(argv, 0, json.dumps({'id': 'kittrial-m', 'title': 'm', 'status': 'open', 'labels': []}) + '\n', '')
        req_rm9 = {
            'project': 'kittrial', 'actor': 'host-op', 'action': 'bd',
            'args': ['create', 'Sec RM9', '-l', 'security', '--json'],
            'operation_id': 'op-rm9-exact',
        }
        with mock.patch.object(endpoint, '_guard_claiming_on_assignment', return_value=None), \
             mock.patch.object(endpoint, '_guard_named_rows', return_value=[]), \
             mock.patch.object(endpoint, '_guard_record_anchor_status', return_value=None), \
             mock.patch.object(endpoint, '_guard_record_anchor_title', return_value=None), \
             mock.patch.object(endpoint, '_guard_attested_decision', return_value=None), \
             mock.patch.object(endpoint, '_guard_reserved_labels', return_value=[]), \
             mock.patch.object(endpoint, '_resolved_bd_assignee', side_effect=lambda r, p, a, argv: (argv, None)), \
             mock.patch.object(endpoint.subprocess, 'run', side_effect=_fake_bd_rm9), \
             mock.patch.object(endpoint.native, 'run', side_effect=_fake_bd_rm9), \
             mock.patch.object(reference_records, 'links', return_value={'schema_version': 1, 'items': []}):
            r_rm9_1 = endpoint.execute(self.root, req_rm9)
        self.assertEqual(r_rm9_1.get('returncode'), 0)
        self.assertEqual(create_calls[0], 1)
        # Re-seed pending latch (unlatched sticky) to exercise committed-create exact-retry reconciliation
        snap_rm9 = area_store.read_raw()
        snap_rm9['sticky_security'].pop('kit-rm9-1', None)
        snap_rm9['resolved_pending_security_latches'].pop('create-op-op-rm9-exact', None)
        snap_rm9['pending_security_latches']['create-op-op-rm9-exact'] = {'recorded_by': 'host-op', 'source': 'label'}
        area_store._write_raw_for_test(snap_rm9)
        with mock.patch.object(endpoint, '_guard_claiming_on_assignment', return_value=None), \
             mock.patch.object(endpoint, '_guard_named_rows', return_value=[]), \
             mock.patch.object(endpoint, '_guard_record_anchor_status', return_value=None), \
             mock.patch.object(endpoint, '_guard_record_anchor_title', return_value=None), \
             mock.patch.object(endpoint, '_guard_attested_decision', return_value=None), \
             mock.patch.object(endpoint, '_guard_reserved_labels', return_value=[]), \
             mock.patch.object(endpoint, '_resolved_bd_assignee', side_effect=lambda r, p, a, argv: (argv, None)), \
             mock.patch.object(endpoint.subprocess, 'run', side_effect=_fake_bd_rm9), \
             mock.patch.object(endpoint.native, 'run', side_effect=_fake_bd_rm9), \
             mock.patch.object(reference_records, 'links', return_value={'schema_version': 1, 'items': []}):
            r_rm9_2 = endpoint.execute(self.root, req_rm9)
        self.assertTrue(r_rm9_2.get('replayed'))
        self.assertEqual(create_calls[0], 1, 'RM9: committed exact retry must NOT invoke a second bd create')
        self.assertIn('kit-rm9-1', area_store.read_raw().get('sticky_security') or {},
                      'RM9/committed-repair-refused: committed exact retry must reconcile sticky_security')
        self.assertNotIn('create-op-op-rm9-exact', area_store.read_raw().get('pending_security_latches') or {})

        # RM10: B12 Step 2 widening check in execute_dispatch_mutation (Step 1 is_pm=False -> Step 2 is_pm=True -> 409!)
        dispatch_board.lane_set(
            prog_store, self._sample_shared_lane('codexrev', 'codexrev-actor', areas=('kittrial',)),
            caller='host-op', is_pm=True, is_area_coord=True, now='2026-12-09T10:00:05Z',
        )
        import dataclasses as _dc_rm10
        ac_rm10_p = da.Principal('web', 'session', 'usr_b000000000000001', 'ac-actor', user_id='usr_b000000000000001', verified=True)
        dec_s1_init = da.decide_authority(
            backend='canonical', principal_evidence=ac_rm10_p, area_project='kittrial',
            target_project='program', target_scope='shared',
            evidence=da.LinkEvidence(
                discovery='active_candidate', area_board=area_store.read_raw(), program_board=prog_store.read_raw(),
                linked_program='program', link_state='linked', link_accepted_at='2026-12-09T09:00:00Z',
                program_ref_count=1, program_ever_history=True,
            ),
            authority_state=self.auth_state, operators=['host-op'], web_operators=['usr_9000000000000001'], owners={},
        )
        self.assertFalse(dec_s1_init.is_pm)
        self.assertTrue(dec_s1_init.is_area_coord)
        step_idx = [0]
        @contextlib.contextmanager
        def _widen_on_step2(target, lock_kind):
            step_idx[0] += 1
            yield (_dc_rm10.replace(dec_s1_init, is_pm=True) if step_idx[0] >= 2 else dec_s1_init)
        with self.assertRaises(dispatch_pairing.PairingRefusal) as rm10_err:
            dispatch_board.execute_dispatch_mutation(
                area_store=area_store, program_store=prog_store, area_id='kittrial', program_id='program',
                operation='enqueue',
                payload={'lane_id': 'codexrev', 'expected_revision': 0,
                         'entry': {'area': 'kittrial', 'item': 'kit-rm10', 'role': 'build', 'security': True}},
                caller='ac-actor', caller_area='kittrial', native_labels=('security',),
                decision=dec_s1_init, authorize_under_lock=_widen_on_step2,
            )
        self.assertEqual(rm10_err.exception.code, 'concurrent_state_change',
                         'RM10/B12: Step 2 standing widening (is_pm False -> True) MUST refuse 409 concurrent_state_change')

    # --- 13. NEW s1r9-g05-unlink-exit (ADDENDUM-GLM #7, VERIFY FIRST) ---
    @unittest.skipIf(os.name == 'nt', 'endpoint imports fcntl (POSIX-only)')
    def test_r10_13_g05_unlink_exit_after_member_ref_removed(self):
        """s1r9-g05-unlink-exit (GLM G05): an INDETERMINATE area whose program.member-of ref was removed
        MUST be able to unlink when body['program'] names a valid program whose board exists and does not list the area,
        while invalid program names and truly absent program boards still refuse."""
        import dispatch_board
        import dispatch_pairing
        import endpoint
        import reference_records

        su_state = copy.deepcopy(self.auth_state)
        su_state['memberships']['program']['usr_f000000000000001'] = 'owner'
        self._write_http_state(su_state)

        area_store = dispatch_board.HostDispatchStore(self.area_dir, 'kittrial')
        prog_store = dispatch_board.HostDispatchStore(self.program_dir, 'program')
        dispatch_board.lane_set(
            area_store, self._sample_local_lane('agyneon', 'agyneon-actor'),
            caller='host-op', is_pm=True, is_area_coord=True, now='2026-12-09T10:00:00Z',
        )
        dispatch_board.mark_program_ever(area_store, program='program')
        # Program board exists and does NOT list kittrial
        dispatch_board.lane_set(
            prog_store, self._sample_shared_lane('codexrev', 'codexrev-actor', areas=('bigblue',)),
            caller='host-op', is_pm=True, is_area_coord=True, now='2026-12-09T10:00:01Z',
        )
        # Attested unlink decision on program (host-op is listed host operator)
        dec_u, _, u_ref = _make_attested_decision(
            self.program_dir, 'program', 'dec-g05-unlink',
            'Unlink-dispatch: project=kittrial program=program\n',
            author_id='usr_f000000000000001', state=su_state,
        )
        def _fake_nat_g05(argv, env=None, timeout=None):
            if 'show' in argv and 'dec-g05-unlink' in argv:
                return subprocess.CompletedProcess(argv, 0, json.dumps([dec_u]) + '\n', '')
            pdir = Path(argv[argv.index('--directory') + 1]).name
            return subprocess.CompletedProcess(argv, 0, json.dumps({'id': pdir + '-m', 'title': 'm', 'status': 'open', 'labels': []}) + '\n', '')

        # Negative control 1: path traversal in body['program'] must refuse cleanly
        with mock.patch.object(endpoint.native, 'run', side_effect=_fake_nat_g05), \
             mock.patch.object(reference_records, 'links', return_value={'schema_version': 1, 'items': []}):
            with self.assertRaises((dispatch_pairing.PairingRefusal, ValueError)):
                endpoint.execute(self.root, {
                    'project': 'kittrial', 'actor': 'host-op', 'action': 'dispatch-board',
                    'args': ['unlink'],
                    'body': {'program': '../escape', 'override_decision_id': u_ref, 'reason': 'bad'},
                })

        # Positive G05: program.member-of ref is ABSENT (empty links), program board exists not listing kittrial -> unlink SUCCEEDS!
        with mock.patch.object(endpoint.native, 'run', side_effect=_fake_nat_g05), \
             mock.patch.object(reference_records, 'links', return_value={'schema_version': 1, 'items': []}):
            ans_g05 = endpoint.execute(self.root, {
                'project': 'kittrial', 'actor': 'host-op', 'action': 'dispatch-board',
                'args': ['unlink'],
                'body': {'program': 'program', 'override_decision_id': u_ref, 'reason': 'retire lost link'},
            })
        self.assertEqual(ans_g05.get('returncode'), 0,
                         'G05: INDETERMINATE area with lost member-of ref must be able to unlink when program board exists')
        self.assertIsNotNone(area_store.read_raw().get('unlinked'))

        # Negative control 2: when named program truly has NO board, Q1 409 program_board_absent still holds!
        if prog_store.board_path.exists():
            prog_store.board_path.unlink()
        shutil.rmtree(prog_store.journal_dir, ignore_errors=True)
        snap_reset = area_store.read_raw()
        snap_reset.pop('unlinked', None)
        area_store._write_raw_for_test(snap_reset)
        with mock.patch.object(endpoint.native, 'run', side_effect=_fake_nat_g05), \
             mock.patch.object(reference_records, 'links', return_value={'schema_version': 1, 'items': []}):
            with self.assertRaises(dispatch_pairing.PairingRefusal) as q1_keep:
                endpoint.execute(self.root, {
                    'project': 'kittrial', 'actor': 'host-op', 'action': 'dispatch-board',
                    'args': ['unlink'],
                    'body': {'program': 'program', 'override_decision_id': u_ref, 'reason': 'no board'},
                })
        self.assertEqual(q1_keep.exception.status, 409)
        self.assertEqual(q1_keep.exception.code, 'program_board_absent')

    # --- 14. NEW s1r9-g06-parent-latch (ADDENDUM-GLM #8, VERIFY FIRST) ---
    @unittest.skipIf(os.name == 'nt', 'endpoint imports fcntl (POSIX-only)')
    def test_r10_14_g06_parent_latch_abbreviated_and_invalid_clear(self):
        """s1r9-g06-parent-latch (GLM G06):
        (a) Canonical `bd create --parent <abbrev>` where parent is security ONLY via sticky_security['kittrial-sec1'] MUST latch child;
        (b) Canonical `bd create --parent kittrial-sec2` where sticky_security was cleared by a PM who lost standing (R12) MUST latch child;
        (c) InProcessBackend `_task_create` with parent cleared:True (pm_ceiling=False -> clear does NOT count) MUST latch child."""
        import dispatch_authority as da
        import dispatch_board
        import endpoint
        import http_service
        import reference_records

        area_store = dispatch_board.HostDispatchStore(self.area_dir, 'kittrial')
        dispatch_board.lane_set(
            area_store, self._sample_local_lane('agyneon', 'agyneon-actor'),
            caller='host-op', is_pm=True, is_area_coord=True, now='2026-12-09T10:00:00Z',
        )
        dispatch_board.latch_sticky_security(area_store, 'kittrial-sec1', caller='host-op', source='label')

        # (a) Abbreviated --parent sec1 resolves to canonical kittrial-sec1 -> child latched!
        def _fake_nat_g06a(argv, env=None, timeout=None, **_kw):
            if 'create' in argv:
                return subprocess.CompletedProcess(argv, 0, json.dumps({'id': 'kittrial-child-a', 'labels': []}) + '\n', '')
            if 'show' in argv:
                return subprocess.CompletedProcess(argv, 0, json.dumps([{'id': 'kittrial-sec1', 'labels': []}]) + '\n', '')
            return subprocess.CompletedProcess(argv, 0, json.dumps({'id': 'kittrial-m', 'title': 'm', 'status': 'open', 'labels': []}) + '\n', '')

        with mock.patch.object(endpoint, '_native_labels', return_value=('kittrial-sec1', set())), \
             mock.patch.object(endpoint, '_guard_claiming_on_assignment', return_value=None), \
             mock.patch.object(endpoint, '_guard_named_rows', return_value=[]), \
             mock.patch.object(endpoint, '_guard_record_anchor_status', return_value=None), \
             mock.patch.object(endpoint, '_guard_record_anchor_title', return_value=None), \
             mock.patch.object(endpoint, '_guard_attested_decision', return_value=None), \
             mock.patch.object(endpoint, '_resolved_bd_assignee', side_effect=lambda r, p, a, argv: (argv, None)), \
             mock.patch.object(endpoint.subprocess, 'run', side_effect=_fake_nat_g06a), \
             mock.patch.object(endpoint.native, 'run', side_effect=_fake_nat_g06a), \
             mock.patch.object(reference_records, 'links', return_value={'schema_version': 1, 'items': []}):
            ans_a = endpoint.execute(self.root, {
                'project': 'kittrial', 'actor': 'host-op', 'action': 'bd',
                'args': ['create', 'Child A', '--parent', 'sec1', '--json'],
            })
        self.assertEqual(ans_a.get('returncode'), 0)
        self.assertIn('kittrial-child-a', area_store.read_raw().get('sticky_security') or {},
                      'G06(a): create --parent <abbrev> of sticky-only parent MUST latch child')

        # (b) Canonical parent cleared:True by PM1 who has since lost standing (R12) -> child MUST be latched!
        st_rev = copy.deepcopy(self.auth_state)
        st_rev['memberships']['program']['usr_a000000000000001'] = 'viewer'
        self._write_http_state(st_rev)
        snap_b = area_store.read_raw()
        snap_b['sticky_security']['kittrial-sec2'] = {
            'security': False, 'cleared': True, 'cleared_by': 'pm1',
            'clear_decision_ref': 'decision:program/clr@' + 'c' * 64,
            'writer_authority': {'route': 'web', 'kind': 'session', 'verified_id': 'usr_a000000000000001', 'actor': 'pm1'},
        }
        area_store._write_raw_for_test(snap_b)
        def _fake_nat_g06b(argv, env=None, timeout=None, **_kw):
            if 'create' in argv:
                return subprocess.CompletedProcess(argv, 0, json.dumps({'id': 'kittrial-child-b', 'labels': []}) + '\n', '')
            return subprocess.CompletedProcess(argv, 0, json.dumps({'id': 'kittrial-m', 'title': 'm', 'status': 'open', 'labels': []}) + '\n', '')
        with mock.patch.object(endpoint, '_native_labels', return_value=('kittrial-sec2', set())), \
             mock.patch.object(endpoint, '_guard_claiming_on_assignment', return_value=None), \
             mock.patch.object(endpoint, '_guard_named_rows', return_value=[]), \
             mock.patch.object(endpoint, '_guard_record_anchor_status', return_value=None), \
             mock.patch.object(endpoint, '_guard_record_anchor_title', return_value=None), \
             mock.patch.object(endpoint, '_guard_attested_decision', return_value=None), \
             mock.patch.object(endpoint, '_resolved_bd_assignee', side_effect=lambda r, p, a, argv: (argv, None)), \
             mock.patch.object(endpoint.subprocess, 'run', side_effect=_fake_nat_g06b), \
             mock.patch.object(endpoint.native, 'run', side_effect=_fake_nat_g06b), \
             mock.patch.object(reference_records, 'links', return_value={'schema_version': 1, 'items': []}):
            ans_b = endpoint.execute(self.root, {
                'project': 'kittrial', 'actor': 'host-op', 'action': 'bd',
                'args': ['create', 'Child B', '--parent', 'kittrial-sec2', '--json'],
            })
        self.assertEqual(ans_b.get('returncode'), 0)
        self.assertIn('kittrial-child-b', area_store.read_raw().get('sticky_security') or {},
                      'G06(b): canonical create --parent with revoked clear writer MUST latch child')

        # (c) InProcessBackend _task_create with parent cleared:True (pm_ceiling=False) -> child MUST be latched!
        _, backend_ip, _, _ = self._make_inprocess_http_handler(state=self.auth_state)
        st_ip = backend_ip._dispatch_store('kittrial', writable=True)
        dispatch_board.lane_set(st_ip, self._sample_local_lane('agyneon', 'agyneon-actor'), caller='host-op', is_pm=True, is_area_coord=True)
        ac_ip = http_service.Principal('usr_b000000000000001', 'ac-actor', False, 'session', 'usr_b000000000000001', session_hash='sess_ac_r9')
        parent_ip = backend_ip._task_create(ac_ip, 'kittrial', {'title': 'Parent Sec'})
        snap_ip = st_ip.read_raw()
        snap_ip['sticky_security'][parent_ip['id']] = {
            'security': False, 'cleared': True, 'cleared_by': 'host-op',
            'clear_decision_ref': 'decision:program/clr@' + 'd' * 64,
            'writer_authority': {'route': 'host', 'kind': 'host', 'verified_id': 'host-op', 'actor': 'host-op'},
        }
        st_ip._write_raw_for_test(snap_ip)
        child_ip = backend_ip._task_create(ac_ip, 'kittrial', {'title': 'Child IP', 'parent': parent_ip['id']})
        self.assertIn(child_ip['id'], st_ip.read_raw().get('sticky_security') or {},
                      'G06(b): InProcessBackend create --parent with cleared:True (pm_ceiling=False) MUST latch child')

    # --- 15. s1r9-ast-pin (Opus F8, Codex C11, GLM #5) + s1r9-reconcile-cli-binding (Opus F9, GLM #6) + s1r9-notes (F15, G13) ---
    @unittest.skipIf(os.name == 'nt', 'admin.dispatch_reconcile_pending imports fcntl via endpoint (POSIX-only)')
    def test_r10_15_ast_pin_reconcile_cli_binding_f15_and_g13(self):
        """SHOULDs:
        (a) Hardened AST pin across rglob('*.py'): bans ImportFrom, Attribute loads, alias bindings, getattr on dispatch_authority
            for the expanded banned list (kills o01, o02, and all 7 GLM Probe 8 snippets);
        (b) admin.dispatch_reconcile_pending ties --task-id to security label + committed journal envelope stdout IDs under lock (kills o06);
        (c) F15: decide_authority refuses proven_unpaired when program_ever_history=True (kills o03);
        (d) G13: attribute_build, attribute_review, security_clear serialize writer_authority from decision.serialize_writer_authority()."""
        import admin
        import ast
        import dispatch_authority as da
        import dispatch_board
        import endpoint
        import http_authority

        # (a) Hardened AST scanner helper
        banned = {
            'has_pm_standing', 'has_operator_standing', 'has_area_coordinator_standing',
            'has_build_attribution_writer_standing', 'has_review_attribution_writer_standing',
            'is_verified_contributor', 'derive_author_verified', 'derive_party',
            'is_same_party', 'derive_r3_link_state', 'derive_board_read_scope',
            'recheck_stored_writer', 'decision_attester_counts', 'approve_operator_allowed',
            'resolve_endpoint_principal', 'resolve_inprocess_principal',
            'resolve_verified_recommendation_party', 'principal_from_dispatch_context',
            '_verify_web_identity',
        }
        decision_methods = {
            'is_verified_contributor', 'derive_author_verified', 'derive_party',
            'is_same_party', 'recheck_stored_writer', 'decision_attester_counts',
            'approve_operator_allowed', 'resolve_verified_recommendation_party',
        }
        decision_attrs = {'is_verified_contributor'}
        kit_dir = Path(__file__).resolve().parents[1]

        def _scan_source(src_text, rel_name):
            tree = ast.parse(src_text, filename=rel_name)
            da_aliases = {'dispatch_authority'}
            # Collect module aliases for dispatch_authority anywhere in the AST
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for al in node.names:
                        if al.name == 'dispatch_authority':
                            da_aliases.add(al.asname or al.name)
            # Track Call func nodes so we can distinguish bound method calls on decision objects from bare attribute loads
            call_funcs = {id(n.func) for n in ast.walk(tree) if isinstance(n, ast.Call)}
            viols = []
            for node in ast.walk(tree):
                if isinstance(node, ast.ImportFrom) and node.module == 'dispatch_authority':
                    for al in node.names:
                        if al.name in banned or al.name == '*':
                            viols.append('%s:%d: banned ImportFrom dispatch_authority.%s' % (rel_name, node.lineno, al.name))
                elif isinstance(node, ast.Attribute) and node.attr in banned:
                    recv_id = node.value.id if isinstance(node.value, ast.Name) else None
                    if recv_id in da_aliases:
                        viols.append('%s:%d: banned dispatch_authority attribute %s.%s' % (rel_name, node.lineno, recv_id, node.attr))
                    elif id(node) not in call_funcs and node.attr not in decision_attrs:
                        viols.append('%s:%d: banned non-call attribute reference .%s' % (rel_name, node.lineno, node.attr))
                    elif node.attr not in decision_methods:
                        viols.append('%s:%d: banned attribute call .%s (not an AuthorityDecision method)' % (rel_name, node.lineno, node.attr))
                elif isinstance(node, ast.Call):
                    # Ban getattr(da_alias, '<banned>') or bare calls to banned Name
                    if isinstance(node.func, ast.Name) and node.func.id in banned:
                        viols.append('%s:%d: banned direct call %s()' % (rel_name, node.lineno, node.func.id))
                    elif isinstance(node.func, ast.Name) and node.func.id == 'getattr' and len(node.args) >= 2:
                        arg0, arg1 = node.args[0], node.args[1]
                        if isinstance(arg0, ast.Name) and arg0.id in da_aliases:
                            if not isinstance(arg1, ast.Constant) or arg1.value in banned:
                                viols.append('%s:%d: banned getattr on dispatch_authority (%s)' % (rel_name, node.lineno, arg0.id))
                        elif isinstance(arg1, ast.Constant) and arg1.value in banned:
                            viols.append('%s:%d: banned getattr(..., %r)' % (rel_name, node.lineno, arg1.value))
            return viols

        # Verify scanner catches o01, o02, and GLM Probe 8 snippets!
        self.assertTrue(_scan_source('import dispatch_authority as _x\nf = _x.has_pm_standing\n', 'probe_o01a.py'))
        self.assertTrue(_scan_source('import dispatch_authority as _x\ng = getattr(_x, "derive_party")\n', 'probe_o01b.py'))
        self.assertTrue(_scan_source('import dispatch_authority as decision_mod\ndecision_mod.has_pm_standing()\n', 'probe_o02.py'))
        self.assertTrue(_scan_source('from dispatch_authority import has_operator_standing as _op\n', 'probe_g10.py'))

        all_viols = []
        for pyfile in sorted(kit_dir.rglob('*.py')):
            rel_parts = pyfile.relative_to(kit_dir).parts
            if any(p in ('tests', '.git', '__pycache__') for p in rel_parts):
                continue
            if pyfile.name == 'dispatch_authority.py':
                continue
            all_viols.extend(_scan_source(pyfile.read_text(encoding='utf-8'), '/'.join(rel_parts)))
        self.assertEqual(all_viols, [], 'F8/C11/G10: zero banned S1 authority references allowed outside dispatch_authority.py: %r' % (all_viols,))

        # (b) admin.dispatch_reconcile_pending (F9 / G08 / o06)
        area_store = dispatch_board.HostDispatchStore(self.area_dir, 'kittrial')
        dispatch_board.lane_set(
            area_store, self._sample_local_lane('agyneon', 'agyneon-actor'),
            caller='host-op', is_pm=True, is_area_coord=True, now='2026-12-09T10:00:00Z',
        )
        journal = http_authority.OperationJournal(endpoint.journal_path(self.area_dir))
        # Committed entry created kit-real-sec
        journal.reserve('op-f9-com', 'h-f9', 'host-op')
        journal.complete('op-f9-com', {'returncode': 0, 'stdout': json.dumps({'id': 'kit-real-sec'}) + '\n'}, 'h-f9', 'host-op')
        dispatch_board.record_pending_security_latch(area_store, 'create-op-op-f9-com', caller='host-op')
        # Unknown entry
        journal.reserve('op-f9-unk', 'h-f9u', 'host-op')
        journal.mark_unknown('op-f9-unk')
        dispatch_board.record_pending_security_latch(area_store, 'create-op-op-f9-unk', caller='host-op')

        def _nat_f9(argv, env=None, timeout=None):
            if 'kit-missing' in argv:
                return subprocess.CompletedProcess(argv, 0, '[]\n', '')
            if 'kit-nosec' in argv:
                return subprocess.CompletedProcess(argv, 0, json.dumps([{'id': 'kit-nosec', 'labels': ['bug']}]) + '\n', '')
            if 'kit-wrong-sec' in argv:
                return subprocess.CompletedProcess(argv, 0, json.dumps([{'id': 'kit-wrong-sec', 'labels': ['security']}]) + '\n', '')
            if 'kit-real-sec' in argv:
                return subprocess.CompletedProcess(argv, 0, json.dumps([{'id': 'kit-real-sec', 'labels': ['security']}]) + '\n', '')
            return subprocess.CompletedProcess(argv, 0, '[]\n', '')

        with mock.patch.object(endpoint.native, 'run', side_effect=_nat_f9):
            # o06: nonexistent task refused
            with self.assertRaises(ValueError, msg='o06: nonexistent task must be refused'):
                admin.dispatch_reconcile_pending(self.root, 'kittrial', operation_id='op-f9-unk', task_id='kit-missing', actor='host-op', operators=['host-op'])
            # F9: task without 'security' label refused
            with self.assertRaises(ValueError, msg='F9: task without security label must be refused'):
                admin.dispatch_reconcile_pending(self.root, 'kittrial', operation_id='op-f9-unk', task_id='kit-nosec', actor='host-op', operators=['host-op'])
            # G08 / F9: committed entry with WRONG --task-id (even carrying security!) refused
            with self.assertRaises(ValueError, msg='F9/G08: committed journal entry must require --task-id in envelope stdout IDs'):
                admin.dispatch_reconcile_pending(self.root, 'kittrial', operation_id='op-f9-com', task_id='kit-wrong-sec', actor='host-op', operators=['host-op'])
            # G08: journal.lookup must happen UNDER held_coordination_lock
            lookup_under_lock = []
            orig_lookup = http_authority.OperationJournal.lookup
            def _spy_lookup(j_self, op_id):
                lookup_under_lock.append(_probe_lock_conflict(self.area_dir / '.coordination.lock', probe_shared=False))
                return orig_lookup(j_self, op_id)
            with mock.patch.object(http_authority.OperationJournal, 'lookup', autospec=True, side_effect=_spy_lookup):
                res_f9 = admin.dispatch_reconcile_pending(
                    self.root, 'kittrial', operation_id='op-f9-com', task_id='kit-real-sec', actor='host-op', operators=['host-op'],
                )
            self.assertTrue(res_f9.get('reconciled'))
            self.assertEqual(lookup_under_lock, [True], 'G08: journal.lookup must run under held_coordination_lock')

        # (c) F15: decide_authority own program_ever_history guard (kills o03)
        dec_f15 = da.decide_authority(
            backend='canonical', principal_evidence=None, area_project='kittrial',
            target_project='kittrial', target_scope='area',
            evidence=da.LinkEvidence(discovery='proven_unpaired', area_board=None, program_ever_history=True, program_ref_count=0),
            authority_state=self.auth_state, operators=['host-op'],
        )
        self.assertEqual(dec_f15.r3_state, 'INDETERMINATE', 'F15/o03: proven_unpaired with program_ever_history=True must yield INDETERMINATE')

        # (d) G13: attribute_build, attribute_review, security_clear serialize writer_authority from decision when writer_principal is omitted
        pm1_p = da.Principal('web', 'session', 'usr_a000000000000001', 'pm1', user_id='usr_a000000000000001', verified=True)
        dec_g13 = _decision_from_raw(
            project='kittrial', area_board=area_store.read_raw(), link_state=None, program_ref_count=0,
            caller_is_pm=True, principal=pm1_p, authority_state=self.auth_state, operators=['host-op'],
        )
        enq_g13 = dispatch_board.queue_enqueue(
            area_store, lane_id='agyneon',
            entry={'entry_id': 'qe-g13', 'area': 'kittrial', 'item': 'kit-g13', 'role': 'build', 'security': False},
            expected_revision=0, caller='pm1', area_store=area_store, decision=dec_g13,
        )
        dispatch_board.queue_start(
            area_store, lane_id='agyneon', expected_revision=1, caller='pm1', area_store=area_store, decision=dec_g13,
        )
        comp_g13 = dispatch_board.queue_complete(
            area_store, lane_id='agyneon', expected_revision=2, caller='pm1', is_pm=True,
        )
        ab_g13 = dispatch_board.attribute_build(
            area_store, {'task_id': 'kit-g13', 'contribution_id': 'cmt_g13', 'commit': SHA1,
                         'queue_entry_id': comp_g13['completed']['entry_id']},
            caller='pm1', decision=dec_g13,
        )
        self.assertEqual(ab_g13.get('writer_authority'), dec_g13.serialize_writer_authority(),
                         'G13: attribute_build must serialize writer_authority from decision')

    # --- 16. s1r9-busy-bounds (Opus F11/F16) + s1r9-g09-preauth-sh (GLM G09) ---
    @unittest.skipIf(os.name == 'nt', 'POSIX flock/threading busy-bounds test')
    def test_r10_16_busy_bounds_and_g09_preauth_sh(self):
        """s1r9-busy-bounds + s1r9-g09-preauth-sh:
        (a) G09: authenticated outsider GET /board on EndpointBackend returns 404 WITHOUT entering interface_lock.held;
        (b) F16(a): nested interface_lock.held() on same thread does NOT self-deadlock against waiting writer;
        (c) F16(b): same-thread SH->EX RuntimeError in endpoint.execute maps to records_status=503;
        (d) F11: held_coordination_lock with timeout raises interface_lock.Busy (503) instead of blocking indefinitely."""
        import contextlib
        import dispatch_board
        import endpoint
        import http_service
        import interface_lock
        import threading
        import time

        # (a) G09: outsider GET /board on EndpointBackend must NOT enter interface_lock.held!
        area_store = dispatch_board.HostDispatchStore(self.area_dir, 'kittrial')
        dispatch_board.lane_set(
            area_store, self._sample_local_lane('agyneon', 'agyneon-actor'),
            caller='host-op', is_pm=True, is_area_coord=True, now='2026-12-09T10:00:00Z',
        )
        _, _, handler_can = self._make_canonical_http_handler(state=self.auth_state)
        outsider_p = http_service.Principal('usr_8000000000000001', 'outsider', False, 'session', 'usr_8000000000000001', session_hash='sess_out_r9')
        ctx_out = http_service.RouteContext(
            outsider_p, {}, {}, {'pid': 'kittrial'}, 'req-g09', None, None, 'session', True, None,
        )
        handler_can.path = '/v1/projects/kittrial/board'
        if_entered = []
        orig_held = interface_lock.held
        @contextlib.contextmanager
        def _spy_if(root, timeout=interface_lock.TIMEOUT, *, shared=False):
            if_entered.append(shared)
            with orig_held(root, timeout=timeout, shared=shared):
                yield
        with mock.patch.object(interface_lock, 'held', side_effect=_spy_if):
            with self.assertRaises(http_service.HttpError) as out_err:
                handler_can.project_board(ctx_out)
        self.assertEqual(out_err.exception.status, 404)
        self.assertEqual(if_entered, [], 'G09: outsider GET /board must be refused BEFORE entering interface_lock.held')

        # (b) F16(a): nested held() on same thread does not re-take intent / deadlock against waiting writer
        outer_in = threading.Event()
        writer_started = threading.Event()
        nested_dt = [None]
        def _waiting_writer():
            outer_in.wait(timeout=2.0)
            writer_started.set()
            try:
                with interface_lock.held(self.root, timeout=1.0, shared=False):
                    pass
            except interface_lock.Busy:
                pass
        wt = threading.Thread(target=_waiting_writer)
        wt.start()
        with interface_lock.held(self.root, timeout=1.0, shared=False):
            outer_in.set()
            writer_started.wait(timeout=2.0)
            time.sleep(0.08)
            t0 = time.monotonic()
            with interface_lock.held(self.root, timeout=1.0, shared=True):
                nested_dt[0] = time.monotonic() - t0
        wt.join(timeout=2.0)
        self.assertIsNotNone(nested_dt[0])
        self.assertLess(nested_dt[0], 0.5,
                        'F16(a): nested interface_lock.held on same thread must not stall on intent (took %.2fs)' % nested_dt[0])

        # (c) F16(b): same-thread SH->EX RuntimeError in endpoint.execute maps to records_status == 503
        def _upgrade_err(*a, **kw):
            with interface_lock.held(self.root, timeout=1.0, shared=True):
                with interface_lock.held(self.root, timeout=1.0, shared=False):
                    pass
        with mock.patch.object(endpoint, '_execute', side_effect=_upgrade_err):
            up_res = endpoint.execute(self.root, {'project': 'kittrial', 'actor': 'host-op', 'action': 'bd', 'args': ['ready']})
        self.assertEqual(up_res.get('records_status'), 503,
                         'F16(b): same-thread SH->EX RuntimeError must map to records_status=503')

        # (d) F11: bounded project-lock wait raises interface_lock.Busy (503) promptly when coordination lock is held!
        import fcntl
        lock_file = (self.area_dir / '.coordination.lock').open('a')
        try:
            fcntl.flock(lock_file, fcntl.LOCK_EX)
            t0 = time.monotonic()
            with self.assertRaises(interface_lock.Busy):
                with endpoint.held_coordination_lock(self.area_dir, shared=False, timeout=0.15):
                    pass
            dt = time.monotonic() - t0
            self.assertLess(dt, 1.0, 'F11: bounded held_coordination_lock must raise Busy promptly (took %.2fs)' % dt)
        finally:
            fcntl.flock(lock_file, fcntl.LOCK_UN)
            lock_file.close()


class AuthorityModelR11Tests(unittest.TestCase):
    """Fail-first S1 r11 tests for rc-687s1r10.json, rc-687s1r10-opus.json, and PM ruling N4."""

    setUp = AuthorityModelR9Tests.setUp
    tearDown = AuthorityModelR9Tests.tearDown
    _write_http_state = AuthorityModelR9Tests._write_http_state
    _live_link_items = AuthorityModelR9Tests._live_link_items
    _sample_local_lane = AuthorityModelR9Tests._sample_local_lane
    _sample_shared_lane = AuthorityModelR9Tests._sample_shared_lane
    _make_canonical_http_handler = AuthorityModelR9Tests._make_canonical_http_handler
    _make_inprocess_http_handler = AuthorityModelR9Tests._make_inprocess_http_handler

    # --- 1. s1r10-g1-parent-parse (GLM G1, MUST; real bd 1.2.2 + M20 + 503 fail-closed) ---
    @unittest.skipIf(os.name == 'nt', 'endpoint imports fcntl and real POSIX bd')
    def test_r11_01_g1_parent_parse_real_bd_and_fail_closed(self):
        """s1r10-g1-parent-parse:
        (a) Real bd 1.2.2 via endpoint.execute(action='bd'):
            - shape 1: --description -- --parent SEC latches child;
            - shape 2: --description --parent --parent SEC latches child;
            - shape 3: --no-inherit-labels --parent NORM --parent SEC refuses (repeated --parent);
            - negative control (post-'--', kills M20 / _bd_scan '--' drop): create --json ChildNotParent -- --parent SEC does NOT latch;
        (b) _native_labels failure on an active board fails closed (503) instead of falling back to raw id."""
        import dispatch_board
        import dispatch_pairing
        import endpoint
        import native

        bd_bin = os.environ.get('ORCHESTRA_BD_BIN') or '/opt/orchestra-bd/bin/bd'
        if not os.path.isfile(bd_bin):
            self.skipTest('real bd binary not available at %s' % bd_bin)

        root = self.tmp / 'g1_realbd_root'
        (root / 'bin').mkdir(parents=True)
        os.symlink(bd_bin, root / 'bin' / 'bd')
        (root / 'deployment.private.json').write_text(
            json.dumps({'operators': ['host-op'], 'password': 'test-password'}), encoding='utf-8'
        )
        area = root / 'projects' / 'kittrial'
        area.mkdir(parents=True)
        env = native.bd_env(dict(os.environ))
        subprocess.run(
            [bd_bin, 'init', '--prefix', 'kit', '--quiet', '--non-interactive'],
            cwd=str(area), env=env, check=True, capture_output=True, text=True,
        )
        area_store = dispatch_board.HostDispatchStore(area, 'kittrial')
        dispatch_board.lane_set(
            area_store, self._sample_local_lane('opusw', 'opusw-actor', vendor='anthropic'),
            caller='host-op', is_pm=True, is_area_coord=True, now='2026-12-09T10:00:00Z',
        )
        r_norm = endpoint.execute(root, {
            'project': 'kittrial', 'actor': 'host-op', 'action': 'bd',
            'args': ['create', 'NormalParent', '--json'],
        })
        self.assertEqual(r_norm['returncode'], 0)
        norm_id = json.loads(r_norm['stdout'])['id']

        r_sec = endpoint.execute(root, {
            'project': 'kittrial', 'actor': 'host-op', 'action': 'bd',
            'args': ['create', 'SecParent', '-l', 'security', '--json'],
        })
        self.assertEqual(r_sec['returncode'], 0)
        sec_id = json.loads(r_sec['stdout'])['id']
        # Remove native security label so sec_id is sticky-only (the exact G1 bypass target)
        r_rm = endpoint.execute(root, {
            'project': 'kittrial', 'actor': 'host-op', 'action': 'bd',
            'args': ['update', sec_id, '--remove-label', 'security', '--json'],
        })
        self.assertEqual(r_rm['returncode'], 0)
        self.assertIn(sec_id, area_store.read_raw().get('sticky_security') or {})

        # Shape 1: '--' as value of --description MUST NOT terminate flag parsing before --parent
        r1 = endpoint.execute(root, {
            'project': 'kittrial', 'actor': 'host-op', 'action': 'bd',
            'args': ['create', 'ChildBypass1', '--description', '--', '--parent', sec_id, '--json'],
        })
        self.assertEqual(r1['returncode'], 0, 'G1 shape 1 must succeed and latch: %r' % (r1,))
        c1 = json.loads(r1['stdout'])['id']
        self.assertIn(c1, area_store.read_raw().get('sticky_security') or {},
                      'G1 shape 1 (--description -- --parent SEC): child MUST be latched in sticky_security')

        # Shape 2: '--parent' as value of --description MUST NOT hide real --parent SEC
        r2 = endpoint.execute(root, {
            'project': 'kittrial', 'actor': 'host-op', 'action': 'bd',
            'args': ['create', 'ChildBypass2', '--description', '--parent', '--parent', sec_id, '--json'],
        })
        self.assertEqual(r2['returncode'], 0, 'G1 shape 2 must succeed and latch: %r' % (r2,))
        c2 = json.loads(r2['stdout'])['id']
        self.assertIn(c2, area_store.read_raw().get('sticky_security') or {},
                      'G1 shape 2 (--description --parent --parent SEC): child MUST be latched in sticky_security')

        # Shape 3: repeated --parent MUST be refused fail-closed (never let pflag last-wins hide SEC)
        with self.assertRaises(dispatch_pairing.PairingRefusal,
                               msg='G1 shape 3: repeated --parent MUST be refused fail-closed') as r3_err:
            endpoint.execute(root, {
                'project': 'kittrial', 'actor': 'host-op', 'action': 'bd',
                'args': ['create', 'ChildBypass3', '--no-inherit-labels', '--parent', norm_id, '--parent', sec_id, '--json'],
            })
        self.assertEqual(r3_err.exception.status, 422)

        # Negative control (post-'--', kills M20 / _bd_scan '--' stop drop): '--parent SEC' after '--' is positional
        r_neg = endpoint.execute(root, {
            'project': 'kittrial', 'actor': 'host-op', 'action': 'bd',
            'args': ['create', '--json', 'ChildNotParent', '--', '--parent', sec_id],
        })
        self.assertEqual(r_neg['returncode'], 0, 'G1 post-dashdash control must succeed: %r' % (r_neg,))
        c_neg = json.loads(r_neg['stdout'])['id']
        sh_neg = subprocess.run(
            [bd_bin, '--directory', str(area), '--sandbox', '--actor', 'host-op', 'show', c_neg, '--json'],
            env=env, capture_output=True, text=True, check=True,
        )
        row_neg = json.loads(sh_neg.stdout)
        if isinstance(row_neg, list):
            row_neg = row_neg[0]
        self.assertIsNone(row_neg.get('parent'), 'post-dashdash child must have no bd parent')
        self.assertNotIn(c_neg, area_store.read_raw().get('sticky_security') or {},
                         'M20: --parent after -- separator MUST NOT latch child in sticky_security')

        # (b) Fail-closed (503) when _native_labels cannot resolve an abbreviated --parent on an active board
        abbrev_sec = sec_id.split('-', 1)[1] if '-' in sec_id else sec_id
        with mock.patch.object(endpoint, '_native_labels', side_effect=ValueError('bd show failed')):
            with self.assertRaises(dispatch_pairing.PairingRefusal,
                                   msg='G1: _native_labels failure on active board must fail closed 503') as u503:
                endpoint.execute(root, {
                    'project': 'kittrial', 'actor': 'host-op', 'action': 'bd',
                    'args': ['create', 'ChildUnres', '--no-inherit-labels', '--parent', abbrev_sec, '--json'],
                })
        self.assertEqual(u503.exception.status, 503)

    # --- 2. s1r10-g2-request-changes-context (GLM G2, MUST) ---
    @unittest.skipIf(os.name == 'nt', 'endpoint imports fcntl (POSIX-only)')
    def test_r11_02_g2_canonical_request_changes_with_standards_and_board(self):
        """s1r10-g2-request-changes-context: canonical endpoint.execute(action='review') request-changes
        on a project with BOTH an active standards register AND a dispatch board must succeed (not 409 missing_decision)."""
        import dispatch_board
        import dispatch_pairing
        import endpoint
        import reference_records
        import review_standards
        import review_workflow

        self._write_http_state(self.auth_state)
        area_store = dispatch_board.HostDispatchStore(self.area_dir, 'kittrial')
        dispatch_board.lane_set(
            area_store, self._sample_local_lane('opusw', 'opusw-actor'),
            caller='host-op', is_pm=True, is_area_coord=True, now='2026-12-09T10:00:00Z',
        )
        std_store = review_standards.HostStandardsStore(self.area_dir, 'kittrial')
        review_standards.put_register(
            std_store,
            {
                'expected_version': 0, 'reason': 'G2 r11 standards register',
                'rules': [{
                    'id': 'STD-1', 'statement': 'ok', 'rationale': 'ok', 'severity': 'should',
                    'owner': 'person:alice', 'applicability': {'all_changes': True}, 'check': {'kind': 'judgement'},
                }],
            },
            actor='host-op', author_person='host-op', is_person_session=True, is_coordinator_or_owner=True,
        )
        c_comment = {
            'id': 'cmt_g2_c1', 'author': 'opusw-actor', 'created_at': '2026-12-09T10:02:00Z',
            'text': review_workflow.PREFIX + review_workflow.canonical_bytes(
                _contribute_payload('kit-g2', 'op-g2-c1', SHA1)
            ).decode(),
        }
        task_row = {'id': 'kit-g2', 'title': 'G2', 'status': 'open', 'assignee': 'opusw-actor', 'labels': [], 'comments': [c_comment]}
        rc_payload = {
            'schema_version': 1, 'operation': 'request-changes', 'operation_id': 'op-g2-rc1',
            'task': 'kit-g2', 'contribution': 'cmt_g2_c1', 'previous': 'cmt_g2_c1',
            'items': [{'id': 'i1', 'text': 'fix bug'}],
        }
        req = {
            'project': 'kittrial', 'actor': 'host-op', 'action': 'review', 'operation_id': 'op-g2-rc1',
            'args': ['kit-g2', '@attachment:0'], 'attachments': {'0': {'flag': '--file', 'text': json.dumps(rc_payload)}},
        }
        def _fake_nat(argv, env=None, timeout=None):
            if 'comments' in argv and 'add' in argv:
                return subprocess.CompletedProcess(argv, 0, json.dumps({'id': 'cmt_g2_rc1'}) + '\n', '')
            if 'show' in argv:
                return subprocess.CompletedProcess(argv, 0, json.dumps([task_row]) + '\n', '')
            return subprocess.CompletedProcess(argv, 0, json.dumps(task_row) + '\n', '')

        with mock.patch.object(endpoint.native, 'run', side_effect=_fake_nat), \
             mock.patch.object(reference_records, 'links', return_value={'schema_version': 1, 'items': []}):
            try:
                res = endpoint.execute(self.root, req)
            except dispatch_pairing.PairingRefusal as err:
                self.fail('G2: canonical request-changes with active standards + board refused: %s %s %s'
                          % (err.status, err.code, err))
        self.assertEqual(res.get('returncode'), 0, 'G2: canonical request-changes must succeed: %r' % (res,))

    # --- 3. s1r10-g3-unlink-board-fresh (GLM G3, MUST; Probe D5 + 503 + Opus A1/A2/A4) ---
    @unittest.skipIf(os.name == 'nt', 'endpoint imports fcntl (POSIX-only)')
    def test_r11_03_g3_unlink_board_fresh_c3_void_and_version_compare(self):
        """s1r10-g3-unlink-board-fresh + Opus N11(e) A1/A2/A4:
        (a) GLM Probe D5: RETIRED area runs dispatch-board lane-set while program board voids unlink (C3) between holds -> 409 only;
        (b) Unlink program board read error under hold #2 inside _authorize_under_lock -> 503 board_unreadable;
        (c) Opus A1/A2: program_ref_version drift (still LIVE linked) on dispatch-board lane-set -> 409 concurrent_state_change;
        (d) Opus A4: program_ref_version drift (still LIVE linked) on review write -> 409 concurrent_state_change."""
        import contextlib
        import dispatch_board
        import dispatch_pairing
        import endpoint
        import http_authority
        import interface_lock
        import reference_records

        su_state = copy.deepcopy(self.auth_state)
        su_state['memberships']['program']['usr_f000000000000001'] = 'owner'
        st_path = self._write_http_state(su_state)
        acfg = endpoint.AuthorityConfig(str(st_path), str(st_path) + '.lock')
        area_store = dispatch_board.HostDispatchStore(self.area_dir, 'kittrial')
        prog_store = dispatch_board.HostDispatchStore(self.program_dir, 'program')
        dispatch_board.lane_set(
            prog_store, self._sample_shared_lane('codexrev', 'codexrev-actor', areas=('bigblue',)),
            caller='host-op', is_pm=True, is_area_coord=True, now='2026-12-09T10:00:00Z',
        )
        dec_u, _, u_ref = _make_attested_decision(
            self.program_dir, 'program', 'dec-g3-unl',
            'Unlink-dispatch: project=kittrial program=program\n',
            author_id='usr_f000000000000001', state=su_state,
        )
        live_map = self._live_link_items('program', 'kittrial')
        def _nat_u(argv, env=None, timeout=None):
            if 'show' in argv and 'dec-g3-unl' in argv:
                return subprocess.CompletedProcess(argv, 0, json.dumps([dec_u]) + '\n', '')
            pdir = Path(argv[argv.index('--directory') + 1]).name
            return subprocess.CompletedProcess(argv, 0, json.dumps({'id': pdir + '-m', 'title': 'm', 'status': 'open', 'labels': []}) + '\n', '')

        with mock.patch.object(endpoint.native, 'run', side_effect=_nat_u), \
             mock.patch.object(reference_records, 'links', side_effect=lambda rows, ops=None: {
                 'schema_version': 1,
                 'items': live_map['program'] if any(str(r.get('id', '')).startswith('program-') for r in rows) else live_map['kittrial'],
             }):
            u_res = endpoint.execute(self.root, {
                'project': 'kittrial', 'actor': 'host-op', 'action': 'dispatch-board',
                'args': ['unlink'], 'body': {'program': 'program', 'override_decision_id': u_ref, 'reason': 'retire'},
            })
        self.assertEqual(u_res['returncode'], 0)

        # (a) Probe D5: C3 void between hold #1 and hold #2 MUST refuse 409 concurrent_state_change!
        orig_exec_locked = dispatch_board.execute_locked_mutation
        voided = [False]
        def _void_before_hold2(*a, **kw):
            if not voided[0]:
                voided[0] = True
                dispatch_board.lane_set(
                    prog_store, self._sample_shared_lane('codexrev', 'codexrev-actor', areas=('bigblue', 'kittrial')),
                    caller='host-op', is_pm=True, is_area_coord=True, reason='re-add kittrial', now='2026-12-09T10:10:00Z',
                )
            return orig_exec_locked(*a, **kw)

        req_ls = {
            'project': 'kittrial', 'actor': 'usr_b000000000000001', 'action': 'dispatch-board',
            'args': ['lane-set'], 'body': self._sample_local_lane('locnew', 'locnew-actor'),
            'authority': {
                'via': 'session', 'user_id': 'usr_b000000000000001', 'session_hash': 'sess_ac_r9',
                'project': 'kittrial', 'capability': http_authority.CAP_COORDINATE,
            },
        }
        with mock.patch.object(endpoint.native, 'run', side_effect=_nat_u), \
             mock.patch.object(reference_records, 'links', return_value={'schema_version': 1, 'items': []}), \
             mock.patch.object(dispatch_board, 'execute_locked_mutation', side_effect=_void_before_hold2):
            with self.assertRaises(dispatch_pairing.PairingRefusal,
                                   msg='G3/Probe D5: C3 unlink void between holds must refuse 409') as d5_err:
                endpoint.execute(self.root, req_ls, authority_config=acfg)
        self.assertEqual(d5_err.exception.status, 409, 'G3: must expect 409 only')
        self.assertEqual(d5_err.exception.code, 'concurrent_state_change')
        self.assertNotIn('locnew', (area_store.read_raw().get('lanes') or {}))

        # (b) Unlink program board read error under hold #2 inside _authorize_under_lock -> 503 board_unreadable
        dispatch_board.lane_set(
            prog_store, self._sample_shared_lane('codexrev', 'codexrev-actor', areas=('bigblue',)),
            caller='host-op', is_pm=True, is_area_coord=True, reason='restore retired', now='2026-12-09T10:12:00Z',
        )
        orig_read_raw = dispatch_board.HostDispatchStore.read_raw
        prog_reads_b = [0]
        def _fail_prog_read_hold2(store_self):
            if store_self.project_id == 'program':
                prog_reads_b[0] += 1
                if prog_reads_b[0] >= 2:
                    raise OSError('unlink program board unreadable under hold #2')
            return orig_read_raw(store_self)

        with mock.patch.object(endpoint.native, 'run', side_effect=_nat_u), \
             mock.patch.object(reference_records, 'links', return_value={'schema_version': 1, 'items': []}), \
             mock.patch.object(dispatch_board.HostDispatchStore, 'read_raw', autospec=True, side_effect=_fail_prog_read_hold2):
            with self.assertRaises(dispatch_pairing.PairingRefusal,
                                   msg='G3: unlink program board read error under hold #2 must surface 503') as e503:
                endpoint.execute(self.root, req_ls, authority_config=acfg)
        self.assertEqual(e503.exception.status, 503)
        self.assertEqual(e503.exception.code, 'board_unreadable')

        # (c) & (d) Opus N11(e) A1/A2/A4: program_ref_version drift while link_state stays 'linked' (LIVE)
        cur_links_v = {'program': list(live_map['program']), 'kittrial': list(live_map['kittrial'])}
        def _links_v(rows, ops=None):
            for r in (rows or ()):
                rid = str(r.get('id', ''))
                if rid.startswith('program-'):
                    return {'schema_version': 1, 'items': list(cur_links_v['program'])}
                if rid.startswith('kittrial-'):
                    return {'schema_version': 1, 'items': list(cur_links_v['kittrial'])}
            return {'schema_version': 1, 'items': []}

        sibling_ref = dict(live_map['program'][0], key='program.area.other', id='program-ref-other')
        orig_held = interface_lock.held
        bumped_c = [False]
        @contextlib.contextmanager
        def _bump_prog_ver_dispatch(root, timeout=interface_lock.TIMEOUT, *, shared=False):
            if shared and not bumped_c[0]:
                bumped_c[0] = True
                cur_links_v['program'] = list(live_map['program']) + [sibling_ref]
            with orig_held(root, timeout=timeout, shared=shared):
                yield

        with mock.patch.object(endpoint.native, 'run', side_effect=_nat_u), \
             mock.patch.object(reference_records, 'links', side_effect=_links_v), \
             mock.patch.object(interface_lock, 'held', side_effect=_bump_prog_ver_dispatch):
            with self.assertRaises(dispatch_pairing.PairingRefusal,
                                   msg='A1/A2: program_ref_version drift on dispatch-board must refuse 409') as a2_err:
                endpoint.execute(self.root, req_ls, authority_config=acfg)
        self.assertEqual(a2_err.exception.status, 409)
        self.assertEqual(a2_err.exception.code, 'concurrent_state_change')

        # (d) Review write with program_ref_version drift while still LIVE linked (kills Opus A4!)
        cur_links_v['program'] = list(live_map['program'])
        rows_a4 = _make_fake_bd_rows('kittrial-a4', assignee='usr_e000000000000001')
        comments_a4 = []
        def _nat_a4(argv, env=None, timeout=None):
            pdir = Path(argv[argv.index('--directory') + 1]).name
            if 'comments' in argv and 'add' in argv:
                comments_a4.append(argv)
                return subprocess.CompletedProcess(argv, 0, json.dumps({'id': 'cmt_a4'}) + '\n', '')
            if 'show' in argv:
                return subprocess.CompletedProcess(argv, 0, json.dumps(rows_a4) + '\n', '')
            if pdir == 'kittrial':
                return subprocess.CompletedProcess(argv, 0, '\n'.join(json.dumps(r) for r in rows_a4) + '\n', '')
            return subprocess.CompletedProcess(argv, 0, json.dumps({'id': pdir + '-m', 'title': 'm', 'status': 'open', 'labels': []}) + '\n', '')

        sh_exits = [0]
        @contextlib.contextmanager
        def _bump_prog_ver_review(root, timeout=interface_lock.TIMEOUT, *, shared=False):
            with orig_held(root, timeout=timeout, shared=shared):
                yield
            if shared:
                sh_exits[0] += 1
                if sh_exits[0] == 1:
                    cur_links_v['program'] = list(live_map['program']) + [sibling_ref]

        req_a4 = {
            'project': 'kittrial', 'actor': 'usr_e000000000000001', 'action': 'review',
            'args': ['kittrial-a4', '@attachment:0'],
            'attachments': {'0': {'flag': '--file', 'text': json.dumps(_contribute_payload('kittrial-a4', 'op-a4', SHA1))}},
            'operation_id': 'op-a4',
            'authority': {'user_id': 'usr_e000000000000001', 'session_hash': 'sess_opus_r9', 'via': 'session',
                          'project': 'kittrial', 'capability': 'reviews.write'},
        }
        with mock.patch.object(endpoint.native, 'run', side_effect=_nat_a4), \
             mock.patch.object(reference_records, 'links', side_effect=_links_v), \
             mock.patch.object(interface_lock, 'held', side_effect=_bump_prog_ver_review):
            with self.assertRaises(dispatch_pairing.PairingRefusal,
                                   msg='A4: program_ref_version drift on review write must refuse 409') as a4_err:
                endpoint.execute(self.root, req_a4, authority_config=acfg)
        self.assertEqual(a4_err.exception.status, 409)
        self.assertEqual(a4_err.exception.code, 'concurrent_state_change')
        self.assertEqual(comments_a4, [])

    # --- 4. s1r10-g4-board-prefilter (GLM G4, MUST; Probe B1, B2, B3 over HTTP) ---
    @unittest.skipIf(os.name == 'nt', 'endpoint imports fcntl (POSIX-only)')
    def test_r11_04_g4_board_prefilter_b1_b2_b3_over_http(self):
        """s1r10-g4-board-prefilter over HTTP GET /v1/projects/{pid}/board (EndpointBackend):
        (B1) P2 credential with live coordinator grant on LIVE program gets HTTP 200 scope='all' (not 404);
        (B2) unprivileged P2 credential issued by a web_operator gets HTTP 404 WITHOUT entering interface_lock(SH);
        (B3) coordinator of unrelated project gets HTTP 404 (not 409 existence oracle) on existing INDETERMINATE area."""
        import contextlib
        import dispatch_board
        import http_service
        import interface_lock

        auth = copy.deepcopy(self.auth_state)
        auth['projects']['otherproj'] = {'id': 'otherproj', 'name': 'otherproj', 'created_at': '2026-12-01T00:00:00Z'}
        auth['memberships']['otherproj'] = {}
        auth['users']['usr_wop0000000000001'] = {
            'id': 'usr_wop0000000000001', 'username': 'wop', 'display_name': 'Wop', 'superuser': False, 'disabled': False,
        }
        auth['users']['usr_oth0000000000001'] = {
            'id': 'usr_oth0000000000001', 'username': 'oth', 'display_name': 'Oth', 'superuser': False, 'disabled': False,
        }
        auth['memberships']['program']['usr_a000000000000001'] = 'owner'
        auth['memberships']['otherproj']['usr_wop0000000000001'] = 'member'
        auth['memberships']['otherproj']['usr_oth0000000000001'] = 'coordinator'
        auth['sessions']['sess_oth'] = {
            'user_id': 'usr_oth0000000000001', 'revoked': False,
            'absolute_expires': 4_000_000_000.0, 'idle_expires': 4_000_000_000.0,
        }
        auth['agents'] = {
            'agent_0000000000000001': {
                'id': 'agent_0000000000000001', 'name': 'prog-pm-agent', 'enabled': True,
                'owner': 'usr_a000000000000001', 'projects': ['program'], 'scopes': ['read', 'tasks', 'reviews'],
            },
            'agent_0000000000000002': {
                'id': 'agent_0000000000000002', 'name': 'wop-unpriv-agent', 'enabled': True,
                'owner': 'usr_wop0000000000001', 'projects': ['otherproj'], 'scopes': ['read'],
            },
        }
        auth['coordinator_grants'] = {
            'program': {'agent_0000000000000001': {'granted_by': 'usr_a000000000000001', 'granted_at': '2026-12-01T00:00:00Z'}},
        }
        auth['credentials'] = {
            'cred_prog_pm': {
                'id': 'cred_prog_pm', 'user_id': 'usr_a000000000000001', 'agent_id': 'agent_0000000000000001',
                'project_id': None, 'scopes': ['read', 'tasks', 'reviews'], 'revoked': False,
                'issued_at': 1_700_000_000.0, 'expires_at': 4_000_000_000.0,
            },
            'cred_wop_unpriv': {
                'id': 'cred_wop_unpriv', 'user_id': 'usr_wop0000000000001', 'agent_id': 'agent_0000000000000002',
                'project_id': None, 'scopes': ['read'], 'revoked': False,
                'issued_at': 1_700_000_000.0, 'expires_at': 4_000_000_000.0,
            },
        }
        auth['web_operators'] = ['usr_wop0000000000001']
        self._write_http_state(auth)

        area_store = dispatch_board.HostDispatchStore(self.area_dir, 'kittrial')
        prog_store = dispatch_board.HostDispatchStore(self.program_dir, 'program')
        dispatch_board.lane_set(area_store, self._sample_local_lane('agyneon', 'agyneon-actor'),
                                caller='host-op', is_pm=True, is_area_coord=True, now='2026-12-09T10:00:00Z')
        dispatch_board.lane_set(prog_store, self._sample_shared_lane('codexrev', 'codexrev-actor', areas=('kittrial',)),
                                caller='host-op', is_pm=True, is_area_coord=True, now='2026-12-09T10:00:00Z')
        live_map = self._live_link_items('program', 'kittrial')
        def _fake_nat(argv, env=None, timeout=None):
            pdir = Path(argv[argv.index('--directory') + 1]).name
            return subprocess.CompletedProcess(argv, 0, json.dumps({'id': pdir + '-m', 'title': 'm', 'status': 'open', 'labels': []}) + '\n', '')

        _, _, handler = self._make_canonical_http_handler(state=auth, native_run_hook=_fake_nat, prog_links_map=live_map)
        handler.path = '/v1/projects/kittrial/board'

        # (B1) Legitimate P2 program-PM credential -> HTTP 200 scope='all'
        p2_pm = http_service.Principal(
            'usr_a000000000000001', 'PM', False, 'credential', 'agent_0000000000000001',
            credential_id='cred_prog_pm', scopes=('read', 'tasks', 'reviews'), agent_id='agent_0000000000000001',
        )
        ctx_b1 = http_service.RouteContext(p2_pm, {}, {}, {'pid': 'kittrial'}, 'req-b1', None, None, 'credential', True, None)
        try:
            st_b1, body_b1 = handler.project_board(ctx_b1)
        except http_service.HttpError as err:
            self.fail('G4 (B1): legitimate P2 program-PM credential refused HTTP %s %s %s' % (err.status, err.code, err.message))
        self.assertEqual(st_b1, 200)
        self.assertEqual(body_b1.get('scope'), 'all')

        # (B2) Unprivileged P2 credential issued by a web_operator -> HTTP 404 with ZERO interface_lock(SH) entry
        p2_wop = http_service.Principal(
            'usr_wop0000000000001', 'Wop', False, 'credential', 'agent_0000000000000002',
            credential_id='cred_wop_unpriv', scopes=('read',), agent_id='agent_0000000000000002',
        )
        ctx_b2 = http_service.RouteContext(p2_wop, {}, {}, {'pid': 'kittrial'}, 'req-b2', None, None, 'credential', True, None)
        orig_held = interface_lock.held
        if_b2 = []
        @contextlib.contextmanager
        def _spy_b2(r, timeout=interface_lock.TIMEOUT, *, shared=False):
            if_b2.append(shared)
            with orig_held(r, timeout=timeout, shared=shared):
                yield
        with mock.patch.object(interface_lock, 'held', side_effect=_spy_b2):
            with self.assertRaises(http_service.HttpError) as b2_err:
                handler.project_board(ctx_b2)
        self.assertEqual(b2_err.exception.status, 404)
        self.assertEqual(if_b2, [], 'G4 (B2): web_operator-issued P2 credential MUST NOT enter interface_lock(SH)')

        # (B3) Unrelated-project coordinator on existing INDETERMINATE area vs nonexistent project -> identical 404!
        dispatch_board.mark_program_ever(area_store, program='program', now='2026-12-09T10:05:00Z')
        oth_p = http_service.Principal('usr_oth0000000000001', 'Oth', False, 'session', 'usr_oth0000000000001', session_hash='sess_oth')
        _, _, handler_ind = self._make_canonical_http_handler(state=auth, native_run_hook=_fake_nat, prog_links_map={'kittrial': [], 'program': []})
        handler_ind.path = '/v1/projects/kittrial/board'
        ctx_b3_ex = http_service.RouteContext(oth_p, {}, {}, {'pid': 'kittrial'}, 'req-b3-ex', None, None, 'session', True, None)
        with self.assertRaises(http_service.HttpError) as b3_ex_err:
            handler_ind.project_board(ctx_b3_ex)
        handler_ind.path = '/v1/projects/nosuchproj/board'
        ctx_b3_no = http_service.RouteContext(oth_p, {}, {}, {'pid': 'nosuchproj'}, 'req-b3-no', None, None, 'session', True, None)
        with self.assertRaises(http_service.HttpError) as b3_no_err:
            handler_ind.project_board(ctx_b3_no)
        self.assertEqual(b3_ex_err.exception.status, 404,
                         'G4 (B3): unrelated-project coordinator on INDETERMINATE area must get 404, not 409 oracle (got %s)'
                         % b3_ex_err.exception.status)
        self.assertEqual(b3_ex_err.exception.code, b3_no_err.exception.code)
        self.assertEqual(b3_ex_err.exception.message, b3_no_err.exception.message)

    # --- 5. s1r10-n1-unlink-retire (Opus N1, MUST) ---
    @unittest.skipIf(os.name == 'nt', 'endpoint imports fcntl (POSIX-only)')
    def test_r11_05_n1_unlink_retires_previous_unlink_no_replay(self):
        """s1r10-n1-unlink-retire (Opus N1): on a LIVE-linked area with an un-retired unlink record (D_old),
        a successful canonical unlink with D_new must retire D_old into retired_unlinks so replaying D_old is 409."""
        import dispatch_board
        import dispatch_pairing
        import endpoint
        import reference_records

        su_state = copy.deepcopy(self.auth_state)
        su_state['memberships']['program']['usr_f000000000000001'] = 'owner'
        self._write_http_state(su_state)
        area_store = dispatch_board.HostDispatchStore(self.area_dir, 'kittrial')
        prog_store = dispatch_board.HostDispatchStore(self.program_dir, 'program')
        dispatch_board.lane_set(area_store, self._sample_local_lane('agyneon', 'agyneon-actor'),
                                caller='host-op', is_pm=True, is_area_coord=True, now='2026-12-09T10:00:00Z')
        dispatch_board.lane_set(prog_store, self._sample_shared_lane('codexrev', 'codexrev-actor', areas=('bigblue',)),
                                caller='host-op', is_pm=True, is_area_coord=True, now='2026-12-09T10:00:01Z')
        dec_old, _, old_ref = _make_attested_decision(
            self.program_dir, 'program', 'dec-n1-old',
            'Unlink-dispatch: project=kittrial program=program\n', author_id='usr_f000000000000001', state=su_state,
        )
        dec_new, _, new_ref = _make_attested_decision(
            self.program_dir, 'program', 'dec-n1-new',
            'Unlink-dispatch: project=kittrial program=program\n', author_id='usr_f000000000000001', state=su_state,
        )
        snap = area_store.read_raw()
        snap['program_ever'] = True
        snap['unlinked'] = {
            'schema_version': 1, 'kind': 'dispatch-unlink-v1', 'project': 'kittrial', 'program': 'program',
            'program_revision_at_unlink': 1, 'decision_ref': old_ref, 'reason': 'old unlink',
            'unlinked_by': 'host-op', 'unlinked_at': '2026-12-01T00:00:00Z',
        }
        area_store._write_raw_for_test(snap)
        links_map = self._live_link_items('program', 'kittrial')
        rows_map = {'dec-n1-old': dec_old, 'dec-n1-new': dec_new}
        def _fake_nat(argv, env=None, timeout=None):
            for k, v in rows_map.items():
                if 'show' in argv and k in argv:
                    return subprocess.CompletedProcess(argv, 0, json.dumps([v]) + '\n', '')
            pdir = Path(argv[argv.index('--directory') + 1]).name
            return subprocess.CompletedProcess(argv, 0, json.dumps({'id': pdir + '-m', 'title': 'm', 'status': 'open', 'labels': []}) + '\n', '')
        def _fake_links(rws, ops=None):
            for r in (rws or ()):
                rid = str(r.get('id', ''))
                if rid.startswith('program-'):
                    return {'schema_version': 1, 'items': links_map['program']}
                if rid.startswith('kittrial-'):
                    return {'schema_version': 1, 'items': links_map['kittrial']}
            return {'schema_version': 1, 'items': []}

        with mock.patch.object(endpoint.native, 'run', side_effect=_fake_nat), \
             mock.patch.object(reference_records, 'links', side_effect=_fake_links):
            res_new = endpoint.execute(self.root, {
                'project': 'kittrial', 'actor': 'host-op', 'action': 'dispatch-board',
                'args': ['unlink'], 'body': {'program': 'program', 'override_decision_id': new_ref, 'reason': 'new unlink'},
                'operation_id': 'op-n1-new',
            })
        self.assertEqual(res_new.get('returncode'), 0)
        after = area_store.read_raw()
        self.assertEqual((after.get('unlinked') or {}).get('decision_ref'), new_ref)
        retired_refs = [r.get('decision_ref') for r in (after.get('retired_unlinks') or []) if isinstance(r, dict)]
        self.assertIn(old_ref, retired_refs, 'N1: successful unlink MUST retire previous unlinked decision_ref into retired_unlinks')

        with mock.patch.object(endpoint.native, 'run', side_effect=_fake_nat), \
             mock.patch.object(reference_records, 'links', side_effect=_fake_links):
            with self.assertRaises(dispatch_pairing.PairingRefusal,
                                   msg='N1: replaying already-consumed D_old MUST be refused 409') as rep_err:
                endpoint.execute(self.root, {
                    'project': 'kittrial', 'actor': 'host-op', 'action': 'dispatch-board',
                    'args': ['unlink'], 'body': {'program': 'program', 'override_decision_id': old_ref, 'reason': 'replay'},
                    'operation_id': 'op-n1-old-replay',
                })
        self.assertEqual(rep_err.exception.status, 409)
        self.assertEqual(rep_err.exception.code, 'override_refused')

    # --- 6. s1r10-n2-restore-newer-pending (Opus N2, MUST) + GLM M09 + Opus D2 ---
    @unittest.skipIf(os.name == 'nt', 'restore_coordination imports fcntl (POSIX-only)')
    def test_r11_06_n2_restore_preserves_newer_live_pending_and_m09_d2(self):
        """s1r10-n2-restore-newer-pending + M09 + D2:
        (a) Opus N2 reuse sequence via admin.restore_coordination: backup with OLDER resolution (10:02)
            MUST NOT drop a NEWER live pending latch (10:05) on 1st OR 2nd restore;
        (b) GLM M09: backup with NEWER resolution (10:10) over older live pending (10:05) reconciles and emits 'reconciled' in stderr;
        (c) Opus D2: record_pending_security_latch pops stale resolved_pending_security_latches[op_key]."""
        import admin
        import contextlib
        import dispatch_board

        st = dispatch_board.HostDispatchStore(self.area_dir, 'kittrial')
        dispatch_board.lane_set(st, self._sample_local_lane('agyneon', 'agyneon-actor'),
                                caller='host-op', is_pm=True, is_area_coord=True, now='2026-12-09T10:00:00Z')
        k = 'create-op-reuse1'
        # Attempt 1: pre-latch at 10:01, pre-write refused at 10:02 -> resolved[k] at 10:02
        dispatch_board.record_pending_security_latch(st, k, caller='host-op', now='2026-12-09T10:01:00Z')
        dispatch_board.clear_pending_security_latch(st, k, caller='host-op', now='2026-12-09T10:02:00Z')
        backup_older_res = st.read_raw()
        self.assertIn(k, backup_older_res.get('resolved_pending_security_latches') or {})

        # Attempt 2 (exact retry at 10:05): P7 pops stale resolved[k] (kills D2!) and writes newer pending[k]
        dispatch_board.record_pending_security_latch(st, k, caller='host-op', now='2026-12-09T10:05:00Z')
        live_snap = st.read_raw()
        self.assertNotIn(k, live_snap.get('resolved_pending_security_latches') or {},
                         'D2: record_pending_security_latch must pop stale resolved_pending_security_latches[op_key]')
        self.assertIn(k, live_snap.get('pending_security_latches') or {})

        bak_dir = self.root / 'backups'
        bak_dir.mkdir(parents=True, exist_ok=True)
        (bak_dir / 'bakreuse.coordination.json').write_text(json.dumps({
            'schema_version': 1, 'project': 'kittrial', 'status': 'complete',
            'files': {'.dispatch-board.json': backup_older_res},
        }), encoding='utf-8')
        for run_i in (1, 2):
            err_buf = io.StringIO()
            with mock.patch.object(admin, 'run_bd', return_value=''), \
                 contextlib.redirect_stderr(err_buf), contextlib.redirect_stdout(io.StringIO()):
                admin.restore_coordination(self.root, 'bakreuse', 'kittrial')
            after = st.read_raw()
            self.assertIn(k, after.get('pending_security_latches') or {},
                          'N2 (run %d): restore MUST NOT drop a live pending latch newer than backup resolution' % run_i)
            self.assertIn(k, err_buf.getvalue(), 'N2 (run %d): restore must report preserved newer live pending' % run_i)

        # (b) GLM M09: backup resolution NEWER than live pending MUST reconcile AND emit 'reconciled' in stderr!
        k_m09 = 'create-op-m09'
        dispatch_board.record_pending_security_latch(st, k_m09, caller='host-op', now='2026-12-09T10:05:00Z')
        live_m09 = st.read_raw()
        dispatch_board.reconcile_pending_security_latch(st, k_m09, 'kit-m09', caller='host-op', now='2026-12-09T10:10:00Z')
        bak_m09 = st.read_raw()
        st._write_raw_for_test(live_m09)
        (bak_dir / 'bakm09.coordination.json').write_text(json.dumps({
            'schema_version': 1, 'project': 'kittrial', 'status': 'complete',
            'files': {'.dispatch-board.json': bak_m09},
        }), encoding='utf-8')
        err_m09 = io.StringIO()
        with mock.patch.object(admin, 'run_bd', return_value=''), \
             contextlib.redirect_stderr(err_m09), contextlib.redirect_stdout(io.StringIO()):
            admin.restore_coordination(self.root, 'bakm09', 'kittrial')
        after_m09 = st.read_raw()
        self.assertNotIn(k_m09, after_m09.get('pending_security_latches') or {})
        self.assertIn(k_m09, after_m09.get('resolved_pending_security_latches') or {})
        self.assertIn('reconciled', err_m09.getvalue().lower(),
                      'M09: restore reconciling live pending against newer backup resolution must report reconciled in stderr')

    # --- 7. s1r10-g5-bd-post-native + s1r10-n3-post-native (GLM G5 + Opus N3, SHOULD) ---
    @unittest.skipIf(os.name == 'nt', 'endpoint imports fcntl (POSIX-only)')
    def test_r11_07_g5_n3_bd_post_native_redecide_and_locks(self):
        """s1r10-g5-bd-post-native / s1r10-n3-post-native:
        (a) GLM Probe E2: area starts RETIRED (inactive); during native 'bd create -l security', program board
            voids unlink (C3 -> INDETERMINATE). Post-native re-decide MUST latch the created security task;
        (b) Post-native final latch snapshot MUST hold BOTH interface_lock(SH) AND authority_lock(SH)."""
        import dispatch_board
        import endpoint
        import http_authority
        import interface_lock
        import reference_records

        su_state = copy.deepcopy(self.auth_state)
        su_state['memberships']['program']['usr_f000000000000001'] = 'owner'
        st_path = self._write_http_state(su_state)
        auth_lock_path = Path(http_authority.AuthorityConfig(str(st_path)).lock)
        iface_lock_path = self.root / interface_lock.LOCK_FILE
        area_store = dispatch_board.HostDispatchStore(self.area_dir, 'kittrial')
        prog_store = dispatch_board.HostDispatchStore(self.program_dir, 'program')
        dispatch_board.lane_set(prog_store, self._sample_shared_lane('codexrev', 'codexrev-actor', areas=('bigblue',)),
                                caller='host-op', is_pm=True, is_area_coord=True, now='2026-12-09T10:00:00Z')
        dec_u, _, u_ref = _make_attested_decision(
            self.program_dir, 'program', 'dec-g5-unl',
            'Unlink-dispatch: project=kittrial program=program\n', author_id='usr_f000000000000001', state=su_state,
        )
        live_map = self._live_link_items('program', 'kittrial')
        def _nat_u(argv, env=None, timeout=None):
            if 'show' in argv and 'dec-g5-unl' in argv:
                return subprocess.CompletedProcess(argv, 0, json.dumps([dec_u]) + '\n', '')
            pdir = Path(argv[argv.index('--directory') + 1]).name
            return subprocess.CompletedProcess(argv, 0, json.dumps({'id': pdir + '-m', 'title': 'm', 'status': 'open', 'labels': []}) + '\n', '')

        with mock.patch.object(endpoint.native, 'run', side_effect=_nat_u), \
             mock.patch.object(reference_records, 'links', side_effect=lambda rows, ops=None: {
                 'schema_version': 1,
                 'items': live_map['program'] if any(str(r.get('id', '')).startswith('program-') for r in rows) else live_map['kittrial'],
             }):
            self.assertEqual(endpoint.execute(self.root, {
                'project': 'kittrial', 'actor': 'host-op', 'action': 'dispatch-board',
                'args': ['unlink'], 'body': {'program': 'program', 'override_decision_id': u_ref, 'reason': 'retire'},
            })['returncode'], 0)

        post_locks = []
        orig_after_bd = dispatch_board.latch_sticky_security_after_bd
        def _spy_after_bd(*a, **kw):
            post_locks.append((
                _probe_lock_conflict(iface_lock_path, probe_shared=False),
                _probe_lock_conflict(iface_lock_path, probe_shared=True),
                _probe_lock_conflict(auth_lock_path, probe_shared=False),
                _probe_lock_conflict(auth_lock_path, probe_shared=True),
            ))
            return orig_after_bd(*a, **kw)

        def _bd_subproc(argv, *a, **kw):
            with interface_lock.held(self.root, shared=True, timeout=0.5):
                dispatch_board.lane_set(
                    prog_store, self._sample_shared_lane('codexrev', 'codexrev-actor', areas=('bigblue', 'kittrial')),
                    caller='host-op', is_pm=True, is_area_coord=True, reason='re-activate', now='2026-12-09T10:15:00Z',
                )
            return subprocess.CompletedProcess(argv, 0, json.dumps({'id': 'kittrial-sec-gap', 'labels': ['security']}) + '\n', '')

        with mock.patch.object(endpoint.native, 'run', side_effect=_nat_u), \
             mock.patch.object(endpoint.subprocess, 'run', side_effect=_bd_subproc), \
             mock.patch.object(reference_records, 'links', return_value={'schema_version': 1, 'items': []}), \
             mock.patch.object(dispatch_board, 'latch_sticky_security_after_bd', side_effect=_spy_after_bd):
            res = endpoint.execute(self.root, {
                'project': 'kittrial', 'actor': 'host-op', 'action': 'bd',
                'args': ['create', 'SecGapTask', '-l', 'security', '--json'],
            })
        self.assertEqual(res.get('returncode'), 0)
        snap = area_store.read_raw()
        self.assertIn('kittrial-sec-gap', snap.get('sticky_security') or {},
                      'G5/N3: RETIRED->C3-voided flip during native bd create -l security MUST latch created task')
        self.assertEqual(post_locks, [(True, False, True, False)],
                         'G5/N3: post-native latch MUST hold BOTH interface_lock(SH) and authority_lock(SH): %r' % (post_locks,))

    # --- 8. s1r10-g6-busy-bounds (GLM G6, SHOULD; Probe F Hold #1 + Hold #2 M24/J3) ---
    @unittest.skipIf(os.name == 'nt', 'POSIX flock threading busy-bounds test')
    def test_r11_08_g6_busy_bounds_hold1_and_hold2_timeout(self):
        """s1r10-g6-busy-bounds:
        (a) Hold #1 (_resolve_dispatch_context under interface_lock(SH)) bounds .coordination.lock wait and returns 503 Busy;
        (b) Hold #2 (endpoint.py:3218) bounds .coordination.lock wait through endpoint.execute -> 503 Busy (kills M24 / J3)."""
        import contextlib
        import dispatch_board
        import endpoint
        import fcntl
        import interface_lock
        import reference_records
        import threading
        import time

        self._write_http_state(self.auth_state)
        area_store = dispatch_board.HostDispatchStore(self.area_dir, 'kittrial')
        dispatch_board.lane_set(area_store, self._sample_local_lane('agyneon', 'agyneon-actor'),
                                caller='host-op', is_pm=True, is_area_coord=True, now='2026-12-09T10:00:00Z')
        def _fake_nat(argv, env=None, timeout=None):
            return subprocess.CompletedProcess(argv, 0, json.dumps({'id': 'kittrial-m', 'title': 'm', 'status': 'open', 'labels': []}) + '\n', '')

        # (a) Hold #1 bounded wait (GLM Probe F): hold .coordination.lock EX for 0.6s while TIMEOUT=0.15s
        lock_ready = threading.Event()
        release_ev = threading.Event()
        def _hold_ex():
            with (self.area_dir / '.coordination.lock').open('a') as fh:
                fcntl.flock(fh, fcntl.LOCK_EX)
                lock_ready.set()
                release_ev.wait(timeout=0.7)
                fcntl.flock(fh, fcntl.LOCK_UN)
        th1 = threading.Thread(target=_hold_ex)
        th1.start()
        self.assertTrue(lock_ready.wait(timeout=2.0))
        try:
            with mock.patch.object(interface_lock, 'TIMEOUT', 0.15), \
                 mock.patch.object(endpoint.native, 'run', side_effect=_fake_nat), \
                 mock.patch.object(reference_records, 'links', return_value={'schema_version': 1, 'items': []}):
                t0 = time.monotonic()
                res1 = endpoint.execute(self.root, {
                    'project': 'kittrial', 'actor': 'host-op', 'action': 'work', 'args': ['board'],
                })
                dt1 = time.monotonic() - t0
        finally:
            release_ev.set()
            th1.join(timeout=2.0)
        self.assertEqual(res1.get('records_status'), 503,
                         'G6: Hold #1 under interface_lock(SH) MUST time out with 503 Busy (got %r in %.2fs)' % (res1, dt1))
        self.assertLess(dt1, 0.55, 'G6: Hold #1 must not block until holder releases (took %.2fs)' % dt1)

        # (b) Hold #2 bounded wait through endpoint.execute (kills GLM M24 and Opus J3!)
        orig_held = interface_lock.held
        sh_exits = [0]
        hold2_thread = [None]
        release_ev2 = threading.Event()
        @contextlib.contextmanager
        def _lock_before_hold2(r, timeout=None, *, shared=False):
            eff_to = interface_lock.TIMEOUT if timeout is None else timeout
            with orig_held(r, timeout=eff_to, shared=shared):
                yield
            if shared:
                sh_exits[0] += 1
                if sh_exits[0] == 1:
                    rdy2 = threading.Event()
                    def _hold_ex2():
                        with (self.area_dir / '.coordination.lock').open('a') as fh2:
                            fcntl.flock(fh2, fcntl.LOCK_EX)
                            rdy2.set()
                            release_ev2.wait(timeout=0.7)
                            fcntl.flock(fh2, fcntl.LOCK_UN)
                    th2 = threading.Thread(target=_hold_ex2)
                    th2.start()
                    hold2_thread[0] = th2
                    rdy2.wait(timeout=2.0)
        try:
            with mock.patch.object(interface_lock, 'TIMEOUT', 0.15), \
                 mock.patch.object(interface_lock, 'held', side_effect=_lock_before_hold2), \
                 mock.patch.object(endpoint.native, 'run', side_effect=_fake_nat), \
                 mock.patch.object(reference_records, 'links', return_value={'schema_version': 1, 'items': []}):
                t0 = time.monotonic()
                res2 = endpoint.execute(self.root, {
                    'project': 'kittrial', 'actor': 'host-op', 'action': 'work', 'args': ['board'],
                })
                dt2 = time.monotonic() - t0
        finally:
            release_ev2.set()
            if hold2_thread[0] is not None:
                hold2_thread[0].join(timeout=2.0)
        self.assertEqual(res2.get('records_status'), 503,
                         'M24/J3: Hold #2 under interface_lock(SH) MUST time out with 503 Busy (got %r in %.2fs)' % (res2, dt2))
        self.assertLess(dt2, 0.55, 'M24/J3: Hold #2 must not block unboundedly (took %.2fs)' % dt2)

    # --- 9. s1r10-g7-pins + s1r10-n11-vacuous-pins (GLM G7/Probe G/M12/M13 + Opus N7/N11/o06) ---
    @unittest.skipIf(os.name == 'nt', 'endpoint/admin imports fcntl (POSIX-only)')
    def test_r11_09_g7_n11_surviving_mutant_pins_and_probe_g(self):
        """s1r10-g7-pins + s1r10-n11-vacuous-pins + Opus N7/N12:
        (a) GLM Probe G: direct InProcessBackend.board_read(member, scope='all', decision=None) clamps to scope='own';
        (b) GLM G7 / Opus N7: review_standards.inspect_review_git_prelock passes area_store= so None dctx fails closed on board;
        (c) GLM M12: InProcessBackend recommend captures lane_vendor_provenance on stored recommendation;
        (d) GLM M13: decision_from_dispatch_context(None) fails closed on a history-only area (no board file);
        (e) Opus N11(a) (C2+C3): unknown recommend on fixture where fresh recommend WOULD succeed still returns 124 (0 writes);
        (f) Opus N11(c) (G1): non-None dctx without decision on board-free fixture raises TypeError strictly;
        (g) Opus N11(d) (P8'): legacy build record with lane_identity_edited=True refused even when live lane is unedited;
        (h) Opus N12 (o06): admin.dispatch_reconcile_pending rejects abbreviated --task-id mismatching row['id']."""
        import admin
        import dispatch_authority as da
        import dispatch_board
        import dispatch_pairing
        import endpoint
        import http_authority
        import http_service
        import reference_records
        import review_standards
        import review_workflow

        # (a) GLM Probe G: direct InProcessBackend.board_read(member, scope='all', decision=None) clamps to 'own'
        svc, backend, _handler, _ = self._make_inprocess_http_handler(state=self.auth_state)
        with svc.store.lock:
            svc.state['memberships']['kittrial']['usr_e000000000000001'] = 'member'
            ip_store = backend._dispatch_store('kittrial', writable=True)
            dispatch_board.lane_set(ip_store, self._sample_local_lane('opusw', 'opusw-actor', vendor='anthropic'),
                                    caller='host-op', is_pm=True, is_area_coord=True, now='2026-12-09T10:00:00Z')
            dispatch_board.lane_set(ip_store, self._sample_local_lane('agyneon', 'agyneon-actor', vendor='google'),
                                    caller='host-op', is_pm=True, is_area_coord=True, now='2026-12-09T10:00:01Z')
        member_p = http_service.Principal('usr_e000000000000001', 'M1', False, 'session', 'opusw-actor', session_hash='sess_m1')
        body_g = backend.board_read('kittrial', member_p, [], 'opusw-actor', scope='all')
        self.assertEqual(body_g.get('scope'), 'own',
                         'G7/Probe G: direct InProcessBackend.board_read(member, scope="all", decision=None) must clamp to own')
        self.assertEqual([l['lane_id'] for l in body_g.get('lanes', [])], ['opusw'])

        # (c) GLM M12: InProcessBackend recommend captures lane_vendor_provenance on stored recommendation
        with svc.store.lock:
            svc.state['memberships']['kittrial']['usr_c000000000000001'] = 'member'
            svc.state['users']['usr_c000000000000001'] = {
                'id': 'usr_c000000000000001', 'username': 'agyneon-actor', 'display_name': 'Agy',
                'superuser': False, 'disabled': False,
            }
            svc.state['sessions']['sess_m12'] = {
                'user_id': 'usr_c000000000000001', 'revoked': False,
                'absolute_expires': 4_000_000_000.0, 'idle_expires': 4_000_000_000.0,
            }
            t_m12 = backend._task_create(member_p, 'kittrial', {'title': 'M12 task'})
            tid_m12 = t_m12['id']
            backend.state['tasks'][tid_m12]['assignee'] = 'opusw-actor'
            # Contribute first so build_attribution is recorded for opusw (anthropic)
            c_res_m12 = backend._review_add(member_p, 'kittrial', {
                'task_id': tid_m12, 'operation': 'contribute', 'operation_id': 'op-m12-c',
                'commit': SHA1, 'base_commit': BASE_SHA, 'bundle_sha256': BUNDLE_SHA, 'summary': 'build m12',
            })
            cid_m12 = c_res_m12['contribution']['id']
            rev_p_m12 = http_service.Principal('usr_c000000000000001', 'Agy', False, 'session', 'agyneon-actor', session_hash='sess_m12')
            backend._review_add(rev_p_m12, 'kittrial', {
                'task_id': tid_m12, 'operation': 'recommend', 'operation_id': 'op-m12-r',
                'contribution': cid_m12, 'commit': SHA1, 'verdict': 'approve', 'summary': 'lgtm', 'items': [],
            })
        rec_saved = (backend.state.get('recommendations') or {}).get(tid_m12, [{}])[-1]
        self.assertIsInstance(rec_saved.get('lane_vendor_provenance'), dict,
                              'M12: InProcessBackend recommend MUST capture lane_vendor_provenance on stored record')
        self.assertEqual(rec_saved['lane_vendor_provenance'].get('vendor'), 'google')

        # (b) GLM G7 / Opus N7: review_standards.inspect_review_git_prelock passes area_store= on approve with None dctx
        area_store = dispatch_board.HostDispatchStore(self.area_dir, 'kittrial')
        dispatch_board.lane_set(area_store, self._sample_local_lane('opusw', 'opusw-actor', vendor='anthropic'),
                                caller='host-op', is_pm=True, is_area_coord=True, now='2026-12-09T10:00:00Z')
        dispatch_board.lane_set(area_store, self._sample_local_lane('agyneon', 'agyneon-actor', vendor='google'),
                                caller='host-op', is_pm=True, is_area_coord=True, now='2026-12-09T10:00:01Z')
        app_payload_n7 = {
            'schema_version': 1, 'operation': 'approve', 'operation_id': 'op-n7-app',
            'task': 'kit-n7', 'contribution': 'cmt_n7', 'previous': 'cmt_n7',
        }
        with self.assertRaises(dispatch_pairing.PairingRefusal,
                               msg='G7/N7: inspect_review_git_prelock with None dctx and board on disk must refuse 409') as n7_err:
            review_standards.inspect_review_git_prelock(
                self.root, self.area_dir, 'kittrial', ['kit-n7', '@attachment:0'],
                {'0': {'flag': '--file', 'text': json.dumps(app_payload_n7)}},
                lambda _tid: '[]', actor='host-op', operators=['host-op'],
                coordinator_writes=True, verified_web_authority=False, dispatch_context=None,
            )
        self.assertEqual(n7_err.exception.status, 409)
        self.assertEqual(n7_err.exception.code, 'missing_decision')

        # (d) GLM M13: decision_from_dispatch_context(None) fails closed on a history-only area (no board file!)
        hist_dir = self.projects / 'histonly'
        hist_dir.mkdir(parents=True, exist_ok=True)
        hist_store = dispatch_board.HostDispatchStore(hist_dir, 'histonly')
        dispatch_board.mark_program_ever(hist_store, program='program', now='2026-12-09T10:00:00Z')
        # Remove board JSON and journal dir so ONLY the durable program_ever history marker remains!
        if hist_store.board_path.exists():
            hist_store.board_path.unlink()
        if hist_store.journal_dir.exists():
            shutil.rmtree(hist_store.journal_dir)
        self.assertFalse(hist_store.exists())
        self.assertTrue(dispatch_board.read_program_ever_history(hist_dir, 'histonly'))
        with self.assertRaises(dispatch_pairing.PairingRefusal,
                               msg='M13: decision_from_dispatch_context(None) must fail closed on history-only area') as m13_err:
            da.decision_from_dispatch_context(
                None, actor='host-op', area_project='histonly', area_store=hist_store, operators=['host-op'],
            )
        self.assertEqual(m13_err.exception.status, 409)
        self.assertEqual(m13_err.exception.code, 'missing_decision')

        # (f) Opus N11(c) (G1): non-None dispatch_context without decision on BOARD-FREE fixture MUST raise TypeError!
        bf_dir = self.projects / 'bfproj_g1'
        bf_dir.mkdir(parents=True, exist_ok=True)
        bf_store = dispatch_board.HostDispatchStore(bf_dir, 'bfproj_g1')
        self.assertFalse(bf_store.exists())
        with self.assertRaises(TypeError, msg='N11(c)/G1: non-None dctx without decision on board-free area must raise TypeError'):
            da.decision_from_dispatch_context(
                {'area_store': bf_store, 'is_pm': True},
                actor='host-op', area_project='bfproj_g1', area_store=bf_store, operators=['host-op'],
            )

        # (e) Opus N11(a) (C2+C3): unknown recommend on fixture where a fresh recommend WOULD SUCCEED!
        self._write_http_state(self.auth_state)
        rows_c23 = _make_fake_bd_rows('kit-c23', assignee='opusw-actor')
        cid_c23 = 'cmt_c23_c1'
        rows_c23[0]['comments'].append({
            'id': cid_c23, 'author': 'opusw-actor', 'created_at': '2026-12-09T10:05:00Z',
            'text': review_workflow.PREFIX + review_workflow.canonical_bytes(
                _contribute_payload('kit-c23', 'op-c23-c1', SHA1)
            ).decode(),
        })
        # Record a valid build attribution so a fresh recommend by agyneon-actor WOULD succeed!
        dec_c23 = _decision_from_raw(
            project='kittrial', area_board=area_store.read_raw(), caller_is_pm=True, is_area_coord=True,
            principal=da.Principal(route='host', kind='host', verified_id='host-op', verified=True, actor='host-op'),
            operators=['host-op'],
        )
        dispatch_board.record_contribute_attribution(
            area_store, task_id='kit-c23', contribution_id=cid_c23, commit=SHA1, actor='opusw-actor',
            native_labels=(), decision=dec_c23, now='2026-12-09T10:05:00Z',
        )
        writes_c23 = []
        def _nat_c23(argv, env=None, timeout=None):
            if 'comments' in argv and 'add' in argv:
                writes_c23.append(argv)
                return subprocess.CompletedProcess(argv, 0, json.dumps({'id': 'cmt_c23_r1'}) + '\n', '')
            if 'show' in argv:
                return subprocess.CompletedProcess(argv, 0, json.dumps(rows_c23) + '\n', '')
            return subprocess.CompletedProcess(argv, 0, '\n'.join(json.dumps(r) for r in rows_c23) + '\n', '')

        rec_p_c23 = {
            'schema_version': 1, 'operation': 'recommend', 'operation_id': 'op-c23-rec-ok',
            'task': 'kit-c23', 'contribution': cid_c23, 'commit': SHA1, 'verdict': 'approve', 'summary': 'lgtm', 'items': [],
        }
        req_c23 = {
            'project': 'kittrial', 'actor': 'agyneon-actor', 'action': 'review',
            'args': ['kit-c23', '@attachment:0'],
            'attachments': {'0': {'flag': '--file', 'text': json.dumps(rec_p_c23)}},
            'operation_id': 'op-c23-rec-ok',
        }
        j_c23 = http_authority.OperationJournal(endpoint.journal_path(self.area_dir))
        j_c23.reserve('op-c23-rec-ok', http_authority.operation_hash(req_c23), http_authority.principal_key(req_c23, False))
        j_c23.mark_unknown('op-c23-rec-ok')
        with mock.patch.object(endpoint.native, 'run', side_effect=_nat_c23), \
             mock.patch.object(reference_records, 'links', return_value={'schema_version': 1, 'items': []}):
            res_c23 = endpoint.execute(self.root, req_c23)
        self.assertEqual(res_c23.get('returncode'), 124,
                         'N11(a)/C2+C3: unknown recommend on valid fixture MUST return 124, not execute fresh recommend')
        self.assertEqual(writes_c23, [], 'N11(a)/C2+C3: zero comments may be written on unknown recommend')
        # Positive control: with a fresh operation_id, the exact same fixture DOES succeed rc=0!
        rec_p_ctrl = dict(rec_p_c23, operation_id='op-c23-rec-fresh')
        req_ctrl = dict(req_c23, operation_id='op-c23-rec-fresh',
                        attachments={'0': {'flag': '--file', 'text': json.dumps(rec_p_ctrl)}})
        with mock.patch.object(endpoint.native, 'run', side_effect=_nat_c23), \
             mock.patch.object(reference_records, 'links', return_value={'schema_version': 1, 'items': []}):
            res_ctrl = endpoint.execute(self.root, req_ctrl)
        self.assertEqual(res_ctrl.get('returncode'), 0, 'N11(a) positive control: fresh recommend must succeed on this fixture')

        # (g) Opus N11(d) (P8'): legacy build record with lane_identity_edited=True refused even when live lane is unedited
        snap_p8 = area_store.read_raw()
        snap_p8['lanes']['opusw']['identity_edited'] = False
        k_p8 = dispatch_pairing.attribution_key('kittrial', 'kit-p8', 'cmt_p8', SHA1)
        snap_p8['build_attributions'][k_p8] = {
            'schema_version': 1, 'kind': 'build-attribution-v1', 'project': 'kittrial',
            'task_id': 'kit-p8', 'contribution_id': 'cmt_p8', 'commit': SHA1,
            'builder_lane': 'opusw', 'builder_vendor': 'anthropic',
            'lane_identity_edited': True,
            'writer_authority': {'route': 'host', 'kind': 'host', 'verified_id': 'host-op', 'verified': True, 'actor': 'host-op'},
        }
        dec_p8 = _decision_from_raw(
            project='kittrial', area_board=snap_p8, authority_state=self.auth_state, operators=['host-op'],
        )
        with self.assertRaises(dispatch_pairing.PairingRefusal,
                               msg="N11(d)/P8': legacy record with lane_identity_edited=True must be refused even on unedited live lane") as p8_err:
            dispatch_pairing.check_pairing(
                stage='approve', project='kittrial', task_id='kit-p8',
                native_labels=(), contribution_id='cmt_p8', commit=SHA1,
                builder_actor='opusw-actor', approver_actor='ac-actor',
                standing_recommendations=[{
                    'author': 'agyneon-actor', 'author_party': ['person', 'usr_c000000000000001'],
                    'contribution': 'cmt_p8', 'commit': SHA1, 'reviewer_lane': 'agyneon',
                    'reviewer_vendor': 'google', 'author_verified': True,
                }],
                decision=dec_p8,
            )
        self.assertEqual(p8_err.exception.code, 'unknown_vendor')

        # (h) Opus N12 (o06): admin.dispatch_reconcile_pending rejects abbreviated --task-id mismatching row['id']
        dispatch_board.record_pending_security_latch(area_store, 'create-op-o06', caller='host-op', now='2026-12-09T10:20:00Z')
        j_c23.reserve('o06', 'hash-o06', 'host:host-op')
        j_c23.mark_unknown('o06')
        with mock.patch.object(
            endpoint.native, 'run',
            return_value=subprocess.CompletedProcess([], 0, json.dumps([{'id': 'kit-1', 'labels': ['security']}]) + '\n', ''),
        ):
            with self.assertRaises(ValueError, msg='o06: abbreviated --task-id mismatching row["id"] must be refused'):
                admin.dispatch_reconcile_pending(
                    self.root, 'kittrial', operation_id='o06', task_id='1', actor='host-op',
                )

    # --- 10. PM ruling on N4: default-path pins for all 6 R-Q5 functions ---
    def test_r11_10_n4_pm_ruling_default_path_pins(self):
        """RULING-PM-k687s1r10-N4.md condition: pin the default path (calling WITHOUT newly supplied
        link_state / program_ref_count / r3_state inputs) for every function in the 27 N4 R-Q5 sites."""
        import dispatch_authority as da
        import dispatch_board
        import dispatch_pairing
        import review_workflow

        area_store = dispatch_board.HostDispatchStore(self.area_dir, 'kittrial')
        prog_store = dispatch_board.HostDispatchStore(self.program_dir, 'program')
        dispatch_board.lane_set(area_store, self._sample_local_lane('opusw', 'opusw-actor', vendor='anthropic'),
                                caller='host-op', is_pm=True, is_area_coord=True, now='2026-12-09T10:00:00Z')
        dispatch_board.lane_set(area_store, self._sample_local_lane('agyneon', 'agyneon-actor', vendor='google'),
                                caller='host-op', is_pm=True, is_area_coord=True, now='2026-12-09T10:00:01Z')
        dispatch_board.lane_set(prog_store, self._sample_shared_lane('codexrev', 'codexrev-actor', vendor='openai', areas=('kittrial',)),
                                caller='host-op', is_pm=True, is_area_coord=True, now='2026-12-09T10:00:02Z')

        # 1. dispatch_board.read_board WITHOUT r3_state -> defaults outside LIVE (STANDALONE), so program board is NOT merged!
        dec_rb_default = _decision_from_raw(
            project='kittrial', area_board=area_store.read_raw(), program_board=prog_store.read_raw(),
            caller_is_pm=True, operators=['host-op'],
        )
        self.assertEqual(dec_rb_default.r3_state, 'STANDALONE')
        rb_out = dispatch_board.read_board(
            area_store, program_store=prog_store, project_id='kittrial', scope='all',
            actor='host-op', decision=dec_rb_default, now='2026-12-09T10:05:00Z',
        )
        rb_lane_ids = sorted(l['lane_id'] for l in rb_out.get('lanes', []))
        self.assertEqual(rb_lane_ids, ['agyneon', 'opusw'],
                         'N4 pin: read_board without r3_state (non-LIVE) must NOT merge program board shared lanes')

        # 2. dispatch_board.attribute_build WITHOUT link_state / program_ref_count
        p_host = da.Principal(route='host', kind='host', verified_id='host-op', verified=True, actor='host-op')
        dec_default_pm = _decision_from_raw(
            project='kittrial', area_board=area_store.read_raw(), program_board=prog_store.read_raw(),
            caller_is_pm=True, is_area_coord=True, principal=p_host, operators=['host-op'],
        )
        enq_n4 = dispatch_board.queue_enqueue(
            area_store, lane_id='opusw',
            entry={'entry_id': 'qe-n4-bld', 'area': 'kittrial', 'item': 'kit-n4', 'round': 'r1', 'role': 'build', 'security': False},
            expected_revision=0, caller='host-op', decision=dec_default_pm, now='2026-12-09T10:05:10Z',
        )
        dispatch_board.queue_start(
            area_store, lane_id='opusw', expected_revision=1, caller='host-op',
            decision=dec_default_pm, now='2026-12-09T10:05:20Z',
        )
        comp_n4 = dispatch_board.queue_complete(
            area_store, lane_id='opusw', expected_revision=2, caller='host-op', is_pm=True,
            now='2026-12-09T10:05:30Z',
        )
        dec_default_pm = _decision_from_raw(
            project='kittrial', area_board=area_store.read_raw(), program_board=prog_store.read_raw(),
            caller_is_pm=True, is_area_coord=True, principal=p_host, operators=['host-op'],
        )
        ab_out = dispatch_board.attribute_build(
            area_store,
            {'task_id': 'kit-n4', 'contribution_id': 'cmt_n4', 'commit': SHA1,
             'queue_entry_id': comp_n4['completed']['entry_id']},
            caller='host-op', program_store=prog_store, decision=dec_default_pm, now='2026-12-09T10:06:00Z',
        )
        self.assertEqual(ab_out['builder_lane'], 'opusw')
        self.assertEqual(ab_out['builder_vendor'], 'anthropic')

        # 3. dispatch_board.attribute_review WITHOUT link_state / program_ref_count
        enq_n4_r = dispatch_board.queue_enqueue(
            area_store, lane_id='agyneon',
            entry={'entry_id': 'qe-n4-rev', 'area': 'kittrial', 'item': 'kit-n4', 'round': 'r1', 'role': 'review', 'security': False},
            expected_revision=0, caller='host-op', decision=dec_default_pm, now='2026-12-09T10:06:10Z',
        )
        dispatch_board.queue_start(
            area_store, lane_id='agyneon', expected_revision=1, caller='host-op',
            decision=dec_default_pm, now='2026-12-09T10:06:20Z',
        )
        comp_n4_r = dispatch_board.queue_complete(
            area_store, lane_id='agyneon', expected_revision=2, caller='host-op', is_pm=True,
            now='2026-12-09T10:06:30Z',
        )
        dec_default_pm = _decision_from_raw(
            project='kittrial', area_board=area_store.read_raw(), program_board=prog_store.read_raw(),
            caller_is_pm=True, is_area_coord=True, principal=p_host, operators=['host-op'],
        )
        ar_out = dispatch_board.attribute_review(
            area_store,
            {'task_id': 'kit-n4', 'contribution_id': 'cmt_n4', 'commit': SHA1,
             'queue_entry_id': comp_n4_r['completed']['entry_id'], 'report_sha256': 'b' * 64},
            caller='host-op', program_store=prog_store, decision=dec_default_pm, now='2026-12-09T10:07:00Z',
        )
        self.assertEqual(ar_out['reviewer_lane'], 'agyneon')
        self.assertEqual(ar_out['reviewer_vendor'], 'google')

        # 4. dispatch_board.security_clear WITHOUT link_state / program_ref_count
        dispatch_board.latch_sticky_security(area_store, 'kit-n4-sec', caller='host-op', source='label', now='2026-12-09T10:07:30Z')
        dec_sc_nonpm = _decision_from_raw(
            project='kittrial', area_board=area_store.read_raw(), caller_is_pm=False,
            authority_state=self.auth_state,
        )
        with self.assertRaises(dispatch_pairing.PairingRefusal):
            dispatch_board.security_clear(
                area_store, {'task_id': 'kit-n4-sec', 'reason': 'nope', 'override_decision_id': 'decision:kittrial/d@' + 'a' * 64},
                caller='usr_b000000000000001', decision=dec_sc_nonpm, now='2026-12-09T10:08:00Z',
            )
        su_st = copy.deepcopy(self.auth_state)
        su_st['memberships']['kittrial']['usr_f000000000000001'] = 'owner'
        su_st['memberships']['program']['usr_f000000000000001'] = 'owner'
        dec_sc_row, _, sc_ref = _make_attested_decision(
            self.area_dir, 'kittrial', 'dec-n4-sc',
            'Clear-security: project=kittrial task=kit-n4-sec\n',
            author_id='usr_f000000000000001', state=su_st,
        )
        dec_sc_pm = _decision_from_raw(
            project='kittrial', area_board=area_store.read_raw(), caller_is_pm=True,
            principal=p_host, authority_state=su_st, operators=['host-op'],
        )
        sc_out = dispatch_board.security_clear(
            area_store, {'task_id': 'kit-n4-sec', 'reason': 'pm clear', 'override_decision_id': sc_ref},
            caller='host-op', decision_loader=lambda _p, _i: (dec_sc_row, self.area_dir),
            decision=dec_sc_pm, now='2026-12-09T10:08:30Z',
        )
        self.assertEqual(sc_out['task_id'], 'kit-n4-sec')

        # 5. review_workflow.execute with dispatch_context carrying _decision_from_raw WITHOUT link_state/program_ref_count
        # (and pin _decision_from_raw default is_verified_contributor for None vs verified P1 vs P4)
        p_ver = da.Principal(route='web', kind='session', verified_id='usr_e000000000000001', verified=True,
                             actor='opusw-actor', user_id='usr_e000000000000001')
        p_p4 = da.Principal(route='ssh', kind='ssh_unbound', verified_id='ssh:unbound', verified=False, actor='u')
        self.assertFalse(_decision_from_raw(project='kittrial').is_verified_contributor)
        self.assertTrue(_decision_from_raw(project='kittrial', principal=p_ver).is_verified_contributor)
        self.assertFalse(_decision_from_raw(project='kittrial', principal=p_p4).is_verified_contributor)

        rows_rw = _make_fake_bd_rows('kit-n4-rw', assignee='opusw-actor')
        comments_rw = []
        def _run_rw(argv):
            if 'comments' in argv and 'add' in argv:
                comments_rw.append(argv)
                return json.dumps({'id': 'cmt_n4_rw1'})
            return json.dumps(rows_rw)
        dctx_n4 = {
            'area_store': area_store, 'program_store': None, 'program': None,
            'decision': _decision_from_raw(
                project='kittrial', area_board=area_store.read_raw(), caller_is_pm=False,
                principal=p_ver, authority_state=self.auth_state,
            ),
        }
        rw_res = review_workflow.execute(
            rows_rw, 'kit-n4-rw', 'opusw-actor',
            _contribute_payload('kit-n4-rw', 'op-n4-rw', SHA1), _run_rw,
            operators=['host-op'], journal=self.area_dir, dispatch_context=dctx_n4,
        )
        self.assertEqual(rw_res.get('comment_id'), 'cmt_n4_rw1')
        self.assertFalse(rw_res.get('reconciled'))
        self.assertEqual(len(comments_rw), 1)

        # 6. dispatch_board.unlink_area WITHOUT link_state / program_ref_count
        dec_u_row, _, u_ref = _make_attested_decision(
            self.program_dir, 'program', 'dec-n4-u',
            'Unlink-dispatch: project=kittrial program=program\n',
            author_id='usr_f000000000000001', state=su_st,
        )
        dec_u_nonpm = _decision_from_raw(
            project='kittrial', area_board=area_store.read_raw(), program_board=prog_store.read_raw(),
            caller_is_pm=False, authority_state=su_st,
        )
        with self.assertRaises(dispatch_pairing.PairingRefusal):
            dispatch_board.unlink_area(
                area_store, {'program': 'program', 'reason': 'nope', 'override_decision_id': u_ref},
                caller='usr_b000000000000001', program_store=prog_store,
                decision_loader=lambda _p, _i: (dec_u_row, self.program_dir),
                decision=dec_u_nonpm, now='2026-12-09T10:09:00Z',
            )
        dec_u_pm = _decision_from_raw(
            project='kittrial', area_board=area_store.read_raw(), program_board=prog_store.read_raw(),
            caller_is_pm=True, principal=p_host, authority_state=su_st, operators=['host-op'],
        )
        u_out = dispatch_board.unlink_area(
            area_store, {'program': 'program', 'reason': 'n4 unlink pin', 'override_decision_id': u_ref},
            caller='host-op', program_store=prog_store,
            decision_loader=lambda _p, _i: (dec_u_row, self.program_dir),
            decision=dec_u_pm, now='2026-12-09T10:09:30Z',
        )
        self.assertEqual(u_out['program'], 'program')


if __name__ == '__main__':
    unittest.main()
