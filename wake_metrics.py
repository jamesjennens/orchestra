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
import collections
import contextlib
import json
import os
import re
import secrets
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
LOCK_BUDGET_SECONDS = 10.0  # withstands multi-second fsync stalls under load (kittrial-5bb.637 r8)
FOREGROUND_LOCK_BUDGET_SECONDS = 0.2  # keeps wake-status close POST well inside Bridge's 2s timeout (r9)
LOCK_POLL_SECONDS = 0.005
RETRY_QUEUE_MAX = 256


class WakeMetricsUnreadable(OSError):
    """Raised when an existing episodes.json cannot be read/parsed cleanly (never clobber history)."""


_RETRY_LOCK = threading.Lock()
_RETRY_QUEUE = collections.deque()
_RETRY_WORKER = None


def _drain_retries():
    global _RETRY_WORKER
    while True:
        with _RETRY_LOCK:
            if not _RETRY_QUEUE:
                _RETRY_WORKER = None
                return
            fn, on_error = _RETRY_QUEUE.popleft()
        try:
            fn()
        except Exception as err:
            if on_error is not None:
                try:
                    on_error(err)
                except Exception:
                    pass


def enqueue_retry(fn, *, on_error=None):
    """Queue a contended wake-metrics write off the request critical path (r9 R8-1)."""
    global _RETRY_WORKER
    full = False
    with _RETRY_LOCK:
        if len(_RETRY_QUEUE) >= RETRY_QUEUE_MAX:
            full = True
        else:
            _RETRY_QUEUE.append((fn, on_error))
            if _RETRY_WORKER is None or not _RETRY_WORKER.is_alive():
                worker = threading.Thread(target=_drain_retries, name='wake-metrics-retry', daemon=True)
                _RETRY_WORKER = worker
                worker.start()
    if full and on_error is not None:
        on_error(RuntimeError('wake-metrics retry queue full (%d)' % RETRY_QUEUE_MAX))


def flush_retries(timeout=5.0):
    """Wait for any queued wake-metrics background retries to drain (used by tests)."""
    deadline = time.monotonic() + float(timeout)
    while time.monotonic() < deadline:
        with _RETRY_LOCK:
            worker = _RETRY_WORKER
            empty = not _RETRY_QUEUE
        if worker is None or not worker.is_alive():
            if empty:
                return True
        else:
            remaining = max(0.01, deadline - time.monotonic())
            worker.join(timeout=min(0.05, remaining))
            continue
        time.sleep(0.005)
    with _RETRY_LOCK:
        return not _RETRY_QUEUE and (_RETRY_WORKER is None or not _RETRY_WORKER.is_alive())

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
def _file_lock(lock_path, budget=None, *, dir_fd=None, leaf_name=None):
    """Cross-thread and cross-process non-blocking lock reusing wake_status's Windows/no-fcntl safe lock (M8)."""
    import wake_status
    if budget is None:
        budget = LOCK_BUDGET_SECONDS
    try:
        with wake_status._agent_file_lock(lock_path, budget=budget, dir_fd=dir_fd, leaf_name=leaf_name):
            yield
    except wake_status.WakeStatusBusy as err:
        raise TimeoutError(str(err)) from None


def _trim_entries(entries):
    kept = entries[-MAX_ENTRIES:]
    while kept:
        blob = (json.dumps({'schema': SCHEMA, 'entries': kept}, separators=(',', ':')) + '\n').encode('utf-8')
        if len(blob) <= MAX_BYTES:
            return kept, blob
        kept = kept[max(1, len(kept) // 10):]
    blob = (json.dumps({'schema': SCHEMA, 'entries': []}, separators=(',', ':')) + '\n').encode('utf-8')
    return [], blob


def _read_file_entries(path, *, dir_fd=None, leaf_name=None, strict=False):
    import wake_status
    try:
        target = leaf_name if dir_fd is not None else str(path)
        if dir_fd is None and os.path.lexists(str(path)):
            wake_status._check_not_link(path)
        flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_BINARY', 0)
        try:
            fd = os.open(target, flags, **({'dir_fd': dir_fd} if dir_fd is not None else {}))
        except FileNotFoundError:
            return []
        try:
            st = os.fstat(fd)
            if wake_status._is_reparse_or_link(st) or not stat.S_ISREG(st.st_mode) or st.st_size > MAX_BYTES * 2:
                if strict:
                    raise WakeMetricsUnreadable('Refusing unreadable or oversized wake-metrics file: %s' % (path,))
                return []
            chunks = []
            total = 0
            limit = MAX_BYTES * 2 + 1
            while total < limit:
                chunk = os.read(fd, limit - total)
                if not chunk:
                    break
                chunks.append(chunk)
                total += len(chunk)
            raw = b''.join(chunks)
            if len(raw) > MAX_BYTES * 2:
                if strict:
                    raise WakeMetricsUnreadable('Wake-metrics file exceeds size limit: %s' % (path,))
                return []
        finally:
            os.close(fd)
        import record_json
        doc = record_json.loads(raw.decode('utf-8'))
        if isinstance(doc, dict) and doc.get('schema') == SCHEMA and isinstance(doc.get('entries'), list):
            return [e for e in doc['entries'] if isinstance(e, dict)]
        if strict:
            raise WakeMetricsUnreadable('Malformed wake-metrics document: %s' % (path,))
    except WakeMetricsUnreadable:
        if strict:
            raise
    except (OSError, ValueError, UnicodeError) as err:
        if strict:
            raise WakeMetricsUnreadable('Unable to read wake-metrics file %s: %s' % (path, err)) from err
    return []


def _mutate_entries(project_dir, project_id, fn, *, budget=None):
    """Apply ``fn(entries) -> (result, changed)`` under lock; skip disk write when ``not changed`` (S3)."""
    if project_dir is None:
        key = str(project_id)
        with _MEM_LOCK:
            entries = list(_MEM_STORES.get(key) or [])
            res, changed = fn(entries)
            if changed:
                kept, _ = _trim_entries(entries)
                _MEM_STORES[key] = kept
            return res
    import wake_status
    with wake_status._open_verified_dir(project_dir, DIRECTORY, create=True) as (mdir, dir_fd):
        path = mdir / FILENAME
        lock_leaf = 'episodes.lock'
        lock_path = mdir / lock_leaf
        with _file_lock(lock_path, budget=budget, dir_fd=dir_fd, leaf_name=lock_leaf):
            entries = _read_file_entries(path, dir_fd=dir_fd, leaf_name=FILENAME, strict=True)
            res, changed = fn(entries)
            if not changed:
                return res
            _kept, blob = _trim_entries(entries)
            tmp_leaf = '.episodes.%d.%d.%s.tmp' % (os.getpid(), threading.get_ident(), secrets.token_hex(6))
            tmp_target = tmp_leaf if dir_fd is not None else str(mdir / tmp_leaf)
            dst_target = FILENAME if dir_fd is not None else str(path)
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_BINARY', 0)
            fd = os.open(tmp_target, flags, 0o600, **({'dir_fd': dir_fd} if dir_fd is not None else {}))
            try:
                tst = os.fstat(fd)
                if wake_status._is_reparse_or_link(tst) or not stat.S_ISREG(tst.st_mode):
                    raise OSError('Refusing non-regular temporary metrics file')
                wake_status._write_all(fd, blob)
                os.fsync(fd)
                os.close(fd)
                fd = None
                wake_status._atomic_replace(tmp_target, dst_target, dir_fd=dir_fd)
            except BaseException:
                if fd is not None:
                    try:
                        os.close(fd)
                    except OSError:
                        pass
                try:
                    os.unlink(tmp_target, **({'dir_fd': dir_fd} if dir_fd is not None else {}))
                except OSError:
                    pass
                raise
            return res


def load_entries(project_dir, project_id):
    if project_dir is None:
        with _MEM_LOCK:
            return [dict(e) for e in (_MEM_STORES.get(str(project_id)) or [])]
    import wake_status
    try:
        with wake_status._open_verified_dir(project_dir, DIRECTORY, create=False) as (mdir, dir_fd):
            return _read_file_entries(mdir / FILENAME, dir_fd=dir_fd, leaf_name=FILENAME)
    except OSError:
        return []


def clear_memory_store(project_id=None):
    """Test helper to reset in-memory metrics stores."""
    with _MEM_LOCK:
        if project_id is None:
            _MEM_STORES.clear()
        else:
            _MEM_STORES.pop(str(project_id), None)


def record_event(project_dir, *, project, task, agent_id, event_kind, t_event=None, episode_id=None, budget=None):
    """Open a wake-latency episode when an event commits for ``agent_id`` (deduplicated by ``episode_id``, M10)."""
    if event_kind not in EVENT_KIND_SET:
        raise ValueError('Unknown wake event_kind: %r' % (event_kind,))
    if not (_SAFE_ID.fullmatch(str(project)) and _SAFE_ID.fullmatch(str(task)) and _SAFE_ID.fullmatch(str(agent_id))):
        raise ValueError('Invalid identifier for wake metrics')
    ts = _iso_utc(t_event)
    eid = (episode_id or ('ep-%s-%s-%s' % (event_kind, task, ts.replace(':', '').replace('-', ''))))[:120]

    def apply(entries):
        if episode_id is not None:
            for existing in entries:
                if existing.get('episode_id') == eid:
                    return dict(existing), False
        entry = {
            'episode_id': eid,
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
        return dict(entry), True

    return _mutate_entries(project_dir, project, apply, budget=budget)


def mark_polled(project_dir, *, project, agent_id, tasks, t_polled=None, budget=None):
    """Stamp ``t_polled`` on open episodes for ``agent_id`` whose task was served in /me/next or /wait."""
    task_set = {str(t) for t in (tasks or []) if t}
    if not task_set:
        return 0
    ts = _iso_utc(t_polled)
    polled_dt = _parse_iso(ts)

    def apply(entries):
        count = 0
        for e in entries:
            if (e.get('agent_id') == str(agent_id) and e.get('outcome') == 'open'
                    and e.get('t_polled') is None and e.get('task') in task_set):
                ev_dt = _parse_iso(e.get('t_event'))
                if ev_dt is None or polled_dt is None or polled_dt >= ev_dt:
                    e['t_polled'] = ts
                    count += 1
        return count, count > 0

    return _mutate_entries(project_dir, project, apply, budget=budget)


def mark_dispatched(project_dir, *, project, agent_id, t_dispatched=None, budget=None):
    """Stamp ``t_dispatched`` only on open, ALREADY-POLLED episodes in time order where ``t_dispatched >= t_polled >= t_event`` (M10)."""
    ts = _iso_utc(t_dispatched)
    disp_dt = _parse_iso(ts)

    def apply(entries):
        if disp_dt is None:
            return 0, False
        eligible = []
        for idx, e in enumerate(entries):
            if (e.get('agent_id') == str(agent_id) and e.get('outcome') == 'open'
                    and e.get('t_dispatched') is None and e.get('t_polled') is not None):
                ev_dt = _parse_iso(e.get('t_event'))
                polled_dt = _parse_iso(e.get('t_polled'))
                if ev_dt is not None and polled_dt is not None and ev_dt <= polled_dt <= disp_dt:
                    eligible.append((ev_dt, idx, e))
        eligible.sort(key=lambda item: (item[0], item[1]))
        for _ev_dt, _idx, e in eligible:
            e['t_dispatched'] = ts
        count = len(eligible)
        return count, count > 0

    return _mutate_entries(project_dir, project, apply, budget=budget)


def mark_first_write(project_dir, *, project, task, agent_id, t_first_write=None, budget=None):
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
        return completed, completed > 0

    return _mutate_entries(project_dir, project, apply, budget=budget)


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
