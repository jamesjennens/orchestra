#!/usr/bin/env python3
"""Dedicated per-agent wake-status sidecar store (kittrial-5bb.637).

Wake status NEVER lives in ``http-state.json`` and is NEVER read or written under
``http_auth.Store.lock``. Each agent's latest Bridge wake-status object lives in
one small bounded file:

    <store_dir>/wake-status/<agent_id>.json

following the same non-blocking ``flock`` + ``O_NOFOLLOW`` + atomic rename +
lazy ``fcntl`` import pattern as ``wake_log.py`` (100% import-safe on Windows).

Write-load hygiene (REVISE items 4 & 5):
- Liveness (``heartbeat-missing``) reuses existing ``agent['last_seen_at']``
  (stamped on every authenticated Bridge poll in ``http_auth.py:2169``).
- Identical payloads arriving sooner than ``WAKE_STATUS_MIN_INTERVAL`` (300 s)
  return ``wrote=False`` with zero disk I/O; any field change writes immediately.
- Lock contention past ``LOCK_BUDGET_SECONDS`` raises :class:`WakeStatusBusy`
  so the HTTP route returns ``503`` with ``Retry-After`` instead of stalling.
"""
import contextlib
import hashlib
import json
import os
import re
import stat
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

SCHEMA_VERSION = 1
DIRECTORY = 'wake-status'
MAX_BYTES = 1024
LOCK_BUDGET_SECONDS = 1.0  # matches wake_log.py:66
LOCK_POLL_SECONDS = 0.005
WAKE_STATUS_MIN_INTERVAL = 300.0  # 5 min throttle for identical payloads
NOT_AWAKE_THRESHOLD_SECONDS = 600  # 10 min (< 15 min SLO)

CLIENT_KINDS = frozenset({'vscode-bridge'})
ON_WORK_VALUES = frozenset({'notify', 'prefill', 'submit'})
STATUS_VALUES = frozenset({'awake', 'not-awake'})
REASONS = frozenset({
    'window-closed',
    'watch-off',
    'restricted-mode',
    'auto-wake-disabled',
    'copilot-unavailable',
    'chat-new-session-unavailable',
    'wake-held-window-focused',
    'wake-held-recent-focus',
    'heartbeat-missing',
    'copilot-no-response',
    'agent-disabled',
    'no-working-credential',
})
ALLOWED_FIELDS = frozenset({
    'client_kind',
    'bridge_version',
    'watching',
    'on_work',
    'max_wakes_per_hour',
    'poll_seconds',
    'status',
    'reason',
    'last_wake_at',
    'last_wake_fp',
    'last_tool_at',
})
REQUIRED_FIELDS = frozenset({
    'client_kind',
    'bridge_version',
    'watching',
    'on_work',
    'max_wakes_per_hour',
    'poll_seconds',
    'status',
})

#: Strictly the 5 justified liveness/version fields exposed to CAP_PROJECT_ADMIN
#: on GET /v1/projects/{pid}/agents (never on_work/max_wakes_per_hour/poll_seconds/watching/last_wake_fp).
PROJECT_AGENT_WAKE_FIELDS = (
    'wake_state',
    'wake_reason',
    'not_awake_since',
    'last_wake_at',
    'bridge_version',
)

_SAFE_ID = re.compile(r'^[A-Za-z0-9][A-Za-z0-9_.-]{0,95}\Z')
_SEMVER = re.compile(r'^[0-9A-Za-z][0-9A-Za-z._-]{0,31}\Z')
_HEX16 = re.compile(r'^[0-9a-f]{8,64}\Z')


class WakeStatusBusy(RuntimeError):
    """Raised when the per-agent sidecar lock cannot be acquired within budget."""


def _parse_iso(value):
    if not isinstance(value, str) or not value.strip():
        return None
    s = value.strip()
    if s.endswith(('Z', 'z')):
        s = s[:-1] + '+00:00'
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None or dt.utcoffset() is None:
        return None
    try:
        return dt.astimezone(timezone.utc)
    except OverflowError:
        return None


def _iso_utc(dt):
    return dt.astimezone(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def _now_dt(now=None):
    if now is None:
        return datetime.now(timezone.utc)
    if isinstance(now, datetime):
        return now.astimezone(timezone.utc) if now.tzinfo else now.replace(tzinfo=timezone.utc)
    if isinstance(now, (int, float)):
        return datetime.fromtimestamp(float(now), timezone.utc)
    parsed = _parse_iso(now)
    if parsed is not None:
        return parsed
    raise TypeError('Invalid now value')


def validate_payload(payload):
    """Validate closed-schema Bridge wake-status payload; return normalized copy or raise ValueError."""
    if not isinstance(payload, dict):
        raise ValueError('wake-status payload must be a JSON object')
    unknown = sorted(set(payload) - ALLOWED_FIELDS)
    if unknown:
        raise ValueError('wake-status unknown fields: ' + ', '.join(unknown))
    missing = sorted(REQUIRED_FIELDS - set(payload))
    if missing:
        raise ValueError('wake-status missing fields: ' + ', '.join(missing))
    client_kind = payload['client_kind']
    if client_kind not in CLIENT_KINDS:
        raise ValueError('client_kind must be one of: ' + ', '.join(sorted(CLIENT_KINDS)))
    bridge_version = payload['bridge_version']
    if not isinstance(bridge_version, str) or not _SEMVER.fullmatch(bridge_version):
        raise ValueError('bridge_version must be a valid version token (<= 32 chars)')
    if type(payload['watching']) is not bool:
        raise ValueError('watching must be a boolean')
    if payload['on_work'] not in ON_WORK_VALUES:
        raise ValueError('on_work must be notify, prefill or submit')
    max_w = payload['max_wakes_per_hour']
    if type(max_w) is not int or not (0 <= max_w <= 1000):
        raise ValueError('max_wakes_per_hour must be an integer 0..1000')
    poll_s = payload['poll_seconds']
    if type(poll_s) is not int or not (1 <= poll_s <= 3600):
        raise ValueError('poll_seconds must be an integer 1..3600')
    status = payload['status']
    if status not in STATUS_VALUES:
        raise ValueError('status must be awake or not-awake')
    reason = payload.get('reason')
    if reason is not None:
        if not isinstance(reason, str) or reason not in REASONS:
            raise ValueError('reason must be a known closed-enum value or null')
    if status == 'not-awake' and reason is None:
        raise ValueError('reason is required when status is not-awake')
    normalized = {
        'schema_version': SCHEMA_VERSION,
        'client_kind': client_kind,
        'bridge_version': bridge_version,
        'watching': payload['watching'],
        'on_work': payload['on_work'],
        'max_wakes_per_hour': max_w,
        'poll_seconds': poll_s,
        'status': status,
        'reason': reason,
    }
    for ts_field in ('last_wake_at', 'last_tool_at'):
        val = payload.get(ts_field)
        if val is None:
            normalized[ts_field] = None
        else:
            dt = _parse_iso(val)
            if dt is None:
                raise ValueError(f'{ts_field} must be an ISO-8601 timestamp with offset or null')
            normalized[ts_field] = _iso_utc(dt)
    fp = payload.get('last_wake_fp')
    if fp is None:
        normalized['last_wake_fp'] = None
    elif isinstance(fp, str) and _HEX16.fullmatch(fp):
        normalized['last_wake_fp'] = fp
    else:
        raise ValueError('last_wake_fp must be 8..64 lowercase hex chars or null')
    return normalized


def _payload_digest(record):
    core = {k: record.get(k) for k in sorted(ALLOWED_FIELDS)}
    return hashlib.sha256(json.dumps(core, sort_keys=True, separators=(',', ':')).encode('utf-8')).hexdigest()


@contextlib.contextmanager
def _agent_file_lock(lock_path, budget=LOCK_BUDGET_SECONDS):
    try:
        import fcntl
    except ImportError:
        yield
        return
    flags = os.O_CREAT | os.O_RDWR | getattr(os, 'O_NOFOLLOW', 0)
    fd = os.open(str(lock_path), flags, 0o600)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise WakeStatusBusy('wake-status lock is not a regular file')
        deadline = time.monotonic() + float(budget)
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise WakeStatusBusy('wake-status lock busy') from None
                time.sleep(LOCK_POLL_SECONDS)
        try:
            yield
        finally:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
    finally:
        os.close(fd)


class WakeStatusStore:
    """Dedicated per-agent sidecar store under ``<store_dir>/wake-status/<agent_id>.json``."""

    def __init__(self, store_dir, *, min_interval=WAKE_STATUS_MIN_INTERVAL, lock_budget=LOCK_BUDGET_SECONDS):
        self.base_dir = Path(store_dir) / DIRECTORY
        self.min_interval = float(min_interval)
        self.lock_budget = float(lock_budget)
        self._mem_lock = threading.Lock()
        self._cache = {}  # agent_id -> (digest, write_epoch, record_copy)

    def _path_for(self, agent_id):
        if not isinstance(agent_id, str) or not _SAFE_ID.fullmatch(agent_id):
            raise ValueError('Invalid agent_id for wake-status')
        return self.base_dir / (agent_id + '.json')

    def _ensure_dir(self):
        self.base_dir.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.base_dir, 0o700)
        except OSError:
            pass

    def write(self, agent_id, payload, *, now=None):
        """Validate, throttle identical payloads (< min_interval), and atomically persist sidecar.

        Returns ``(record, wrote: bool)``.
        """
        norm = validate_payload(payload)
        now_dt = _now_dt(now)
        now_ts = now_dt.timestamp()
        digest = _payload_digest(norm)
        with self._mem_lock:
            cached = self._cache.get(agent_id)
            if cached is not None:
                prev_digest, prev_ts, prev_rec = cached
                if prev_digest == digest and 0 <= (now_ts - prev_ts) < self.min_interval:
                    return dict(prev_rec), False

        path = self._path_for(agent_id)
        self._ensure_dir()
        lock_path = self.base_dir / (agent_id + '.lock')
        record = dict(norm, agent_id=agent_id, updated_at=_iso_utc(now_dt))
        raw = (json.dumps(record, sort_keys=True, separators=(',', ':')) + '\n').encode('utf-8')
        if len(raw) > MAX_BYTES:
            raise ValueError('wake-status record exceeds %d bytes' % MAX_BYTES)

        with _agent_file_lock(lock_path, budget=self.lock_budget):
            tmp_path = self.base_dir / ('.%s.%d.%d.tmp' % (agent_id, os.getpid(), threading.get_ident()))
            flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, 'O_NOFOLLOW', 0)
            fd = os.open(str(tmp_path), flags, 0o600)
            try:
                os.write(fd, raw)
                os.fsync(fd)
            finally:
                os.close(fd)
            os.replace(str(tmp_path), str(path))

        with self._mem_lock:
            self._cache[agent_id] = (digest, now_ts, dict(record))
        return record, True

    def read(self, agent_id):
        """Read one agent's sidecar (from in-memory cache first, else disk); never raises on missing/corrupt."""
        with self._mem_lock:
            cached = self._cache.get(agent_id)
            if cached is not None:
                return dict(cached[2])
        try:
            path = self._path_for(agent_id)
        except ValueError:
            return None
        try:
            flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0)
            fd = os.open(str(path), flags)
            try:
                st = os.fstat(fd)
                if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_BYTES * 2:
                    return None
                raw = os.read(fd, MAX_BYTES * 2 + 1)
            finally:
                os.close(fd)
            import record_json
            data = record_json.loads(raw.decode('utf-8'))
            if not isinstance(data, dict) or data.get('schema_version') != SCHEMA_VERSION:
                return None
            if data.get('agent_id') != agent_id:
                return None
        except (OSError, ValueError, UnicodeError):
            return None
        digest = _payload_digest(data)
        updated_dt = _parse_iso(data.get('updated_at'))
        ts = updated_dt.timestamp() if updated_dt else 0.0
        with self._mem_lock:
            self._cache[agent_id] = (digest, ts, dict(data))
        return dict(data)


def _has_working_credential(agent_view):
    creds = agent_view.get('credentials')
    if not isinstance(creds, list):
        return True
    return any(isinstance(c, dict) and c.get('working') is True for c in creds)


def evaluate(agent_view, sidecar, *, now=None, has_actionable_work=False, last_write_at=None):
    """Compute server-side wake state from agent view + sidecar (reusing ``last_seen_at``).

    Returns ``dict(wake_state, wake_reason, not_awake_since, last_wake_at, bridge_version)``.
    Non-Bridge agents (``sidecar is None``) return ``wake_state='unknown'`` with all else ``None``.
    """
    if not isinstance(sidecar, dict) or sidecar.get('client_kind') != 'vscode-bridge':
        return {
            'wake_state': 'unknown',
            'wake_reason': None,
            'not_awake_since': None,
            'last_wake_at': None,
            'bridge_version': None,
        }

    now_dt = _now_dt(now)
    updated_iso = sidecar.get('updated_at')
    updated_dt = _parse_iso(updated_iso)
    last_seen_dt = _parse_iso(agent_view.get('last_seen_at')) if isinstance(agent_view, dict) else None
    last_wake_iso = sidecar.get('last_wake_at')
    last_wake_dt = _parse_iso(last_wake_iso)
    bridge_version = sidecar.get('bridge_version')

    def result(state, reason, since_dt=None):
        return {
            'wake_state': state,
            'wake_reason': reason,
            'not_awake_since': _iso_utc(since_dt) if since_dt is not None else None,
            'last_wake_at': last_wake_iso,
            'bridge_version': bridge_version,
        }

    # 1. Agent disabled or no working credential (immediate)
    if isinstance(agent_view, dict) and agent_view.get('enabled') is False:
        return result('not-awake', 'agent-disabled', updated_dt or now_dt)
    if isinstance(agent_view, dict) and not _has_working_credential(agent_view):
        return result('not-awake', 'no-working-credential', updated_dt or now_dt)

    # 2. Explicit Bridge-reported not-awake reason (immediate: window-closed, watch-off,
    #    restricted-mode, copilot-unavailable, chat-new-session-unavailable,
    #    wake-held-window-focused, wake-held-recent-focus, copilot-no-response)
    if sidecar.get('status') == 'not-awake' and sidecar.get('reason') in REASONS:
        return result('not-awake', sidecar['reason'], updated_dt or now_dt)

    # 3. Watch off (immediate)
    if sidecar.get('watching') is False:
        return result('not-awake', 'watch-off', updated_dt or now_dt)

    # 4. Auto-wake disabled by client settings (immediate)
    if sidecar.get('on_work') == 'notify' or sidecar.get('max_wakes_per_hour') == 0:
        return result('not-awake', 'auto-wake-disabled', updated_dt or now_dt)

    # 5. Reused liveness signal (Item 4): max(agent.last_seen_at, sidecar.updated_at) > 600s
    contacts = [dt for dt in (last_seen_dt, updated_dt) if dt is not None]
    last_contact = max(contacts) if contacts else None
    if last_contact is not None and (now_dt - last_contact).total_seconds() > NOT_AWAKE_THRESHOLD_SECONDS:
        return result('not-awake', 'heartbeat-missing', last_contact + timedelta(seconds=NOT_AWAKE_THRESHOLD_SECONDS))

    # 6. Server-detected copilot-no-response: actionable work pending, last_wake_at > 600s ago,
    #    and no kit write since last_wake_at.
    if has_actionable_work and last_wake_dt is not None:
        write_dt = _parse_iso(last_write_at) or _parse_iso(sidecar.get('last_tool_at'))
        wrote_after_wake = write_dt is not None and write_dt >= last_wake_dt
        if not wrote_after_wake and (now_dt - last_wake_dt).total_seconds() > NOT_AWAKE_THRESHOLD_SECONDS:
            return result('not-awake', 'copilot-no-response',
                          last_wake_dt + timedelta(seconds=NOT_AWAKE_THRESHOLD_SECONDS))

    return result('awake', None, None)


def owner_wake_view(agent_view, sidecar, *, now=None, has_actionable_work=False, last_write_at=None):
    """Full owner-diagnostic wake object for GET /v1/agents & GET /v1/agents/{aid}."""
    ev = evaluate(agent_view, sidecar, now=now, has_actionable_work=has_actionable_work,
                  last_write_at=last_write_at)
    if not isinstance(sidecar, dict) or sidecar.get('client_kind') != 'vscode-bridge':
        return dict(ev, client_kind=None)
    return {
        **ev,
        'client_kind': sidecar.get('client_kind'),
        'watching': sidecar.get('watching'),
        'on_work': sidecar.get('on_work'),
        'max_wakes_per_hour': sidecar.get('max_wakes_per_hour'),
        'poll_seconds': sidecar.get('poll_seconds'),
        'updated_at': sidecar.get('updated_at'),
    }


def project_agent_wake_fields(agent_view, sidecar, *, now=None, has_actionable_work=False, last_write_at=None):
    """Strictly the 5 justified liveness/version fields for CAP_PROJECT_ADMIN on /projects/{pid}/agents.

    Explicitly withholds owner-private knobs (on_work, max_wakes_per_hour, poll_seconds, watching, last_wake_fp).
    """
    ev = evaluate(agent_view, sidecar, now=now, has_actionable_work=has_actionable_work,
                  last_write_at=last_write_at)
    return {k: ev[k] for k in PROJECT_AGENT_WAKE_FIELDS}
