"""Lane-file policy for the watcher side (jjbp-j02.678 PLAN-678-r7, sections 2.2, 4.1, 4.2, 4.7, 7.1).

identity_tuple     2.2 / 6.2 / 7.1 (r7 MUST 3): the stable principal the plan matches on.
NoticeSpool        7.1 (r7 MUST 4): ten closed v1 kinds, fixed detail codes, unknown kinds refused
                   and counted, one notice per pin-mismatch episode.
PinLatch, run_tick 4.1 / 4.2 step 0 (r7 MUST 1): a pin mismatch refuses everything, in-flight
                   runs are cancelled, the tick's replies are discarded (two-phase commit), the halt
                   is latched across ticks, and only a probe reporting ok-pin clears it.

Nothing here touches the filesystem, the network or a real koopa account. The watcher's
runner is injected as callables, one per account, each taking a cancel event.
"""
import threading

V1_KINDS = frozenset({
    "unregistered-delivery", "ambiguous", "unrouted", "journal-unreadable",
    "watcher-absent", "watcher-never-started", "damaged-registration",
    "account-stuck", "roots-pin-mismatch", "helper-pin-mismatch",
})
DETAIL_CODES = {
    "roots-pin-mismatch": "roots-sha-mismatch",
    "helper-pin-mismatch": "helper-sha-mismatch",
}
PIN_KINDS = frozenset(DETAIL_CODES)
#: sha256 of lane_file_helper.LANE_READ_SOURCE (UTF-8). Checked by the test suite and, at deploy, by koopa (PLAN-678-r7 4.1).
HELPER_SHA256 = "6d7c2137d413918b3b98d1bab33038f0b0cab1686ebb38d7172cad6dabeb3bb5"
PIN_REPLY = {"roots-pin-mismatch": "roots-pin-mismatch", "helper-pin-mismatch": "helper-pin-mismatch"}


def identity_tuple(principal):
    """The stable identity of 2.2 and 6.2. credential_id is never part of it.

    credential: (via, user_id, agent_id), agent_id required (a grant or a membership without it is refused).
    session:    (via, user_id, None); an agent_id on a session is refused.
    """
    if not isinstance(principal, dict):
        raise ValueError("principal must be a mapping")
    via = principal.get("via")
    user_id = principal.get("user_id")
    agent_id = principal.get("agent_id")
    if not isinstance(user_id, str) or not user_id:
        raise ValueError("user_id is required")
    if via == "credential":
        if not isinstance(agent_id, str) or not agent_id:
            raise ValueError("a credential identity requires agent_id")
        return ("credential", user_id, agent_id)
    if via == "session":
        if agent_id is not None:
            raise ValueError("a session identity carries no agent_id")
        return ("session", user_id, None)
    raise ValueError("via must be 'credential' or 'session'")


class NoticeSpool:
    """Append-only notice lines for the ops coordinator (7.1). Unknown kinds are refused and counted."""

    def __init__(self):
        self.lines = []
        self.unknown_kind_refused = 0
        self._open_episodes = set()

    def spool(self, kind, detail):
        if kind not in V1_KINDS:
            self.unknown_kind_refused += 1
            raise ValueError("unknown notice kind %r refused" % (kind,))
        if kind in DETAIL_CODES and detail != DETAIL_CODES[kind]:
            raise ValueError("detail for %s must be the fixed code %s" % (kind, DETAIL_CODES[kind]))
        if kind in PIN_KINDS:
            if kind in self._open_episodes:
                return False                      # one notice per pin-mismatch episode
            self._open_episodes.add(kind)
        self.lines.append("kind=%s detail=%s" % (kind, detail))
        return True

    def end_episode(self, kind):
        self._open_episodes.discard(kind)


class PinLatch:
    """Watcher-wide halt for a pin mismatch, persisted in the heartbeat (4.2 step 0)."""

    def __init__(self):
        self.latched = False
        self.kind = None

    def set(self, kind):
        self.latched = True
        self.kind = kind

    def clear(self):
        self.latched = False
        self.kind = None


class TickResult:
    def __init__(self, halted, committed, replies, probe=None):
        self.halted = halted
        self.committed = committed
        self.replies = replies
        self.probe = probe


def _pin_error(reply):
    error = reply.get("error") if isinstance(reply, dict) else None
    return error if error in PIN_REPLY else None


def run_tick(accounts, latch, spool):
    """One watcher tick over the accounts, as runner callables taking a cancel event.

    Latched: no scan runs. The first account (sorted) runs a probe. Only an ok-pin reply clears
    the latch, and the probe commits nothing.
    Not latched: every account runs concurrently. The first pin-mismatch reply sets the shared
    cancel event, so in-flight runs stop. Every reply is then discarded (two-phase commit), the
    latch is set, and one notice is spooled for the episode.
    Otherwise every account with a clean reply is committed.
    """
    names = sorted(accounts)
    cancel = threading.Event()
    if latch.latched:
        probe_name = names[0]
        try:
            reply = accounts[probe_name](cancel)
        except Exception as error:               # a failed probe never clears the latch
            reply = {"status": "error", "error": type(error).__name__}
        if isinstance(reply, dict) and reply.get("status") == "ok-pin":
            latch.clear()
            spool.end_episode(latch.kind or "roots-pin-mismatch")
            return TickResult(halted=False, committed=[], replies={probe_name: reply}, probe="ok-pin")
        return TickResult(halted=True, committed=[], replies={probe_name: reply}, probe="still-mismatched")

    results = {}
    done = threading.Event()
    lock = threading.Lock()
    pending = {name for name in names}

    def worker(name):
        try:
            reply = accounts[name](cancel)
        except Exception as error:               # a runner failure is a non-commit, never a commit
            reply = {"status": "error", "error": type(error).__name__}
        with lock:
            results[name] = reply
            pending.discard(name)
            if not pending:
                done.set()
            if _pin_error(reply) is not None:
                cancel.set()

    threads = [threading.Thread(target=worker, args=(name,), daemon=True) for name in names]
    for thread in threads:
        thread.start()
    done.wait(60)
    for thread in threads:
        thread.join(5)

    mismatch = [(name, _pin_error(results.get(name))) for name in names if _pin_error(results.get(name))]
    if mismatch:
        kind = mismatch[0][1]
        latch.set(kind)
        spool.spool(kind, DETAIL_CODES[kind])
        return TickResult(halted=True, committed=[], replies=results)
    committed = [name for name in names if isinstance(results.get(name), dict) and results[name].get("status") == "ok"]
    return TickResult(halted=False, committed=committed, replies=results)
