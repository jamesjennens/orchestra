"""Dispatch board store, records, authority, read join, and seed parser (kittrial-5bb.687.1 S1).

Library-only module (no __main__ block). Uses export_requirements.parse_json for all JSON
parsing (bounded nesting + duplicate-key refusal).
"""
import copy
import hashlib
import json
import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

import coordination
import dispatch_pairing
import export_requirements
import field_limits
import lane_state
from dispatch_pairing import (
    DECISION_REF_RE,
    HEX40_RE,
    HEX64_RE,
    LANE_ID_RE,
    PairingRefusal,
    ROLES,
    ROUTES,
    TAG_RE,
    VENDORS,
    attribution_key,
)
from regular_file import read_regular_text
from requirements import canonical_bytes

BOARD_FILE = '.dispatch-board.json'
JOURNAL_DIR = '.dispatch-board'
MAX_QUEUE_ENTRIES = 50
MAX_CAPACITY_DAYS = 30

JOURNAL_KINDS = frozenset({
    'lane-registry-v1',
    'lane-identity-edit-v1',
    'dispatch-capacity-v1',
    'lane-queue-v1',
    'lane-queue-completed-v1',
    'sticky-security-v1',
    'security-clear-v1',
    'build-attribution-v1',
    'review-attribution-v1',
    'pairing-override-v1',
    'dispatch-unlink-v1',
    'dispatch-seed-v1',
})

BOARD_TOP_KEYS = frozenset({
    'schema_version',
    'project',
    'revision',
    'pairing_ever_active',
    'lanes',
    'capacity',
    'queues',
    'completed_entries',
    'sticky_security',
    'security_clears',
    'build_attributions',
    'review_attributions',
    'consumed_overrides',
    'unlinked',
    'retired_unlinks',
    'seed_digest',
    'pm_approvals_owed_note',
    'coordinator_owes',
})

SEED_VENDOR_MAP = {
    'gemini': ('google', 'gemini'),
    'anthropic opus': ('anthropic', 'opus'),
    'anthropic haiku': ('anthropic', 'haiku'),
    'openai codex': ('openai', 'codex'),
}

SEED_ROUTE_MAP = {
    'file, snapshot only': ('file', True),
    'file': ('file', False),
    'orchestra': ('orchestra', False),
}

SEED_ROLE_MAP = {
    'build': ('build', False, None),
    'plan': ('plan', False, None),
    'review': ('review', False, None),
    'delta': ('delta', False, None),
    'delta review': ('delta', False, None),
    'plan delta review': ('delta', False, 'plan delta review'),
    'security delta review': ('delta', True, 'security delta review'),
    'short security delta review': ('delta', True, 'SHORT security delta review'),
}


def _now_iso(now=None):
    if isinstance(now, str) and now.strip():
        dt = lane_state.due_moment(now.strip(), 'now')
        return dt.astimezone(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
    if isinstance(now, datetime):
        dt = now.astimezone(timezone.utc)
    else:
        dt = datetime.now(timezone.utc)
    return dt.strftime('%Y-%m-%dT%H:%M:%SZ')


def _parse_moment(ts, field_name='timestamp'):
    dt = lane_state.due_moment(ts, field_name).astimezone(timezone.utc)
    canon = dt.strftime('%Y-%m-%dT%H:%M:%SZ')
    return canon, dt


def _check_printable(value, name, limit=240, *, required=True):
    if value is None and not required:
        return None
    if not isinstance(value, str):
        raise PairingRefusal('%s must be text' % name, status=422, code='invalid_field')
    stripped = value.strip()
    if required and not stripped:
        raise PairingRefusal('%s must not be empty' % name, status=422, code='invalid_field')
    if len(stripped) > limit:
        raise PairingRefusal('%s exceeds %d characters' % (name, limit), status=422, code='invalid_field')
    if not stripped.isprintable() or '\n' in stripped or '\r' in stripped or '\x00' in stripped:
        raise PairingRefusal('%s must be printable single-line text' % name, status=422, code='invalid_field')
    field_limits.check_text(stripped, name, limit)
    return stripped


def empty_board(project_id):
    return {
        'schema_version': 1,
        'project': project_id,
        'revision': 0,
        'pairing_ever_active': False,
        'lanes': {},
        'capacity': {},
        'queues': {},
        'completed_entries': {},
        'sticky_security': {},
        'security_clears': [],
        'build_attributions': {},
        'review_attributions': {},
        'consumed_overrides': {},
        'unlinked': None,
        'retired_unlinks': [],
        'seed_digest': None,
        'pm_approvals_owed_note': None,
        'coordinator_owes': [],
    }


def validate_board_state(record, *, expected_project=None):
    """Validate .dispatch-board.json snapshot schema (used on read, write, and admin.py restore)."""
    if not isinstance(record, dict):
        raise ValueError('Dispatch board snapshot must be a JSON object')
    unknown = set(record) - BOARD_TOP_KEYS
    if unknown:
        raise ValueError('Dispatch board snapshot has unknown keys: ' + ', '.join(sorted(unknown)))
    if type(record.get('schema_version')) is not int or record['schema_version'] != 1:
        raise ValueError('Dispatch board snapshot must have schema_version 1')
    proj = record.get('project')
    if not isinstance(proj, str) or not proj.strip():
        raise ValueError('Dispatch board snapshot missing valid project')
    if expected_project is not None and proj != expected_project:
        raise ValueError('Dispatch board project mismatch: %r != %r' % (proj, expected_project))
    if type(record.get('revision')) is not int or record['revision'] < 0:
        raise ValueError('Dispatch board snapshot must have non-negative integer revision')
    if type(record.get('pairing_ever_active')) is not bool:
        raise ValueError('Dispatch board pairing_ever_active must be boolean')
    for dict_key in ('lanes', 'capacity', 'queues', 'completed_entries', 'sticky_security',
                     'build_attributions', 'review_attributions', 'consumed_overrides'):
        if not isinstance(record.get(dict_key), dict):
            raise ValueError('Dispatch board %s must be an object' % dict_key)
    if not isinstance(record.get('security_clears'), list):
        raise ValueError('Dispatch board security_clears must be a list')
    unlinked = record.get('unlinked')
    if unlinked is not None and (not isinstance(unlinked, dict) or unlinked.get('kind') != 'dispatch-unlink-v1'):
        raise ValueError('Dispatch board unlinked must be null or dispatch-unlink-v1')
    return record


def validate_board_journal_entry(record, filename):
    """Validate flat .dispatch-board/<64-hex>.json entry (pre-write restore validation)."""
    if not isinstance(record, dict):
        raise ValueError('Dispatch board journal entry must be a JSON object')
    if not isinstance(filename, str) or not re.fullmatch(r'[0-9a-f]{64}\.json\Z', filename):
        raise ValueError('Dispatch board journal filename must be <64-hex>.json')
    if type(record.get('schema_version')) is not int or record['schema_version'] != 1:
        raise ValueError('Dispatch board journal entry must have schema_version 1')
    if record.get('kind') not in JOURNAL_KINDS:
        raise ValueError('Dispatch board journal entry has unknown kind %r' % (record.get('kind'),))
    expected = hashlib.sha256(canonical_bytes(record)).hexdigest() + '.json'
    if filename != expected:
        raise ValueError('Dispatch board journal digest mismatch for %s' % filename)
    return record


def _journal_filename_and_bytes(entry):
    raw = canonical_bytes(entry)
    digest = hashlib.sha256(raw).hexdigest()
    return digest, digest + '.json', raw


class HostDispatchStore:
    """Host-backed flat dispatch board store (<project>/.dispatch-board.json + .dispatch-board/<64-hex>.json)."""

    def __init__(self, project_path, project_id):
        self.project_path = Path(project_path)
        self.project_id = str(project_id)
        self.board_path = self.project_path / BOARD_FILE
        self.journal_dir = self.project_path / JOURNAL_DIR

    def exists(self):
        return (self.board_path.exists() or self.board_path.is_symlink()
                or self.journal_dir.exists() or self.journal_dir.is_symlink())

    def read_raw(self):
        """Read and validate snapshot, or return None if unconfigured. Raises PairingRefusal on corruption."""
        if self.board_path.is_symlink() or self.journal_dir.is_symlink():
            raise PairingRefusal(
                'Pairing refused: configured dispatch board registry cannot be verified (symlink refused); '
                'repair or re-target the registry before proceeding.',
                status=409, code='corrupt_registry',
            )
        if not self.board_path.exists():
            if self.journal_dir.exists():
                raise PairingRefusal(
                    'Pairing refused: configured dispatch board registry cannot be verified '
                    '(.dispatch-board/ exists without .dispatch-board.json); '
                    'repair or re-target the registry before proceeding.',
                    status=409, code='corrupt_registry',
                )
            return None
        try:
            text = read_regular_text(self.board_path)
            data = export_requirements.parse_json(text)
            validate_board_state(data, expected_project=self.project_id)
        except Exception as err:
            raise PairingRefusal(
                'Pairing refused: configured dispatch board registry cannot be verified (%s); '
                'repair or re-target the registry before proceeding.' % err,
                status=409, code='corrupt_registry',
            ) from None
        return data

    def write_snapshot_and_journal(self, snapshot, journal_entry):
        validate_board_state(snapshot, expected_project=self.project_id)
        if self.board_path.is_symlink() or self.journal_dir.is_symlink():
            raise PairingRefusal('Dispatch board path must not be a symlink', status=409, code='corrupt_registry')
        self.journal_dir.mkdir(mode=0o700, exist_ok=True)
        digest, fname, _ = _journal_filename_and_bytes(journal_entry)
        jpath = self.journal_dir / fname
        if jpath.is_symlink():
            raise PairingRefusal('Dispatch board journal entry must not be a symlink', status=409, code='corrupt_registry')
        if not jpath.exists():
            coordination.atomic(jpath, journal_entry)
        coordination.atomic(self.board_path, snapshot)
        return digest

    def _write_raw_for_test(self, snapshot):
        coordination.atomic(self.board_path, snapshot)


class DictDispatchStore:
    """In-process dispatch board store for InProcessBackend (mirrors DictStandardsStore)."""

    def __init__(self, boards_dict, project_id):
        self.boards_dict = boards_dict
        self.project_id = str(project_id)

    def exists(self):
        return isinstance(self.boards_dict, dict) and self.project_id in self.boards_dict

    def read_raw(self):
        if not isinstance(self.boards_dict, dict) or self.project_id not in self.boards_dict:
            return None
        entry = self.boards_dict[self.project_id]
        if not isinstance(entry, dict) or not isinstance(entry.get('snapshot'), dict):
            raise PairingRefusal(
                'Pairing refused: configured dispatch board registry cannot be verified (malformed state); '
                'repair or re-target the registry before proceeding.',
                status=409, code='corrupt_registry',
            )
        try:
            snap = copy.deepcopy(entry['snapshot'])
            validate_board_state(snap, expected_project=self.project_id)
        except Exception as err:
            raise PairingRefusal(
                'Pairing refused: configured dispatch board registry cannot be verified (%s); '
                'repair or re-target the registry before proceeding.' % err,
                status=409, code='corrupt_registry',
            ) from None
        return snap

    def write_snapshot_and_journal(self, snapshot, journal_entry):
        validate_board_state(snapshot, expected_project=self.project_id)
        digest, fname, _ = _journal_filename_and_bytes(journal_entry)
        slot = self.boards_dict.setdefault(self.project_id, {'snapshot': None, 'journal': {}})
        slot['journal'][fname] = copy.deepcopy(journal_entry)
        slot['snapshot'] = copy.deepcopy(snapshot)
        return digest

    def _write_raw_for_test(self, snapshot):
        slot = self.boards_dict.setdefault(self.project_id, {'snapshot': None, 'journal': {}})
        slot['snapshot'] = copy.deepcopy(snapshot)


def backup_files(project_path):
    """Collect .dispatch-board.json and flat .dispatch-board/*.json for admin.py backup (symlink-refused)."""
    path = Path(project_path)
    out = {}
    board = path / BOARD_FILE
    if board.is_symlink():
        raise ValueError('Dispatch board snapshot must not be a symlink')
    if board.exists():
        data = export_requirements.parse_json(read_regular_text(board))
        validate_board_state(data)
        out[BOARD_FILE] = data
    jdir = path / JOURNAL_DIR
    if jdir.is_symlink():
        raise ValueError('Dispatch board journal must not be a symlink')
    if jdir.exists():
        for rec_path in sorted(jdir.glob('*.json')):
            if rec_path.is_symlink():
                raise ValueError('Dispatch board journal entry must not be a symlink')
            rec = export_requirements.parse_json(read_regular_text(rec_path))
            validate_board_journal_entry(rec, rec_path.name)
            out[JOURNAL_DIR + '/' + rec_path.name] = rec
    return out


def has_pm_standing(
    *,
    actor=None,
    user_id=None,
    linked_program=None,
    link_state=None,
    area_project=None,
    authority_state=None,
    operators=None,
    owners=None,
):
    """PM authority per kittrial-yncq Q1: live CAP_COORDINATE in a LIVE linked program, superuser, or listed operator.

    r2-2: a program's coordinator grant counts ONLY when link_state == 'linked' (or when no non-live
    link_state is present on a direct legacy caller); superseded/one-sided/left/proposed links NEVER
    grant program coordinator PM standing, and standalone area agent-coordinators never hold PM standing.
    """
    from review_workflow import listed_operator_actor

    if actor and listed_operator_actor(actor, operators, owners):
        return True
    if not isinstance(authority_state, dict):
        return False
    users = authority_state.get('users') or {}
    if user_id and isinstance(users.get(user_id), dict):
        u = users[user_id]
        if u.get('disabled'):
            return False
        if u.get('superuser'):
            return True
    live_program = linked_program if (linked_program and (link_state is None or link_state == 'linked')) else None
    if live_program:
        prog_memberships = (authority_state.get('memberships') or {}).get(live_program) or {}
        if user_id and prog_memberships.get(user_id) in ('owner', 'coordinator'):
            return True
        if actor and isinstance((authority_state.get('agents') or {}).get(actor), dict):
            import http_authority
            agent = authority_state['agents'][actor]
            if agent.get('enabled') and live_program in (agent.get('projects') or ()):
                grant = http_authority.coordinator_grant(authority_state, live_program, actor)
                if grant is not None and http_authority.grant_issuer_holds(authority_state, live_program, grant):
                    return True
    if area_project and not linked_program and link_state is None:
        area_memberships = (authority_state.get('memberships') or {}).get(area_project) or {}
        if user_id and area_memberships.get(user_id) == 'owner':
            return True
    return False


def resolve_project_path(root, name):
    """Resolve and validate a project directory under root (delegates to admin.project_dir)."""
    from admin import project_dir
    return project_dir(root, name)


def resolve_program_link(area_id, *, area_ref_items=None, program_ref_loader=None, authority_state=None,
                         inprocess_links=None):
    """Resolve program link for area_id, including 'superseded' program.member-of (PLAN r4 X3 + cx1/cx2)."""
    import program_links
    import program_view

    if isinstance(inprocess_links, dict) and area_id in inprocess_links:
        info = inprocess_links[area_id]
        if isinstance(info, dict):
            return {
                'program': info.get('program'),
                'link_state': info.get('link_state'),
                'link_accepted_at': info.get('link_accepted_at'),
            }

    member_item = None
    for item in (area_ref_items or ()):
        if isinstance(item, dict) and item.get('key') == program_links.MEMBER_OF:
            member_item = item
            break
    if member_item is None:
        return {'program': None, 'link_state': None, 'link_accepted_at': None}
    rec = member_item.get('record') if isinstance(member_item.get('record'), dict) else {}
    stmt = rec.get('statement') if isinstance(rec.get('statement'), str) else (rec.get('body') or '')
    program_name = None
    for line in str(stmt).splitlines():
        if line.strip().startswith('Program:'):
            program_name = line.split(':', 1)[1].strip()
            break
    if not program_name:
        return {'program': None, 'link_state': 'not-accepted', 'link_accepted_at': None}
    memberships, users = program_links.link_people(authority_state, {program_name, area_id})
    if member_item.get('state') == 'superseded':
        return {'program': program_name, 'link_state': 'superseded',
                'link_accepted_at': member_item.get('accepted_at')}
    prog_item = None
    if callable(program_ref_loader):
        expected_key = 'program.area.' + area_id
        for item in (program_ref_loader(program_name) or ()):
            if isinstance(item, dict) and item.get('key') == expected_key:
                prog_item = item
                break
    if prog_item is None:
        side = program_links.side_status(member_item, area_id, program_name, memberships, users)[0]
        ls = 'left' if side == 'left' else ('one-sided' if side == 'in' else 'proposed')
        return {'program': program_name, 'link_state': ls, 'link_accepted_at': member_item.get('accepted_at')}
    ls = program_view.link_state(program_name, area_id, prog_item, member_item, memberships, users)
    # Record newest acceptance timestamp when link sides exist (for C3 durable unlink invalidation)
    acc_times = [t for t in (member_item.get('accepted_at'), prog_item.get('accepted_at'))
                 if isinstance(t, str) and t.strip()]
    link_accepted_at = max(acc_times) if acc_times else None
    return {'program': program_name, 'link_state': ls, 'link_accepted_at': link_accepted_at}


def retire_unlink_if_linked(area_store, *, link_state, linked_program=None, now=None):
    """Condition C3 / cx2: durably retire an old dispatch-unlink-v1 when a live re-link is observed,
    so the old unlink cannot revive if the link is later dropped again."""
    if link_state != 'linked' or area_store is None:
        return False
    snap = area_store.read_raw()
    if not isinstance(snap, dict) or not isinstance(snap.get('unlinked'), dict):
        return False
    now_str = _now_iso(now)
    old = dict(snap['unlinked'])
    retired = dict(old, retired_at=now_str, retired_reason='live-relink',
                   retired_program=linked_program or old.get('program'))
    snap.setdefault('retired_unlinks', []).append(retired)
    snap['unlinked'] = None
    snap['pairing_ever_active'] = True
    snap['revision'] += 1
    area_store.write_snapshot_and_journal(snap, {
        'schema_version': 1,
        'kind': 'dispatch-unlink-v1',
        'action': 'retire',
        'project': area_store.project_id,
        'program': linked_program or old.get('program'),
        'retired_decision_ref': old.get('decision_ref'),
        'retired_reason': 'live-relink',
        'retired_at': now_str,
    })
    return True


def _validate_lane_record(payload, *, store_project_id, caller, now):
    if not isinstance(payload, dict):
        raise PairingRefusal('Lane record must be an object', status=422, code='invalid_field')
    lane_id = payload.get('lane_id')
    if not isinstance(lane_id, str) or not LANE_ID_RE.fullmatch(lane_id):
        raise PairingRefusal('Invalid lane_id %r' % (lane_id,), status=422, code='invalid_field')
    vendor = dispatch_pairing.normalize_vendor(payload.get('vendor'))
    model = _check_printable(payload.get('model'), 'model', 64, required=True)
    route = payload.get('route')
    if route not in ROUTES:
        raise PairingRefusal('Invalid route %r: expected one of %s' % (route, ', '.join(ROUTES)),
                             status=422, code='invalid_field')
    unix_user = _check_printable(payload.get('unix_user'), 'unix_user', 64, required=True)
    account = _check_printable(payload.get('account'), 'account', 120, required=True)
    actor = payload.get('actor')
    if actor is not None:
        actor = _check_printable(actor, 'actor', 120, required=True)
    snapshot_only = bool(payload.get('snapshot_only', False))
    done_pattern = payload.get('done_path_pattern')
    if route == 'orchestra':
        done_pattern = None
    elif done_pattern is not None:
        done_pattern = _check_printable(done_pattern, 'done_path_pattern', 240, required=True)
    owner_scope = payload.get('owner_scope')
    if owner_scope != 'shared' and owner_scope != 'area:' + store_project_id:
        raise PairingRefusal(
            'owner_scope must be "shared" or "area:%s" (got %r)' % (store_project_id, owner_scope),
            status=422, code='invalid_field',
        )
    areas = payload.get('areas')
    if not isinstance(areas, list) or not areas or any(not isinstance(a, str) or not a.strip() for a in areas):
        raise PairingRefusal('areas must be a non-empty list of project ids', status=422, code='invalid_field')
    areas_clean = list(dict.fromkeys(a.strip() for a in areas))
    restrictions = payload.get('restrictions') or []
    if not isinstance(restrictions, list) or any(not isinstance(t, str) or not TAG_RE.fullmatch(t) for t in restrictions):
        raise PairingRefusal('restrictions must be a list of slug tags', status=422, code='invalid_field')
    active = bool(payload.get('active', True))
    return {
        'schema_version': 1,
        'lane_id': lane_id,
        'actor': actor,
        'unix_user': unix_user,
        'account': account,
        'vendor': vendor,
        'model': model,
        'route': route,
        'snapshot_only': snapshot_only,
        'done_path_pattern': done_pattern,
        'owner_scope': owner_scope,
        'areas': areas_clean,
        'restrictions': list(dict.fromkeys(restrictions)),
        'active': active,
        'updated_by': caller,
        'updated_at': _now_iso(now),
    }


def lane_set(
    store,
    lane_payload,
    *,
    caller,
    is_pm=False,
    reason=None,
    other_store=None,
    now=None,
):
    """Register or update a lane (enforcing PM Ruling 2, C3, C4, M5)."""
    now_str = _now_iso(now)
    snap = store.read_raw()
    if snap is None:
        snap = empty_board(store.project_id)
    other_snap = other_store.read_raw() if other_store is not None else None
    rec = _validate_lane_record(lane_payload, store_project_id=store.project_id, caller=caller, now=now_str)
    lane_id = rec['lane_id']

    if rec['owner_scope'] == 'shared' and not is_pm:
        raise PairingRefusal(
            'Dispatch write refused for shared lane %s: only the PM may register or edit a shared lane; '
            'area coordinators may append, start/complete own-area head/current, or edit own-area entries.' % lane_id,
            status=403, code='forbidden',
        )

    other_lanes = (other_snap.get('lanes') or {}) if isinstance(other_snap, dict) else {}
    own_lanes = snap.get('lanes') or {}
    if lane_id in other_lanes:
        raise PairingRefusal(
            'Lane registration refused for %s: lane_id is already registered on lane %s.' % (lane_id, lane_id),
            status=409, code='collision',
        )

    existing = own_lanes.get(lane_id)
    all_other_lanes = {k: v for k, v in dict(other_lanes, **own_lanes).items() if k != lane_id}

    # Global uniqueness across merged registry: actor (M5) AND (route, unix_user) (C4!)
    for other_id, other in all_other_lanes.items():
        if rec['actor'] is not None and other.get('actor') == rec['actor']:
            raise PairingRefusal(
                'Lane registration refused for %s: actor is already registered on lane %s.' % (lane_id, other_id),
                status=409, code='collision',
            )
        if (other.get('route') == rec['route'] and other.get('unix_user') == rec['unix_user']):
            raise PairingRefusal(
                'Lane registration refused for %s: (route, unix_user) is already registered on lane %s.'
                % (lane_id, other_id),
                status=409, code='collision',
            )

    # C4: A first registration that reuses an existing unix_user (across routes) is PM-only!
    if existing is None:
        reusing_unix = any(other.get('unix_user') == rec['unix_user'] for other in all_other_lanes.values())
        if reusing_unix and not is_pm:
            raise PairingRefusal(
                'Lane registration refused for %s: reusing unix_user %r across routes requires PM standing.'
                % (lane_id, rec['unix_user']),
                status=403, code='forbidden',
            )

    # PM Ruling 2 (M5): after first registration, editing vendor or actor on ANY lane is PM-only + reason
    identity_changed = False
    if existing is not None:
        old_vendor, old_actor = existing.get('vendor'), existing.get('actor')
        if old_vendor != rec['vendor'] or old_actor != rec['actor']:
            identity_changed = True
            if not is_pm:
                raise PairingRefusal(
                    'Lane identity edit refused for %s: editing vendor or actor after first registration '
                    'requires PM standing and an explicit audit reason.' % lane_id,
                    status=403, code='forbidden',
                )
            reason_clean = _check_printable(reason, 'reason', 400, required=False)
            if not reason_clean:
                raise PairingRefusal(
                    'Lane identity edit refused for %s: editing vendor or actor after first registration '
                    'requires PM standing and an explicit audit reason.' % lane_id,
                    status=422, code='missing_reason',
                )
        else:
            reason_clean = _check_printable(reason, 'reason', 400, required=False)
    else:
        reason_clean = _check_printable(reason, 'reason', 400, required=False)

    snap['revision'] += 1
    rec['lane_revision'] = snap['revision']
    snap['lanes'][lane_id] = rec
    # X3: every area-store write sets pairing_ever_active = True; C3: local lane-set invalidates local unlinked
    if rec['owner_scope'] != 'shared':
        snap['pairing_ever_active'] = True
        snap['unlinked'] = None

    if identity_changed:
        journal_entry = {
            'schema_version': 1,
            'kind': 'lane-identity-edit-v1',
            'project': store.project_id,
            'lane_id': lane_id,
            'old_vendor': existing.get('vendor'),
            'new_vendor': rec['vendor'],
            'old_actor': existing.get('actor'),
            'new_actor': rec['actor'],
            'reason': reason_clean,
            'edited_by': caller,
            'edited_at': now_str,
        }
    else:
        journal_entry = {
            'schema_version': 1,
            'kind': 'lane-registry-v1',
            'project': store.project_id,
            'lane': rec,
            'recorded_by': caller,
            'recorded_at': now_str,
        }
    store.write_snapshot_and_journal(snap, journal_entry)
    return rec


def capacity_set(store, payload, *, caller, now=None):
    """Manual capacity note with future expires_at (Q4: zero automated probes)."""
    now_str, now_dt = _parse_moment(_now_iso(now), 'now')
    if not isinstance(payload, dict):
        raise PairingRefusal('Capacity payload must be an object', status=422, code='invalid_field')
    account = _check_printable(payload.get('account'), 'account', 120, required=True)
    note = _check_printable(payload.get('note'), 'note', 400, required=True)
    exp_raw = payload.get('expires_at') or payload.get('expires')
    if not isinstance(exp_raw, str):
        raise PairingRefusal('expires_at is required', status=422, code='invalid_field')
    try:
        exp_str, exp_dt = _parse_moment(exp_raw, 'expires_at')
    except ValueError as err:
        raise PairingRefusal(str(err), status=422, code='invalid_field') from None
    if exp_dt <= now_dt:
        raise PairingRefusal('Capacity expires_at must be in the future', status=422, code='invalid_field')
    if exp_dt > now_dt + timedelta(days=MAX_CAPACITY_DAYS):
        raise PairingRefusal('Capacity expires_at must be within %d days' % MAX_CAPACITY_DAYS,
                             status=422, code='invalid_field')

    snap = store.read_raw()
    if snap is None:
        snap = empty_board(store.project_id)
    rec = {
        'schema_version': 1,
        'account': account,
        'note': note,
        'expires_at': exp_str,
        'updated_by': caller,
        'updated_at': now_str,
    }
    snap['revision'] += 1
    snap['capacity'][account] = rec
    snap['pairing_ever_active'] = True
    journal_entry = {
        'schema_version': 1,
        'kind': 'dispatch-capacity-v1',
        'project': store.project_id,
        'capacity': rec,
    }
    store.write_snapshot_and_journal(snap, journal_entry)
    return rec


def _get_or_init_queue(snap, lane_id):
    q = snap['queues'].get(lane_id)
    if q is None:
        q = {'schema_version': 1, 'lane_id': lane_id, 'revision': 0, 'current': None, 'queue': []}
    return q


def _require_cas(q, expected_revision, lane_id):
    if type(expected_revision) is not int or expected_revision != q['revision']:
        raise PairingRefusal(
            'Dispatch write conflict for lane %s: expected_revision %r does not match current revision %d; '
            're-read the board and retry.' % (lane_id, expected_revision, q['revision']),
            status=409, code='cas_conflict',
        )


def latch_sticky_security(area_store, task_id, *, caller, source='queue', now=None):
    """Persist sticky_security[task_id]=True and pairing_ever_active=True in area store (M1/X1/X3/X8)."""
    now_str = _now_iso(now)
    snap = area_store.read_raw()
    if snap is None:
        snap = empty_board(area_store.project_id)
    cur = snap['sticky_security'].get(task_id)
    if isinstance(cur, dict) and cur.get('security') is True and not cur.get('cleared'):
        if not snap.get('pairing_ever_active'):
            snap['pairing_ever_active'] = True
            snap['revision'] += 1
            area_store.write_snapshot_and_journal(snap, {
                'schema_version': 1, 'kind': 'sticky-security-v1', 'project': area_store.project_id,
                'task_id': task_id, 'source': source, 'set_by': caller, 'set_at': now_str,
            })
        return cur
    rec = {'security': True, 'set_at': now_str, 'set_by': caller, 'source': source, 'cleared': False}
    snap['sticky_security'][task_id] = rec
    snap['pairing_ever_active'] = True
    snap['revision'] += 1
    area_store.write_snapshot_and_journal(snap, {
        'schema_version': 1, 'kind': 'sticky-security-v1', 'project': area_store.project_id,
        'task_id': task_id, 'source': source, 'set_by': caller, 'set_at': now_str,
    })
    return rec


def _merge_override_into_snap(snap, ov, caller, now_str):
    """Merge one stage consumption into snap['consumed_overrides'] under the area lock (cx4 + r2-4).

    Refuses any conflicting operation_id for an already-recorded stage or any mismatch in
    (project, task_id, target, lane, rule). Allows exact-operation_id idempotent retry.
    """
    ref = ov['decision_ref']
    stage = ov['stage']
    op_id = ov['operation_id']
    task_id = ov.get('task_id') if ov.get('task_id') is not None else ov.get('task')
    existing = snap['consumed_overrides'].get(ref)
    if isinstance(existing, dict):
        for field, incoming in (
            ('project', ov['project']),
            ('task_id', task_id),
            ('target', ov['target']),
            ('lane', ov['lane']),
            ('rule', ov['rule']),
        ):
            if existing.get(field) != incoming:
                raise PairingRefusal(
                    'Override %s was already consumed for a different %s (%r != %r)'
                    % (ref, field, existing.get(field), incoming),
                    status=409, code='override_refused',
                )
        stages = dict(existing.get('stages') or {})
        prior_op = stages.get(stage)
        if prior_op is not None and prior_op != op_id:
            raise PairingRefusal(
                'Override %s stage %s was already consumed by conflicting operation_id %r (cannot overwrite with %r)'
                % (ref, stage, prior_op, op_id),
                status=409, code='override_refused',
            )
        stages[stage] = op_id
        updated = dict(existing, stages=stages)
    else:
        updated = {
            'decision_ref': ref,
            'project': ov['project'],
            'task_id': task_id,
            'target': ov['target'],
            'lane': ov['lane'],
            'rule': ov['rule'],
            'stages': {stage: op_id},
            'overridden_by': caller,
            'consumed_at': now_str,
        }
    snap['consumed_overrides'][ref] = updated
    return updated


def record_override_consumption(area_store, override_used, *, caller, now=None):
    """Persist single-use override consumption in area store (P3/S3/X3/cx4)."""
    if not isinstance(override_used, dict):
        return None
    now_str = _now_iso(now)
    snap = area_store.read_raw()
    if snap is None:
        snap = empty_board(area_store.project_id)
    updated = _merge_override_into_snap(snap, override_used, caller, now_str)
    snap['pairing_ever_active'] = True
    snap['revision'] += 1
    area_store.write_snapshot_and_journal(snap, {
        'schema_version': 1,
        'kind': 'pairing-override-v1',
        'project': area_store.project_id,
        'override': updated,
        'recorded_by': caller,
        'recorded_at': now_str,
    })
    return updated


def _validate_queue_entry(entry, *, lane_rec, caller, now_str, builder_info=None, is_sec=False):
    if not isinstance(entry, dict):
        raise PairingRefusal('Queue entry must be an object', status=422, code='invalid_field')
    entry_id = _check_printable(entry.get('entry_id'), 'entry_id', 64, required=True)
    area = _check_printable(entry.get('area'), 'area', 96, required=True)
    item = _check_printable(entry.get('item'), 'item', 160, required=True)
    round_id = _check_printable(entry.get('round'), 'round', 32, required=False)
    role = entry.get('role')
    if role not in ROLES:
        raise PairingRefusal('Invalid role %r: expected one of %s' % (role, ', '.join(ROLES)),
                             status=422, code='invalid_field')
    tags = entry.get('tags') or []
    if not isinstance(tags, list) or any(not isinstance(t, str) or not TAG_RE.fullmatch(t) for t in tags):
        raise PairingRefusal('tags must be a list of slug tags', status=422, code='invalid_field')
    scope_note = _check_printable(entry.get('scope_note'), 'scope_note', 160, required=False)
    brief_path = _check_printable(entry.get('brief_path'), 'brief_path', 240, required=False)
    done_path = _check_printable(entry.get('done_path'), 'done_path', 240, required=False)
    waits_on = _check_printable(entry.get('waits_on'), 'waits_on', 240, required=False)
    note = _check_printable(entry.get('note'), 'note', 400, required=False)
    cid = _check_printable(entry.get('contribution_id'), 'contribution_id', 120, required=False)
    commit = entry.get('commit')
    if commit is not None:
        if not isinstance(commit, str) or not HEX40_RE.fullmatch(commit.lower()):
            raise PairingRefusal('commit must be a 40-char hex SHA', status=422, code='invalid_field')
        commit = commit.lower()
    ov = entry.get('override_decision_id')
    if ov is not None:
        dispatch_pairing.parse_decision_ref(ov)

    is_review = role in ('review', 'delta') or (role == 'plan' and scope_note and 'review' in scope_note.lower())
    builder_lane = builder_info['builder_lane'] if builder_info else (lane_rec['lane_id'] if role in ('build', 'plan') else None)
    builder_vendor = builder_info['builder_vendor'] if builder_info else (lane_rec['vendor'] if role in ('build', 'plan') else None)
    reviewer_vendor = lane_rec['vendor'] if is_review else None

    return {
        'entry_id': entry_id,
        'area': area,
        'item': item,
        'round': round_id,
        'role': role,
        'security': bool(entry.get('security', False)) or bool(is_sec),
        'scope_note': scope_note,
        'brief_path': brief_path,
        'done_path': done_path,
        'requested_by': caller,
        'builder_lane': builder_lane,
        'builder_vendor': builder_vendor,
        'reviewer_vendor': reviewer_vendor,
        'contribution_id': cid,
        'commit': commit,
        'override_decision_id': ov,
        'tags': list(dict.fromkeys(tags)),
        'waits_on': waits_on,
        'note': note,
        'added_at': now_str,
    }


def queue_enqueue(
    store,
    *,
    lane_id,
    entry,
    expected_revision,
    caller,
    is_pm=False,
    caller_area=None,
    area_store=None,
    program_store=None,
    link_state=None,
    link_accepted_at=None,
    native_labels=(),
    decision_loader=None,
    authority_state=None,
    operators=None,
    operation_id=None,
    now=None,
):
    """Append an item to a lane's queue tail with CAS, ownership, restrictions, and pairing checks."""
    now_str = _now_iso(now)
    snap = store.read_raw()
    if snap is None or lane_id not in snap.get('lanes', {}):
        raise PairingRefusal('Unknown lane %r' % (lane_id,), status=404, code='unknown_lane')
    lane_rec = snap['lanes'][lane_id]
    is_shared = lane_rec['owner_scope'] == 'shared'
    entry_area = entry.get('area') if isinstance(entry, dict) else None
    if is_shared and not is_pm:
        if not caller_area or entry_area != caller_area:
            raise PairingRefusal(
                'Dispatch write refused for shared lane %s: only the PM may enqueue another area\'s item; '
                'area coordinators may append, start/complete own-area head/current, or edit own-area entries.' % lane_id,
                status=403, code='forbidden',
            )
    q = _get_or_init_queue(snap, lane_id)
    _require_cas(q, expected_revision, lane_id)
    if len(q['queue']) >= MAX_QUEUE_ENTRIES:
        raise PairingRefusal('Queue for lane %s is at the cap (%d)' % (lane_id, MAX_QUEUE_ENTRIES),
                             status=409, code='queue_full')
    existing_ids = {e['entry_id'] for e in q['queue']} | ({q['current']['entry_id']} if q.get('current') else set())
    if isinstance(entry, dict) and entry.get('entry_id') in existing_ids:
        raise PairingRefusal('Duplicate entry_id %r on lane %s' % (entry.get('entry_id'), lane_id),
                             status=409, code='duplicate_entry')

    area_board = area_store.read_raw() if area_store is not None else (snap if not is_shared else None)
    prog_board = program_store.read_raw() if program_store is not None else (snap if is_shared else None)

    # Refuse attempting to downgrade a sticky-security task via security: false
    task_id = entry.get('item') if isinstance(entry, dict) else None
    if task_id and entry.get('security') is False:
        sticky = (area_board.get('sticky_security') or {}).get(task_id) if isinstance(area_board, dict) else None
        if isinstance(sticky, dict) and sticky.get('security') is True and not sticky.get('cleared'):
            raise PairingRefusal(
                'Queue entry for %s cannot set security=false: task is sticky-security (clear only via PM-attested dispatch security clear).' % task_id,
                status=409, code='sticky_security',
            )

    pairing_res = dispatch_pairing.check_pairing(
        stage='enqueue',
        project=entry_area or store.project_id,
        task_id=task_id or '',
        area_board=area_board,
        program_board=prog_board,
        link_state=link_state,
        link_accepted_at=link_accepted_at,
        linked_program=program_store.project_id if program_store is not None else None,
        native_labels=native_labels,
        contribution_id=entry.get('contribution_id'),
        commit=entry.get('commit'),
        round_id=entry.get('round'),
        queue_entry=entry,
        reviewer_lane_id=lane_id,
        override_decision_id=entry.get('override_decision_id'),
        operation_id=operation_id or ('enqueue-' + str(entry.get('entry_id'))),
        caller_is_pm=is_pm,
        decision_loader=decision_loader,
        authority_state=authority_state,
        operators=operators,
    )
    binfo = ({'builder_lane': pairing_res['builder_lane'], 'builder_vendor': pairing_res['builder_vendor']}
             if pairing_res.get('builder_vendor') else None)
    clean_entry = _validate_queue_entry(
        entry, lane_rec=lane_rec, caller=caller, now_str=now_str,
        builder_info=binfo, is_sec=bool(pairing_res.get('is_security')),
    )
    q['queue'].append(clean_entry)
    q['revision'] += 1
    snap['queues'][lane_id] = q
    snap['revision'] += 1
    if not is_shared:
        snap['pairing_ever_active'] = True
        if clean_entry['security']:
            cur_st = snap['sticky_security'].get(clean_entry['item'])
            if not (isinstance(cur_st, dict) and cur_st.get('security') and not cur_st.get('cleared')):
                snap['sticky_security'][clean_entry['item']] = {
                    'security': True, 'set_at': now_str, 'set_by': caller, 'source': 'queue', 'cleared': False,
                }
        if pairing_res.get('override_used'):
            _merge_override_into_snap(snap, pairing_res['override_used'], caller, now_str)
    store.write_snapshot_and_journal(snap, {
        'schema_version': 1,
        'kind': 'lane-queue-v1',
        'project': store.project_id,
        'lane_id': lane_id,
        'action': 'enqueue',
        'entry': clean_entry,
        'revision': q['revision'],
        'recorded_by': caller,
        'recorded_at': now_str,
    })
    return {'queue': q, 'entry': clean_entry, 'override_used': pairing_res.get('override_used'),
            'is_security': clean_entry['security']}


def queue_start(
    store,
    *,
    lane_id,
    expected_revision,
    caller,
    is_pm=False,
    caller_area=None,
    area_store=None,
    program_store=None,
    link_state=None,
    link_accepted_at=None,
    native_labels=(),
    decision_loader=None,
    authority_state=None,
    operators=None,
    operation_id=None,
    now=None,
):
    """Promote queue[0] to current (enforcing head ownership on shared lanes + pairing)."""
    now_str = _now_iso(now)
    snap = store.read_raw()
    if snap is None or lane_id not in snap.get('lanes', {}):
        raise PairingRefusal('Unknown lane %r' % (lane_id,), status=404, code='unknown_lane')
    lane_rec = snap['lanes'][lane_id]
    is_shared = lane_rec['owner_scope'] == 'shared'
    q = _get_or_init_queue(snap, lane_id)
    _require_cas(q, expected_revision, lane_id)
    if q.get('current') is not None:
        raise PairingRefusal('Lane %s already has a current entry; complete it first' % lane_id,
                             status=409, code='lane_busy')
    if not q['queue']:
        raise PairingRefusal('Lane %s queue is empty' % lane_id, status=409, code='queue_empty')
    head = q['queue'][0]
    if is_shared and not is_pm and head.get('area') != caller_area:
        raise PairingRefusal(
            'Dispatch write refused for shared lane %s: only the PM may start another area\'s head entry; '
            'area coordinators may append, start/complete own-area head/current, or edit own-area entries.' % lane_id,
            status=403, code='forbidden',
        )
    area_board = area_store.read_raw() if area_store is not None else (snap if not is_shared else None)
    prog_board = program_store.read_raw() if program_store is not None else (snap if is_shared else None)
    pairing_res = dispatch_pairing.check_pairing(
        stage='start',
        project=head['area'],
        task_id=head['item'],
        area_board=area_board,
        program_board=prog_board,
        link_state=link_state,
        link_accepted_at=link_accepted_at,
        linked_program=program_store.project_id if program_store is not None else None,
        native_labels=native_labels,
        contribution_id=head.get('contribution_id'),
        commit=head.get('commit'),
        round_id=head.get('round'),
        queue_entry=head,
        reviewer_lane_id=lane_id,
        override_decision_id=head.get('override_decision_id'),
        operation_id=operation_id or ('start-' + head['entry_id']),
        caller_is_pm=is_pm,
        decision_loader=decision_loader,
        authority_state=authority_state,
        operators=operators,
    )
    q['current'] = q['queue'].pop(0)
    if pairing_res.get('is_security'):
        q['current']['security'] = True
    q['revision'] += 1
    snap['queues'][lane_id] = q
    snap['revision'] += 1
    if not is_shared:
        snap['pairing_ever_active'] = True
        if q['current']['security']:
            snap['sticky_security'][q['current']['item']] = {
                'security': True, 'set_at': now_str, 'set_by': caller, 'source': 'queue', 'cleared': False,
            }
        if pairing_res.get('override_used'):
            _merge_override_into_snap(snap, pairing_res['override_used'], caller, now_str)
    store.write_snapshot_and_journal(snap, {
        'schema_version': 1, 'kind': 'lane-queue-v1', 'project': store.project_id,
        'lane_id': lane_id, 'action': 'start', 'entry': q['current'], 'revision': q['revision'],
        'recorded_by': caller, 'recorded_at': now_str,
    })
    return {'queue': q, 'current': q['current'], 'is_security': q['current']['security'],
            'override_used': pairing_res.get('override_used')}


def queue_complete(store, *, lane_id, expected_revision, caller, is_pm=False, caller_area=None, now=None):
    """Mark current done and emit immutable lane-queue-completed-v1 flat journal entry (Note S4)."""
    now_str = _now_iso(now)
    snap = store.read_raw()
    if snap is None or lane_id not in snap.get('lanes', {}):
        raise PairingRefusal('Unknown lane %r' % (lane_id,), status=404, code='unknown_lane')
    lane_rec = snap['lanes'][lane_id]
    is_shared = lane_rec['owner_scope'] == 'shared'
    q = _get_or_init_queue(snap, lane_id)
    _require_cas(q, expected_revision, lane_id)
    cur = q.get('current')
    if cur is None:
        raise PairingRefusal('Lane %s has no current entry to complete' % lane_id, status=409, code='no_current')
    if is_shared and not is_pm and cur.get('area') != caller_area:
        raise PairingRefusal(
            'Dispatch write refused for shared lane %s: only the PM may complete another area\'s current entry; '
            'area coordinators may append, start/complete own-area head/current, or edit own-area entries.' % lane_id,
            status=403, code='forbidden',
        )
    completed = {
        'schema_version': 1,
        'kind': 'lane-queue-completed-v1',
        'entry_id': cur['entry_id'],
        'lane_id': lane_id,
        'area': cur['area'],
        'item': cur['item'],
        'round': cur.get('round'),
        'role': cur['role'],
        'security': bool(cur.get('security')),
        'scope_note': cur.get('scope_note'),
        'builder_lane': cur.get('builder_lane') or (lane_id if cur['role'] in ('build', 'plan') else None),
        'builder_vendor': cur.get('builder_vendor') or (lane_rec['vendor'] if cur['role'] in ('build', 'plan') else None),
        'reviewer_vendor': cur.get('reviewer_vendor') or (lane_rec['vendor'] if cur['role'] in ('review', 'delta') else None),
        'done_path': cur.get('done_path'),
        'completed_by': caller,
        'completed_at': now_str,
    }
    q['current'] = None
    q['revision'] += 1
    snap['queues'][lane_id] = q
    snap['completed_entries'][cur['entry_id']] = completed
    snap['revision'] += 1
    if not is_shared:
        snap['pairing_ever_active'] = True
    store.write_snapshot_and_journal(snap, completed)
    return {'queue': q, 'completed': completed}


def queue_update(store, *, lane_id, entry_id, updates, expected_revision, caller, is_pm=False, caller_area=None, now=None):
    """Update brief_path/done_path/waits_on/note/security on an existing queue or current entry."""
    now_str = _now_iso(now)
    snap = store.read_raw()
    if snap is None or lane_id not in snap.get('lanes', {}):
        raise PairingRefusal('Unknown lane %r' % (lane_id,), status=404, code='unknown_lane')
    lane_rec = snap['lanes'][lane_id]
    is_shared = lane_rec['owner_scope'] == 'shared'
    q = _get_or_init_queue(snap, lane_id)
    _require_cas(q, expected_revision, lane_id)
    target = None
    if isinstance(q.get('current'), dict) and q['current'].get('entry_id') == entry_id:
        target = q['current']
    else:
        for e in q['queue']:
            if e.get('entry_id') == entry_id:
                target = e
                break
    if target is None:
        raise PairingRefusal('Queue entry %r not found on lane %s' % (entry_id, lane_id),
                             status=404, code='unknown_entry')
    if is_shared and not is_pm and target.get('area') != caller_area:
        raise PairingRefusal(
            'Dispatch write refused for shared lane %s: only the PM may update another area\'s entry; '
            'area coordinators may append, start/complete own-area head/current, or edit own-area entries.' % lane_id,
            status=403, code='forbidden',
        )
    allowed = {'brief_path', 'done_path', 'waits_on', 'note', 'security'}
    unknown = set(updates or {}) - allowed
    if unknown:
        raise PairingRefusal('Unsupported update fields: ' + ', '.join(sorted(unknown)),
                             status=422, code='invalid_field')
    for k in ('brief_path', 'done_path', 'waits_on', 'note'):
        if k in updates:
            target[k] = _check_printable(updates[k], k, 400 if k == 'note' else 240, required=False)
    if 'security' in updates:
        if updates['security'] is False and target.get('security') is True:
            raise PairingRefusal('Cannot downgrade security=true to false on queue entry',
                                 status=409, code='sticky_security')
        if updates['security'] is True:
            target['security'] = True
    q['revision'] += 1
    snap['queues'][lane_id] = q
    snap['revision'] += 1
    if not is_shared:
        snap['pairing_ever_active'] = True
        if target.get('security'):
            snap['sticky_security'][target['item']] = {
                'security': True, 'set_at': now_str, 'set_by': caller, 'source': 'queue', 'cleared': False,
            }
    store.write_snapshot_and_journal(snap, {
        'schema_version': 1, 'kind': 'lane-queue-v1', 'project': store.project_id,
        'lane_id': lane_id, 'action': 'update', 'entry': target, 'revision': q['revision'],
        'recorded_by': caller, 'recorded_at': now_str,
    })
    return {'queue': q, 'entry': target}


def queue_reorder(store, *, lane_id, entry_ids, expected_revision, caller, is_pm=False, now=None):
    """Reorder pending queue entries (PM-only on shared lanes — Q5)."""
    now_str = _now_iso(now)
    snap = store.read_raw()
    if snap is None or lane_id not in snap.get('lanes', {}):
        raise PairingRefusal('Unknown lane %r' % (lane_id,), status=404, code='unknown_lane')
    lane_rec = snap['lanes'][lane_id]
    if lane_rec['owner_scope'] == 'shared' and not is_pm:
        raise PairingRefusal(
            'Dispatch write refused for shared lane %s: only the PM may reorder on a shared lane; '
            'area coordinators may append, start/complete own-area head/current, or edit own-area entries.' % lane_id,
            status=403, code='forbidden',
        )
    q = _get_or_init_queue(snap, lane_id)
    _require_cas(q, expected_revision, lane_id)
    by_id = {e['entry_id']: e for e in q['queue']}
    if not isinstance(entry_ids, list) or len(entry_ids) != len(by_id) or set(entry_ids) != set(by_id):
        raise PairingRefusal('entry_ids must be an exact permutation of current pending queue entry ids',
                             status=422, code='invalid_field')
    q['queue'] = [by_id[eid] for eid in entry_ids]
    q['revision'] += 1
    snap['queues'][lane_id] = q
    snap['revision'] += 1
    if lane_rec['owner_scope'] != 'shared':
        snap['pairing_ever_active'] = True
    store.write_snapshot_and_journal(snap, {
        'schema_version': 1, 'kind': 'lane-queue-v1', 'project': store.project_id,
        'lane_id': lane_id, 'action': 'reorder', 'order': list(entry_ids), 'revision': q['revision'],
        'recorded_by': caller, 'recorded_at': now_str,
    })
    return {'queue': q}


def queue_remove(store, *, lane_id, entry_id, expected_revision, caller, is_pm=False, caller_area=None, now=None):
    """Remove a pending queue entry (area coordinators may remove own-area entries only; PM any)."""
    now_str = _now_iso(now)
    snap = store.read_raw()
    if snap is None or lane_id not in snap.get('lanes', {}):
        raise PairingRefusal('Unknown lane %r' % (lane_id,), status=404, code='unknown_lane')
    lane_rec = snap['lanes'][lane_id]
    is_shared = lane_rec['owner_scope'] == 'shared'
    q = _get_or_init_queue(snap, lane_id)
    _require_cas(q, expected_revision, lane_id)
    idx = next((i for i, e in enumerate(q['queue']) if e.get('entry_id') == entry_id), None)
    if idx is None:
        raise PairingRefusal('Queue entry %r not found in pending queue of lane %s' % (entry_id, lane_id),
                             status=404, code='unknown_entry')
    if is_shared and not is_pm and q['queue'][idx].get('area') != caller_area:
        raise PairingRefusal(
            'Dispatch write refused for shared lane %s: only the PM may remove another area\'s entry; '
            'area coordinators may append, start/complete own-area head/current, or edit own-area entries.' % lane_id,
            status=403, code='forbidden',
        )
    removed = q['queue'].pop(idx)
    q['revision'] += 1
    snap['queues'][lane_id] = q
    snap['revision'] += 1
    if not is_shared:
        snap['pairing_ever_active'] = True
    store.write_snapshot_and_journal(snap, {
        'schema_version': 1, 'kind': 'lane-queue-v1', 'project': store.project_id,
        'lane_id': lane_id, 'action': 'remove', 'entry_id': entry_id, 'revision': q['revision'],
        'recorded_by': caller, 'recorded_at': now_str,
    })
    return {'queue': q, 'removed': removed}


def _find_completed_entry(entry_id, area_store, program_store=None):
    for store in (area_store, program_store):
        if store is None:
            continue
        snap = store.read_raw()
        if isinstance(snap, dict):
            ce = (snap.get('completed_entries') or {}).get(entry_id)
            if isinstance(ce, dict):
                return ce, store
    return None, None


def attribute_build(area_store, payload, *, caller, is_pm=False, program_store=None, now=None):
    """Bind a carried file-route build to a contribution strictly from lane-queue-completed-v1 (S4)."""
    now_str = _now_iso(now)
    if not isinstance(payload, dict):
        raise PairingRefusal('attribute-build payload must be an object', status=422, code='invalid_field')
    task_id = _check_printable(payload.get('task_id'), 'task_id', 160, required=True)
    cid = _check_printable(payload.get('contribution_id'), 'contribution_id', 120, required=True)
    commit = payload.get('commit')
    if not isinstance(commit, str) or not HEX40_RE.fullmatch(commit.lower()):
        raise PairingRefusal('commit must be a 40-char hex SHA', status=422, code='invalid_field')
    commit = commit.lower()
    qid = _check_printable(payload.get('queue_entry_id'), 'queue_entry_id', 64, required=True)

    ce, _ = _find_completed_entry(qid, area_store, program_store)
    if ce is None or ce.get('kind') != 'lane-queue-completed-v1':
        raise PairingRefusal(
            'Build attribution refused for %s: no lane-queue-completed-v1 record exists for queue_entry_id %r'
            % (task_id, qid),
            status=409, code='missing_completed_entry',
        )
    if ce.get('area') != area_store.project_id or ce.get('item') != task_id or ce.get('role') not in ('build', 'plan'):
        raise PairingRefusal(
            'Build attribution refused for %s: completed entry %r does not match (project=%s, item=%s, role=build|plan)'
            % (task_id, qid, area_store.project_id, task_id),
            status=409, code='entry_mismatch',
        )
    builder_lane = ce.get('builder_lane') or ce.get('lane_id')
    builder_vendor = ce.get('builder_vendor')
    if not builder_lane or builder_vendor not in VENDORS:
        raise PairingRefusal('Completed entry %r lacks snapshotted builder lane/vendor' % qid,
                             status=409, code='unknown_vendor')

    snap = area_store.read_raw()
    if snap is None:
        snap = empty_board(area_store.project_id)
    key = attribution_key(area_store.project_id, task_id, cid, commit)
    existing = snap['build_attributions'].get(key)
    if isinstance(existing, dict):
        if (existing.get('builder_lane') == builder_lane
                and existing.get('builder_vendor') == builder_vendor
                and existing.get('queue_entry_id') == qid):
            return dict(existing, reconciled=True)
        raise PairingRefusal(
            'Build attribution conflict for %s (%s@%s): immutable build-attribution-v1 already recorded'
            % (task_id, cid, commit),
            status=409, code='attribution_conflict',
        )
    is_sec = bool(ce.get('security')) or bool(
        (snap['sticky_security'].get(task_id) or {}).get('security')
        and not (snap['sticky_security'].get(task_id) or {}).get('cleared')
    )
    rec = {
        'schema_version': 1,
        'kind': 'build-attribution-v1',
        'project': area_store.project_id,
        'task_id': task_id,
        'contribution_id': cid,
        'commit': commit,
        'builder_lane': builder_lane,
        'builder_vendor': builder_vendor,
        'security': is_sec,
        'queue_entry_id': qid,
        'recorded_by': caller,
        'recorded_at': now_str,
    }
    snap['build_attributions'][key] = rec
    snap['pairing_ever_active'] = True
    if is_sec:
        snap['sticky_security'][task_id] = {
            'security': True, 'set_at': now_str, 'set_by': caller, 'source': 'queue', 'cleared': False,
        }
    snap['revision'] += 1
    area_store.write_snapshot_and_journal(snap, rec)
    return rec


def attribute_review(
    area_store,
    payload,
    *,
    caller,
    is_area_coord=False,
    is_pm=False,
    program_store=None,
    now=None,
):
    """Record interim review-attribution-v1 (X5 gate, R1 owning-coordinator-only, S4 completed entry)."""
    if not dispatch_pairing.INTERIM_REVIEW_ATTRIBUTION_ENABLED:
        raise PairingRefusal(
            'Interim review-attribution-v1 is disabled because .668 on_behalf_of is active; '
            'record file-route reviews via recommend --on-behalf-of instead.',
            status=409, code='interim_disabled',
        )
    now_str = _now_iso(now)
    if not isinstance(payload, dict):
        raise PairingRefusal('attribute-review payload must be an object', status=422, code='invalid_field')
    task_id = _check_printable(payload.get('task_id'), 'task_id', 160, required=True)
    cid = _check_printable(payload.get('contribution_id'), 'contribution_id', 120, required=True)
    commit = payload.get('commit')
    if not isinstance(commit, str) or not HEX40_RE.fullmatch(commit.lower()):
        raise PairingRefusal('commit must be a 40-char hex SHA', status=422, code='invalid_field')
    commit = commit.lower()
    qid = _check_printable(payload.get('queue_entry_id'), 'queue_entry_id', 64, required=True)
    report_sha = payload.get('report_sha256')
    if not isinstance(report_sha, str) or not HEX64_RE.fullmatch(report_sha.lower()):
        raise PairingRefusal('report_sha256 must be a 64-char hex digest', status=422, code='invalid_field')
    report_sha = report_sha.lower()

    ce, owner_store = _find_completed_entry(qid, area_store, program_store)
    if ce is None or ce.get('kind') != 'lane-queue-completed-v1':
        raise PairingRefusal(
            'Review attribution refused for %s: no lane-queue-completed-v1 record exists for queue_entry_id %r'
            % (task_id, qid),
            status=409, code='missing_completed_entry',
        )
    is_review_role = ce.get('role') in ('review', 'delta') or (
        ce.get('role') == 'plan' and 'review' in str(ce.get('scope_note') or '').lower()
    )
    if ce.get('area') != area_store.project_id or ce.get('item') != task_id or not is_review_role:
        raise PairingRefusal(
            'Review attribution refused for %s: completed entry %r does not match review entry for (%s, %s)'
            % (task_id, qid, area_store.project_id, task_id),
            status=409, code='entry_mismatch',
        )
    owner_snap = owner_store.read_raw() or {}
    lane_rec = (owner_snap.get('lanes') or {}).get(ce['lane_id'])
    is_shared_lane = isinstance(lane_rec, dict) and lane_rec.get('owner_scope') == 'shared'

    # R1 (PM Ruling 1): ONLY owning area coordinator for area-local lane; ONLY PM for shared lane!
    if is_shared_lane:
        if not is_pm:
            raise PairingRefusal(
                'Review attribution refused for shared lane %s: only the PM owns shared lanes and may write '
                'review-attribution-v1 for them.' % ce['lane_id'],
                status=403, code='forbidden',
            )
    else:
        if not is_area_coord:
            raise PairingRefusal(
                'Review attribution refused for area-local lane %s: only the owning area coordinator '
                '(CAP_COORDINATE in %s) may write review-attribution-v1 for an area-local lane.'
                % (ce['lane_id'], area_store.project_id),
                status=403, code='forbidden',
            )

    rev_lane = ce['lane_id']
    rev_vendor = ce.get('reviewer_vendor') or (lane_rec.get('vendor') if isinstance(lane_rec, dict) else None)
    if rev_vendor not in VENDORS:
        raise PairingRefusal('Completed entry %r lacks snapshotted reviewer_vendor' % qid,
                             status=409, code='unknown_vendor')

    snap = area_store.read_raw()
    if snap is None:
        snap = empty_board(area_store.project_id)
    key = attribution_key(area_store.project_id, task_id, cid, commit)
    existing_list = list(snap['review_attributions'].get(key) or [])
    for ex in existing_list:
        if ex.get('queue_entry_id') == qid and ex.get('reviewer_lane') == rev_lane:
            if ex.get('report_sha256') == report_sha:
                return dict(ex, reconciled=True)
            raise PairingRefusal('Conflicting review-attribution-v1 for %s on lane %s' % (task_id, rev_lane),
                                 status=409, code='attribution_conflict')

    rec = {
        'schema_version': 1,
        'kind': 'review-attribution-v1',
        'project': area_store.project_id,
        'task_id': task_id,
        'contribution_id': cid,
        'commit': commit,
        'reviewer_lane': rev_lane,
        'reviewer_vendor': rev_vendor,
        'queue_entry_id': qid,
        'report_sha256': report_sha,
        'recorded_by': caller,
        'recorded_at': now_str,
    }
    existing_list.append(rec)
    snap['review_attributions'][key] = existing_list
    snap['pairing_ever_active'] = True
    snap['revision'] += 1
    area_store.write_snapshot_and_journal(snap, rec)
    return rec


def security_clear(
    area_store,
    payload,
    *,
    caller,
    is_pm=False,
    linked_program=None,
    authority_state=None,
    operators=None,
    decision_loader=None,
    now=None,
):
    """PM-only attested clear of sticky_security (X7), consumed once and shown on board."""
    now_str = _now_iso(now)
    if not isinstance(payload, dict):
        raise PairingRefusal('security-clear payload must be an object', status=422, code='invalid_field')
    task_id = _check_printable(payload.get('task_id'), 'task_id', 160, required=True)
    reason = _check_printable(payload.get('reason'), 'reason', 400, required=True)
    dec_ref = payload.get('override_decision_id')
    if not dec_ref:
        raise PairingRefusal(
            'Security clear refused for %s: PM standing and attested decision:<project>/<id>@<64-hex> '
            'with Clear-security line are required.' % task_id,
            status=422, code='override_refused',
        )
    dec_project, dec_id, pin_sha = dispatch_pairing.parse_decision_ref(dec_ref)
    canon_ref = 'decision:%s/%s@%s' % (dec_project, dec_id, pin_sha)
    snap = area_store.read_raw()
    if snap is None:
        snap = empty_board(area_store.project_id)
    if canon_ref in (snap.get('consumed_overrides') or {}):
        raise PairingRefusal(
            'Pairing override refused for %s: decision %s was already consumed '
            '(PM standing, an open live-attested decision:<project>/<id>@<64-hex> matching '
            'project/task/target/lane/rule, and single-use availability are required; '
            'decision status: already-consumed).' % (task_id, canon_ref),
            status=409, code='override_refused',
        )
    dec_row, dec_journal = (decision_loader(dec_project, dec_id) if callable(decision_loader) else (None, None))
    dispatch_pairing.verify_attested_decision(
        canon_ref,
        area_project=area_store.project_id,
        linked_program=linked_program,
        decision_row=dec_row,
        decision_journal=dec_journal,
        authority_state=authority_state,
        operators=operators,
        require_caller_pm=True,
        caller_is_pm=is_pm,
        item_label=task_id,
    )
    parsed = dispatch_pairing.parse_clear_security_line(dec_row.get('description'))
    if parsed['project'] != area_store.project_id or parsed['task'] != task_id:
        raise PairingRefusal(
            'Security clear refused for %s: Clear-security line does not match (project=%s, task=%s)'
            % (task_id, area_store.project_id, task_id),
            status=409, code='override_refused',
        )

    rec = {
        'schema_version': 1,
        'kind': 'security-clear-v1',
        'project': area_store.project_id,
        'task_id': task_id,
        'decision_ref': canon_ref,
        'reason': reason,
        'cleared_by': caller,
        'cleared_at': now_str,
    }
    snap['sticky_security'][task_id] = {
        'security': False,
        'set_at': now_str,
        'set_by': caller,
        'source': 'security-clear-v1',
        'cleared': True,
        'cleared_at': now_str,
        'decision_ref': canon_ref,
    }
    snap['consumed_overrides'][canon_ref] = {
        'decision_ref': canon_ref,
        'project': area_store.project_id,
        'task_id': task_id,
        'target': 'security-clear:' + task_id,
        'lane': 'security-clear',
        'rule': 'security-clear',
        'stages': {'security-clear': canon_ref},
        'overridden_by': caller,
        'consumed_at': now_str,
    }
    snap['security_clears'].append(rec)
    snap['pairing_ever_active'] = True
    snap['revision'] += 1
    area_store.write_snapshot_and_journal(snap, rec)
    return rec


def unlink_area(
    area_store,
    payload,
    *,
    caller,
    is_pm=False,
    program_store=None,
    authority_state=None,
    operators=None,
    decision_loader=None,
    now=None,
):
    """PM-only attested dispatch-unlink-v1 retiring an area's pairing (X3 + C3).

    Per C3: decision consumption is journalled under the unlink record itself (NOT as a pairing
    write that sets pairing_ever_active); unlink clears pairing_ever_active and wins over it
    while link is not 'linked'.
    """
    now_str = _now_iso(now)
    if not isinstance(payload, dict):
        raise PairingRefusal('unlink payload must be an object', status=422, code='invalid_field')
    program = _check_printable(payload.get('program'), 'program', 96, required=True)
    reason = _check_printable(payload.get('reason'), 'reason', 400, required=True)
    dec_ref = payload.get('override_decision_id')
    if not dec_ref:
        raise PairingRefusal('Unlink refused: attested decision:<project>/<id>@<64-hex> required',
                             status=422, code='override_refused')
    dec_project, dec_id, pin_sha = dispatch_pairing.parse_decision_ref(dec_ref)
    canon_ref = 'decision:%s/%s@%s' % (dec_project, dec_id, pin_sha)
    snap = area_store.read_raw()
    if snap is None:
        snap = empty_board(area_store.project_id)
    if (canon_ref in (snap.get('consumed_overrides') or {})
            or (isinstance(snap.get('unlinked'), dict) and snap['unlinked'].get('decision_ref') == canon_ref)
            or any(isinstance(r, dict) and r.get('decision_ref') == canon_ref for r in (snap.get('retired_unlinks') or ()))):
        raise PairingRefusal('Unlink decision %s was already consumed' % canon_ref,
                             status=409, code='override_refused')
    dec_row, dec_journal = (decision_loader(dec_project, dec_id) if callable(decision_loader) else (None, None))
    dispatch_pairing.verify_attested_decision(
        canon_ref,
        area_project=area_store.project_id,
        linked_program=program,
        decision_row=dec_row,
        decision_journal=dec_journal,
        authority_state=authority_state,
        operators=operators,
        require_caller_pm=True,
        caller_is_pm=is_pm,
        item_label=area_store.project_id,
    )
    parsed = dispatch_pairing.parse_unlink_dispatch_line(dec_row.get('description'))
    if parsed['project'] != area_store.project_id or parsed['program'] != program:
        raise PairingRefusal(
            'Unlink refused: Unlink-dispatch line does not match (project=%s, program=%s)'
            % (area_store.project_id, program),
            status=409, code='override_refused',
        )
    prog_snap = program_store.read_raw() if program_store is not None else None
    prog_rev = prog_snap.get('revision', 0) if isinstance(prog_snap, dict) else 0
    rec = {
        'schema_version': 1,
        'kind': 'dispatch-unlink-v1',
        'project': area_store.project_id,
        'program': program,
        'decision_ref': canon_ref,
        'program_revision_at_unlink': prog_rev,
        'reason': reason,
        'unlinked_by': caller,
        'unlinked_at': now_str,
    }
    snap['unlinked'] = rec
    # C3: unlink wins over pairing_ever_active; decision consumption lives under unlink (not a pairing write!)
    snap['pairing_ever_active'] = False
    snap['revision'] += 1
    area_store.write_snapshot_and_journal(snap, rec)
    return rec


def record_contribute_attribution(
    area_store,
    *,
    task_id,
    contribution_id,
    commit,
    actor,
    on_behalf_of=None,
    native_labels=(),
    program_store=None,
    link_state=None,
    link_accepted_at=None,
    now=None,
):
    """Idempotent post-write contribute hook (X2 + C2). No-op if board unconfigured or actor not a lane."""
    retire_unlink_if_linked(area_store, link_state=link_state,
                            linked_program=program_store.project_id if program_store is not None else None, now=now)
    area_board = area_store.read_raw()
    prog_board = program_store.read_raw() if program_store is not None else None
    activation = dispatch_pairing.evaluate_board_activation(
        project=area_store.project_id,
        area_board=area_board,
        program_board=prog_board,
        link_state=link_state,
        link_accepted_at=link_accepted_at,
        item_label=task_id,
    )
    if not activation['active']:
        return None
    lanes = dispatch_pairing.merged_lanes(area_board, prog_board)
    lane_rec = lanes.get(on_behalf_of) if on_behalf_of else dispatch_pairing.find_lane_by_actor(lanes, actor)
    if not isinstance(lane_rec, dict):
        # Coordinator-carried build: no build-attribution-v1 written here (must use attribute-build)
        # Still latch sticky security if task carries native 'security' label
        if any(str(lbl).strip().lower() == 'security' for lbl in (native_labels or ())):
            latch_sticky_security(area_store, task_id, caller=actor, source='label', now=now)
        return None

    now_str = _now_iso(now)
    snap = area_board if area_board is not None else empty_board(area_store.project_id)
    commit_l = str(commit).lower()
    key = attribution_key(area_store.project_id, task_id, contribution_id, commit_l)
    existing = snap['build_attributions'].get(key)
    if isinstance(existing, dict):
        # Idempotent exact retry (C2)
        return dict(existing, reconciled=True)
    is_sec = dispatch_pairing.is_task_security(
        task_id=task_id, native_labels=native_labels, area_board=snap, program_board=prog_board,
    )
    rec = {
        'schema_version': 1,
        'kind': 'build-attribution-v1',
        'project': area_store.project_id,
        'task_id': task_id,
        'contribution_id': str(contribution_id),
        'commit': commit_l,
        'builder_lane': lane_rec['lane_id'],
        'builder_vendor': lane_rec['vendor'],
        'security': is_sec,
        'queue_entry_id': None,
        'recorded_by': actor,
        'recorded_at': now_str,
    }
    snap['build_attributions'][key] = rec
    snap['pairing_ever_active'] = True
    if is_sec:
        cur_st = snap['sticky_security'].get(task_id)
        if not (isinstance(cur_st, dict) and cur_st.get('security') and not cur_st.get('cleared')):
            snap['sticky_security'][task_id] = {
                'security': True, 'set_at': now_str, 'set_by': actor, 'source': 'label', 'cleared': False,
            }
    snap['revision'] += 1
    area_store.write_snapshot_and_journal(snap, rec)
    return rec


def _bd_argv_adds_security_label(argv):
    """Return True if a bd create/update argv adds label 'security'."""
    if not argv or argv[0] not in ('create', 'update'):
        return False
    cmd = argv[0]
    i = 1
    while i < len(argv):
        tok = argv[i]
        val = None
        if cmd == 'update':
            if tok in ('--add-label', '--set-labels') and i + 1 < len(argv):
                val = argv[i + 1]
                i += 2
            elif tok.startswith('--add-label='):
                val = tok.split('=', 1)[1]
                i += 1
            elif tok.startswith('--set-labels='):
                val = tok.split('=', 1)[1]
                i += 1
            else:
                i += 1
        else:  # create
            if tok in ('--label', '--labels', '-l', '-ql') and i + 1 < len(argv):
                val = argv[i + 1]
                i += 2
            elif tok.startswith('--label='):
                val = tok.split('=', 1)[1]
                i += 1
            elif tok.startswith('--labels='):
                val = tok.split('=', 1)[1]
                i += 1
            else:
                i += 1
        if val is not None:
            parts = [p.strip().lower() for p in val.split(',') if p.strip()]
            if 'security' in parts:
                return True
    return False


def _extract_task_ids_from_bd(argv, stdout_text):
    ids = []
    if isinstance(stdout_text, str) and stdout_text.strip()[:1] in ('{', '['):
        try:
            parsed = export_requirements.parse_json(stdout_text)
            if isinstance(parsed, dict) and isinstance(parsed.get('id'), str):
                ids.append(parsed['id'])
            elif isinstance(parsed, list):
                for row in parsed:
                    if isinstance(row, dict) and isinstance(row.get('id'), str):
                        ids.append(row['id'])
        except ValueError:
            pass
    if not ids and argv and argv[0] == 'update':
        for tok in argv[1:]:
            if not tok.startswith('-'):
                ids.append(tok)
                break
    return list(dict.fromkeys(ids))


def latch_sticky_security_after_bd(project_path, project_id, argv, stdout_text, *, actor, program_store=None,
                                   link_state=None, link_accepted_at=None, inherited_security=False, now=None):
    """Condition C5 / X8 / cx1 / r3-s3: latch sticky security AFTER native bd label write if board is active."""
    if not (_bd_argv_adds_security_label(argv) or inherited_security):
        return []
    area_store = HostDispatchStore(project_path, project_id)
    retire_unlink_if_linked(area_store, link_state=link_state,
                            linked_program=program_store.project_id if program_store is not None else None, now=now)
    area_board = area_store.read_raw()
    prog_board = program_store.read_raw() if program_store is not None else None
    activation = dispatch_pairing.evaluate_board_activation(
        project=project_id, area_board=area_board, program_board=prog_board,
        link_state=link_state, link_accepted_at=link_accepted_at,
    )
    if not activation['active']:
        return []
    tids = _extract_task_ids_from_bd(argv, stdout_text)
    if not tids:
        raise PairingRefusal(
            'Partial commit: native bd security-label write succeeded, but task ID could not be extracted '
            'to latch sticky_security in %s.' % project_id,
            status=503, code='latch_failed', partial_commit=True,
            committed_step='native bd security-label write in %s' % project_id,
        )
    latched = []
    for tid in tids:
        latch_sticky_security(area_store, tid, caller=actor, source='label', now=now)
        latched.append(tid)
    return latched


def execute_dispatch_mutation(
    *,
    area_store,
    program_store,
    area_id,
    program_id,
    operation,
    payload,
    caller,
    is_pm=False,
    is_area_coord=False,
    caller_area=None,
    link_state=None,
    link_accepted_at=None,
    native_labels=(),
    labels_error=None,
    decision_loader=None,
    authority_state=None,
    operators=None,
    now=None,
    area_lock=None,
    program_lock=None,
):
    """Unified area-first dispatch mutation runner for BOTH host and InProcessBackend (S6 + C1 + cx3 + cx4 + r2-3 + r2-4).

    Never nests cross-project locks:
    - Pre-check (r2-3): if native_labels is None (lookup failed/unknown) on enqueue/start/update, refuses fail-closed.
    - Step 1 (under area_lock, BEFORE program_lock):
      (a) for shared enqueue/start carrying override_decision_id: verifies pairing & durably reserves
          override consumption in area_store FIRST (rejecting conflicting stage operation_ids under area_lock
          and enabling idempotent exact-retry recovery if Step 2 fails);
      (b) for shared enqueue/start/update carrying security=True or native 'security' label:
          latches area sticky_security FIRST under area_lock;
      then releases area_lock.
    - Step 2: executes the mutation under target lock (program_lock for shared, area_lock for local);
      on failure after Step 1 committed, attaches partial_commit=True & committed_step and explicitly
      reports which step(s) committed and which failed.
    """
    import contextlib

    def _lock(fn):
        return fn() if callable(fn) else contextlib.nullcontext()

    def _raise_partial(err, committed_desc, step2_desc):
        msg = (
            'Partial commit: step 1 (%s) COMMITTED; step 2 (%s) FAILED: %s'
            % (committed_desc, step2_desc, err)
        )
        if isinstance(err, PairingRefusal):
            raise PairingRefusal(
                msg, status=err.status, code=err.code,
                partial_commit=True, committed_step=committed_desc,
            ) from None
        if isinstance(err, OSError):
            exc = OSError(err.errno, msg) if err.errno is not None else OSError(msg)
            exc.partial_commit = True
            exc.committed_step = committed_desc
            raise exc from None
        exc = RuntimeError(msg)
        exc.partial_commit = True
        exc.committed_step = committed_desc
        raise exc from err

    if operation in ('security-clear', 'unlink'):
        if not is_pm:
            raise PairingRefusal(
                'Dispatch %s refused: PM standing required.' % operation,
                status=403, code='forbidden',
            )
    elif not (is_area_coord or is_pm):
        raise PairingRefusal(
            'Dispatch %s refused: area coordinator or PM authority required.' % operation,
            status=403, code='forbidden',
        )

    if operation in ('enqueue', 'start', 'update') and native_labels is None:
        # Check board activation first so non-live links / corrupt boards surface their exact code,
        # and active boards refuse fail-closed with labels_unreadable BEFORE any mutation!
        dispatch_pairing.evaluate_board_activation(
            project=area_id,
            area_board=area_store.read_raw() if area_store is not None else None,
            program_board=program_store.read_raw() if program_store is not None else None,
            link_state=link_state,
            link_accepted_at=link_accepted_at,
            linked_program=program_id,
            item_label=area_id,
        )
        raise PairingRefusal(
            'Dispatch %s refused: authoritative task labels cannot be verified (%s); cannot confirm security status.'
            % (operation, labels_error or 'label lookup failed'),
            status=503, code='labels_unreadable',
        )

    lane_id = payload.get('lane_id') if isinstance(payload, dict) else None
    owner_scope = payload.get('owner_scope') if isinstance(payload, dict) else None
    is_shared_target = False
    if operation == 'lane-set':
        is_shared_target = (owner_scope == 'shared')
    elif operation in ('enqueue', 'start', 'complete', 'update', 'reorder', 'remove') and lane_id:
        p_snap = program_store.read_raw() if program_store is not None else None
        if isinstance(p_snap, dict) and lane_id in (p_snap.get('lanes') or {}):
            is_shared_target = True

    has_native_sec = any(str(l).strip().lower() == 'security' for l in (native_labels or ()))
    committed_steps = []
    reserved_override_ref = None
    eff_op_id = payload.get('operation_id') if isinstance(payload, dict) else None

    # C1 / cx3 / r2-4: Step 1 — area-first override reservation & sticky security latch under area_lock
    if is_shared_target and operation in ('enqueue', 'start', 'update'):
        sec_requested = False
        sec_task_id = None
        ov_ref = None
        ov_entry = None
        if operation == 'enqueue' and isinstance(payload.get('entry'), dict):
            ov_entry = payload['entry']
            sec_task_id = ov_entry.get('item')
            sec_requested = bool(ov_entry.get('security')) or has_native_sec
            ov_ref = ov_entry.get('override_decision_id')
            if not eff_op_id:
                eff_op_id = 'enqueue-' + str(ov_entry.get('entry_id'))
        elif operation == 'update' and isinstance(payload.get('updates'), dict):
            sec_requested = bool(payload['updates'].get('security')) or has_native_sec
            if program_store is not None:
                ps = program_store.read_raw() or {}
                q = (ps.get('queues') or {}).get(lane_id) or {}
                for e in ([q['current']] if q.get('current') else []) + list(q.get('queue') or []):
                    if isinstance(e, dict) and e.get('entry_id') == payload.get('entry_id'):
                        sec_task_id = e.get('item')
                        sec_requested = sec_requested or bool(e.get('security'))
                        break
        elif operation == 'start' and program_store is not None:
            ps = program_store.read_raw() or {}
            q = (ps.get('queues') or {}).get(lane_id) or {}
            if q.get('queue'):
                ov_entry = q['queue'][0]
                sec_task_id = ov_entry.get('item')
                sec_requested = bool(ov_entry.get('security')) or has_native_sec
                ov_ref = ov_entry.get('override_decision_id')
                if not eff_op_id and ov_entry.get('entry_id') is not None:
                    eff_op_id = 'start-' + str(ov_entry.get('entry_id'))

        need_area_step1 = (sec_requested and bool(sec_task_id)) or (
            operation in ('enqueue', 'start') and bool(ov_ref) and isinstance(ov_entry, dict)
        )
        if need_area_step1:
            with _lock(area_lock):
                ov_to_record = None
                if operation in ('enqueue', 'start') and ov_ref and isinstance(ov_entry, dict):
                    a_snap_pre = area_store.read_raw()
                    p_snap_pre = program_store.read_raw() if program_store is not None else None
                    pr_pre = dispatch_pairing.check_pairing(
                        stage=operation,
                        project=ov_entry.get('area') or area_id,
                        task_id=ov_entry.get('item') or '',
                        area_board=a_snap_pre,
                        program_board=p_snap_pre,
                        link_state=link_state,
                        link_accepted_at=link_accepted_at,
                        linked_program=program_id,
                        native_labels=native_labels,
                        contribution_id=ov_entry.get('contribution_id'),
                        commit=ov_entry.get('commit'),
                        round_id=ov_entry.get('round'),
                        queue_entry=ov_entry,
                        reviewer_lane_id=lane_id,
                        override_decision_id=ov_ref,
                        operation_id=eff_op_id,
                        caller_is_pm=is_pm,
                        decision_loader=decision_loader,
                        authority_state=authority_state,
                        operators=operators,
                    )
                    ov_to_record = pr_pre.get('override_used')
                if sec_requested and sec_task_id:
                    latch_sticky_security(area_store, sec_task_id, caller=caller, source='queue', now=now)
                    committed_steps.append('area sticky_security latch for %s in %s' % (sec_task_id, area_id))
                if ov_to_record is not None:
                    try:
                        record_override_consumption(area_store, ov_to_record, caller=caller, now=now)
                    except Exception as err:
                        if committed_steps:
                            _raise_partial(err, '; '.join(committed_steps),
                                           'area override consumption write in %s' % area_id)
                        raise
                    reserved_override_ref = ov_to_record['decision_ref']
                    committed_steps.append(
                        'area override consumption for %s (%s) in %s'
                        % (reserved_override_ref, operation, area_id)
                    )

    if is_shared_target:
        if program_store is None:
            raise PairingRefusal('Shared lane operation requires a linked program project',
                                 status=409, code='non_live_link')
        try:
            with _lock(program_lock):
                res = _dispatch_op_under_lock(
                    store=program_store, other_store=area_store, area_store=area_store, program_store=program_store,
                    operation=operation, payload=payload, caller=caller, is_pm=is_pm, is_area_coord=is_area_coord,
                    caller_area=caller_area or area_id, link_state=link_state, link_accepted_at=link_accepted_at,
                    native_labels=native_labels, decision_loader=decision_loader, authority_state=authority_state,
                    operators=operators, operation_id=eff_op_id, now=now,
                )
        except Exception as err:
            if committed_steps:
                _raise_partial(err, '; '.join(committed_steps), 'program %s write on %s' % (operation, program_id))
            raise
        # Safety net: if an override was returned that wasn't already reserved in Step 1, persist under sequential area_lock
        if isinstance(res, dict) and res.get('override_used') is not None:
            ov_res = res['override_used']
            if ov_res.get('decision_ref') != reserved_override_ref:
                try:
                    with _lock(area_lock):
                        record_override_consumption(area_store, ov_res, caller=caller, now=now)
                except Exception as err:
                    _raise_partial(err, 'program %s write on %s' % (operation, program_id),
                                   'area override consumption write in %s' % area_id)
        return res

    with _lock(area_lock):
        return _dispatch_op_under_lock(
            store=area_store, other_store=program_store, area_store=area_store, program_store=program_store,
            operation=operation, payload=payload, caller=caller, is_pm=is_pm, is_area_coord=is_area_coord,
            caller_area=caller_area or area_id, link_state=link_state, link_accepted_at=link_accepted_at,
            native_labels=native_labels, decision_loader=decision_loader, authority_state=authority_state,
            operators=operators, operation_id=eff_op_id, now=now,
        )


def execute_locked_mutation(
    *,
    root,
    area_path,
    area_id,
    program_path,
    program_id,
    operation,
    payload,
    caller,
    is_pm=False,
    is_area_coord=False,
    caller_area=None,
    link_state=None,
    link_accepted_at=None,
    native_labels=(),
    labels_error=None,
    decision_loader=None,
    authority_state=None,
    operators=None,
    now=None,
):
    """Pre-lock scope-branched host mutation runner delegating to execute_dispatch_mutation."""
    import endpoint

    area_store = HostDispatchStore(area_path, area_id)
    prog_store = HostDispatchStore(program_path, program_id) if (program_path and program_id) else None
    return execute_dispatch_mutation(
        area_store=area_store,
        program_store=prog_store,
        area_id=area_id,
        program_id=program_id,
        operation=operation,
        payload=payload,
        caller=caller,
        is_pm=is_pm,
        is_area_coord=is_area_coord,
        caller_area=caller_area,
        link_state=link_state,
        link_accepted_at=link_accepted_at,
        native_labels=native_labels,
        labels_error=labels_error,
        decision_loader=decision_loader,
        authority_state=authority_state,
        operators=operators,
        now=now,
        area_lock=lambda: endpoint.held_coordination_lock(area_path, shared=False),
        program_lock=(lambda: endpoint.held_coordination_lock(program_path, shared=False)) if program_path else None,
    )


def _dispatch_op_under_lock(
    *,
    store,
    other_store,
    area_store,
    program_store,
    operation,
    payload,
    caller,
    is_pm,
    is_area_coord,
    caller_area,
    link_state,
    link_accepted_at=None,
    native_labels,
    decision_loader,
    authority_state,
    operators,
    operation_id=None,
    now,
):
    if operation in ('security-clear', 'unlink'):
        if not is_pm:
            raise PairingRefusal(
                'Dispatch %s refused: PM standing required.' % operation,
                status=403, code='forbidden',
            )
    elif not (is_area_coord or is_pm):
        raise PairingRefusal(
            'Dispatch %s refused: area coordinator or PM authority required.' % operation,
            status=403, code='forbidden',
        )
    if operation == 'lane-set':
        return lane_set(store, payload, caller=caller, is_pm=is_pm, reason=payload.get('reason'),
                        other_store=other_store, now=now)
    if operation == 'capacity-set':
        return capacity_set(store, payload, caller=caller, now=now)
    if operation == 'enqueue':
        return queue_enqueue(
            store, lane_id=payload['lane_id'], entry=payload['entry'],
            expected_revision=payload['expected_revision'], caller=caller, is_pm=is_pm,
            caller_area=caller_area, area_store=area_store, program_store=program_store,
            link_state=link_state, link_accepted_at=link_accepted_at, native_labels=native_labels,
            decision_loader=decision_loader, authority_state=authority_state, operators=operators,
            operation_id=operation_id, now=now,
        )
    if operation == 'start':
        return queue_start(
            store, lane_id=payload['lane_id'], expected_revision=payload['expected_revision'],
            caller=caller, is_pm=is_pm, caller_area=caller_area, area_store=area_store,
            program_store=program_store, link_state=link_state, link_accepted_at=link_accepted_at,
            native_labels=native_labels, decision_loader=decision_loader, authority_state=authority_state,
            operators=operators, operation_id=operation_id, now=now,
        )
    if operation == 'complete':
        return queue_complete(
            store, lane_id=payload['lane_id'], expected_revision=payload['expected_revision'],
            caller=caller, is_pm=is_pm, caller_area=caller_area, now=now,
        )
    if operation == 'update':
        return queue_update(
            store, lane_id=payload['lane_id'], entry_id=payload['entry_id'], updates=payload.get('updates') or {},
            expected_revision=payload['expected_revision'], caller=caller, is_pm=is_pm,
            caller_area=caller_area, now=now,
        )
    if operation == 'reorder':
        return queue_reorder(
            store, lane_id=payload['lane_id'], entry_ids=payload['entry_ids'],
            expected_revision=payload['expected_revision'], caller=caller, is_pm=is_pm, now=now,
        )
    if operation == 'remove':
        return queue_remove(
            store, lane_id=payload['lane_id'], entry_id=payload['entry_id'],
            expected_revision=payload['expected_revision'], caller=caller, is_pm=is_pm,
            caller_area=caller_area, now=now,
        )
    if operation == 'attribute-build':
        return attribute_build(area_store, payload, caller=caller, is_pm=is_pm,
                               program_store=program_store, now=now)
    if operation == 'attribute-review':
        return attribute_review(area_store, payload, caller=caller, is_area_coord=is_area_coord,
                                is_pm=is_pm, program_store=program_store, now=now)
    if operation == 'security-clear':
        return security_clear(
            area_store, payload, caller=caller, is_pm=is_pm,
            linked_program=program_store.project_id if program_store else None,
            authority_state=authority_state, operators=operators, decision_loader=decision_loader, now=now,
        )
    if operation == 'unlink':
        return unlink_area(
            area_store, payload, caller=caller, is_pm=is_pm, program_store=program_store,
            authority_state=authority_state, operators=operators, decision_loader=decision_loader, now=now,
        )
    raise PairingRefusal('Unknown dispatch-board operation %r' % (operation,), status=422, code='unknown_operation')


def read_board(
    area_store,
    *,
    program_store=None,
    lanes_payload=None,
    project_id,
    scope='all',
    scope_basis=None,
    actor=None,
    lane_filter=None,
    area_filter=None,
    readable_area_stores=None,
    now=None,
):
    """Build dispatch-board-read-v1 joining lanes.read() + local + linked program board (read-only)."""
    now_str, now_dt = _parse_moment(_now_iso(now), 'now')
    area_snap = area_store.read_raw() if area_store is not None else None
    prog_snap = program_store.read_raw() if program_store is not None else None

    live_by_actor = {}
    for row in (lanes_payload.get('items') if isinstance(lanes_payload, dict) else []) or []:
        if isinstance(row, dict) and row.get('actor'):
            live_by_actor[row['actor']] = row

    cap_map = {}
    for src in (prog_snap, area_snap):
        if isinstance(src, dict):
            for acct, rec in (src.get('capacity') or {}).items():
                if isinstance(rec, dict):
                    _, exp_dt = _parse_moment(rec['expires_at'], 'expires_at')
                    cap_map[acct] = dict(rec, expired=(now_dt > exp_dt))

    merged_lanes_map = dispatch_pairing.merged_lanes(area_snap, prog_snap)
    merged_queues = {}
    for src in (prog_snap, area_snap):
        if isinstance(src, dict):
            for lid, q in (src.get('queues') or {}).items():
                if isinstance(q, dict):
                    merged_queues[lid] = q

    lanes_out = []
    for lid in sorted(merged_lanes_map):
        reg = merged_lanes_map[lid]
        if lane_filter and lid != lane_filter:
            continue
        if area_filter and area_filter not in (reg.get('areas') or ()):
            continue
        if scope == 'own':
            if not actor or (reg.get('actor') != actor and reg.get('lane_id') != actor):
                continue
        q = merged_queues.get(lid) or {'revision': 0, 'current': None, 'queue': []}
        cur = q.get('current')
        row = {
            'lane_id': lid,
            'actor': reg.get('actor'),
            'unix_user': reg.get('unix_user'),
            'account': reg.get('account'),
            'vendor': reg.get('vendor'),
            'model': reg.get('model'),
            'route': reg.get('route'),
            'snapshot_only': bool(reg.get('snapshot_only')),
            'done_path_pattern': reg.get('done_path_pattern'),
            'owner_scope': reg.get('owner_scope'),
            'areas': list(reg.get('areas') or ()),
            'restrictions': list(reg.get('restrictions') or ()),
            'active': bool(reg.get('active', True)),
            'capacity_note': cap_map.get(reg.get('account')),
            'revision': q.get('revision', 0),
            'current': cur,
            'queue': list(q.get('queue') or ()),
            'expected_done': cur.get('done_path') if isinstance(cur, dict) else None,
        }
        if reg.get('route') == 'orchestra' and reg.get('actor') in live_by_actor:
            live = live_by_actor[reg['actor']]
            row['live_state'] = live.get('state') or 'idle'
            row['live_source'] = 'lanes'
            row['held'] = live.get('held')
            row['flags'] = live.get('flags')
            row['last_write'] = live.get('last_write')
            row['last_write_age_seconds'] = live.get('last_write_age_seconds')
            row['needs_investigation'] = live.get('needs_investigation')
        else:
            row['live_state'] = 'working' if cur is not None else 'idle'
            row['live_source'] = 'dispatch-board'
        lanes_out.append(row)

    result = {
        'schema': 'dispatch-board-read-v1',
        'generated_at': now_str,
        'project': project_id,
        'scope': scope,
        'scope_basis': scope_basis,
        'lanes': lanes_out,
    }
    if scope == 'own':
        return result

    overrides = []
    security_clears = []
    unlinked = None
    if isinstance(area_snap, dict):
        overrides = [dict(v) for v in (area_snap.get('consumed_overrides') or {}).values()]
        security_clears = list(area_snap.get('security_clears') or [])
        unlinked = area_snap.get('unlinked')
    # Program board aggregates readable areas (Note 5 + r2-0 fail closed on corrupt area board)
    if readable_area_stores:
        unlinked_list = []
        for a_name, a_store in sorted(readable_area_stores.items()):
            a_snap = a_store.read_raw()
            if not isinstance(a_snap, dict):
                continue
            for v in (a_snap.get('consumed_overrides') or {}).values():
                overrides.append(dict(v, project=a_name))
            for sc in (a_snap.get('security_clears') or []):
                security_clears.append(dict(sc, project=a_name))
            if isinstance(a_snap.get('unlinked'), dict):
                unlinked_list.append(dict(a_snap['unlinked'], project=a_name))
        unlinked = unlinked_list

    interim_note = None
    for src in (area_snap, prog_snap):
        if isinstance(src, dict) and src.get('pm_approvals_owed_note'):
            interim_note = src['pm_approvals_owed_note']
            break
    result['capacity'] = list(cap_map.values())
    result['overrides'] = overrides
    result['security_clears'] = security_clears
    result['unlinked'] = unlinked
    result['pm_approvals_owed'] = {
        'schema': 'obligations-slot-v1',
        'status': 's2-pending',
        'items': [],
        'interim_note': interim_note,
    }
    if isinstance(area_snap, dict) and area_snap.get('coordinator_owes'):
        result['coordinator_owes'] = list(area_snap['coordinator_owes'])
    return result


def _split_seed_item(item_text):
    """Split 'kittrial-5bb.680 r5' or 'kittrial-5bb.681 PLAN r2' into (item, round)."""
    txt = str(item_text or '').strip()
    m = re.match(r'^(.+?)\s+(r\d+)\Z', txt)
    if m:
        return m.group(1).strip(), m.group(2)
    return txt, None


def _normalize_seed_moment(raw):
    s = str(raw or '').strip()
    if re.fullmatch(r'\d{4}-\d{2}-\d{2}T\d{2}:\d{2}Z', s):
        s = s[:-1] + ':00Z'
    elif re.fullmatch(r'\d{4}-\d{2}-\d{2}T\d{2}:\d{2}[+-]\d{2}:\d{2}', s):
        s = s[:-6] + ':00' + s[-6:]
    return s


def parse_seed_document(text, *, default_area='kittrial', now=None):
    """Parse a Kind: dispatch-board-v1 comment/file with deterministic normalization (§5)."""
    raw = text.strip()
    if raw.startswith('Kind: dispatch-board-v1'):
        _, _, raw = raw.partition('\n')
    doc = export_requirements.parse_json(raw)
    if not isinstance(doc, dict) or doc.get('schema') != 'dispatch-board-v1':
        raise ValueError('Seed document must have schema "dispatch-board-v1"')
    area = str(doc.get('area') or default_area).strip()
    now_str = _now_iso(now or _normalize_seed_moment(doc.get('as_of')))
    digest = hashlib.sha256(canonical_bytes(doc)).hexdigest()

    capacities = []
    for cap in (doc.get('capacity') or []):
        exp_str, _ = _parse_moment(_normalize_seed_moment(cap['expires']), 'capacity.expires')
        capacities.append({
            'account': cap['account'].strip(),
            'note': cap['note'].strip(),
            'expires_at': exp_str,
        })

    lanes = []
    for idx, l in enumerate(doc.get('lanes') or []):
        v_raw = str(l.get('vendor') or '').strip().lower()
        if v_raw not in SEED_VENDOR_MAP:
            raise ValueError('Unmapped seed vendor %r on lane %r' % (l.get('vendor'), l.get('lane')))
        vendor, model = SEED_VENDOR_MAP[v_raw]
        r_raw = str(l.get('route') or '').strip().lower()
        if r_raw not in SEED_ROUTE_MAP:
            raise ValueError('Unmapped seed route %r on lane %r' % (l.get('route'), l.get('lane')))
        route, snap_only = SEED_ROUTE_MAP[r_raw]
        lane_id = str(l['lane']).strip()
        unix_user = str(l['unix_user']).strip()

        def norm_entry(e, slot_name):
            if e is None:
                return None
            item_raw = str(e.get('item') or '').strip()
            item_id, rnd = _split_seed_item(item_raw)
            role_raw = str(e.get('role') or 'build').strip().lower()
            if role_raw not in SEED_ROLE_MAP:
                raise ValueError('Unmapped seed role %r on lane %r' % (e.get('role'), lane_id))
            role, is_sec, scope_note = SEED_ROLE_MAP[role_raw]
            return {
                'entry_id': 'seed-%s-%s' % (lane_id, slot_name),
                'area': area,
                'item': item_id,
                'round': rnd,
                'role': role,
                'security': is_sec,
                'scope_note': scope_note,
                'brief_path': e.get('brief'),
                'done_path': e.get('done'),
                'waits_on': e.get('waits_on'),
                'note': e.get('note') or e.get('by'),
                'builder_lane': lane_id if role in ('build', 'plan') else None,
                'builder_vendor': vendor if role in ('build', 'plan') else None,
                'reviewer_vendor': vendor if role in ('review', 'delta') else None,
            }

        cur_norm = norm_entry(l.get('current'), 'current')
        q_norm = [norm_entry(qe, 'q%d' % qi) for qi, qe in enumerate(l.get('queue') or [])]
        is_shared = (lane_id in ('agyim', 'opusrev', 'agyrev', 'codexrev'))
        lanes.append({
            'lane_id': lane_id,
            'actor': (lane_id + '-actor') if route == 'orchestra' else None,
            'unix_user': unix_user,
            'account': '%s-%s' % (model, lane_id),
            'vendor': vendor,
            'model': model,
            'route': route,
            'snapshot_only': snap_only,
            'done_path_pattern': None,
            'owner_scope': 'shared' if is_shared else ('area:' + area),
            'areas': [area],
            'restrictions': [],
            'active': True,
            'current': cur_norm,
            'queue': q_norm,
        })

    return {
        'area': area,
        'digest': digest,
        'as_of': now_str,
        'capacities': capacities,
        'lanes': lanes,
        'pm_owes_note': doc.get('pm_owes_kittrial'),
        'coordinator_owes': doc.get('coordinator_owes') or [],
    }


def parse_request_payload(text):
    """Parse a JSON dispatch-board request attachment via export_requirements.parse_json."""
    obj = export_requirements.parse_json(text)
    if not isinstance(obj, dict):
        raise PairingRefusal('Dispatch-board payload must be a JSON object', status=422, code='invalid_field')
    return obj
