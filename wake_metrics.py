#!/usr/bin/env python3
"""Best-effort server-side wake-latency metrics log (kittrial-5bb.637).

Lives beside ``wake_log.py`` under ``<project>/.wake-metrics/episodes.json``
with a per-project append-only journal (``journal-YYYYMMDD.jsonl``,
``O_APPEND`` + ``fsync``; appends to the same journal file are serialized
in-process via a per-path lock so Windows CRT ``_O_APPEND`` seek-then-write
cannot lose events across threads within one server process).

Best-effort contract (kittrial-5bb.637 r11, PM stop rule 01a23ea5):
- Metrics NEVER block or fail the wake, poll, or close HTTP paths: HTTP
  handlers dispatch journal appends off the request path via
  ``dispatch_best_effort`` so ``POST /v1/agents/me/wake-status``
  (window-closed) and ``GET /v1/agents/me/next`` never wait on metrics disk
  I/O or ``os.fsync`` stalls.
- Loss CAN occur and is explicitly counted in ``dropped_events`` and
  ``dropped_by_reason`` (visible on ``GET /v1/projects/{pid}/wake-metrics``
  and ``GET /v1/agents/{aid}/wake-metrics``) across every detectable loss path:
  - ``oversize-line``: a journal line exceeds ``MAX_JOURNAL_LINE_BYTES`` (4096 B)
    on write or fold (multi-task ``mark_polled`` batches are split automatically
    at encoded-byte boundaries to avoid dropping normal polls);
  - ``torn-line``: a truncated/corrupt journal line or torn trailing tail;
  - ``append-failed``: journal append/fsync or wrapper I/O error;
  - ``queue-full``: best-effort async queue full (``BEST_EFFORT_QUEUE_MAX``)
    during sustained metrics-disk stalls;
  - ``file-replaced``: journal shrank below its folded offset (externally
    replaced/truncated) or became non-regular;
  - ``unreadable-store``: existing ``episodes.json`` is corrupt/unreadable
    (preserved untouched rather than clobbered).
- Undetectable process-level loss modes under best-effort delivery:
  - An abrupt ``SIGKILL`` before the async best-effort dispatcher flushes queued
    events to ``journal-YYYYMMDD.jsonl`` can lose queued in-memory events (clean
    server shutdown drains via ``flush_best_effort`` + ``fold_pending``);
  - On Windows, concurrent appenders from *separate OS processes* writing to the
    same journal file remain subject to non-atomic CRT ``_O_APPEND``
    seek-then-write overwrites (within a single server process, per-path lock
    serialization eliminates this race).

Records zero free text: only bounded IDs, closed event kinds, closed drop
reasons, and UTC timestamps.
"""
import collections
import contextlib
import json
import os
import re
import secrets
import stat
import sys
import threading
import time
import weakref
from datetime import datetime, timezone
from pathlib import Path

SCHEMA = 'wake-metrics-v1'
DELIVERY_MODE = 'best-effort'
DIRECTORY = '.wake-metrics'
FILENAME = 'episodes.json'
JOURNAL_PREFIX = 'journal-'
JOURNAL_SUFFIX = '.jsonl'
JOURNAL_LEGACY_FILENAME = 'journal.jsonl'
MAX_ENTRIES = 500
MAX_BYTES = 131072
MAX_JOURNAL_LINE_BYTES = 4096
MAX_JOURNAL_FOLD_BYTES = 4 * 1024 * 1024
JOURNAL_GC_GRACE_SECONDS = 3600
LOCK_BUDGET_SECONDS = 10.0  # withstands multi-second fsync stalls under load (kittrial-5bb.637 r8)
FOREGROUND_LOCK_BUDGET_SECONDS = 0.2
LOCK_POLL_SECONDS = 0.005
BEST_EFFORT_QUEUE_MAX = 512

DROP_REASONS = (
    'queue-full',
    'append-failed',
    'oversize-line',
    'torn-line',
    'file-replaced',
    'unreadable-store',
)
DROP_REASON_SET = frozenset(DROP_REASONS)


class WakeMetricsUnreadable(OSError):
    """Raised when an existing episodes.json cannot be read/parsed cleanly (never clobber history)."""


EVENT_KINDS = (
    'assignment',
    'request-changes',
    'comment-or-note',
    'review-request',
    'reassignment-away',
)
EVENT_KIND_SET = frozenset(EVENT_KINDS)
OUTCOMES = frozenset({'open', 'completed', 'not-awake'})
_VALID_OPS = frozenset({'record_event', 'mark_polled', 'mark_dispatched', 'mark_first_write'})

_SAFE_ID = re.compile(r'^[A-Za-z0-9][A-Za-z0-9_.:/@-]{0,160}\Z')
_MEM_LOCK = threading.Lock()
_MEM_STORES = {}  # key -> list[dict]
_PENDING_LOCK = threading.Lock()
_PENDING_DIRS = set()  # set of (str(project_dir), str(project_id))

# Process-local best-effort drop counters (write/dispatch/unreadable paths)
_DROP_LOCK = threading.Lock()
_PROCESS_DROPS = {}  # project_id -> {reason: count}

# Best-effort non-blocking async metrics dispatcher (r11: wake/close paths never wait on metrics I/O)
_BE_LOCK = threading.Lock()
_BE_QUEUE = collections.deque()
_BE_WORKER = None
_BE_IN_FLIGHT = 0


class _PathLock:
    """Weakly-referenceable holder for a per-journal-path in-process threading lock (Opus MUST-1)."""
    __slots__ = ('lock', '__weakref__')

    def __init__(self):
        self.lock = threading.Lock()


_JOURNAL_PATH_LOCKS_GUARD = threading.Lock()
_JOURNAL_PATH_LOCKS = weakref.WeakValueDictionary()


@contextlib.contextmanager
def _journal_path_lock(path):
    """Serialize in-process appends per journal file without touching episodes.lock (prevents Windows CRT _O_APPEND races)."""
    key = os.path.normcase(os.path.abspath(str(path)))
    with _JOURNAL_PATH_LOCKS_GUARD:
        holder = _JOURNAL_PATH_LOCKS.get(key)
        if holder is None:
            holder = _PathLock()
            _JOURNAL_PATH_LOCKS[key] = holder
    with holder.lock:
        yield


def record_drop(project_id, reason, count=1):
    """Increment the best-effort dropped-event counter for ``(project_id, reason)``."""
    if not project_id or count <= 0:
        return
    clean_reason = reason if reason in DROP_REASON_SET else 'append-failed'
    pid = str(project_id)
    with _DROP_LOCK:
        bucket = _PROCESS_DROPS.setdefault(pid, {})
        bucket[clean_reason] = int(bucket.get(clean_reason, 0)) + int(count)


def clear_drop_counts(project_id=None):
    """Test helper to reset in-process drop counters."""
    with _DROP_LOCK:
        if project_id is None:
            _PROCESS_DROPS.clear()
        else:
            _PROCESS_DROPS.pop(str(project_id), None)


def _process_drop_counts(project_id):
    with _DROP_LOCK:
        return dict(_PROCESS_DROPS.get(str(project_id)) or {})


def _drain_best_effort():
    global _BE_WORKER, _BE_IN_FLIGHT
    try:
        while True:
            with _BE_LOCK:
                if not _BE_QUEUE:
                    _BE_WORKER = None
                    return
                pid, fn, on_error = _BE_QUEUE.popleft()
                _BE_IN_FLIGHT += 1
            try:
                fn()
            except Exception as err:
                record_drop(pid, 'append-failed')
                if on_error is not None:
                    try:
                        on_error(err)
                    except Exception:
                        pass
            finally:
                with _BE_LOCK:
                    _BE_IN_FLIGHT = max(0, _BE_IN_FLIGHT - 1)
    finally:
        with _BE_LOCK:
            if _BE_WORKER is threading.current_thread():
                _BE_WORKER = None


def _ensure_be_worker_locked():
    global _BE_WORKER
    if _BE_WORKER is None or not _BE_WORKER.is_alive():
        worker = threading.Thread(target=_drain_best_effort, name='wake-metrics-best-effort', daemon=True)
        _BE_WORKER = worker
        worker.start()


def dispatch_best_effort(project_id, fn, *, on_error=None):
    """Enqueue a best-effort metrics write off the HTTP request path (never blocks wake/close)."""
    pid = str(project_id or '')
    overflow = False
    with _BE_LOCK:
        if len(_BE_QUEUE) >= BEST_EFFORT_QUEUE_MAX:
            overflow = True
            # Still ensure a live worker drains the backlog even on overflow (prevents dead-worker wedging).
            _ensure_be_worker_locked()
        else:
            _BE_QUEUE.append((pid, fn, on_error))
            _ensure_be_worker_locked()
    if overflow:
        record_drop(pid, 'queue-full')
        err = RuntimeError('wake-metrics best-effort queue full (%d)' % BEST_EFFORT_QUEUE_MAX)
        if on_error is not None:
            try:
                on_error(err)
            except Exception:
                pass
        else:
            try:
                print('wake-metrics: dropped event (project=%s): %s' % (pid, err), file=sys.stderr, flush=True)
            except Exception:
                pass


def has_pending_best_effort():
    with _BE_LOCK:
        return bool(_BE_QUEUE) or _BE_IN_FLIGHT > 0


def flush_best_effort(timeout=5.0):
    """Wait up to ``timeout`` seconds for queued best-effort dispatches to finish."""
    deadline = time.monotonic() + max(0.0, float(timeout))
    while True:
        with _BE_LOCK:
            idle = (not _BE_QUEUE) and (_BE_IN_FLIGHT == 0)
            worker = _BE_WORKER
        if idle:
            return True
        if time.monotonic() >= deadline:
            return False
        if worker is not None and worker.is_alive():
            remaining = max(0.005, deadline - time.monotonic())
            worker.join(timeout=min(0.05, remaining))
        else:
            with _BE_LOCK:
                if _BE_QUEUE:
                    _ensure_be_worker_locked()
            time.sleep(0.005)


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


def _journal_leaf_for_now():
    return '%s%s%s' % (JOURNAL_PREFIX, datetime.now(timezone.utc).strftime('%Y%m%d'), JOURNAL_SUFFIX)


def journal_path(project_dir):
    """Return the active append-only journal path for ``project_dir``."""
    return Path(project_dir) / DIRECTORY / _journal_leaf_for_now()


def has_pending_journal():
    with _PENDING_LOCK:
        return bool(_PENDING_DIRS) or has_pending_best_effort()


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


def _empty_meta():
    return {
        'journal_offsets': {},
        'journal_torn_lines': 0,
        'journal_last_torn': {},
        'journal_dropped_by_reason': {},
    }


def _record_meta_drop(meta, reason, count=1):
    if count <= 0:
        return
    clean_reason = reason if reason in DROP_REASON_SET else 'torn-line'
    bucket = meta.setdefault('journal_dropped_by_reason', {})
    bucket[clean_reason] = int(bucket.get(clean_reason, 0)) + int(count)


def _encode_doc(entries, meta=None):
    doc = {'schema': SCHEMA, 'entries': entries}
    if isinstance(meta, dict):
        offsets = meta.get('journal_offsets')
        if isinstance(offsets, dict) and offsets:
            doc['journal_offsets'] = offsets
        torn = meta.get('journal_torn_lines')
        if isinstance(torn, int) and torn > 0:
            doc['journal_torn_lines'] = torn
        last_torn = meta.get('journal_last_torn')
        if isinstance(last_torn, dict) and last_torn:
            doc['journal_last_torn'] = last_torn
        dropped_by_reason = meta.get('journal_dropped_by_reason')
        if isinstance(dropped_by_reason, dict) and dropped_by_reason:
            doc['journal_dropped_by_reason'] = dropped_by_reason
    return (json.dumps(doc, separators=(',', ':')) + '\n').encode('utf-8')


def _trim_entries(entries, meta=None):
    kept = entries[-MAX_ENTRIES:]
    while kept:
        blob = _encode_doc(kept, meta)
        if len(blob) <= MAX_BYTES:
            return kept, blob
        kept = kept[max(1, len(kept) // 10):]
    blob = _encode_doc([], meta)
    return [], blob


def _read_file_doc(path, *, dir_fd=None, leaf_name=None, strict=False):
    import wake_status
    meta = _empty_meta()
    try:
        target = leaf_name if dir_fd is not None else str(path)
        if dir_fd is None and os.path.lexists(str(path)):
            wake_status._check_not_link(path)
        flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_BINARY', 0)
        try:
            fd = os.open(target, flags, **({'dir_fd': dir_fd} if dir_fd is not None else {}))
        except FileNotFoundError:
            return [], meta
        try:
            st = os.fstat(fd)
            if wake_status._is_reparse_or_link(st) or not stat.S_ISREG(st.st_mode) or st.st_size > MAX_BYTES * 2:
                if strict:
                    raise WakeMetricsUnreadable('Refusing unreadable or oversized wake-metrics file: %s' % (path,))
                return [], meta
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
                return [], meta
        finally:
            os.close(fd)
        import record_json
        doc = record_json.loads(raw.decode('utf-8'))
        if isinstance(doc, dict) and doc.get('schema') == SCHEMA and isinstance(doc.get('entries'), list):
            if isinstance(doc.get('journal_offsets'), dict):
                meta['journal_offsets'] = {
                    str(k): int(v) for k, v in doc['journal_offsets'].items()
                    if isinstance(k, str) and isinstance(v, int) and not isinstance(v, bool) and v >= 0
                }
            if isinstance(doc.get('journal_torn_lines'), int) and not isinstance(doc.get('journal_torn_lines'), bool):
                meta['journal_torn_lines'] = max(0, doc['journal_torn_lines'])
            if isinstance(doc.get('journal_last_torn'), dict):
                meta['journal_last_torn'] = {
                    str(k): int(v) for k, v in doc['journal_last_torn'].items()
                    if isinstance(k, str) and isinstance(v, int) and not isinstance(v, bool) and v >= 0
                }
            if isinstance(doc.get('journal_dropped_by_reason'), dict):
                meta['journal_dropped_by_reason'] = {
                    str(k): int(v) for k, v in doc['journal_dropped_by_reason'].items()
                    if isinstance(k, str) and k in DROP_REASON_SET
                    and isinstance(v, int) and not isinstance(v, bool) and v > 0
                }
            return [e for e in doc['entries'] if isinstance(e, dict)], meta
        if strict:
            raise WakeMetricsUnreadable('Malformed wake-metrics document: %s' % (path,))
    except WakeMetricsUnreadable:
        if strict:
            raise
    except (OSError, ValueError, UnicodeError) as err:
        if strict:
            raise WakeMetricsUnreadable('Unable to read wake-metrics file %s: %s' % (path, err)) from err
    return [], meta


def _read_file_entries(path, *, dir_fd=None, leaf_name=None, strict=False):
    entries, _meta = _read_file_doc(path, dir_fd=dir_fd, leaf_name=leaf_name, strict=strict)
    return entries


def _write_file_doc(mdir, dir_fd, entries, meta=None):
    import wake_status
    path = mdir / FILENAME
    _kept, blob = _trim_entries(entries, meta)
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
    return _kept


def _list_journal_leaves(mdir, dir_fd=None):
    try:
        names = os.listdir(dir_fd) if dir_fd is not None else os.listdir(str(mdir))
    except OSError:
        return []
    leaves = [
        name for name in names
        if name == JOURNAL_LEGACY_FILENAME
        or (name.startswith(JOURNAL_PREFIX) and name.endswith(JOURNAL_SUFFIX))
    ]
    leaves.sort()
    return leaves


def _append_journal_op(project_dir, project_id, op_record):
    """Append one bounded JSON line to the per-project journal (per-path in-process lock, O_APPEND, fsync; never episodes.lock)."""
    import wake_status
    payload_bytes = json.dumps(op_record, separators=(',', ':')).encode('utf-8')
    if len(payload_bytes) > MAX_JOURNAL_LINE_BYTES:
        record_drop(project_id, 'oversize-line')
        try:
            print('wake-metrics: dropped oversize journal line (%d > %d bytes, project=%s)'
                  % (len(payload_bytes), MAX_JOURNAL_LINE_BYTES, project_id), file=sys.stderr, flush=True)
        except Exception:
            pass
        return
    with wake_status._open_verified_dir(project_dir, DIRECTORY, create=True) as (mdir, dir_fd):
        leaf = _journal_leaf_for_now()
        jpath = mdir / leaf
        target = leaf if dir_fd is not None else str(jpath)
        with _journal_path_lock(jpath):
            if dir_fd is None and os.path.lexists(str(jpath)):
                wake_status._check_not_link(jpath)
            flags = (os.O_WRONLY | os.O_CREAT | os.O_APPEND
                     | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_BINARY', 0))
            fd = os.open(target, flags, 0o600, **({'dir_fd': dir_fd} if dir_fd is not None else {}))
            try:
                st = os.fstat(fd)
                if wake_status._is_reparse_or_link(st) or not stat.S_ISREG(st.st_mode):
                    raise OSError('Refusing non-regular wake-metrics journal file')
                # Leading + trailing newline isolates any prior crash-torn last line on its own line.
                line = b'\n' + payload_bytes + b'\n'
                wake_status._write_all(fd, line)
                os.fsync(fd)
            finally:
                os.close(fd)
    with _PENDING_LOCK:
        _PENDING_DIRS.add((str(Path(project_dir)), str(project_id)))


def _apply_record_event(entries, *, project, task, agent_id, event_kind, ts, eid, dedupe=False):
    if dedupe:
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


def _apply_mark_polled(entries, *, agent_id, task_set, ts):
    if not task_set:
        return 0, False
    polled_dt = _parse_iso(ts)
    count = 0
    for e in entries:
        if (e.get('agent_id') == str(agent_id) and e.get('outcome') == 'open'
                and e.get('t_polled') is None and e.get('task') in task_set):
            ev_dt = _parse_iso(e.get('t_event'))
            if ev_dt is None or polled_dt is None or polled_dt >= ev_dt:
                e['t_polled'] = ts
                count += 1
    return count, count > 0


def _apply_mark_dispatched(entries, *, agent_id, ts):
    disp_dt = _parse_iso(ts)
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


def _apply_mark_first_write(entries, *, task, agent_id, ts):
    write_dt = _parse_iso(ts)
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


def _apply_journal_op(entries, op_rec):
    op = op_rec.get('op')
    if op == 'record_event':
        project = op_rec.get('project')
        task = op_rec.get('task')
        agent_id = op_rec.get('agent_id')
        event_kind = op_rec.get('event_kind')
        ts = op_rec.get('t_event')
        eid = op_rec.get('episode_id')
        if (event_kind not in EVENT_KIND_SET or not isinstance(eid, str) or not eid
                or not isinstance(ts, str) or _parse_iso(ts) is None
                or not (_SAFE_ID.fullmatch(str(project or ''))
                        and _SAFE_ID.fullmatch(str(task or ''))
                        and _SAFE_ID.fullmatch(str(agent_id or '')))):
            return False, False
        _res, changed = _apply_record_event(
            entries, project=project, task=task, agent_id=agent_id,
            event_kind=event_kind, ts=ts, eid=eid[:120], dedupe=True,
        )
        return True, changed
    if op == 'mark_polled':
        agent_id = op_rec.get('agent_id')
        tasks = op_rec.get('tasks')
        ts = op_rec.get('t_polled')
        if not isinstance(agent_id, str) or not isinstance(tasks, list) or not isinstance(ts, str) or _parse_iso(ts) is None:
            return False, False
        task_set = {str(t) for t in tasks if isinstance(t, str) and t}
        _cnt, changed = _apply_mark_polled(entries, agent_id=agent_id, task_set=task_set, ts=ts)
        return True, changed
    if op == 'mark_dispatched':
        agent_id = op_rec.get('agent_id')
        ts = op_rec.get('t_dispatched')
        if not isinstance(agent_id, str) or not isinstance(ts, str) or _parse_iso(ts) is None:
            return False, False
        _cnt, changed = _apply_mark_dispatched(entries, agent_id=agent_id, ts=ts)
        return True, changed
    if op == 'mark_first_write':
        agent_id = op_rec.get('agent_id')
        task = op_rec.get('task')
        ts = op_rec.get('t_first_write')
        if not isinstance(agent_id, str) or not isinstance(task, str) or not isinstance(ts, str) or _parse_iso(ts) is None:
            return False, False
        _cnt, changed = _apply_mark_first_write(entries, task=task, agent_id=agent_id, ts=ts)
        return True, changed
    return False, False


def _fold_journal_into_entries(mdir, dir_fd, entries, meta, *, record_warnings=True):
    """Fold all unfolded journal lines in ``mdir`` into ``entries`` in journal order.

    Returns ``(folded_ops, entries_changed, meta_changed, gc_leaves)``.
    """
    import record_json
    import wake_status

    leaves = _list_journal_leaves(mdir, dir_fd=dir_fd)
    if not leaves:
        return 0, False, False, []

    offsets = meta.setdefault('journal_offsets', {})
    last_torn = meta.setdefault('journal_last_torn', {})
    today_leaf = _journal_leaf_for_now()
    now_epoch = time.time()

    folded_ops = 0
    entries_changed = False
    meta_changed = False
    gc_leaves = []

    for leaf in leaves:
        jpath = mdir / leaf
        target = leaf if dir_fd is not None else str(jpath)
        if dir_fd is None and os.path.lexists(str(jpath)):
            try:
                wake_status._check_not_link(jpath)
            except OSError:
                _record_meta_drop(meta, 'file-replaced')
                meta_changed = True
                continue
        flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_BINARY', 0)
        try:
            fd = os.open(target, flags, **({'dir_fd': dir_fd} if dir_fd is not None else {}))
        except OSError:
            continue
        try:
            st = os.fstat(fd)
            if wake_status._is_reparse_or_link(st) or not stat.S_ISREG(st.st_mode):
                _record_meta_drop(meta, 'file-replaced')
                meta_changed = True
                continue
            file_size = st.st_size
            file_mtime = st.st_mtime
            start_off = offsets.get(leaf, 0)
            if start_off > file_size:
                start_off = 0
                offsets[leaf] = 0
                last_torn.pop(leaf, None)
                _record_meta_drop(meta, 'file-replaced')
                meta_changed = True
                if record_warnings:
                    try:
                        print('wake-metrics: journal %s shrank/replaced (size %d < offset); resetting offset'
                              % (leaf, file_size), file=sys.stderr, flush=True)
                    except Exception:
                        pass
            if start_off < file_size:
                os.lseek(fd, start_off, os.SEEK_SET)
                remaining = min(file_size - start_off, MAX_JOURNAL_FOLD_BYTES)
                chunks = []
                got = 0
                while got < remaining:
                    chunk = os.read(fd, remaining - got)
                    if not chunk:
                        break
                    chunks.append(chunk)
                    got += len(chunk)
                raw = b''.join(chunks)
            else:
                raw = b''
        finally:
            os.close(fd)

        pos = start_off
        idx = 0
        raw_len = len(raw)
        while idx < raw_len:
            nl = raw.find(b'\n', idx)
            if nl == -1:
                # Trailing incomplete fragment without newline = torn last line.
                frag = raw[idx:]
                if frag.strip():
                    if last_torn.get(leaf) != pos:
                        meta['journal_torn_lines'] = int(meta.get('journal_torn_lines') or 0) + 1
                        _record_meta_drop(meta, 'torn-line')
                        last_torn[leaf] = pos
                        meta_changed = True
                        if record_warnings:
                            try:
                                print('wake-metrics: skipped torn last journal line in %s at offset %d'
                                      % (leaf, pos), file=sys.stderr, flush=True)
                            except Exception:
                                pass
                else:
                    pos += len(frag)
                break
            line_bytes = raw[idx:nl]
            next_pos = pos + (nl - idx) + 1
            stripped = line_bytes.strip()
            if stripped:
                if len(stripped) > MAX_JOURNAL_LINE_BYTES:
                    if last_torn.get(leaf) != pos:
                        _record_meta_drop(meta, 'oversize-line')
                        meta_changed = True
                        if record_warnings:
                            try:
                                print('wake-metrics: skipped oversize journal line in %s at offset %d (%d bytes)'
                                      % (leaf, pos, len(stripped)), file=sys.stderr, flush=True)
                            except Exception:
                                pass
                    if last_torn.get(leaf) == pos:
                        last_torn.pop(leaf, None)
                        meta_changed = True
                else:
                    parsed_ok = False
                    try:
                        op_rec = record_json.loads(stripped.decode('utf-8'))
                        if isinstance(op_rec, dict) and op_rec.get('op') in _VALID_OPS:
                            valid, mutated = _apply_journal_op(entries, op_rec)
                            if valid:
                                parsed_ok = True
                                folded_ops += 1
                                if mutated:
                                    entries_changed = True
                    except (ValueError, UnicodeError):
                        parsed_ok = False
                    if not parsed_ok:
                        if last_torn.get(leaf) != pos:
                            meta['journal_torn_lines'] = int(meta.get('journal_torn_lines') or 0) + 1
                            _record_meta_drop(meta, 'torn-line')
                            meta_changed = True
                            if record_warnings:
                                try:
                                    print('wake-metrics: skipped torn journal line in %s at offset %d'
                                          % (leaf, pos), file=sys.stderr, flush=True)
                                except Exception:
                                    pass
                        if last_torn.get(leaf) == pos:
                            last_torn.pop(leaf, None)
                            meta_changed = True
            pos = next_pos
            idx = nl + 1

        if pos != offsets.get(leaf, 0):
            offsets[leaf] = pos
            meta_changed = True

        if (leaf != today_leaf and leaf != JOURNAL_LEGACY_FILENAME
                and pos == file_size and leaf not in last_torn
                and (now_epoch - file_mtime) > JOURNAL_GC_GRACE_SECONDS):
            gc_leaves.append(leaf)

    live_set = set(leaves)
    for stale in [k for k in list(offsets.keys()) if k not in live_set]:
        offsets.pop(stale, None)
        last_torn.pop(stale, None)
        meta_changed = True

    return folded_ops, entries_changed, meta_changed, gc_leaves


def _unlink_gc_leaves(mdir, dir_fd, gc_leaves):
    for leaf in gc_leaves:
        target = leaf if dir_fd is not None else str(mdir / leaf)
        try:
            os.unlink(target, **({'dir_fd': dir_fd} if dir_fd is not None else {}))
        except OSError:
            pass


def fold_journal(project_dir, project_id, *, budget=None):
    """Fold any unfolded journal entries for ``project_dir`` into ``episodes.json`` under lock.

    Idempotent: calling twice produces zero double counting and skips redundant writes.
    """
    if has_pending_best_effort():
        flush_best_effort(timeout=FOREGROUND_LOCK_BUDGET_SECONDS)
    if project_dir is None:
        with _MEM_LOCK:
            return {'folded': 0, 'torn_lines': 0, 'entries': len(_MEM_STORES.get(str(project_id)) or [])}
    import wake_status
    try:
        cm = wake_status._open_verified_dir(project_dir, DIRECTORY, create=False)
    except OSError:
        return {'folded': 0, 'torn_lines': 0, 'entries': 0}
    try:
        with cm as (mdir, dir_fd):
            leaves = _list_journal_leaves(mdir, dir_fd=dir_fd)
            if not leaves:
                entries, meta = _read_file_doc(mdir / FILENAME, dir_fd=dir_fd, leaf_name=FILENAME, strict=False)
                return {
                    'folded': 0,
                    'torn_lines': int(meta.get('journal_torn_lines') or 0),
                    'entries': len(entries),
                }
            lock_leaf = 'episodes.lock'
            lock_path = mdir / lock_leaf
            with _file_lock(lock_path, budget=budget, dir_fd=dir_fd, leaf_name=lock_leaf):
                entries, meta = _read_file_doc(mdir / FILENAME, dir_fd=dir_fd, leaf_name=FILENAME, strict=True)
                folded_ops, entries_changed, meta_changed, gc_leaves = _fold_journal_into_entries(
                    mdir, dir_fd, entries, meta, record_warnings=True,
                )
                for leaf in gc_leaves:
                    meta['journal_offsets'].pop(leaf, None)
                    meta['journal_last_torn'].pop(leaf, None)
                    meta_changed = True
                if entries_changed or meta_changed:
                    entries = _write_file_doc(mdir, dir_fd, entries, meta)
                    _unlink_gc_leaves(mdir, dir_fd, gc_leaves)
                return {
                    'folded': folded_ops,
                    'torn_lines': int(meta.get('journal_torn_lines') or 0),
                    'entries': len(entries),
                }
    except FileNotFoundError:
        return {'folded': 0, 'torn_lines': 0, 'entries': 0}


def fold_pending(timeout=None):
    """Drain best-effort dispatches and fold all project directories with pending journal entries (server shutdown)."""
    budget_total = LOCK_BUDGET_SECONDS if timeout is None else max(0.0, float(timeout))
    deadline = time.monotonic() + budget_total
    if has_pending_best_effort():
        flush_best_effort(timeout=max(0.0, deadline - time.monotonic()))
    with _PENDING_LOCK:
        targets = list(_PENDING_DIRS)
    if not targets:
        return True
    all_ok = True
    for pdir_str, pid in targets:
        rem = max(0.0, deadline - time.monotonic())
        try:
            fold_journal(Path(pdir_str), pid, budget=rem)
            with _PENDING_LOCK:
                _PENDING_DIRS.discard((pdir_str, pid))
        except Exception as err:
            all_ok = False
            try:
                print('wake-metrics: fold_pending deferred (project=%s): %s' % (pid, err),
                      file=sys.stderr, flush=True)
            except Exception:
                pass
    return all_ok


def _mutate_entries(project_dir, project_id, fn, *, budget=None):
    """Apply ``fn(entries) -> (result, changed)`` under lock (folding any pending journal first); skip disk write when unchanged."""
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
            entries, meta = _read_file_doc(path, dir_fd=dir_fd, leaf_name=FILENAME, strict=True)
            _folded, j_changed, meta_changed, gc_leaves = _fold_journal_into_entries(
                mdir, dir_fd, entries, meta, record_warnings=True,
            )
            res, changed = fn(entries)
            for leaf in gc_leaves:
                meta['journal_offsets'].pop(leaf, None)
                meta['journal_last_torn'].pop(leaf, None)
                meta_changed = True
            if not (changed or j_changed or meta_changed):
                return res
            _write_file_doc(mdir, dir_fd, entries, meta)
            _unlink_gc_leaves(mdir, dir_fd, gc_leaves)
            return res


def load_entries(project_dir, project_id):
    if has_pending_best_effort():
        flush_best_effort(timeout=FOREGROUND_LOCK_BUDGET_SECONDS)
    if project_dir is None:
        with _MEM_LOCK:
            return [dict(e) for e in (_MEM_STORES.get(str(project_id)) or [])]
    import wake_status
    try:
        with wake_status._open_verified_dir(project_dir, DIRECTORY, create=False) as (mdir, dir_fd):
            leaves = _list_journal_leaves(mdir, dir_fd=dir_fd)
            if not leaves:
                return _read_file_entries(mdir / FILENAME, dir_fd=dir_fd, leaf_name=FILENAME)
            lock_leaf = 'episodes.lock'
            lock_path = mdir / lock_leaf
            try:
                with _file_lock(lock_path, budget=FOREGROUND_LOCK_BUDGET_SECONDS, dir_fd=dir_fd, leaf_name=lock_leaf):
                    entries, meta = _read_file_doc(mdir / FILENAME, dir_fd=dir_fd, leaf_name=FILENAME, strict=True)
                    _folded, j_changed, meta_changed, gc_leaves = _fold_journal_into_entries(
                        mdir, dir_fd, entries, meta, record_warnings=True,
                    )
                    for leaf in gc_leaves:
                        meta['journal_offsets'].pop(leaf, None)
                        meta['journal_last_torn'].pop(leaf, None)
                        meta_changed = True
                    if j_changed or meta_changed:
                        entries = _write_file_doc(mdir, dir_fd, entries, meta)
                        _unlink_gc_leaves(mdir, dir_fd, gc_leaves)
                    return entries
            except TimeoutError:
                entries, meta = _read_file_doc(mdir / FILENAME, dir_fd=dir_fd, leaf_name=FILENAME, strict=False)
                _fold_journal_into_entries(mdir, dir_fd, entries, meta, record_warnings=False)
                kept, _ = _trim_entries(entries, meta)
                return kept
            except WakeMetricsUnreadable:
                record_drop(project_id, 'unreadable-store')
                return []
    except OSError:
        return []


def load_drop_stats(project_dir, project_id):
    """Return combined persisted + in-process dropped-event stats for ``project_id``."""
    by_reason = _process_drop_counts(project_id)
    if project_dir is not None:
        import wake_status
        try:
            with wake_status._open_verified_dir(project_dir, DIRECTORY, create=False) as (mdir, dir_fd):
                _entries, meta = _read_file_doc(mdir / FILENAME, dir_fd=dir_fd, leaf_name=FILENAME, strict=False)
                for reason, cnt in (meta.get('journal_dropped_by_reason') or {}).items():
                    if reason in DROP_REASON_SET and isinstance(cnt, int) and cnt > 0:
                        by_reason[reason] = int(by_reason.get(reason, 0)) + cnt
        except OSError:
            pass
    cleaned = {k: int(v) for k, v in sorted(by_reason.items()) if k in DROP_REASON_SET and int(v) > 0}
    return {
        'dropped_events': sum(cleaned.values()),
        'dropped_by_reason': cleaned,
    }


def merge_drop_stats(stats_list):
    """Combine multiple per-project drop-stat dicts (for owner multi-project agent wake-metrics)."""
    combined = {}
    for st in stats_list or ():
        if not isinstance(st, dict):
            continue
        for reason, cnt in (st.get('dropped_by_reason') or {}).items():
            if reason in DROP_REASON_SET and isinstance(cnt, int) and cnt > 0:
                combined[reason] = int(combined.get(reason, 0)) + cnt
    cleaned = {k: int(v) for k, v in sorted(combined.items()) if int(v) > 0}
    return {
        'dropped_events': sum(cleaned.values()),
        'dropped_by_reason': cleaned,
    }


def clear_memory_store(project_id=None):
    """Test helper to reset in-memory metrics stores."""
    with _MEM_LOCK:
        if project_id is None:
            _MEM_STORES.clear()
        else:
            _MEM_STORES.pop(str(project_id), None)


def record_event(project_dir, *, project, task, agent_id, event_kind, t_event=None, episode_id=None, budget=None, journal=False):
    """Open a wake-latency episode when an event commits for ``agent_id`` (deduplicated by ``episode_id``, M10)."""
    if event_kind not in EVENT_KIND_SET:
        raise ValueError('Unknown wake event_kind: %r' % (event_kind,))
    if not (_SAFE_ID.fullmatch(str(project)) and _SAFE_ID.fullmatch(str(task)) and _SAFE_ID.fullmatch(str(agent_id))):
        raise ValueError('Invalid identifier for wake metrics')
    ts = _iso_utc(t_event)
    if episode_id is not None:
        eid = str(episode_id)[:120]
    elif journal:
        eid = ('ep-%s-%s-%s-%s' % (event_kind, task, ts.replace(':', '').replace('-', ''), secrets.token_hex(4)))[:120]
    else:
        eid = ('ep-%s-%s-%s' % (event_kind, task, ts.replace(':', '').replace('-', '')))[:120]

    if journal and project_dir is not None:
        _append_journal_op(project_dir, project, {
            'op': 'record_event',
            'episode_id': eid,
            'project': str(project),
            'task': str(task),
            'agent_id': str(agent_id),
            'event_kind': event_kind,
            't_event': ts,
        })
        return {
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

    def apply(entries):
        return _apply_record_event(
            entries, project=project, task=task, agent_id=agent_id,
            event_kind=event_kind, ts=ts, eid=eid, dedupe=(episode_id is not None),
        )

    return _mutate_entries(project_dir, project, apply, budget=budget)


def _split_poll_batches(agent_id, task_list, ts):
    """Split a poll task list so every encoded journal line stays <= MAX_JOURNAL_LINE_BYTES."""
    batches = []
    current = []
    for task_id in task_list:
        candidate = current + [task_id]
        rec = {'op': 'mark_polled', 'agent_id': str(agent_id), 'tasks': candidate, 't_polled': ts}
        encoded_len = len(json.dumps(rec, separators=(',', ':')).encode('utf-8'))
        if encoded_len <= MAX_JOURNAL_LINE_BYTES:
            current = candidate
        else:
            if current:
                batches.append(current)
                current = [task_id]
            else:
                # Single task_id alone exceeds MAX_JOURNAL_LINE_BYTES: let _append_journal_op record oversize-line drop.
                batches.append([task_id])
                current = []
    if current:
        batches.append(current)
    return batches


def mark_polled(project_dir, *, project, agent_id, tasks, t_polled=None, budget=None, journal=False):
    """Stamp ``t_polled`` on open episodes for ``agent_id`` whose task was served in /me/next or /wait."""
    task_list = sorted({str(t) for t in (tasks or []) if t})
    if not task_list:
        return 0
    ts = _iso_utc(t_polled)

    if journal and project_dir is not None:
        for batch in _split_poll_batches(agent_id, task_list, ts):
            _append_journal_op(project_dir, project, {
                'op': 'mark_polled',
                'agent_id': str(agent_id),
                'tasks': batch,
                't_polled': ts,
            })
        return 0

    task_set = set(task_list)

    def apply(entries):
        return _apply_mark_polled(entries, agent_id=agent_id, task_set=task_set, ts=ts)

    return _mutate_entries(project_dir, project, apply, budget=budget)


def mark_dispatched(project_dir, *, project, agent_id, t_dispatched=None, budget=None, journal=False):
    """Stamp ``t_dispatched`` only on open, ALREADY-POLLED episodes in time order where ``t_dispatched >= t_polled >= t_event`` (M10)."""
    ts = _iso_utc(t_dispatched)

    if journal and project_dir is not None:
        _append_journal_op(project_dir, project, {
            'op': 'mark_dispatched',
            'agent_id': str(agent_id),
            't_dispatched': ts,
        })
        return 0

    def apply(entries):
        return _apply_mark_dispatched(entries, agent_id=agent_id, ts=ts)

    return _mutate_entries(project_dir, project, apply, budget=budget)


def mark_first_write(project_dir, *, project, task, agent_id, t_first_write=None, budget=None, journal=False):
    """Complete open episodes for ``(agent_id, task)`` on the agent's first accepted kit write."""
    ts = _iso_utc(t_first_write)

    if journal and project_dir is not None:
        _append_journal_op(project_dir, project, {
            'op': 'mark_first_write',
            'agent_id': str(agent_id),
            'task': str(task),
            't_first_write': ts,
        })
        return 0

    def apply(entries):
        return _apply_mark_first_write(entries, task=task, agent_id=agent_id, ts=ts)

    return _mutate_entries(project_dir, project, apply, budget=budget)


def summarize(entries, *, agent_id=None, drop_stats=None):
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
    stats = drop_stats if isinstance(drop_stats, dict) else {'dropped_events': 0, 'dropped_by_reason': {}}
    dropped_by_reason = dict(stats.get('dropped_by_reason') or {})
    dropped_events = int(stats.get('dropped_events') or sum(dropped_by_reason.values()))
    return {
        'schema': SCHEMA,
        'delivery_mode': DELIVERY_MODE,
        'total_episodes': len(filtered),
        'completed_episodes': sum(v['completed'] for v in by_kind.values()),
        'dropped_events': dropped_events,
        'dropped_by_reason': dropped_by_reason,
        'by_kind': by_kind,
        'recent': filtered[-20:],
    }
