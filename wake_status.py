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
import errno
import hashlib
import json
import os
import re
import secrets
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
MAX_FUTURE_SKEW_SECONDS = 300      # reject future-dated last_wake_at skewing p95 metrics (N-F)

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
    'awaiting-first-confirmation',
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


class WakeStatusLockUnsupported(WakeStatusBusy):
    """Raised when neither fcntl nor msvcrt crash-safe locking is available (M8, kittrial-5bb.637)."""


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
    if not isinstance(client_kind, str) or client_kind not in CLIENT_KINDS:
        raise ValueError('client_kind must be one of: ' + ', '.join(sorted(CLIENT_KINDS)))
    bridge_version = payload['bridge_version']
    if not isinstance(bridge_version, str) or not _SEMVER.fullmatch(bridge_version):
        raise ValueError('bridge_version must be a valid version token (<= 32 chars)')
    if type(payload['watching']) is not bool:
        raise ValueError('watching must be a boolean')
    on_work = payload['on_work']
    if not isinstance(on_work, str) or on_work not in ON_WORK_VALUES:
        raise ValueError('on_work must be notify, prefill or submit')
    max_w = payload['max_wakes_per_hour']
    if type(max_w) is not int or not (0 <= max_w <= 1000):
        raise ValueError('max_wakes_per_hour must be an integer 0..1000')
    poll_s = payload['poll_seconds']
    if type(poll_s) is not int or not (1 <= poll_s <= 3600):
        raise ValueError('poll_seconds must be an integer 1..3600')
    status = payload['status']
    if not isinstance(status, str) or status not in STATUS_VALUES:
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


def _effective_status_key(rec):
    """Effective ``(wake_state, wake_reason)`` for a Bridge sidecar (SHOULD-6: stable ``status_since``)."""
    if not isinstance(rec, dict):
        return None
    if rec.get('status') == 'not-awake' and rec.get('reason') in REASONS:
        return ('not-awake', rec['reason'])
    if rec.get('watching') is False:
        return ('not-awake', 'watch-off')
    if rec.get('on_work') == 'notify' or rec.get('max_wakes_per_hour') == 0:
        return ('not-awake', 'auto-wake-disabled')
    return ('awake', None)


_FILE_ATTRIBUTE_REPARSE_POINT = 0x0400
_FILE_ATTRIBUTE_DIRECTORY = 0x0010
# In CPython, os.supports_dir_fd lists single-dir_fd primitives (open, mkdir, unlink, stat, rename),
# whereas os.replace takes src_dir_fd/dst_dir_fd (same renameat syscall as os.rename) and is NOT in
# os.supports_dir_fd on Linux. Check the actual supported primitives (M9, kittrial-5bb.637).
_DIR_FD_SET = getattr(os, 'supports_dir_fd', set())
_SUPPORTS_DIR_FD = (
    os.name == 'posix'
    and os.open in _DIR_FD_SET
    and os.mkdir in _DIR_FD_SET
    and os.unlink in _DIR_FD_SET
    and os.stat in _DIR_FD_SET
    and (os.replace in _DIR_FD_SET or os.rename in _DIR_FD_SET)
    and hasattr(os, 'O_DIRECTORY')
    and hasattr(os, 'O_NOFOLLOW')
    and hasattr(os, 'fchmod')
)
_THREAD_LOCKS_GUARD = threading.Lock()
_THREAD_LOCKS = {}


def _thread_lock_for(key):
    with _THREAD_LOCKS_GUARD:
        lock = _THREAD_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _THREAD_LOCKS[key] = lock
        return lock


def _is_reparse_or_link(st):
    if stat.S_ISLNK(st.st_mode):
        return True
    attrs = getattr(st, 'st_file_attributes', 0)
    return bool(attrs & _FILE_ATTRIBUTE_REPARSE_POINT)


def _check_not_link(path):
    st = os.lstat(str(path))
    if _is_reparse_or_link(st):
        raise OSError('Refusing symlink or reparse component: %s' % (path,))
    return st


@contextlib.contextmanager
def _hold_windows_dir_handle(path):
    """Open and hold a non-following Windows directory handle denying delete sharing (r5 MUST-1).

    Denying ``FILE_SHARE_DELETE`` (0x4) while keeping the handle open across the caller's writes
    prevents another process from renaming, deleting, or swapping the directory into a reparse point
    for the entire lifetime of the sidecar operation.
    """
    if os.name != 'nt':
        yield None
        return
    import ctypes
    from ctypes import wintypes

    class _BY_HANDLE_FILE_INFORMATION(ctypes.Structure):
        _fields_ = [
            ('dwFileAttributes', wintypes.DWORD),
            ('ftCreationTime', wintypes.FILETIME),
            ('ftLastAccessTime', wintypes.FILETIME),
            ('ftLastWriteTime', wintypes.FILETIME),
            ('dwVolumeSerialNumber', wintypes.DWORD),
            ('nFileSizeHigh', wintypes.DWORD),
            ('nFileSizeLow', wintypes.DWORD),
            ('nNumberOfLinks', wintypes.DWORD),
            ('nFileIndexHigh', wintypes.DWORD),
            ('nFileIndexLow', wintypes.DWORD),
        ]

    kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
    if isinstance(kernel32, ctypes.CDLL):
        kernel32.CreateFileW.argtypes = [
            wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
            wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
        ]
        kernel32.CreateFileW.restype = wintypes.HANDLE
        kernel32.GetFileInformationByHandle.argtypes = [wintypes.HANDLE, wintypes.LPVOID]
        kernel32.GetFileInformationByHandle.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL
    INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
    # Request FILE_LIST_DIRECTORY (0x1, non-zero access) so Windows IoSetShareAccess actively
    # registers ShareAccess and omitting FILE_SHARE_DELETE (0x4) actually blocks rename/delete
    # of the held directory and its parent on NTFS (r8 item windows-errors-and-pins c).
    FILE_LIST_DIRECTORY = 0x00000001
    # FILE_SHARE_READ | FILE_SHARE_WRITE ONLY — explicitly omit FILE_SHARE_DELETE (0x4)
    FILE_SHARE_NO_DELETE = 0x00000001 | 0x00000002
    OPEN_EXISTING = 3
    FILE_FLAG_BACKUP_SEMANTICS = 0x02000000
    FILE_FLAG_OPEN_REPARSE_POINT = 0x00200000
    handle = kernel32.CreateFileW(
        str(path), FILE_LIST_DIRECTORY, FILE_SHARE_NO_DELETE, None, OPEN_EXISTING,
        FILE_FLAG_BACKUP_SEMANTICS | FILE_FLAG_OPEN_REPARSE_POINT, None,
    )
    if handle in (INVALID_HANDLE_VALUE, -1, 0, None):
        err = getattr(ctypes, 'get_last_error', lambda: None)()
        raise OSError('Unable to open verified Windows directory handle (err=%r): %s' % (err, path))
    try:
        info = _BY_HANDLE_FILE_INFORMATION()
        if not kernel32.GetFileInformationByHandle(handle, ctypes.byref(info)):
            err = getattr(ctypes, 'get_last_error', lambda: None)()
            raise OSError('Unable to inspect Windows directory handle (err=%r): %s' % (err, path))
        attrs = int(info.dwFileAttributes)
        if (attrs & _FILE_ATTRIBUTE_REPARSE_POINT) or not (attrs & _FILE_ATTRIBUTE_DIRECTORY):
            raise OSError('Refusing Windows reparse point or non-directory sidecar dir: %s' % (path,))
        yield handle
    finally:
        kernel32.CloseHandle(handle)


def _verify_windows_dir_handle(path):
    """Context manager alias kept for callers/probes inspecting the Windows directory verifier."""
    return _hold_windows_dir_handle(path)


def _write_all(fd, data):
    """Write every byte of ``data`` to ``fd`` or raise OSError (M8, kittrial-5bb.637)."""
    view = memoryview(data)
    written = 0
    total = len(view)
    while written < total:
        n = os.write(fd, view[written:])
        if n <= 0:
            raise OSError('Short/zero write to sidecar file')
        written += n


def _is_msvcrt_lock_contention(err):
    """True ONLY for recognized Windows CRT/Win32 lock contention, never WinError 5/6/etc. (r8)."""
    winerr = getattr(err, 'winerror', None)
    if winerr is not None:
        return winerr in (32, 33, 36)
    return getattr(err, 'errno', None) in (errno.EACCES, errno.EAGAIN, errno.EDEADLK)


def _atomic_replace(src, dst, *, dir_fd=None, budget=0.5):
    """Atomically replace ``dst`` with ``src``; on Windows retry ONLY sharing/lock violations 32/33 (r8)."""
    kw = {'src_dir_fd': dir_fd, 'dst_dir_fd': dir_fd} if dir_fd is not None else {}
    if os.name != 'nt':
        os.replace(src, dst, **kw)
        return
    deadline = time.monotonic() + float(budget)
    while True:
        try:
            os.replace(src, dst, **kw)
            return
        except OSError as err:
            winerr = getattr(err, 'winerror', None)
            if winerr not in (32, 33) or time.monotonic() >= deadline:
                raise
            time.sleep(LOCK_POLL_SECONDS)


@contextlib.contextmanager
def _open_verified_dir(parent_dir, subdir_name, *, create=True):
    """Verify parent and sidecar directory against symlink/reparse substitution (M9, kittrial-5bb.637).

    On POSIX, anchors from a verified ``O_DIRECTORY | O_NOFOLLOW`` parent handle, creates/opens
    ``subdir_name`` via ``dir_fd``, enforces ``fchmod(dir_fd, 0o700)`` without swallowing errors,
    and verifies private permissions ``(mode & 0o077) == 0`` before yielding ``(dir_path, dir_fd)``.
    On Windows/non-POSIX, checks path components and verifies a non-reparse directory handle.
    """
    if not isinstance(subdir_name, str) or not subdir_name or '/' in subdir_name or '\\' in subdir_name or subdir_name in ('.', '..'):
        raise ValueError('Invalid sidecar subdirectory name: %r' % (subdir_name,))
    parent = parent_dir if isinstance(parent_dir, Path) else Path(parent_dir)
    if create:
        if os.path.lexists(str(parent)):
            pst = _check_not_link(parent)
            if not stat.S_ISDIR(pst.st_mode):
                raise OSError('Sidecar parent is not a directory')
        else:
            parent.mkdir(parents=True, exist_ok=True)
            pst = _check_not_link(parent)
            if not stat.S_ISDIR(pst.st_mode):
                raise OSError('Sidecar parent is not a directory')
    else:
        pst = _check_not_link(parent)
        if not stat.S_ISDIR(pst.st_mode):
            raise OSError('Sidecar parent is not a directory')

    target = parent / subdir_name
    if _SUPPORTS_DIR_FD:
        parent_fd = os.open(str(parent), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            pst = os.fstat(parent_fd)
            if not stat.S_ISDIR(pst.st_mode):
                raise OSError('Opened sidecar parent fd is not a directory')
            if create:
                try:
                    os.mkdir(subdir_name, 0o700, dir_fd=parent_fd)
                except FileExistsError:
                    pass
            dir_fd = os.open(subdir_name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent_fd)
        finally:
            os.close(parent_fd)
        try:
            fst = os.fstat(dir_fd)
            if not stat.S_ISDIR(fst.st_mode):
                raise OSError('Opened sidecar directory fd is not a directory')
            if create:
                os.fchmod(dir_fd, 0o700)
                fst = os.fstat(dir_fd)
                if (fst.st_mode & 0o077) != 0:
                    raise OSError('Sidecar directory permissions are not private: %s' % oct(fst.st_mode & 0o777))
            yield target, dir_fd
        finally:
            os.close(dir_fd)
    else:
        with _hold_windows_dir_handle(parent):
            if create:
                try:
                    st = os.lstat(str(target))
                except FileNotFoundError:
                    try:
                        os.mkdir(str(target), 0o700)
                    except FileExistsError:
                        pass
                    st = os.lstat(str(target))
                if _is_reparse_or_link(st) or not stat.S_ISDIR(st.st_mode):
                    raise OSError('Refusing non-directory or symlink sidecar directory')
                if os.name != 'nt':
                    os.chmod(str(target), 0o700)
                    st = os.lstat(str(target))
                    if _is_reparse_or_link(st) or not stat.S_ISDIR(st.st_mode):
                        raise OSError('Refusing non-directory or symlink sidecar directory')
                    if (st.st_mode & 0o077) != 0:
                        raise OSError('Sidecar directory permissions are not private: %s' % oct(st.st_mode & 0o777))
            else:
                st = _check_not_link(target)
                if not stat.S_ISDIR(st.st_mode):
                    raise OSError('Sidecar directory is not a directory')
            with _hold_windows_dir_handle(target):
                yield target, None


def _stat_sig(st):
    return (st.st_ino, st.st_mtime_ns, st.st_size)


@contextlib.contextmanager
def _agent_file_lock(lock_path, budget=LOCK_BUDGET_SECONDS, *, dir_fd=None, leaf_name=None):
    """Cross-thread and crash-released cross-process non-blocking lock (M8, kittrial-5bb.637).

    Uses kernel crash-released ``fcntl.flock`` on POSIX (anchored to ``dir_fd`` when provided)
    or ``msvcrt.locking`` on Windows (tied to ``lock_path``). If neither locking primitive is
    available, refuses BEFORE acknowledging any write with :class:`WakeStatusLockUnsupported`
    rather than creating an unanchored or crash-orphaned marker file.
    """
    key = os.path.abspath(str(lock_path))
    tlock = _thread_lock_for(key)
    deadline = time.monotonic() + float(budget)
    if not tlock.acquire(timeout=max(0.0, float(budget))):
        raise WakeStatusBusy('wake-status lock busy')
    try:
        fcntl_mod = None
        msvcrt_mod = None
        # Detect real OS locking by capability, NEVER by import alone (ci-windows: a stub
        # fcntl injected by another test lacks flock/LOCK_NB and must fall through to msvcrt).
        try:
            import fcntl as _f
            if (hasattr(_f, 'flock') and hasattr(_f, 'LOCK_EX')
                    and hasattr(_f, 'LOCK_NB') and hasattr(_f, 'LOCK_UN')):
                fcntl_mod = _f
        except ImportError:
            pass
        if fcntl_mod is None:
            try:
                import msvcrt as _m
                if hasattr(_m, 'locking') and hasattr(_m, 'LK_NBLCK') and hasattr(_m, 'LK_UNLCK'):
                    msvcrt_mod = _m
            except ImportError:
                pass

        if fcntl_mod is not None:
            flags = os.O_CREAT | os.O_RDWR | getattr(os, 'O_NOFOLLOW', 0)
            target = leaf_name if (dir_fd is not None and leaf_name is not None) else str(lock_path)
            if dir_fd is None and os.path.lexists(str(lock_path)):
                _check_not_link(lock_path)
            fd = os.open(target, flags, 0o600,
                         **({'dir_fd': dir_fd} if (dir_fd is not None and leaf_name is not None) else {}))
            try:
                st = os.fstat(fd)
                if not stat.S_ISREG(st.st_mode):
                    raise WakeStatusBusy('wake-status lock is not a regular file')
                while True:
                    try:
                        fcntl_mod.flock(fd, fcntl_mod.LOCK_EX | fcntl_mod.LOCK_NB)
                        break
                    except BlockingIOError:
                        if time.monotonic() >= deadline:
                            raise WakeStatusBusy('wake-status lock busy') from None
                        time.sleep(LOCK_POLL_SECONDS)
                try:
                    yield
                finally:
                    try:
                        fcntl_mod.flock(fd, fcntl_mod.LOCK_UN)
                    except OSError:
                        pass
            finally:
                os.close(fd)
        elif msvcrt_mod is not None:
            if os.path.lexists(str(lock_path)):
                _check_not_link(lock_path)
            flags = os.O_CREAT | os.O_RDWR | getattr(os, 'O_BINARY', 0)
            fd = os.open(str(lock_path), flags, 0o600)
            try:
                st = os.fstat(fd)
                if _is_reparse_or_link(st) or not stat.S_ISREG(st.st_mode):
                    raise WakeStatusBusy('wake-status lock is not a regular file')
                # Never write to byte 0 before locking: Windows msvcrt.locking is a mandatory
                # byte-range lock (Win32 LockFile) that locks [0, 1) cleanly on a 0-byte file
                # (matching http_authority.py); writing byte 0 pre-lock races with a concurrent
                # holder and raises PermissionError (WinError 33 / ERROR_LOCK_VIOLATION).
                while True:
                    try:
                        os.lseek(fd, 0, os.SEEK_SET)
                        msvcrt_mod.locking(fd, msvcrt_mod.LK_NBLCK, 1)
                        break
                    except OSError as err:
                        if not _is_msvcrt_lock_contention(err):
                            raise
                        if time.monotonic() >= deadline:
                            raise WakeStatusBusy('wake-status lock busy') from None
                        time.sleep(LOCK_POLL_SECONDS)
                try:
                    yield
                finally:
                    try:
                        os.lseek(fd, 0, os.SEEK_SET)
                        msvcrt_mod.locking(fd, msvcrt_mod.LK_UNLCK, 1)
                    except OSError:
                        pass
            finally:
                os.close(fd)
        else:
            raise WakeStatusLockUnsupported(
                'Crash-safe interprocess file locking requires fcntl or msvcrt'
            )
    finally:
        tlock.release()


class WakeStatusStore:
    """Dedicated per-agent sidecar store under ``<store_dir>/wake-status/<agent_id>.json``."""

    def __init__(self, store_dir, *, min_interval=WAKE_STATUS_MIN_INTERVAL, lock_budget=LOCK_BUDGET_SECONDS):
        self.store_dir = Path(store_dir)
        self.base_dir = self.store_dir / DIRECTORY
        self.min_interval = float(min_interval)
        self.lock_budget = float(lock_budget)
        self._mem_lock = threading.Lock()
        self._cache = {}  # agent_id -> (digest, write_epoch, record_copy, stat_sig)

    def _leaf_for(self, agent_id):
        if not isinstance(agent_id, str) or not _SAFE_ID.fullmatch(agent_id):
            raise ValueError('Invalid agent_id for wake-status')
        return agent_id + '.json'

    def _path_for(self, agent_id):
        return self.base_dir / self._leaf_for(agent_id)

    def _read_locked_or_disk(self, agent_id, dir_fd, leaf):
        """Read sidecar anchored to ``dir_fd``; returns ``(data, stat_sig)`` or ``(None, None)``."""
        try:
            if dir_fd is None and os.path.lexists(str(self.base_dir / leaf)):
                _check_not_link(self.base_dir / leaf)
            flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_BINARY', 0)
            fd = os.open(leaf if dir_fd is not None else str(self.base_dir / leaf), flags,
                         **({'dir_fd': dir_fd} if dir_fd is not None else {}))
            try:
                st = os.fstat(fd)
                if _is_reparse_or_link(st) or not stat.S_ISREG(st.st_mode) or st.st_size > MAX_BYTES * 2:
                    return None, None
                raw = os.read(fd, MAX_BYTES * 2 + 1)
                sig = _stat_sig(st)
            finally:
                os.close(fd)
            import record_json
            data = record_json.loads(raw.decode('utf-8'))
            if not isinstance(data, dict) or data.get('schema_version') != SCHEMA_VERSION:
                return None, None
            if data.get('agent_id') != agent_id:
                return None, None
            return data, sig
        except (OSError, ValueError, UnicodeError):
            return None, None

    def write(self, agent_id, payload, *, now=None):
        """Validate, throttle identical payloads (< min_interval), and atomically persist sidecar.

        Returns ``(record, wrote: bool)``.
        """
        norm = validate_payload(payload)
        now_dt = _now_dt(now)
        now_ts = now_dt.timestamp()
        now_iso = _iso_utc(now_dt)
        if norm.get('last_wake_at'):
            lw_dt = _parse_iso(norm['last_wake_at'])
            if lw_dt is not None and lw_dt > now_dt:
                # Clamp future-skewed Bridge clocks (WSL2/VM sleep, Opus S-2) to server now
                # so status/reason reports (window-closed, watch-off) are never lost with 422.
                norm['last_wake_at'] = now_iso
        if norm.get('last_tool_at'):
            lt_dt = _parse_iso(payload.get('last_tool_at'))
            if lt_dt is None:
                lt_dt = _parse_iso(norm['last_tool_at'])
            if lt_dt is not None and lt_dt > now_dt:
                # Ignore future-dated last_tool_at (kittrial-5bb.650.6 / .637 r20 R19-02 / r21 R20-03):
                # compare the parsed input at its original precision before serialization/digest;
                # record as absent (None), never clamp to now (clamping would satisfy >= last_wake_at).
                norm['last_tool_at'] = None
        digest = _payload_digest(norm)
        leaf = self._leaf_for(agent_id)

        with _open_verified_dir(self.store_dir, DIRECTORY, create=True) as (base_dir, dir_fd):
            # Fast cache check: only trust cached throttle if on-disk file stat still matches (S2).
            try:
                st = os.stat(leaf if dir_fd is not None else str(base_dir / leaf),
                             follow_symlinks=False,
                             **({'dir_fd': dir_fd} if dir_fd is not None else {}))
                cur_sig = _stat_sig(st) if not _is_reparse_or_link(st) and stat.S_ISREG(st.st_mode) else None
            except OSError:
                cur_sig = None
            with self._mem_lock:
                cached = self._cache.get(agent_id)
                if cached is not None and cur_sig is not None and cached[3] == cur_sig:
                    prev_digest, prev_ts, prev_rec, _ = cached
                    if prev_digest == digest and 0 <= (now_ts - prev_ts) < self.min_interval:
                        return dict(prev_rec), False

            lock_leaf = agent_id + '.lock'
            lock_path = base_dir / lock_leaf
            with _agent_file_lock(lock_path, budget=self.lock_budget, dir_fd=dir_fd, leaf_name=lock_leaf):
                # Re-check disk under lock for cross-instance/process throttle coherence (S2).
                disk_rec, disk_sig = self._read_locked_or_disk(agent_id, dir_fd, leaf)
                if disk_rec is not None and disk_sig is not None:
                    disk_digest = _payload_digest(disk_rec)
                    disk_dt = _parse_iso(disk_rec.get('updated_at'))
                    disk_ts = disk_dt.timestamp() if disk_dt else 0.0
                    if disk_digest == digest and 0 <= (now_ts - disk_ts) < self.min_interval:
                        with self._mem_lock:
                            self._cache[agent_id] = (disk_digest, disk_ts, dict(disk_rec), disk_sig)
                        return dict(disk_rec), False

                # SHOULD-6 (kittrial-5bb.637 r4): preserve status_since across unchanged re-sends so
                # not_awake_since only moves when status or reason actually changes.
                if disk_rec is not None and _effective_status_key(disk_rec) == _effective_status_key(norm):
                    status_since = disk_rec.get('status_since') or disk_rec.get('updated_at') or now_iso
                else:
                    status_since = now_iso
                record = dict(norm, agent_id=agent_id, updated_at=now_iso, status_since=status_since)
                raw = (json.dumps(record, sort_keys=True, separators=(',', ':')) + '\n').encode('utf-8')
                if len(raw) > MAX_BYTES:
                    raise ValueError('wake-status record exceeds %d bytes' % MAX_BYTES)

                tmp_leaf = '.%s.%d.%d.%s.tmp' % (agent_id, os.getpid(), threading.get_ident(), secrets.token_hex(6))
                tmp_target = tmp_leaf if dir_fd is not None else str(base_dir / tmp_leaf)
                dst_target = leaf if dir_fd is not None else str(base_dir / leaf)
                flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_BINARY', 0)
                fd = os.open(tmp_target, flags, 0o600, **({'dir_fd': dir_fd} if dir_fd is not None else {}))
                try:
                    tst = os.fstat(fd)
                    if _is_reparse_or_link(tst) or not stat.S_ISREG(tst.st_mode):
                        raise OSError('Refusing non-regular temporary sidecar file')
                    _write_all(fd, raw)
                    os.fsync(fd)
                    os.close(fd)
                    fd = None
                    _atomic_replace(tmp_target, dst_target, dir_fd=dir_fd)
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
                try:
                    new_st = os.stat(dst_target, follow_symlinks=False,
                                     **({'dir_fd': dir_fd} if dir_fd is not None else {}))
                    new_sig = _stat_sig(new_st)
                except OSError:
                    new_sig = None
                with self._mem_lock:
                    self._cache[agent_id] = (digest, now_ts, dict(record), new_sig)
        return record, True

    def read(self, agent_id):
        """Read one agent's sidecar (coherent with disk across instances/processes); never raises."""
        try:
            leaf = self._leaf_for(agent_id)
        except ValueError:
            return None
        try:
            with _open_verified_dir(self.store_dir, DIRECTORY, create=False) as (base_dir, dir_fd):
                st = os.stat(leaf if dir_fd is not None else str(base_dir / leaf),
                             follow_symlinks=False,
                             **({'dir_fd': dir_fd} if dir_fd is not None else {}))
                if _is_reparse_or_link(st) or not stat.S_ISREG(st.st_mode) or st.st_size > MAX_BYTES * 2:
                    with self._mem_lock:
                        self._cache.pop(agent_id, None)
                    return None
                sig = _stat_sig(st)
                with self._mem_lock:
                    cached = self._cache.get(agent_id)
                    if cached is not None and cached[3] == sig:
                        return dict(cached[2])
                data, read_sig = self._read_locked_or_disk(agent_id, dir_fd, leaf)
                if data is None:
                    with self._mem_lock:
                        self._cache.pop(agent_id, None)
                    return None
                digest = _payload_digest(data)
                updated_dt = _parse_iso(data.get('updated_at'))
                ts = updated_dt.timestamp() if updated_dt else 0.0
                with self._mem_lock:
                    self._cache[agent_id] = (digest, ts, dict(data), read_sig)
                return dict(data)
        except OSError:
            with self._mem_lock:
                self._cache.pop(agent_id, None)
            return None


def _has_working_credential(agent_view):
    creds = agent_view.get('credentials')
    if not isinstance(creds, list):
        return True
    return any(isinstance(c, dict) and c.get('working') is True for c in creds)


def _parse_expiry_moment(value):
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        try:
            return datetime.fromtimestamp(float(value), timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
    return _parse_iso(value)


def _credential_effective_end(cred, now_dt=None):
    """Earliest effective end of one dead credential (codexrev S2 / Opus S-1).

    Returns ``(dt, unknown)``:
    - If revoked and ``revoked_at`` is absent or unparseable -> ``(None, True)`` (fail closed).
    - If revoked with valid ``revoked_at`` -> ``(min(revoked_at, expires_at), False)`` so the
      original expiry never shifts onset forward after an earlier revocation.
    - If not revoked -> ``(expires_at, False)`` when expired at ``now_dt``, else ``(None, False)``.
    """
    if not isinstance(cred, dict):
        return None, False
    is_revoked = bool(cred.get('revoked')) or ('revoked_at' in cred and cred.get('revoked_at') is not None)
    if is_revoked:
        rev = _parse_iso(cred.get('revoked_at'))
        if rev is None:
            return None, True
        exp = _parse_expiry_moment(cred.get('expires_at'))
        return (min(rev, exp) if exp is not None else rev), False
    exp = _parse_expiry_moment(cred.get('expires_at'))
    if exp is not None and (now_dt is None or exp <= now_dt):
        return exp, False
    return None, False


def _server_derived_since(agent_view, reason, now_dt):
    """Server-side transition onset for server-derived NOT AWAKE reasons (r5 SHOULD c, r8 item 3).

    Never reuses an unrelated Bridge ``status_since`` timestamp; returns ``None`` (unknown onset)
    when the server view carries no explicit transition timestamp or a revoked key lacks a
    readable ``revoked_at``.
    """
    if not isinstance(agent_view, dict):
        return None
    if reason == 'agent-disabled':
        return _parse_iso(agent_view.get('disabled_at'))
    if reason == 'no-working-credential':
        if agent_view.get('last_credential_end_unknown'):
            return None
        ends = []
        for cred in agent_view.get('credentials') or []:
            end_dt, unknown = _credential_effective_end(cred, now_dt)
            if unknown:
                return None
            if end_dt is not None:
                ends.append(end_dt)
        persisted = _parse_iso(agent_view.get('last_credential_ended_at'))
        if persisted is not None and persisted <= now_dt:
            ends.append(persisted)
        return max(ends) if ends else None
    return None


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
    status_since_dt = _parse_iso(sidecar.get('status_since')) or updated_dt or now_dt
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

    # 1. Agent disabled or no working credential (immediate; server-derived onset, never unrelated Bridge status_since)
    if isinstance(agent_view, dict) and agent_view.get('enabled') is False:
        return result('not-awake', 'agent-disabled', _server_derived_since(agent_view, 'agent-disabled', now_dt))
    if isinstance(agent_view, dict) and not _has_working_credential(agent_view):
        return result('not-awake', 'no-working-credential', _server_derived_since(agent_view, 'no-working-credential', now_dt))

    # 2. Explicit Bridge-reported not-awake reason (immediate: window-closed, watch-off,
    #    restricted-mode, copilot-unavailable, chat-new-session-unavailable,
    #    wake-held-window-focused, wake-held-recent-focus, awaiting-first-confirmation,
    #    copilot-no-response)
    if sidecar.get('status') == 'not-awake' and sidecar.get('reason') in REASONS:
        return result('not-awake', sidecar['reason'], status_since_dt)

    # 3. Watch off (immediate)
    if sidecar.get('watching') is False:
        return result('not-awake', 'watch-off', status_since_dt)

    # 4. Auto-wake disabled by client settings (immediate)
    if sidecar.get('on_work') == 'notify' or sidecar.get('max_wakes_per_hour') == 0:
        return result('not-awake', 'auto-wake-disabled', status_since_dt)

    # 5. Reused liveness signal (Item 4): max(agent.last_seen_at, sidecar.updated_at) > 600s
    contacts = [dt for dt in (last_seen_dt, updated_dt) if dt is not None]
    last_contact = max(contacts) if contacts else None
    if last_contact is not None and (now_dt - last_contact).total_seconds() > NOT_AWAKE_THRESHOLD_SECONDS:
        return result('not-awake', 'heartbeat-missing', last_contact + timedelta(seconds=NOT_AWAKE_THRESHOLD_SECONDS))

    # 6. Server-detected copilot-no-response: actionable work pending, last_wake_at > 600s ago,
    #    and no kit write since last_wake_at.
    if has_actionable_work and last_wake_dt is not None:
        sidecar_tool_dt = _parse_iso(sidecar.get('last_tool_at'))
        if sidecar_tool_dt is not None and sidecar_tool_dt > now_dt:
            sidecar_tool_dt = None
        write_dt = _parse_iso(last_write_at) or sidecar_tool_dt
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
