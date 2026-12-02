#!/usr/bin/env python3
"""Bounded server-side wake-latency metrics log (kittrial-5bb.637).

Lives beside ``wake_log.py`` under ``<project>/.wake-metrics/episodes.json``
(with an in-memory fallback for disposable/in-process backends without a host
project directory). Reuses ``wake_log.py``'s non-blocking ``flock`` +
``O_NOFOLLOW`` + atomic rename + lazy ``fcntl`` Windows-safe pattern and
``waits.nearest_rank_percentile`` so wait metrics and wake metrics share
identical quantile math.

Records zero free text: only bounded IDs, closed event kinds, and UTC timestamps.
"""
import contextlib
import json
import os
import re
import stat
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

SCHEMA = 'wake-metrics-v1'
DIRECTORY = '.wake-metrics'
FILENAME = 'episodes.json'
MAX_ENTRIES = 500
MAX_BYTES = 131072
LOCK_BUDGET_SECONDS = 1.0  # matches wake_log.py:66
LOCK_POLL_SECONDS = 0.005

EVENT_KINDS = (
    'assignment',
    'request-changes',
    'comment-or-note',
    'review-request',
    'reassignment-away',
)
EVENT_KIND_SET = frozenset(EVENT_KINDS)
OUTCOMES = frozenset({'open', 'completed', 'not-awake'})

_SAFE_ID = re.compile(r'^[A-Za-z0-9][A-Za-z0-9_.:/@-]{0,160}\Z')
_MEM_LOCK = threading.Lock()
_MEM_STORES = {}  # key -> list[dict]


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
    if isinstance(dt, str):
        parsed = _parse_iso(dt)
        if parsed is None:
            raise ValueError('Invalid ISO-8601 timestamp: %r' % (dt,))
        dt = parsed
    elif isinstance(dt, (int, float)):
        dt = datetime.fromtimestamp(float(dt), timezone.utc)
    elif dt is None:
        dt = datetime.now(timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    return dt.strftime('%Y-%m-%dT%H:%M:%S.%f')[:-3] + 'Z'


@contextlib.contextmanager
def _file_lock(lock_path, budget=LOCK_BUDGET_SECONDS):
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
            raise OSError('wake-metrics lock is not a regular file')
        deadline = time.monotonic() + float(budget)
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise TimeoutError('wake-metrics lock busy') from None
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


def _trim_entries(entries):
    kept = entries[-MAX_ENTRIES:]
    while kept:
        blob = (json.dumps({'schema': SCHEMA, 'entries': kept}, separators=(',', ':')) + '\n').encode('utf-8')
        if len(blob) <= MAX_BYTES:
            return kept, blob
        kept = kept[max(1, len(kept) // 10):]
    blob = (json.dumps({'schema': SCHEMA, 'entries': []}, separators=(',', ':')) + '\n').encode('utf-8')
    return [], blob


def _read_file_entries(path):
    try:
        flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0)
        fd = os.open(str(path), flags)
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_BYTES * 2:
                return []
            raw = os.read(fd, MAX_BYTES * 2 + 1)
        finally:
            os.close(fd)
        import record_json
        doc = record_json.loads(raw.decode('utf-8'))
        if isinstance(doc, dict) and doc.get('schema') == SCHEMA and isinstance(doc.get('entries'), list):
            return [e for e in doc['entries'] if isinstance(e, dict)]
    except (OSError, ValueError, UnicodeError):
        pass
    return []


def _mutate_entries(project_dir, project_id, fn):
    """Apply ``fn(entries) -> result`` under lock to disk (if ``project_dir``) or in-memory store."""
    if project_dir is None:
        key = str(project_id)
        with _MEM_LOCK:
            entries = list(_MEM_STORES.get(key) or [])
            res = fn(entries)
            kept, _ = _trim_entries(entries)
            _MEM_STORES[key] = kept
            return res
    mdir = Path(project_dir) / DIRECTORY
    mdir.mkdir(parents=True, exist_ok=True)
    path = mdir / FILENAME
    lock_path = mdir / 'episodes.lock'
    with _file_lock(lock_path):
        entries = _read_file_entries(path)
        res = fn(entries)
        _kept, blob = _trim_entries(entries)
        tmp = mdir / ('.episodes.%d.%d.tmp' % (os.getpid(), threading.get_ident()))
        flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, 'O_NOFOLLOW', 0)
        fd = os.open(str(tmp), flags, 0o600)
        try:
            os.write(fd, blob)
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(str(tmp), str(path))
        return res


def load_entries(project_dir, project_id):
    if project_dir is None:
        with _MEM_LOCK:
            return [dict(e) for e in (_MEM_STORES.get(str(project_id)) or [])]
    path = Path(project_dir) / DIRECTORY / FILENAME
    return _read_file_entries(path)


def clear_memory_store(project_id=None):
    """Test helper to reset in-memory metrics stores."""
    with _MEM_LOCK:
        if project_id is None:
            _MEM_STORES.clear()
        else:
            _MEM_STORES.pop(str(project_id), None)


def record_event(project_dir, *, project, task, agent_id, event_kind, t_event=None, episode_id=None):
    """Open a wake-latency episode when an event commits for ``agent_id``."""
    if event_kind not in EVENT_KIND_SET:
        raise ValueError('Unknown wake event_kind: %r' % (event_kind,))
    if not (_SAFE_ID.fullmatch(str(project)) and _SAFE_ID.fullmatch(str(task)) and _SAFE_ID.fullmatch(str(agent_id))):
        raise ValueError('Invalid identifier for wake metrics')
    ts = _iso_utc(t_event)
    eid = episode_id or ('ep-%s-%s-%s' % (event_kind, task, ts.replace(':', '').replace('-', '')))

    def apply(entries):
        entry = {
            'episode_id': eid[:120],
            'project': str(project),
            'task': str(task),
            'agent_id': str(agent_id),
            'event_kind': event_kind,
            't_event': ts,
            't_polled': None,
            't_dispatched': None,
            't_first_write': None,
            'latency_ms': None,
            'outcome': 'open',
        }
        entries.append(entry)
        return dict(entry)

    return _mutate_entries(project_dir, project, apply)


def mark_polled(project_dir, *, project, agent_id, tasks, t_polled=None):
    """Stamp ``t_polled`` on open episodes for ``agent_id`` whose task was served in /me/next or /wait."""
    task_set = {str(t) for t in (tasks or []) if t}
    if not task_set:
        return 0
    ts = _iso_utc(t_polled)

    def apply(entries):
        count = 0
        for e in entries:
            if (e.get('agent_id') == str(agent_id) and e.get('outcome') == 'open'
                    and e.get('t_polled') is None and e.get('task') in task_set):
                e['t_polled'] = ts
                count += 1
        return count

    return _mutate_entries(project_dir, project, apply)


def mark_dispatched(project_dir, *, project, agent_id, t_dispatched=None):
    """Stamp ``t_dispatched`` on open polled episodes for ``agent_id`` when Bridge reports a wake dispatch."""
    ts = _iso_utc(t_dispatched)

    def apply(entries):
        count = 0
        for e in entries:
            if (e.get('agent_id') == str(agent_id) and e.get('outcome') == 'open'
                    and e.get('t_dispatched') is None):
                e['t_dispatched'] = ts
                count += 1
        return count

    return _mutate_entries(project_dir, project, apply)


def mark_first_write(project_dir, *, project, task, agent_id, t_first_write=None):
    """Complete open episodes for ``(agent_id, task)`` on the agent's first accepted kit write."""
    ts = _iso_utc(t_first_write)
    write_dt = _parse_iso(ts)

    def apply(entries):
        completed = 0
        for e in entries:
            if (e.get('agent_id') == str(agent_id) and e.get('task') == str(task)
                    and e.get('outcome') == 'open'):
                ev_dt = _parse_iso(e.get('t_event'))
                if ev_dt is not None and write_dt is not None and write_dt >= ev_dt:
                    e['t_first_write'] = ts
                    e['latency_ms'] = max(0, int(round((write_dt - ev_dt).total_seconds() * 1000)))
                    e['outcome'] = 'completed'
                    completed += 1
        return completed

    return _mutate_entries(project_dir, project, apply)


def summarize(entries, *, agent_id=None):
    """Summarize episodes using ``waits.nearest_rank_percentile`` (shared quantile math)."""
    from waits import nearest_rank_percentile
    filtered = [e for e in (entries or []) if isinstance(e, dict)
                and (agent_id is None or e.get('agent_id') == str(agent_id))]
    by_kind = {}
    for kind in EVENT_KINDS:
        kind_eps = [e for e in filtered if e.get('event_kind') == kind]
        durs = [e['latency_ms'] for e in kind_eps
                if e.get('outcome') == 'completed' and type(e.get('latency_ms')) is int]
        by_kind[kind] = {
            'count': len(kind_eps),
            'completed': len(durs),
            'open': sum(1 for e in kind_eps if e.get('outcome') == 'open'),
            'p50_ms': nearest_rank_percentile(durs, 50),
            'p95_ms': nearest_rank_percentile(durs, 95),
            'max_ms': max(durs) if durs else None,
        }
    return {
        'schema': SCHEMA,
        'total_episodes': len(filtered),
        'completed_episodes': sum(v['completed'] for v in by_kind.values()),
        'by_kind': by_kind,
        'recent': filtered[-20:],
    }
