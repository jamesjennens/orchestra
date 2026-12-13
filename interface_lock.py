"""Deployment-wide interface mutation order: this lock, then project locks.

No POSIX import at module scope. The kit's common order is this semantic mutex
when needed, one project coordination lock at a time, authority/store, and journals.
No effect under authority acquires another project's lock. Interface snapshots are
prepared before that effect and frozen; live permissions are refreshed at use.
Only program-link references and capability interface declarations/withdrawals need
this mutex. Store-only membership/account/agent/registration mutations use authority
alone; unrelated reference/capability writes use their ordinary project/authority
boundary. A bounded acquisition refuses busy rather than waiting indefinitely.
"""
from contextlib import contextmanager, ExitStack
import os
from pathlib import Path
import threading
import time

TIMEOUT = 5.0
BUSY = 'Interface mutations are busy; retry the identical operation later.'
INTENT_FILE = '.interface-mutations.intent'
LOCK_FILE = '.interface-mutations.lock'

_LOCAL = threading.local()


class Busy(ValueError):
    status = 503


@contextmanager
def held(root, timeout=TIMEOUT, *, shared=False):
    """Acquire the deployment-wide interface mutation lock with writer preference (C1 / B6 / F16).

    - ``shared=False`` (EX writer): acquires ``.interface-mutations.intent`` EX before
      ``.interface-mutations.lock`` EX, releasing ``intent`` once main EX is held (or on exit),
      preventing writer starvation under continuous shared-reader churn.
    - ``shared=True`` (SH reader): takes and releases ``.interface-mutations.intent`` SH before
      acquiring ``.interface-mutations.lock`` SH, so incoming readers yield to a waiting writer
      while concurrent readers run in parallel.
    - Per-thread re-entrancy (F16a): a nested ``held()`` on the same thread skips re-taking
      ``intent`` (preventing self-deadlock against a waiting writer), while a same-thread SH->EX
      upgrade raises RuntimeError (B11 refusal, never silent no-op).
    - Respects the total ``timeout`` budget (default 5.0 s) and raises :class:`Busy` (status 503).
    """
    from http_authority import file_lock

    root_p = Path(root)
    intent_path = root_p / INTENT_FILE
    main_path = root_p / LOCK_FILE
    key = os.path.realpath(str(main_path))
    depths = getattr(_LOCAL, 'held', None)
    if depths is None:
        depths = _LOCAL.held = {}
    if key in depths:
        cur_mode, cur_count = depths[key]
        if cur_mode == 'SH' and not shared:
            raise RuntimeError('Cannot upgrade shared interface_lock to exclusive on the same thread: %s' % key)
        depths[key] = (cur_mode, cur_count + 1)
        try:
            yield
        finally:
            rem = depths[key][1] - 1
            if rem <= 0:
                depths.pop(key, None)
            else:
                depths[key] = (cur_mode, rem)
        return

    deadline = time.monotonic() + max(0.0, float(timeout))

    def _remaining():
        return max(0.0, deadline - time.monotonic())

    with ExitStack() as stack:
        try:
            if shared:
                # Yield to any waiting EX writer via intent SH, then release intent before main SH.
                with file_lock(intent_path, timeout=_remaining(), shared=True):
                    pass
                stack.enter_context(file_lock(main_path, timeout=_remaining(), shared=True))
            else:
                # Signal writer intent EX until main EX is acquired, then release intent.
                with file_lock(intent_path, timeout=_remaining(), shared=False):
                    stack.enter_context(file_lock(main_path, timeout=_remaining(), shared=False))
        except TimeoutError:
            raise Busy(BUSY) from None
        depths[key] = ('SH' if shared else 'EX', 1)
        try:
            yield
        finally:
            depths.pop(key, None)
