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
PROGRAM_EVER_FILE = '.dispatch-program-ever.json'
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
    'program_ever',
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
    'c3_area_invalidations',
    'pending_security_latches',
    'resolved_pending_security_latches',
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
        'program_ever': False,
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
        'c3_area_invalidations': {},
        'pending_security_latches': {},
        'resolved_pending_security_latches': {},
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
    if 'program_ever' in record and type(record.get('program_ever')) is not bool:
        raise ValueError('Dispatch board program_ever must be boolean')
    for dict_key in ('lanes', 'capacity', 'queues', 'completed_entries', 'sticky_security',
                     'build_attributions', 'review_attributions', 'consumed_overrides'):
        if not isinstance(record.get(dict_key), dict):
            raise ValueError('Dispatch board %s must be an object' % dict_key)
    if not isinstance(record.get('security_clears'), list):
        raise ValueError('Dispatch board security_clears must be a list')
    if 'c3_area_invalidations' in record and not isinstance(record.get('c3_area_invalidations'), dict):
        raise ValueError('Dispatch board c3_area_invalidations must be an object')
    if 'pending_security_latches' in record and not isinstance(record.get('pending_security_latches'), dict):
        raise ValueError('Dispatch board pending_security_latches must be an object')
    if 'resolved_pending_security_latches' in record and not isinstance(record.get('resolved_pending_security_latches'), dict):
        raise ValueError('Dispatch board resolved_pending_security_latches must be an object')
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
        """Read and validate snapshot AND journal entries, or return None if unconfigured (C04/R5)."""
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
            if self.journal_dir.exists():
                if not self.journal_dir.is_dir():
                    raise ValueError('Dispatch board journal path is not a directory')
                for jf in sorted(self.journal_dir.iterdir()):
                    if jf.is_symlink():
                        raise ValueError('Dispatch board journal entry %s must not be a symlink' % jf.name)
                    if coordination.is_temporary(jf.name) or jf.name.endswith('.tmp'):
                        continue
                    if not jf.name.endswith('.json') or not jf.is_file():
                        raise ValueError('Unexpected entry in dispatch board journal: %s' % jf.name)
                    rec = export_requirements.parse_json(read_regular_text(jf))
                    validate_board_journal_entry(rec, jf.name)
        except PairingRefusal:
            raise
        except Exception as err:
            raise PairingRefusal(
                'Pairing refused: configured dispatch board registry cannot be verified (%s); '
                'repair or re-target the registry before proceeding.' % err,
                status=409, code='corrupt_registry',
            ) from None
        return data

    def write_snapshot_and_journal(self, snapshot, journal_entry):
        if read_program_ever_history(self.project_path, self.project_id) and snapshot.get('program_ever') is not True:
            snapshot = copy.deepcopy(snapshot)
            snapshot['program_ever'] = True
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
            journal = entry.get('journal')
            if journal is not None:
                if not isinstance(journal, dict):
                    raise ValueError('Dispatch board journal must be an object')
                for fname, rec in journal.items():
                    validate_board_journal_entry(rec, fname)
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


def area_may_have_board(root, path, name):
    """Portable (no-fcntl) B4 option (b) / C3 dispatch-board discovery.

    Safe on BOTH POSIX and Windows (used by endpoint.py and http_service.py without importing endpoint/fcntl).
    Returns True (active_candidate) iff:
    (1) This area's own HostDispatchStore has any board marker (.dispatch-board.json or .dispatch-board,
        including symlinks); OR
    (2) ANY sibling project directory under root/projects has a board marker (HostDispatchStore.exists()).
    Because BOARD_TOP_KEYS has no key marking a board as a program's board and evaluate_board_activation
    activates LIVE links whenever program_board is not None (even with lanes={}), any board marker under
    root/projects forces the full reference read (PM ruling 2026-12-12, 01a2679e-fe2f, option (b)).
    Any OSError inspecting markers raises PairingRefusal (status=503, fail closed).
    """
    area_store = HostDispatchStore(path, name)
    try:
        if area_store.exists():
            return True
    except OSError as err:
        raise PairingRefusal(
            'Pairing refused: dispatch board path for %s cannot be verified (%s)' % (name, err),
            status=503, code='corrupt_board',
        ) from None

    proj_root = Path(root) / 'projects'
    try:
        if not proj_root.is_dir():
            return False
        children = list(proj_root.iterdir())
    except OSError as err:
        raise PairingRefusal(
            'Pairing refused: projects directory cannot be verified for %s (%s)' % (name, err),
            status=503, code='corrupt_board',
        ) from None

    for child in children:
        try:
            if child == Path(path) or not child.is_dir():
                continue
            if HostDispatchStore(child, child.name).exists():
                return True
        except OSError as err:
            raise PairingRefusal(
                'Pairing refused: dispatch board discovery failed for %s (%s)' % (name, err),
                status=503, code='corrupt_board',
            ) from None
    return False


def validate_program_ever_history(record, *, expected_project=None):
    """Validate .dispatch-program-ever.json write-once acceptance history marker (D03 / R3 / [B])."""
    if not isinstance(record, dict):
        raise ValueError('Program history marker must be a JSON object')
    unknown = set(record) - {'schema_version', 'project', 'program_ever', 'program', 'recorded_at'}
    if unknown:
        raise ValueError('Program history marker has unknown keys: ' + ', '.join(sorted(unknown)))
    if type(record.get('schema_version')) is not int or record['schema_version'] != 1:
        raise ValueError('Program history marker must have schema_version 1')
    proj = record.get('project')
    if not isinstance(proj, str) or not proj.strip():
        raise ValueError('Program history marker missing valid project')
    if expected_project is not None and proj != expected_project:
        raise ValueError('Program history marker project mismatch: %r != %r' % (proj, expected_project))
    if record.get('program_ever') is not True:
        raise ValueError('Program history marker program_ever must be true')
    return record


def read_program_ever_history(project_path, project_id):
    """D03 / R3: Read write-once program acceptance history independently of board activation."""
    mpath = Path(project_path) / PROGRAM_EVER_FILE
    if mpath.is_symlink():
        raise PairingRefusal(
            'Pairing refused: program acceptance history marker for %s is a symlink' % project_id,
            status=409, code='corrupt_registry',
        )
    if not mpath.exists():
        return False
    try:
        data = export_requirements.parse_json(read_regular_text(mpath))
        validate_program_ever_history(data, expected_project=str(project_id))
    except PairingRefusal:
        raise
    except Exception as err:
        raise PairingRefusal(
            'Pairing refused: program acceptance history marker for %s cannot be verified (%s)'
            % (project_id, err),
            status=409, code='corrupt_registry',
        ) from None
    return True


def mark_program_ever_history(project_path, project_id, *, program=None, now=None):
    """D03 / R3: Durably record write-once program acceptance history WITHOUT activating a dispatch board."""
    mpath = Path(project_path) / PROGRAM_EVER_FILE
    if mpath.is_symlink():
        raise PairingRefusal(
            'Pairing refused: program acceptance history marker for %s is a symlink' % project_id,
            status=409, code='corrupt_registry',
        )
    if mpath.exists():
        read_program_ever_history(project_path, project_id)
        return False
    rec = {
        'schema_version': 1,
        'project': str(project_id),
        'program_ever': True,
        'program': program,
        'recorded_at': _now_iso(now),
    }
    validate_program_ever_history(rec, expected_project=str(project_id))
    coordination.atomic(mpath, rec)
    return True


def backup_files(project_path):
    """Collect .dispatch-board.json, .dispatch-program-ever.json, and flat .dispatch-board/*.json for admin.py backup."""
    path = Path(project_path)
    out = {}
    pe_path = path / PROGRAM_EVER_FILE
    if pe_path.is_symlink():
        raise ValueError('Program history marker must not be a symlink')
    if pe_path.exists():
        pe_data = export_requirements.parse_json(read_regular_text(pe_path))
        validate_program_ever_history(pe_data)
        out[PROGRAM_EVER_FILE] = pe_data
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


def mark_program_ever(area_store, *, program=None, now=None):
    """E4: write-once program_ever latch on area board; never cleared, not even by restore."""
    if area_store is None:
        return False
    if isinstance(area_store, HostDispatchStore):
        mark_program_ever_history(area_store.project_path, area_store.project_id, program=program, now=now)
    snap = area_store.read_raw()
    if isinstance(snap, dict) and snap.get('program_ever') is True:
        return False
    if snap is None:
        snap = empty_board(area_store.project_id)
    now_str = _now_iso(now)
    snap['program_ever'] = True
    snap['revision'] += 1
    area_store.write_snapshot_and_journal(snap, {
        'schema_version': 1,
        'kind': 'dispatch-unlink-v1',
        'action': 'mark-program-ever',
        'project': area_store.project_id,
        'program': program,
        'recorded_at': now_str,
    })
    return True


def merge_restored_board_state(live_snap, backup_snap, *, project_id):
    """R10 / Q6 / [B] / E4: restore NEVER rewinds consumed_overrides, sticky_security,
    unlink records, or program_ever, and reports each item it preserved."""
    reports = []
    if not isinstance(live_snap, dict) or live_snap.get('project') != project_id:
        return (copy.deepcopy(backup_snap) if isinstance(backup_snap, dict) else None), reports
    if backup_snap is None:
        # Older backup lacked .dispatch-board.json completely: preserve live security fields in place and report
        preserved = copy.deepcopy(live_snap)
        for ref in sorted((live_snap.get('consumed_overrides') or {})):
            reports.append({
                'field': 'consumed_override', 'key': ref,
                'message': 'WARNING: restore preserved consumed_override %s (older backup lacked board; would have re-armed override)' % ref,
            })
        for tid, st in sorted((live_snap.get('sticky_security') or {}).items()):
            if not isinstance(st, dict):
                continue
            if st.get('cleared') is True:
                reports.append({
                    'field': 'sticky_security', 'key': tid,
                    'message': 'WARNING: restore preserved attested security clear for %s (older backup lacked board)' % tid,
                })
            elif st.get('security') is True and not st.get('cleared'):
                reports.append({
                    'field': 'sticky_security', 'key': tid,
                    'message': 'WARNING: restore preserved sticky_security for %s (older backup lacked board)' % tid,
                })
        live_clears_nb = [c for c in (live_snap.get('security_clears') or []) if isinstance(c, dict)]
        if live_clears_nb:
            reports.append({
                'field': 'sticky_security', 'key': 'security_clears',
                'message': 'WARNING: restore preserved security_clears ledger entries for %s (older backup lacked board)' % project_id,
            })
        for pk in sorted((live_snap.get('pending_security_latches') or {})):
            reports.append({
                'field': 'sticky_security', 'key': 'pending:' + str(pk),
                'message': 'WARNING: restore preserved pending security latch %s for %s (older backup lacked board)' % (pk, project_id),
            })
        if live_snap.get('unlinked') is not None or live_snap.get('retired_unlinks'):
            reports.append({
                'field': 'unlink', 'key': project_id,
                'message': 'WARNING: restore preserved unlink records for %s (older backup lacked board)' % project_id,
            })
        for a_name in sorted((live_snap.get('c3_area_invalidations') or {})):
            reports.append({
                'field': 'unlink', 'key': 'c3:' + str(a_name),
                'message': 'WARNING: restore preserved durable C3 shared-lane invalidation for area %s in %s (older backup lacked board)' % (a_name, project_id),
            })
        if live_snap.get('program_ever') is True:
            reports.append({
                'field': 'program_ever', 'key': project_id,
                'message': 'WARNING: restore preserved program_ever=true for %s (older backup lacked board)' % project_id,
            })
        return preserved, reports

    merged = copy.deepcopy(backup_snap)
    if merged.get('project') != project_id:
        # Restoring a backup of another project under a new name leaves project mismatch (R3 INDETERMINATE)
        return merged, reports

    # 1. Q6: consumed_overrides never rewound (union of refs and stages)
    live_ovs = live_snap.get('consumed_overrides') or {}
    bak_ovs = merged.setdefault('consumed_overrides', {})
    for ref, live_ov in sorted(live_ovs.items()):
        if not isinstance(live_ov, dict):
            continue
        bak_ov = bak_ovs.get(ref)
        if not isinstance(bak_ov, dict):
            bak_ovs[ref] = copy.deepcopy(live_ov)
            reports.append({
                'field': 'consumed_override', 'key': ref,
                'message': 'WARNING: restore preserved consumed_override %s (backup would have re-armed override)' % ref,
            })
        else:
            live_stages = dict(live_ov.get('stages') or {})
            bak_stages = dict(bak_ov.get('stages') or {})
            missing_stages = {k: v for k, v in live_stages.items() if k not in bak_stages}
            if missing_stages:
                merged_stages = dict(bak_stages)
                merged_stages.update(live_stages)
                bak_ovs[ref] = dict(live_ov, stages=merged_stages)
                reports.append({
                    'field': 'consumed_override', 'key': ref,
                    'message': 'WARNING: restore preserved consumed_override %s stages %s (backup would have re-armed)'
                               % (ref, ', '.join(sorted(missing_stages))),
                })

    # 2. [B] / C08: sticky_security never rewound (preserve BOTH active latches AND live attested clears!)
    live_sec = live_snap.get('sticky_security') or {}
    bak_sec = merged.setdefault('sticky_security', {})
    for tid, live_st in sorted(live_sec.items()):
        if not isinstance(live_st, dict):
            continue
        bak_st = bak_sec.get(tid)
        if live_st.get('cleared') is True:
            if bak_st != live_st:
                bak_sec[tid] = copy.deepcopy(live_st)
                reports.append({
                    'field': 'sticky_security', 'key': tid,
                    'message': 'WARNING: restore preserved attested security clear for %s (backup would have displaced clear)' % tid,
                })
        elif live_st.get('security') is True and not live_st.get('cleared'):
            if not (isinstance(bak_st, dict) and bak_st.get('security') is True and not bak_st.get('cleared')):
                bak_sec[tid] = copy.deepcopy(live_st)
                reports.append({
                    'field': 'sticky_security', 'key': tid,
                    'message': 'WARNING: restore preserved sticky_security for %s (backup would have rewound security state)' % tid,
                })
    # Preserve security_clears ledger entries monotonically
    live_clears = [c for c in (live_snap.get('security_clears') or []) if isinstance(c, dict)]
    bak_clears = [c for c in (merged.get('security_clears') or []) if isinstance(c, dict)]
    clears_by_key = {}
    for c in bak_clears + live_clears:
        ckey = c.get('decision_ref') or json.dumps(c, sort_keys=True)
        clears_by_key[ckey] = copy.deepcopy(c)
    merged_clears = list(clears_by_key.values())
    if merged_clears != bak_clears:
        merged['security_clears'] = merged_clears
        reports.append({
            'field': 'sticky_security', 'key': 'security_clears',
            'message': 'WARNING: restore preserved security_clears ledger entries for %s' % project_id,
        })
    # D06 / B8: Preserve durable resolved_pending_security_latches monotonically AND never let backup
    # resurrect a pending latch that live state already resolved.
    # B8: resolved_pending_security_latches is the ONLY affirmative evidence to drop a backup pending key!
    live_resolved = live_snap.get('resolved_pending_security_latches') or {}
    bak_resolved = merged.setdefault('resolved_pending_security_latches', {})
    if isinstance(live_resolved, dict):
        for rk, rv in sorted(live_resolved.items()):
            if bak_resolved.get(rk) != rv:
                bak_resolved[rk] = copy.deepcopy(rv)
    live_pending = live_snap.get('pending_security_latches')
    live_pending_map = live_pending if isinstance(live_pending, dict) else {}
    bak_pending = merged.setdefault('pending_security_latches', {})
    # Drop a backup pending key ONLY when live state explicitly recorded its resolution.
    for pk in sorted(list(bak_pending.keys())):
        if pk in bak_resolved:
            bak_pending.pop(pk, None)
            reports.append({
                'field': 'sticky_security', 'key': 'resolved_pending:' + str(pk),
                'message': 'WARNING: restore refused to resurrect resolved pending security latch %s for %s' % (pk, project_id),
            })
        elif pk not in live_pending_map:
            reports.append({
                'field': 'sticky_security', 'key': 'retained_pending:' + str(pk),
                'message': 'WARNING: restore retained unresolved backup pending security latch %s for %s (no resolution record)' % (pk, project_id),
            })
    # Preserve any unresolved live pending latches missing from backup
    for pk, pv in sorted(live_pending_map.items()):
        if bak_pending.get(pk) != pv:
            bak_pending[pk] = copy.deepcopy(pv)
            reports.append({
                'field': 'sticky_security', 'key': 'pending:' + str(pk),
                'message': 'WARNING: restore preserved pending security latch %s for %s' % (pk, project_id),
            })

    # 3. [B] / C08: unlink records (unlinked + retired_unlinks) never rewound, overwritten, or resurrected
    live_retired = [r for r in (live_snap.get('retired_unlinks') or []) if isinstance(r, dict)]
    bak_retired = [r for r in (merged.get('retired_unlinks') or []) if isinstance(r, dict)]
    retired_by_ref = {}
    for r in bak_retired + live_retired:
        key = r.get('decision_ref') or json.dumps(r, sort_keys=True)
        retired_by_ref[key] = copy.deepcopy(r)
    merged_retired = list(retired_by_ref.values())
    if merged_retired != bak_retired:
        merged['retired_unlinks'] = merged_retired
        reports.append({
            'field': 'unlink', 'key': 'retired_unlinks',
            'message': 'WARNING: restore preserved retired_unlinks ledger entries for %s (backup would have displaced/rewound retired_unlinks)'
                       % project_id,
        })
    live_un = live_snap.get('unlinked')
    bak_un = merged.get('unlinked')
    # Never let backup resurrect an already-retired unlink!
    if isinstance(bak_un, dict) and bak_un.get('decision_ref') in retired_by_ref:
        merged['unlinked'] = copy.deepcopy(live_un) if isinstance(live_un, dict) else None
        reports.append({
            'field': 'unlink', 'key': bak_un.get('decision_ref') or 'unlinked',
            'message': 'WARNING: restore refused to resurrect retired unlink %s for %s' % (bak_un.get('decision_ref'), project_id),
        })
    elif isinstance(live_un, dict) and bak_un != live_un:
        merged['unlinked'] = copy.deepcopy(live_un)
        reports.append({
            'field': 'unlink', 'key': live_un.get('decision_ref') or 'unlinked',
            'message': 'WARNING: restore preserved active unlink record %s for %s (backup would have rewound unlink)'
                       % (live_un.get('decision_ref'), project_id),
        })

    # 3b. C08 / C3: durable shared lane-set area invalidations never rewound
    live_c3 = live_snap.get('c3_area_invalidations') or {}
    if isinstance(live_c3, dict) and live_c3:
        bak_c3 = merged.setdefault('c3_area_invalidations', {})
        for a_name, live_inv in sorted(live_c3.items()):
            if not isinstance(live_inv, dict):
                continue
            bak_inv = bak_c3.get(a_name)
            live_rev = live_inv.get('last_listed_revision')
            bak_rev = bak_inv.get('last_listed_revision') if isinstance(bak_inv, dict) else -1
            live_at = str(live_inv.get('last_listed_at') or '')
            bak_at = str(bak_inv.get('last_listed_at') or '') if isinstance(bak_inv, dict) else ''
            if (not isinstance(bak_inv, dict)
                    or (isinstance(live_rev, int) and (not isinstance(bak_rev, int) or live_rev > bak_rev))
                    or (live_at > bak_at)):
                bak_c3[a_name] = copy.deepcopy(live_inv)
                reports.append({
                    'field': 'unlink', 'key': 'c3:' + str(a_name),
                    'message': 'WARNING: restore preserved durable C3 shared-lane invalidation for area %s in %s' % (a_name, project_id),
                })

    # 4. [B] / E4: write-once program_ever never cleared
    if live_snap.get('program_ever') is True and merged.get('program_ever') is not True:
        merged['program_ever'] = True
        reports.append({
            'field': 'program_ever', 'key': project_id,
            'message': 'WARNING: restore preserved program_ever=true for %s (backup would have cleared program_ever)' % project_id,
        })

    return merged, reports


def _compat_decision(
    *,
    area_project,
    area_board=None,
    program_board=None,
    unlink_program_board=None,
    linked_program=None,
    link_state=None,
    link_accepted_at=None,
    program_ref_count=None,
    program_ever=False,
    r3_state=None,
    caller=None,
    is_pm=False,
    writer_principal=None,
    authority_state=None,
    operators=None,
    web_operators=None,
    owners=None,
    target_project=None,
):
    """Build an AuthorityDecision via dispatch_authority.decide_authority() for legacy direct callers."""
    import dispatch_authority

    princ = writer_principal
    eff_ops = operators
    if princ is None:
        if is_pm and caller:
            princ = dispatch_authority.Principal(
                route='host', kind='host', verified_id=caller, actor=caller, verified=True,
            )
            eff_ops = list(operators or ()) + [caller]
        elif caller:
            princ = dispatch_authority.Principal(
                route='web', kind='session', verified_id=None, actor=caller, verified=False,
            )
    if r3_state == 'LIVE' and link_state is None and linked_program:
        ev = dispatch_authority.LinkEvidence(
            discovery='active_candidate', area_board=area_board, program_board=program_board,
            unlink_program_board=unlink_program_board, linked_program=linked_program,
            link_state='linked', link_accepted_at=link_accepted_at, program_ref_count=1,
            program_ever_history=bool(program_ever),
        )
    elif r3_state == 'STANDALONE' and link_state is None:
        ev = dispatch_authority.LinkEvidence(
            discovery='active_candidate', area_board=area_board, program_board=None,
            unlink_program_board=None, linked_program=None,
            link_state=None, link_accepted_at=None, program_ref_count=0,
            program_ever_history=False,
        )
    elif r3_state == 'INDETERMINATE' and link_state is None:
        ev = dispatch_authority.LinkEvidence(
            discovery='active_candidate', area_board=area_board, program_board=program_board,
            unlink_program_board=unlink_program_board, linked_program=linked_program,
            link_state='unverified', link_accepted_at=link_accepted_at, program_ref_count=program_ref_count,
            program_ever_history=True,
        )
    else:
        ev = dispatch_authority.LinkEvidence(
            discovery='active_candidate', area_board=area_board, program_board=program_board,
            unlink_program_board=unlink_program_board, linked_program=linked_program,
            link_state=link_state, link_accepted_at=link_accepted_at, program_ref_count=program_ref_count,
            program_ever_history=bool(program_ever),
        )
    dec = dispatch_authority.decide_authority(
        backend='canonical',
        principal_evidence=princ,
        area_project=area_project or '',
        target_project=target_project,
        target_scope=('shared' if (target_project and linked_program and target_project == linked_program) else 'area'),
        evidence=ev,
        authority_state=authority_state,
        operators=eff_ops,
        web_operators=web_operators,
        owners=owners,
    )
    if is_pm and not dec.is_pm and dec.r3_state != 'INDETERMINATE':
        import dataclasses
        dec = dataclasses.replace(dec, is_pm=True, is_area_coord=True)
    return dec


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
        # D02 / decision-711: InProcessBackend holds no native bilateral reference records and MUST NEVER
        # derive LIVE or infer program_ref_count=1 from a stored summary. Fail closed -> INDETERMINATE!
        return {'program': None, 'link_state': 'inprocess_unverified', 'link_accepted_at': None, 'program_ref_count': None}

    if area_ref_items is None:
        # D03 / R5: Distinguish an unread/unavailable area reference source from an inspected empty one!
        return {'program': None, 'link_state': 'unverified', 'link_accepted_at': None, 'program_ref_count': None}

    member_items = [
        item for item in area_ref_items
        if isinstance(item, dict) and item.get('key') == program_links.MEMBER_OF
    ]
    if not member_items:
        return {'program': None, 'link_state': None, 'link_accepted_at': None, 'program_ref_count': 0}
    if len(member_items) >= 2:
        # R3: two or more program references -> INDETERMINATE!
        return {'program': None, 'link_state': 'ambiguous', 'link_accepted_at': None, 'program_ref_count': len(member_items)}
    member_item = member_items[0]
    rec = member_item.get('record') if isinstance(member_item.get('record'), dict) else {}
    stmt = rec.get('statement') if isinstance(rec.get('statement'), str) else (rec.get('body') or '')
    program_name = None
    for line in str(stmt).splitlines():
        if line.strip().startswith('Program:'):
            program_name = line.split(':', 1)[1].strip()
            break
    if not program_name:
        return {'program': None, 'link_state': 'not-accepted', 'link_accepted_at': None, 'program_ref_count': 1}
    memberships, users = program_links.link_people(authority_state, {program_name, area_id})
    if member_item.get('state') == 'superseded':
        return {'program': program_name, 'link_state': 'superseded',
                'link_accepted_at': member_item.get('accepted_at'), 'program_ref_count': 1}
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
        return {'program': program_name, 'link_state': ls, 'link_accepted_at': member_item.get('accepted_at'), 'program_ref_count': 1}
    ls = program_view.link_state(program_name, area_id, prog_item, member_item, memberships, users)
    # Record newest acceptance timestamp when link sides exist (for C3 durable unlink invalidation)
    acc_times = [t for t in (member_item.get('accepted_at'), prog_item.get('accepted_at'))
                 if isinstance(t, str) and t.strip()]
    link_accepted_at = max(acc_times) if acc_times else None
    return {'program': program_name, 'link_state': ls, 'link_accepted_at': link_accepted_at, 'program_ref_count': 1}


def retire_unlink_if_linked(area_store, *, link_state, linked_program=None, now=None):
    """Condition C3 / cx2 / E4: durably retire an old dispatch-unlink-v1 when a live re-link is observed,
    and set write-once program_ever=True so a later lost reference cannot revert to STANDALONE."""
    if link_state != 'linked' or area_store is None:
        return False
    snap = area_store.read_raw()
    if not isinstance(snap, dict):
        return False
    if not isinstance(snap.get('unlinked'), dict):
        if snap.get('program_ever') is not True:
            mark_program_ever(area_store, program=linked_program, now=now)
        return False
    now_str = _now_iso(now)
    old = dict(snap['unlinked'])
    retired = dict(old, retired_at=now_str, retired_reason='live-relink',
                   retired_program=linked_program or old.get('program'))
    snap.setdefault('retired_unlinks', []).append(retired)
    snap['unlinked'] = None
    snap['pairing_ever_active'] = True
    snap['program_ever'] = True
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


def _writer_auth_payload(writer_principal, *, operators=None, web_operators=None, owners=None, authority_state=None):
    if writer_principal is None:
        return None
    import dispatch_authority
    return dispatch_authority.serialize_writer_authority(
        writer_principal, operators=operators, web_operators=web_operators,
        owners=owners, authority_state=authority_state,
    )


def lane_set(
    store,
    lane_payload,
    *,
    caller,
    is_pm=False,
    is_area_coord=False,
    reason=None,
    other_store=None,
    writer_principal=None,
    operators=None,
    web_operators=None,
    owners=None,
    authority_state=None,
    now=None,
):
    """Register or update a lane (enforcing PM Ruling 2, C3, C4, M5, C07/R9 fail-closed default)."""
    if not (is_area_coord or is_pm):
        raise PairingRefusal(
            'Dispatch write refused: area coordinator or PM standing is required to register or edit a lane.',
            status=403, code='forbidden',
        )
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
    wa = _writer_auth_payload(
        writer_principal, operators=operators, web_operators=web_operators,
        owners=owners, authority_state=authority_state,
    )
    if identity_changed:
        rec['identity_edited'] = True
        rec['identity_writer_authority'] = wa
    elif existing is not None and existing.get('identity_edited'):
        rec['identity_edited'] = True
        rec['identity_writer_authority'] = existing.get('identity_writer_authority')
    snap['lanes'][lane_id] = rec
    # X3: every area-store write sets pairing_ever_active = True;
    # C08 / C3: local lane-set moves active unlink into retired_unlinks before clearing it;
    # shared lane-set durably records C3 area invalidation so later area removal never revives the unlink!
    if rec['owner_scope'] != 'shared':
        snap['pairing_ever_active'] = True
        if isinstance(snap.get('unlinked'), dict):
            old_u = dict(snap['unlinked'])
            snap.setdefault('retired_unlinks', []).append(dict(
                old_u, retired_at=now_str, retired_reason='local-lane-set', retired_lane=lane_id,
            ))
        snap['unlinked'] = None
    else:
        c3_map = snap.setdefault('c3_area_invalidations', {})
        for listed_area in rec['areas']:
            c3_map[listed_area] = {
                'last_listed_revision': rec['lane_revision'],
                'last_listed_at': now_str,
                'lane_id': lane_id,
            }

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
            'writer_authority': wa,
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
        if wa is not None:
            journal_entry['writer_authority'] = wa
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


def record_pending_security_latch(area_store, op_key, *, caller, parent=None, source='label', now=None):
    """C05 / R7: persist recoverable pending security latch BEFORE native bd create runs."""
    now_str = _now_iso(now)
    snap = area_store.read_raw()
    if snap is None:
        snap = empty_board(area_store.project_id)
    pending = snap.setdefault('pending_security_latches', {})
    rec = {'op_key': str(op_key), 'caller': caller, 'parent': parent, 'source': source, 'recorded_at': now_str}
    pending[str(op_key)] = rec
    snap['pairing_ever_active'] = True
    snap['revision'] += 1
    area_store.write_snapshot_and_journal(snap, {
        'schema_version': 1, 'kind': 'sticky-security-v1', 'action': 'pending',
        'project': area_store.project_id, 'op_key': str(op_key), 'parent': parent,
        'source': source, 'set_by': caller, 'set_at': now_str,
    })
    return rec


def clear_pending_security_latch(area_store, op_key, *, caller, now=None):
    """C05 / R7 / D06: clear a pending security latch when native bd create fails pre-commit and record resolution."""
    now_str = _now_iso(now)
    snap = area_store.read_raw()
    if not isinstance(snap, dict):
        return False
    pending = snap.get('pending_security_latches')
    if not isinstance(pending, dict) or str(op_key) not in pending:
        return False
    pending.pop(str(op_key), None)
    snap.setdefault('resolved_pending_security_latches', {})[str(op_key)] = {
        'resolved_at': now_str, 'task_id': None, 'reason': 'cleared', 'resolved_by': caller,
    }
    snap['revision'] += 1
    area_store.write_snapshot_and_journal(snap, {
        'schema_version': 1, 'kind': 'sticky-security-v1', 'action': 'clear-pending',
        'project': area_store.project_id, 'op_key': str(op_key),
        'set_by': caller, 'set_at': now_str,
    })
    return True


def reconcile_pending_security_latch(area_store, op_key, task_id, *, caller, source='label', now=None):
    """D12 / R7: Recover/reconcile an unresolved pending create latch once the created canonical task_id is known."""
    if not isinstance(op_key, str) or not op_key.strip():
        raise PairingRefusal('Pending security latch op_key is required', status=422, code='invalid_field')
    if not isinstance(task_id, str) or not task_id.strip():
        raise PairingRefusal('Canonical task_id is required to reconcile pending security latch',
                             status=422, code='invalid_field')
    return latch_sticky_security(
        area_store, task_id.strip(), caller=caller, source=source, clear_pending_key=op_key.strip(), now=now,
    )


def latch_sticky_security(area_store, task_id, *, caller, source='queue', clear_pending_key=None, now=None):
    """Persist sticky_security[task_id]=True and pairing_ever_active=True in area store (M1/X1/X3/X8/C05/D06)."""
    now_str = _now_iso(now)
    snap = area_store.read_raw()
    if snap is None:
        snap = empty_board(area_store.project_id)
    pending_cleared = False
    if clear_pending_key is not None and isinstance(snap.get('pending_security_latches'), dict):
        if str(clear_pending_key) in snap['pending_security_latches']:
            snap['pending_security_latches'].pop(str(clear_pending_key), None)
            snap.setdefault('resolved_pending_security_latches', {})[str(clear_pending_key)] = {
                'resolved_at': now_str, 'task_id': task_id, 'reason': 'latched', 'resolved_by': caller,
            }
            pending_cleared = True
    cur = snap['sticky_security'].get(task_id)
    if isinstance(cur, dict) and cur.get('security') is True and not cur.get('cleared'):
        if not snap.get('pairing_ever_active') or pending_cleared:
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


def latch_sticky_security_batch(area_store, task_ids, *, caller, source='label', clear_pending_key=None, now=None):
    """D04: Atomically latch sticky_security for one or more canonical task IDs in a single commit."""
    unique_tids = list(dict.fromkeys(t.strip() for t in (task_ids or ()) if isinstance(t, str) and t.strip()))
    if not unique_tids:
        return []
    if len(unique_tids) == 1:
        latch_sticky_security(
            area_store, unique_tids[0], caller=caller, source=source,
            clear_pending_key=clear_pending_key, now=now,
        )
        return unique_tids
    now_str = _now_iso(now)
    snap = area_store.read_raw()
    if snap is None:
        snap = empty_board(area_store.project_id)
    pending_cleared = False
    if clear_pending_key is not None and isinstance(snap.get('pending_security_latches'), dict):
        if str(clear_pending_key) in snap['pending_security_latches']:
            snap['pending_security_latches'].pop(str(clear_pending_key), None)
            snap.setdefault('resolved_pending_security_latches', {})[str(clear_pending_key)] = {
                'resolved_at': now_str, 'task_id': unique_tids[0], 'reason': 'latched', 'resolved_by': caller,
            }
            pending_cleared = True
    changed = pending_cleared or not snap.get('pairing_ever_active')
    for tid in unique_tids:
        cur = snap['sticky_security'].get(tid)
        if not (isinstance(cur, dict) and cur.get('security') is True and not cur.get('cleared')):
            snap['sticky_security'][tid] = {
                'security': True, 'set_at': now_str, 'set_by': caller, 'source': source, 'cleared': False,
            }
            changed = True
    if changed:
        snap['pairing_ever_active'] = True
        snap['revision'] += 1
        area_store.write_snapshot_and_journal(snap, {
            'schema_version': 1, 'kind': 'sticky-security-v1', 'action': 'batch',
            'project': area_store.project_id, 'task_ids': unique_tids,
            'source': source, 'set_by': caller, 'set_at': now_str,
        })
    return unique_tids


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


def _snapshot_lane_vendor_provenance(lane_rec):
    """D08: Snapshot immutable lane vendor & identity-edit provenance at the FIRST vendor copy."""
    if not isinstance(lane_rec, dict):
        return None
    prov = {
        'lane_id': lane_rec.get('lane_id'),
        'vendor': lane_rec.get('vendor'),
        'owner_scope': lane_rec.get('owner_scope'),
        'identity_edited': bool(lane_rec.get('identity_edited') is True),
    }
    if lane_rec.get('identity_edited') is True:
        prov['identity_writer_authority'] = copy.deepcopy(lane_rec.get('identity_writer_authority'))
    return prov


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
    vendor_prov = _snapshot_lane_vendor_provenance(lane_rec) if (not builder_info and role in ('build', 'plan')) else (
        _snapshot_lane_vendor_provenance(lane_rec) if is_review else None
    )

    out_entry = {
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
    if vendor_prov is not None:
        out_entry['lane_vendor_provenance'] = vendor_prov
        if vendor_prov.get('identity_edited') is True:
            out_entry['lane_identity_edited'] = True
            out_entry['lane_identity_writer_authority'] = copy.deepcopy(vendor_prov.get('identity_writer_authority'))
            out_entry['lane_owner_scope'] = vendor_prov.get('owner_scope')
    return out_entry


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
    program_ref_count=None,
    native_labels=(),
    decision_loader=None,
    authority_state=None,
    operators=None,
    web_operators=None,
    owners=None,
    caller_principal=None,
    operation_id=None,
    decision=None,
    now=None,
):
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

    dec = decision
    if dec is None:
        dec = _compat_decision(
            area_project=entry_area or store.project_id,
            area_board=area_board,
            program_board=prog_board,
            linked_program=(program_store.project_id if program_store is not None else None),
            link_state=link_state,
            link_accepted_at=link_accepted_at,
            program_ref_count=program_ref_count,
            caller=caller,
            is_pm=is_pm,
            writer_principal=caller_principal,
            authority_state=authority_state,
            operators=operators,
            web_operators=web_operators,
            owners=owners,
        )
    pairing_res = dispatch_pairing.check_pairing(
        stage='enqueue',
        project=entry_area or store.project_id,
        task_id=task_id or '',
        area_board=area_board,
        program_board=prog_board,
        native_labels=native_labels,
        contribution_id=entry.get('contribution_id'),
        commit=entry.get('commit'),
        round_id=entry.get('round'),
        queue_entry=entry,
        reviewer_lane_id=lane_id,
        override_decision_id=entry.get('override_decision_id'),
        operation_id=operation_id or ('enqueue-' + str(entry.get('entry_id'))),
        decision_loader=decision_loader,
        decision=dec,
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
    program_ref_count=None,
    native_labels=(),
    decision_loader=None,
    authority_state=None,
    operators=None,
    web_operators=None,
    owners=None,
    caller_principal=None,
    operation_id=None,
    decision=None,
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
    dec = decision
    if dec is None:
        dec = _compat_decision(
            area_project=head['area'],
            area_board=area_board,
            program_board=prog_board,
            linked_program=(program_store.project_id if program_store is not None else None),
            link_state=link_state,
            link_accepted_at=link_accepted_at,
            program_ref_count=program_ref_count,
            caller=caller,
            is_pm=is_pm,
            writer_principal=caller_principal,
            authority_state=authority_state,
            operators=operators,
            web_operators=web_operators,
            owners=owners,
        )
    pairing_res = dispatch_pairing.check_pairing(
        stage='start',
        project=head['area'],
        task_id=head['item'],
        area_board=area_board,
        program_board=prog_board,
        native_labels=native_labels,
        contribution_id=head.get('contribution_id'),
        commit=head.get('commit'),
        round_id=head.get('round'),
        queue_entry=head,
        reviewer_lane_id=lane_id,
        override_decision_id=head.get('override_decision_id'),
        operation_id=operation_id or ('start-' + head['entry_id']),
        decision_loader=decision_loader,
        decision=dec,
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
    # D08: Propagate lane_vendor_provenance verbatim from enqueue (NEVER overwrite with newer lane editor!)
    if isinstance(cur.get('lane_vendor_provenance'), dict):
        prov = copy.deepcopy(cur['lane_vendor_provenance'])
        completed['lane_vendor_provenance'] = prov
        if prov.get('identity_edited') is True:
            completed['lane_identity_edited'] = True
            completed['lane_identity_writer_authority'] = copy.deepcopy(prov.get('identity_writer_authority'))
            completed['lane_owner_scope'] = prov.get('owner_scope')
    elif cur.get('lane_identity_edited') is True:
        completed['lane_identity_edited'] = True
        completed['lane_identity_writer_authority'] = copy.deepcopy(cur.get('lane_identity_writer_authority'))
        completed['lane_owner_scope'] = cur.get('lane_owner_scope')
    elif lane_rec.get('identity_edited') is True:
        # Legacy pre-r9 queue entry without provenance: only attach if vendor matches; otherwise omit so Q3 fails closed!
        if cur.get('builder_vendor') in (None, lane_rec.get('vendor')):
            completed['lane_identity_edited'] = True
            completed['lane_identity_writer_authority'] = copy.deepcopy(lane_rec.get('identity_writer_authority'))
            completed['lane_owner_scope'] = lane_rec.get('owner_scope')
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


def attribute_build(
    area_store,
    payload,
    *,
    caller,
    is_pm=False,
    program_store=None,
    writer_principal=None,
    r3_state=None,
    authority_state=None,
    operators=None,
    web_operators=None,
    owners=None,
    decision=None,
    now=None,
):
    """Bind a carried file-route build to a contribution strictly from lane-queue-completed-v1 (S4, E3, Q3, R12)."""
    if decision is not None:
        if not decision.can_write_build_attribution:
            raise PairingRefusal(
                'Build attribution refused: area coordinator or PM standing as P1, P3, or P5 is required '
                '(never a credential or unverified SSH line).',
                status=403, code='forbidden',
            )
    elif writer_principal is not None:
        dec = _compat_decision(
            area_project=area_store.project_id,
            linked_program=program_store.project_id if program_store is not None else None,
            r3_state=r3_state,
            caller=caller,
            writer_principal=writer_principal,
            authority_state=authority_state,
            operators=operators,
            web_operators=web_operators,
            owners=owners,
        )
        if not dec.can_write_build_attribution:
            raise PairingRefusal(
                'Build attribution refused: area coordinator or PM standing as P1, P3, or P5 is required '
                '(never a credential or unverified SSH line).',
                status=403, code='forbidden',
            )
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

    ce, owner_store = _find_completed_entry(qid, area_store, program_store)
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
    wa = _writer_auth_payload(
        writer_principal, operators=operators, web_operators=web_operators,
        owners=owners, authority_state=authority_state,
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
        'builder_party': ['principal', 'lane:' + str(builder_lane)],
        'security': is_sec,
        'queue_entry_id': qid,
        'recorded_by': caller,
        'recorded_at': now_str,
        'writer_authority': wa,
    }
    # D08 / R12: propagate snapshotted lane_vendor_provenance verbatim from completed entry!
    if isinstance(ce.get('lane_vendor_provenance'), dict):
        prov = copy.deepcopy(ce['lane_vendor_provenance'])
        rec['lane_vendor_provenance'] = prov
        if prov.get('identity_edited') is True:
            rec['lane_identity_edited'] = True
            rec['lane_identity_writer_authority'] = copy.deepcopy(prov.get('identity_writer_authority'))
            rec['lane_owner_scope'] = prov.get('owner_scope')
    elif ce.get('lane_identity_edited') is True:
        rec['lane_identity_edited'] = True
        rec['lane_identity_writer_authority'] = copy.deepcopy(ce.get('lane_identity_writer_authority'))
        rec['lane_owner_scope'] = ce.get('lane_owner_scope')
    else:
        owner_snap_b = owner_store.read_raw() if owner_store is not None else None
        lane_cur_b = ((owner_snap_b or {}).get('lanes') or {}).get(builder_lane)
        if isinstance(lane_cur_b, dict) and lane_cur_b.get('identity_edited') is True:
            if lane_cur_b.get('vendor') == builder_vendor:
                rec['lane_identity_edited'] = True
                rec['lane_identity_writer_authority'] = copy.deepcopy(lane_cur_b.get('identity_writer_authority'))
                rec['lane_owner_scope'] = lane_cur_b.get('owner_scope')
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
    writer_principal=None,
    r3_state=None,
    authority_state=None,
    operators=None,
    web_operators=None,
    owners=None,
    decision=None,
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

    # R1 / [A] / Q3: ONLY owning area coordinator for area-local lane (NEVER LIVE-implied PM);
    # ONLY PM for shared lane; NEVER a credential!
    if decision is not None or writer_principal is not None:
        dec = decision if decision is not None else _compat_decision(
            area_project=area_store.project_id,
            linked_program=program_store.project_id if program_store is not None else None,
            r3_state=r3_state,
            caller=caller,
            writer_principal=writer_principal,
            authority_state=authority_state,
            operators=operators,
            web_operators=web_operators,
            owners=owners,
        )
        allowed_ra = dec.can_write_review_attribution_shared if is_shared_lane else dec.can_write_review_attribution_local
        if not allowed_ra:
            if is_shared_lane:
                raise PairingRefusal(
                    'Review attribution refused for shared lane %s: only the PM (P1, P3, or P5, never a credential) '
                    'owns shared lanes and may write review-attribution-v1 for them.' % ce['lane_id'],
                    status=403, code='forbidden',
                )
            raise PairingRefusal(
                'Review attribution refused for area-local lane %s: only the owning area coordinator '
                '(own CAP_COORDINATE in %s as P1, P3, or P5; never a LIVE-only PM or credential) '
                'may write review-attribution-v1 for an area-local lane.'
                % (ce['lane_id'], area_store.project_id),
                status=403, code='forbidden',
            )
    elif is_shared_lane:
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

    wa = _writer_auth_payload(
        writer_principal, operators=operators, web_operators=web_operators,
        owners=owners, authority_state=authority_state,
    )
    rec = {
        'schema_version': 1,
        'kind': 'review-attribution-v1',
        'project': area_store.project_id,
        'task_id': task_id,
        'contribution_id': cid,
        'commit': commit,
        'reviewer_lane': rev_lane,
        'reviewer_vendor': rev_vendor,
        'lane_owner_scope': 'shared' if is_shared_lane else ('area:' + area_store.project_id),
        'queue_entry_id': qid,
        'report_sha256': report_sha,
        'recorded_by': caller,
        'recorded_at': now_str,
        'writer_authority': wa,
    }
    if isinstance(ce.get('lane_vendor_provenance'), dict):
        rec['lane_vendor_provenance'] = copy.deepcopy(ce['lane_vendor_provenance'])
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
    r3_state=None,
    authority_state=None,
    operators=None,
    web_operators=None,
    owners=None,
    writer_principal=None,
    decision_loader=None,
    decision=None,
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
    dec = decision if decision is not None else _compat_decision(
        area_project=area_store.project_id,
        area_board=snap,
        linked_program=linked_program,
        r3_state=r3_state or ('LIVE' if linked_program else 'STANDALONE'),
        caller=caller,
        is_pm=is_pm,
        writer_principal=writer_principal,
        authority_state=authority_state,
        operators=operators,
        web_operators=web_operators,
        owners=owners,
    )
    dispatch_pairing.verify_attested_decision(
        canon_ref,
        decision=dec,
        decision_row=dec_row,
        decision_journal=dec_journal,
        require_caller_pm=True,
        item_label=task_id,
    )
    parsed = dispatch_pairing.parse_clear_security_line(dec_row.get('description'))
    if parsed['project'] != area_store.project_id or parsed['task'] != task_id:
        raise PairingRefusal(
            'Security clear refused for %s: Clear-security line does not match (project=%s, task=%s)'
            % (task_id, area_store.project_id, task_id),
            status=409, code='override_refused',
        )

    wa = _writer_auth_payload(
        writer_principal, operators=operators, web_operators=web_operators,
        owners=owners, authority_state=authority_state,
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
        'writer_authority': wa,
    }
    snap['sticky_security'][task_id] = {
        'security': False,
        'set_at': now_str,
        'set_by': caller,
        'source': 'security-clear-v1',
        'cleared': True,
        'cleared_at': now_str,
        'decision_ref': canon_ref,
        'writer_authority': wa,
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
    r3_state=None,
    authority_state=None,
    operators=None,
    web_operators=None,
    owners=None,
    writer_principal=None,
    decision_loader=None,
    decision=None,
    now=None,
):
    """PM-only attested dispatch-unlink-v1 retiring an area's pairing (X3 + C3 + Q1/B9)."""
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
    dec = decision if decision is not None else _compat_decision(
        area_project=area_store.project_id,
        area_board=snap,
        linked_program=program,
        r3_state=r3_state or 'INDETERMINATE',
        caller=caller,
        is_pm=is_pm,
        writer_principal=writer_principal,
        authority_state=authority_state,
        operators=operators,
        web_operators=web_operators,
        owners=owners,
    )
    dispatch_pairing.verify_attested_decision(
        canon_ref,
        decision=dec,
        decision_row=dec_row,
        decision_journal=dec_journal,
        require_caller_pm=True,
        item_label=area_store.project_id,
    )
    parsed = dispatch_pairing.parse_unlink_dispatch_line(dec_row.get('description'))
    if parsed['project'] != area_store.project_id or parsed['program'] != program:
        raise PairingRefusal(
            'Unlink refused: Unlink-dispatch line does not match (project=%s, program=%s)'
            % (area_store.project_id, program),
            status=409, code='override_refused',
        )
    # Q1 / B9 / D07: Refuse 409 (nothing written) when program has no dispatch board!
    prog_snap = program_store.read_raw() if program_store is not None else None
    if not isinstance(prog_snap, dict):
        raise PairingRefusal(
            'Unlink refused: program %s has no dispatch board, so C3 unlink evidence cannot be recorded '
            '(nothing written to area board, references, or journal). Exit path: initialize a program '
            'dispatch board on %s that does not list area %s, then re-run unlink.'
            % (program, program, area_store.project_id),
            status=409, code='program_board_absent',
        )
    prog_rev = prog_snap.get('revision', 0)
    wa = dec.serialize_writer_authority() if decision is not None else _writer_auth_payload(
        writer_principal, operators=operators, web_operators=web_operators,
        owners=owners, authority_state=authority_state,
    )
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
        'writer_authority': wa,
    }
    snap['unlinked'] = rec
    # C3: unlink wins over pairing_ever_active; E4: program_ever stays True (write-once, never cleared!)
    snap['pairing_ever_active'] = False
    snap['program_ever'] = True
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
    program_ref_count=None,
    writer_principal=None,
    authority_state=None,
    operators=None,
    web_operators=None,
    owners=None,
    decision=None,
    now=None,
):
    """Idempotent post-write contribute hook (X2 + C2 + Finding 1 Verified builder + Q3 + R12 + D08 + B3)."""
    eff_link_state = decision.evidence.link_state if decision is not None else link_state
    eff_linked_prog = (
        decision.evidence.linked_program if decision is not None
        else (program_store.project_id if program_store is not None else None)
    )
    retire_unlink_if_linked(area_store, link_state=eff_link_state, linked_program=eff_linked_prog, now=now)
    area_board = area_store.read_raw()
    prog_board = (
        program_store.read_raw() if program_store is not None
        else (decision.evidence.program_board if (decision is not None and decision.evidence.linked_program)
              else (decision.evidence.unlink_program_board if decision is not None else None))
    )
    dec = decision
    if dec is None:
        dec = _compat_decision(
            area_project=area_store.project_id,
            area_board=area_board,
            program_board=prog_board,
            linked_program=eff_linked_prog,
            link_state=link_state,
            link_accepted_at=link_accepted_at,
            program_ref_count=program_ref_count,
            caller=actor,
            writer_principal=writer_principal,
            authority_state=authority_state,
            operators=operators,
            web_operators=web_operators,
            owners=owners,
        )
    activation = dispatch_pairing.evaluate_board_activation(decision=dec, item_label=task_id)
    if not activation.active:
        return None
    # Finding 1 & Q3: ONLY a verified contributor (P1, P3 owning actor, or P5; NEVER P2/P4) writes build-attribution-v1!
    if not dec.is_verified_contributor:
        if any(str(lbl).strip().lower() == 'security' for lbl in (native_labels or ())):
            latch_sticky_security(area_store, task_id, caller=actor, source='label', now=now)
        return None
    eff_prog = None if activation.local_only else prog_board
    raw_lanes = dispatch_pairing.merged_lanes(area_board, eff_prog)
    # C10 / R12: exclude lanes whose identity edit lost PM standing before writing build-attribution-v1!
    lanes = dispatch_pairing._filter_valid_lanes(raw_lanes, decision=dec)
    lane_rec = lanes.get(on_behalf_of) if on_behalf_of else dispatch_pairing.find_lane_by_actor(lanes, actor)
    if not isinstance(lane_rec, dict):
        if any(str(lbl).strip().lower() == 'security' for lbl in (native_labels or ())):
            latch_sticky_security(area_store, task_id, caller=actor, source='label', now=now)
        return None

    now_str = _now_iso(now)
    snap = area_board if area_board is not None else empty_board(area_store.project_id)
    commit_l = str(commit).lower()
    key = attribution_key(area_store.project_id, task_id, contribution_id, commit_l)
    existing = snap['build_attributions'].get(key)
    if isinstance(existing, dict):
        return dict(existing, reconciled=True)
    is_sec = dispatch_pairing.is_task_security(
        task_id=task_id, native_labels=native_labels, area_board=snap, program_board=eff_prog,
        decision=dec,
    )
    wa = dec.serialize_writer_authority()
    bld_party = dec.serialize_party()
    prov = _snapshot_lane_vendor_provenance(lane_rec)
    rec = {
        'schema_version': 1,
        'kind': 'build-attribution-v1',
        'project': area_store.project_id,
        'task_id': task_id,
        'contribution_id': str(contribution_id),
        'commit': commit_l,
        'builder_lane': lane_rec['lane_id'],
        'builder_vendor': lane_rec['vendor'],
        'builder_party': bld_party,
        'security': is_sec,
        'queue_entry_id': None,
        'recorded_by': actor,
        'recorded_at': now_str,
        'writer_authority': wa,
        'lane_vendor_provenance': prov,
    }
    if lane_rec.get('identity_edited') is True:
        rec['lane_identity_edited'] = True
        rec['lane_identity_writer_authority'] = copy.deepcopy(lane_rec.get('identity_writer_authority'))
        rec['lane_owner_scope'] = lane_rec.get('owner_scope')
    snap['build_attributions'][key] = rec
    snap['pairing_ever_active'] = True
    if eff_link_state == 'linked':
        snap['program_ever'] = True
    if is_sec:
        cur_st = snap['sticky_security'].get(task_id)
        if not (isinstance(cur_st, dict) and cur_st.get('security') and not cur_st.get('cleared')):
            snap['sticky_security'][task_id] = {
                'security': True, 'set_at': now_str, 'set_by': actor, 'source': 'label', 'cleared': False,
            }
    snap['revision'] += 1
    area_store.write_snapshot_and_journal(snap, rec)
    return rec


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
        try:
            import reserved_comments
            wt = reserved_comments.write_targets(list(argv), {})
            if isinstance(wt, dict) and isinstance(wt.get('targets'), list):
                ids.extend(t for t in wt['targets'] if isinstance(t, str) and t.strip())
        except Exception:
            pass
    return list(dict.fromkeys(ids))


def latch_sticky_security_after_bd(project_path, project_id, argv, stdout_text, *, actor, program_store=None,
                                   link_state=None, link_accepted_at=None, inherited_security=False,
                                   activation=None, authority_state=None, operators=None, web_operators=None,
                                   owners=None, program_ref_count=None, pending_key=None, decision=None,
                                   attachments=None, now=None):
    """Condition C5 / X8 / cx1 / r3-s3 / R5-07 / R7 / C05 / A3 / B2: latch sticky security AFTER native bd create write."""
    import reserved_comments

    if not (reserved_comments.bd_adds_security_label(argv, attachments=attachments) or inherited_security):
        return []
    area_store = HostDispatchStore(project_path, project_id)
    eff_act = activation
    if eff_act is None:
        if decision is not None:
            eff_act = dispatch_pairing.evaluate_board_activation(decision=decision, item_label=project_id)
        else:
            retire_unlink_if_linked(area_store, link_state=link_state,
                                    linked_program=program_store.project_id if program_store is not None else None, now=now)
            area_board = area_store.read_raw()
            prog_board = program_store.read_raw() if program_store is not None else None
            dec = _compat_decision(
                area_project=project_id, area_board=area_board, program_board=prog_board,
                linked_program=(program_store.project_id if program_store is not None else None),
                link_state=link_state, link_accepted_at=link_accepted_at,
                program_ref_count=program_ref_count, authority_state=authority_state,
                operators=operators, web_operators=web_operators, owners=owners,
            )
            eff_act = dispatch_pairing.evaluate_board_activation(decision=dec, item_label=project_id)
    if not eff_act['active']:
        return []
    tids = _extract_task_ids_from_bd(argv, stdout_text)
    if not tids:
        raise PairingRefusal(
            'Partial commit: native bd security-label write succeeded, but task ID could not be extracted '
            'to latch sticky_security in %s.' % project_id,
            status=503, code='latch_failed', partial_commit=True,
            committed_step='native bd security-label write in %s' % project_id,
        )
    try:
        return latch_sticky_security_batch(
            area_store, tids, caller=actor, source='label', clear_pending_key=pending_key, now=now,
        )
    except Exception as err:
        raise PairingRefusal(
            'Partial commit: native bd security-label write succeeded, but sticky_security latch failed for %s: %s'
            % (', '.join(tids), err),
            status=503, code='latch_failed', partial_commit=True,
            committed_step='native bd security-label write in %s' % project_id,
        ) from None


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
    program_ref_count=None,
    r3_state=None,
    writer_principal=None,
    native_labels=(),
    labels_error=None,
    decision_loader=None,
    authority_state=None,
    operators=None,
    web_operators=None,
    owners=None,
    now=None,
    area_lock=None,
    program_lock=None,
    decision=None,
    authorize_under_lock=None,
):
    """Unified area-first dispatch mutation runner (D01 held lock, B12 narrowing, zero re-derivation)."""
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

    lane_id = payload.get('lane_id') if isinstance(payload, dict) else None
    owner_scope = payload.get('owner_scope') if isinstance(payload, dict) else None
    is_shared_target = False
    if operation == 'lane-set':
        is_shared_target = (owner_scope == 'shared')
    elif operation in ('enqueue', 'start', 'complete', 'update', 'reorder', 'remove') and lane_id:
        p_snap = program_store.read_raw() if program_store is not None else None
        if isinstance(p_snap, dict) and lane_id in (p_snap.get('lanes') or {}):
            is_shared_target = True

    eff_target_init = program_id if (is_shared_target and program_id) else area_id
    cur_dec = decision
    if cur_dec is None:
        cur_dec = _compat_decision(
            area_project=area_id,
            area_board=(area_store.read_raw() if area_store is not None else None),
            program_board=(program_store.read_raw() if program_store is not None else None),
            linked_program=program_id,
            link_state=link_state,
            link_accepted_at=link_accepted_at,
            program_ref_count=program_ref_count,
            r3_state=r3_state,
            caller=caller,
            is_pm=is_pm,
            writer_principal=writer_principal,
            authority_state=authority_state,
            operators=operators,
            web_operators=web_operators,
            owners=owners,
            target_project=eff_target_init,
        )

    eff_is_pm = cur_dec.is_pm if decision is not None else (cur_dec.is_pm if writer_principal is not None else bool(is_pm))
    eff_is_area_coord = cur_dec.is_area_coord if decision is not None else (
        cur_dec.is_area_coord if writer_principal is not None else bool(is_area_coord)
    )

    if operation in ('security-clear', 'unlink'):
        if not eff_is_pm:
            raise PairingRefusal(
                'Dispatch %s refused: PM standing required.' % operation,
                status=403, code='forbidden',
            )
    elif not (eff_is_area_coord or eff_is_pm):
        raise PairingRefusal(
            'Dispatch %s refused: area coordinator or PM authority required.' % operation,
            status=403, code='forbidden',
        )

    if operation in ('enqueue', 'start', 'update') and native_labels is None:
        dispatch_pairing.evaluate_board_activation(decision=cur_dec, item_label=area_id)
        raise PairingRefusal(
            'Dispatch %s refused: authoritative task labels cannot be verified (%s); cannot confirm security status.'
            % (operation, labels_error or 'label lookup failed'),
            status=503, code='labels_unreadable',
        )

    has_native_sec = any(str(l).strip().lower() == 'security' for l in (native_labels or ()))
    committed_steps = []
    reserved_override_ref = None
    eff_op_id = payload.get('operation_id') if isinstance(payload, dict) else None
    step1_decision = None

    @contextlib.contextmanager
    def _auth_scope(*, lock_kind):
        eff_target_now = program_id if (is_shared_target and program_id) else area_id
        if callable(authorize_under_lock):
            with authorize_under_lock(eff_target_now, lock_kind) as fresh_dec:
                # B12: Step 2 may only preserve or narrow Step 1's standing/activation!
                if step1_decision is not None:
                    if ((not step1_decision.is_pm and fresh_dec.is_pm)
                            or (not step1_decision.is_area_coord and fresh_dec.is_area_coord)
                            or fresh_dec.r3_state != step1_decision.r3_state
                            or fresh_dec.activation != step1_decision.activation
                            or fresh_dec.principal != step1_decision.principal):
                        raise PairingRefusal(
                            'Dispatch %s refused: authority/link state drifted between shared-lane lock steps.' % operation,
                            status=409, code='concurrent_state_change',
                        )
                if operation in ('security-clear', 'unlink'):
                    if not fresh_dec.is_pm:
                        raise PairingRefusal(
                            'Dispatch %s refused: PM standing no longer valid under lock.' % operation,
                            status=403, code='forbidden',
                        )
                elif not (fresh_dec.is_pm or fresh_dec.is_area_coord):
                    raise PairingRefusal(
                        'Dispatch %s refused: coordinator or PM standing no longer valid under lock.' % operation,
                        status=403, code='forbidden',
                    )
                yield fresh_dec
        else:
            yield cur_dec

    # C09 / C1 / cx3 / r2-4: PRE-AUTHORIZE destination shared-lane entry BEFORE performing any
    # area-side security latch or override consumption so unauthorized/bad-CAS requests write NOTHING!
    if is_shared_target and operation in ('enqueue', 'start', 'update'):
        if program_store is None:
            raise PairingRefusal('Shared lane operation requires a linked program project',
                                 status=409, code='non_live_link')
        ps_pre = program_store.read_raw()
        lanes_pre = (ps_pre.get('lanes') or {}) if isinstance(ps_pre, dict) else {}
        lane_pre = lanes_pre.get(lane_id)
        if not isinstance(lane_pre, dict):
            raise PairingRefusal('Unknown lane %r' % (lane_id,), status=404, code='unknown_lane')
        q_pre = (ps_pre.get('queues') or {}).get(lane_id) or {'revision': 0, 'current': None, 'queue': []}
        eff_caller_area = caller_area or area_id
        _require_cas(q_pre, payload.get('expected_revision'), lane_id)
        sec_requested = False
        sec_task_id = None
        ov_ref = None
        ov_entry = None
        if operation == 'enqueue':
            if not isinstance(payload.get('entry'), dict):
                raise PairingRefusal('enqueue requires entry object', status=422, code='invalid_field')
            ov_entry = payload['entry']
            target_area = ov_entry.get('area')
            if not eff_is_pm and target_area != eff_caller_area:
                raise PairingRefusal(
                    'Shared lane %s: area coordinator for %s may only enqueue entries for %s, not %r.'
                    % (lane_id, eff_caller_area, eff_caller_area, target_area),
                    status=403, code='forbidden',
                )
            if target_area not in (lane_pre.get('areas') or ()):
                raise PairingRefusal(
                    'Lane %s does not serve area %r' % (lane_id, target_area),
                    status=409, code='lane_area_mismatch',
                )
            sec_task_id = ov_entry.get('item')
            sec_requested = bool(ov_entry.get('security')) or has_native_sec
            ov_ref = ov_entry.get('override_decision_id')
            if not eff_op_id:
                eff_op_id = 'enqueue-' + str(ov_entry.get('entry_id'))
        elif operation == 'update':
            if not isinstance(payload.get('updates'), dict):
                raise PairingRefusal('update requires updates object', status=422, code='invalid_field')
            target_entry = None
            for e in ([q_pre['current']] if q_pre.get('current') else []) + list(q_pre.get('queue') or []):
                if isinstance(e, dict) and e.get('entry_id') == payload.get('entry_id'):
                    target_entry = e
                    break
            if target_entry is None:
                raise PairingRefusal('Queue entry %r not found on lane %s' % (payload.get('entry_id'), lane_id),
                                     status=404, code='unknown_entry')
            if not eff_is_pm and target_entry.get('area') != eff_caller_area:
                raise PairingRefusal(
                    'Shared lane %s: area coordinator for %s may only update entries for %s, not %r.'
                    % (lane_id, eff_caller_area, eff_caller_area, target_entry.get('area')),
                    status=403, code='forbidden',
                )
            sec_task_id = target_entry.get('item')
            sec_requested = bool(payload['updates'].get('security')) or has_native_sec or bool(target_entry.get('security'))
        elif operation == 'start':
            if q_pre.get('current') is not None:
                raise PairingRefusal('Lane %s already has a current entry' % lane_id, status=409, code='lane_busy')
            if not q_pre.get('queue'):
                raise PairingRefusal('Lane %s queue is empty' % lane_id, status=409, code='queue_empty')
            ov_entry = q_pre['queue'][0]
            if not eff_is_pm and ov_entry.get('area') != eff_caller_area:
                raise PairingRefusal(
                    'Shared lane %s: area coordinator for %s may only start head entry for %s, not %r.'
                    % (lane_id, eff_caller_area, eff_caller_area, ov_entry.get('area')),
                    status=403, code='forbidden',
                )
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
                with _auth_scope(lock_kind='area') as dec_s1:
                    step1_decision = dec_s1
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
                            native_labels=native_labels,
                            contribution_id=ov_entry.get('contribution_id'),
                            commit=ov_entry.get('commit'),
                            round_id=ov_entry.get('round'),
                            queue_entry=ov_entry,
                            reviewer_lane_id=lane_id,
                            override_decision_id=ov_ref,
                            operation_id=eff_op_id,
                            decision_loader=decision_loader,
                            decision=dec_s1,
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
                with _auth_scope(lock_kind='program') as dec_s2:
                    use_pm = dec_s2.is_pm if (decision is not None or callable(authorize_under_lock) or writer_principal is not None) else bool(is_pm)
                    use_ac = dec_s2.is_area_coord if (decision is not None or callable(authorize_under_lock) or writer_principal is not None) else bool(is_area_coord)
                    res = _dispatch_op_under_lock(
                        store=program_store, other_store=area_store, area_store=area_store, program_store=program_store,
                        operation=operation, payload=payload, caller=caller, is_pm=use_pm, is_area_coord=use_ac,
                        caller_area=caller_area or area_id,
                        decision=dec_s2, native_labels=native_labels, decision_loader=decision_loader,
                        operation_id=eff_op_id, now=now,
                    )
        except Exception as err:
            if committed_steps:
                _raise_partial(err, '; '.join(committed_steps), 'program %s write on %s' % (operation, program_id))
            raise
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
        with _auth_scope(lock_kind='area') as dec_loc:
            use_pm = dec_loc.is_pm if (decision is not None or callable(authorize_under_lock) or writer_principal is not None) else bool(is_pm)
            use_ac = dec_loc.is_area_coord if (decision is not None or callable(authorize_under_lock) or writer_principal is not None) else bool(is_area_coord)
            return _dispatch_op_under_lock(
                store=area_store, other_store=program_store, area_store=area_store, program_store=program_store,
                operation=operation, payload=payload, caller=caller, is_pm=use_pm, is_area_coord=use_ac,
                caller_area=caller_area or area_id,
                decision=dec_loc, native_labels=native_labels, decision_loader=decision_loader,
                operation_id=eff_op_id, now=now,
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
    program_ref_count=None,
    r3_state=None,
    writer_principal=None,
    native_labels=(),
    labels_error=None,
    decision_loader=None,
    authority_state=None,
    operators=None,
    web_operators=None,
    owners=None,
    now=None,
    decision=None,
    authorize_under_lock=None,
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
        program_ref_count=program_ref_count,
        r3_state=r3_state,
        writer_principal=writer_principal,
        native_labels=native_labels,
        labels_error=labels_error,
        decision_loader=decision_loader,
        authority_state=authority_state,
        operators=operators,
        web_operators=web_operators,
        owners=owners,
        now=now,
        area_lock=lambda: endpoint.held_coordination_lock(area_path, shared=False),
        program_lock=(lambda: endpoint.held_coordination_lock(program_path, shared=False)) if program_path else None,
        decision=decision,
        authorize_under_lock=authorize_under_lock,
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
    decision=None,
    native_labels=(),
    decision_loader=None,
    operation_id=None,
    link_state=None,
    link_accepted_at=None,
    program_ref_count=None,
    r3_state=None,
    writer_principal=None,
    authority_state=None,
    operators=None,
    web_operators=None,
    owners=None,
    now=None,
):
    if decision is None:
        decision = _compat_decision(
            area_project=(area_store.project_id if area_store is not None else store.project_id),
            area_board=(area_store.read_raw() if (area_store is not None and area_store.exists()) else None),
            program_board=(program_store.read_raw() if (program_store is not None and program_store.exists()) else None),
            linked_program=(program_store.project_id if program_store is not None else None),
            link_state=link_state,
            link_accepted_at=link_accepted_at,
            program_ref_count=program_ref_count,
            r3_state=r3_state,
            caller=caller,
            is_pm=is_pm,
            writer_principal=writer_principal,
            authority_state=authority_state,
            operators=operators,
            web_operators=web_operators,
            owners=owners,
        )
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
        return lane_set(store, payload, caller=caller, is_pm=is_pm, is_area_coord=is_area_coord,
                        reason=payload.get('reason'),
                        other_store=other_store, writer_principal=decision.principal,
                        operators=decision.operators, web_operators=decision.web_operators,
                        owners=decision.owners, authority_state=decision.authority_state, now=now)
    if operation == 'capacity-set':
        return capacity_set(store, payload, caller=caller, now=now)
    if operation == 'enqueue':
        return queue_enqueue(
            store, lane_id=payload['lane_id'], entry=payload['entry'],
            expected_revision=payload['expected_revision'], caller=caller, is_pm=is_pm,
            caller_area=caller_area, area_store=area_store, program_store=program_store,
            native_labels=native_labels, decision_loader=decision_loader,
            operation_id=operation_id, decision=decision, now=now,
        )
    if operation == 'start':
        return queue_start(
            store, lane_id=payload['lane_id'], expected_revision=payload['expected_revision'],
            caller=caller, is_pm=is_pm, caller_area=caller_area, area_store=area_store,
            program_store=program_store, native_labels=native_labels,
            decision_loader=decision_loader, operation_id=operation_id, decision=decision, now=now,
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
                               program_store=program_store, writer_principal=decision.principal,
                               authority_state=decision.authority_state, operators=decision.operators,
                               web_operators=decision.web_operators, owners=decision.owners,
                               decision=decision, now=now)
    if operation == 'attribute-review':
        return attribute_review(area_store, payload, caller=caller, is_area_coord=is_area_coord,
                                is_pm=is_pm, program_store=program_store, writer_principal=decision.principal,
                                authority_state=decision.authority_state, operators=decision.operators,
                                web_operators=decision.web_operators, owners=decision.owners,
                                decision=decision, now=now)
    if operation == 'security-clear':
        return security_clear(
            area_store, payload, caller=caller, is_pm=is_pm,
            linked_program=program_store.project_id if program_store else None,
            authority_state=decision.authority_state, operators=decision.operators,
            web_operators=decision.web_operators, owners=decision.owners,
            writer_principal=decision.principal, decision_loader=decision_loader,
            decision=decision, now=now,
        )
    if operation == 'unlink':
        return unlink_area(
            area_store, payload, caller=caller, is_pm=is_pm, program_store=program_store,
            authority_state=decision.authority_state, operators=decision.operators,
            web_operators=decision.web_operators, owners=decision.owners,
            writer_principal=decision.principal, decision_loader=decision_loader,
            decision=decision, now=now,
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
    r3_state=None,
    linked_program=None,
    authority_state=None,
    operators=None,
    web_operators=None,
    owners=None,
    decision=None,
    now=None,
):
    """Build dispatch-board-read-v1 joining lanes.read() + local + LIVE linked program board (read-only).

    D09 / C03 / C10 / B3:
    - Requires explicit r3_state == 'LIVE' (from decision when supplied) to merge program_store;
    - Filters merged lanes via _filter_valid_lanes(decision=dec);
    - Derives visible program capacity accounts from validated prog_lanes_for_merge EXCLUDING locally shadowed IDs;
    - Projects authorized `areas` ([project_id] on shared area reads) BEFORE applying `area_filter`!
    """
    now_str, now_dt = _parse_moment(_now_iso(now), 'now')
    area_snap = area_store.read_raw() if area_store is not None else None
    eff_r3 = decision.r3_state if decision is not None else r3_state
    eff_prog_store = program_store if eff_r3 == 'LIVE' else None
    prog_snap = eff_prog_store.read_raw() if eff_prog_store is not None else None
    prog_project_id = (
        (decision.evidence.linked_program if decision is not None else linked_program)
        or (eff_prog_store.project_id if eff_prog_store is not None else None)
    )
    is_area_read = bool(prog_snap is not None and prog_project_id and project_id != prog_project_id)

    dec = decision
    if dec is None:
        dec = _compat_decision(
            area_project=project_id,
            area_board=area_snap,
            program_board=prog_snap,
            linked_program=(prog_project_id if eff_r3 == 'LIVE' else None),
            r3_state=(eff_r3 if eff_r3 in ('LIVE', 'STANDALONE', 'RETIRED', 'INDETERMINATE') else 'STANDALONE'),
            authority_state=authority_state,
            operators=operators,
            web_operators=web_operators,
            owners=owners,
        )

    live_by_actor = {}
    for row in (lanes_payload.get('items') if isinstance(lanes_payload, dict) else []) or []:
        if isinstance(row, dict) and row.get('actor'):
            live_by_actor[row['actor']] = row

    prog_lanes_for_merge = {}
    prog_queues_for_merge = {}
    if isinstance(prog_snap, dict):
        for lid, reg in (prog_snap.get('lanes') or {}).items():
            if not isinstance(reg, dict):
                continue
            if is_area_read:
                if reg.get('owner_scope') != 'shared':
                    continue
                if project_id not in (reg.get('areas') or ()):
                    continue
            prog_lanes_for_merge[lid] = reg
        for lid, q in (prog_snap.get('queues') or {}).items():
            if isinstance(q, dict) and lid in prog_lanes_for_merge:
                prog_queues_for_merge[lid] = q

    local_lanes_raw = {}
    if isinstance(area_snap, dict):
        for lid, reg in (area_snap.get('lanes') or {}).items():
            if isinstance(reg, dict):
                local_lanes_raw[lid] = reg

    raw_merged_lanes = dict(prog_lanes_for_merge)
    raw_merged_lanes.update(local_lanes_raw)

    # C10 / R12 / B3: filter out lanes whose identity editor lost PM standing!
    merged_lanes_map = dispatch_pairing._filter_valid_lanes(raw_merged_lanes, decision=dec)
    valid_prog_lanes = dispatch_pairing._filter_valid_lanes(prog_lanes_for_merge, decision=dec)

    merged_queues = dict(prog_queues_for_merge)
    if isinstance(area_snap, dict):
        for lid, q in (area_snap.get('queues') or {}).items():
            if isinstance(q, dict):
                merged_queues[lid] = q

    # D09: Derive permitted program capacity accounts ONLY from validated, non-locally-shadowed program lanes!
    visible_prog_accounts = {
        reg.get('account') for lid, reg in valid_prog_lanes.items()
        if lid not in local_lanes_raw and isinstance(reg, dict) and reg.get('account')
    }
    cap_map = {}
    if isinstance(prog_snap, dict):
        for acct, rec in (prog_snap.get('capacity') or {}).items():
            if isinstance(rec, dict) and (not is_area_read or acct in visible_prog_accounts):
                _, exp_dt = _parse_moment(rec['expires_at'], 'expires_at')
                cap_map[acct] = dict(rec, expired=(now_dt > exp_dt))
    if isinstance(area_snap, dict):
        for acct, rec in (area_snap.get('capacity') or {}).items():
            if isinstance(rec, dict):
                _, exp_dt = _parse_moment(rec['expires_at'], 'expires_at')
                cap_map[acct] = dict(rec, expired=(now_dt > exp_dt))

    lanes_out = []
    for lid in sorted(merged_lanes_map):
        reg = merged_lanes_map[lid]
        if is_area_read and reg.get('owner_scope') == 'shared' and project_id not in (reg.get('areas') or ()):
            continue
        if lane_filter and lid != lane_filter:
            continue
        # D09: Project authorized `areas` BEFORE applying `area_filter` so sibling membership is never observable!
        projected_areas = (
            [project_id] if (is_area_read and reg.get('owner_scope') == 'shared') else list(reg.get('areas') or ())
        )
        if area_filter and area_filter not in projected_areas:
            continue
        if scope == 'own':
            if not actor or (reg.get('actor') != actor and reg.get('lane_id') != actor):
                continue
        q = merged_queues.get(lid) or {'revision': 0, 'current': None, 'queue': []}
        cur = q.get('current')
        queue_entries = list(q.get('queue') or ())
        if is_area_read and reg.get('owner_scope') == 'shared':
            if not (isinstance(cur, dict) and cur.get('area') == project_id):
                cur = None
            queue_entries = [e for e in queue_entries if isinstance(e, dict) and e.get('area') == project_id]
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
            'areas': projected_areas,
            'restrictions': list(reg.get('restrictions') or ()),
            'active': bool(reg.get('active', True)),
            'capacity_note': cap_map.get(reg.get('account')),
            'revision': q.get('revision', 0),
            'current': cur,
            'queue': queue_entries,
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

    # D09: On an area read, NEVER copy the program's free-text pm_approvals_owed_note!
    interim_note = None
    note_sources = (area_snap,) if is_area_read else (area_snap, prog_snap)
    for src in note_sources:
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
