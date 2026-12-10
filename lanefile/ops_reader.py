"""The independent reader (kittrial-5bb.678 PLAN-678-r7 7.1 and 7.6; round 4).

A timer-driven run on koopa, not the watcher. It reads the heartbeat, the registrations and the spool, raises its own
notices (``watcher-absent``, ``watcher-never-started``, ``account-stuck``; seq ``R<n>``, one per episode), and delivers
notices to the standing ``ops_task`` through the production comment route (a port).

Delivery modes (QUESTIONS/ANSWERS-678-build-r4 Q-R4-1, ruled (b)):

``hold`` (DEFAULT_MODE, production until S1): post nothing, keep the spool, show ``ops-undelivered``. The 6.2 authority
    record that proves a delivery is deferred to S1 (decision .696), so no post could ever be confirmed.
``verified`` (the plan's 7.1 rule, for after S1): a notice is delivered only when an authenticated exact notice exists:
    same text, and ``verify`` (the 6.2 record check) confirms task, writer tuple, seq and digest. A text match alone is
    not delivery. Refuses to post without a verifier. Not wired in production.
``once`` (option (a), kept behind the switch): post each notice at most once and show ``ops-unverified``.

Every failure posts nothing more and shows ``ops-undelivered``; the spool is never deleted. Option (c) (repost on
every run without a record) is not built (ruling).
"""
import hashlib
import json
import math
import os
from pathlib import Path

from briefing import same_activity_actor
from lane_file_policy import identity_tuple
from lanefile import spool as spool_mod

HEARTBEAT_STALE_S = 600       # 4.6: above the 420 s worst cycle
NEVER_STARTED_S = 600
SCAN_OVERDUE_S = 900
STUCK_TIMEOUTS = 2            # 4.6: "consecutive cycles"
DEFAULT_MODE = "hold"
MODES = ("hold", "verified", "once")
NOTICE_PREFIX = "lane-file ops notice seq="
STATE_KEYS = ("schema_version", "delivered_seq", "reader_seq", "pending", "episodes", "posted_once")


class PostRefused(Exception):
    """The route refused the post (for example 403: the writer holds no grant on ops_task)."""


class UncertainOutcome(Exception):
    """The route wrote the comment but not its record (6.2 step 3)."""


def notice_text(seq, kind, lane, detail):
    return "%s%s kind=%s lane=%s: %s" % (NOTICE_PREFIX, seq, kind, lane if lane is not None else "-", detail)


def notice_digest(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _finite(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


# ---------------------------------------------------------------------------------------------- heartbeat, 7.6

def write_heartbeat(path, doc):
    """Atomic: tmp, fsync, os.replace (7.6)."""
    spool_mod._write_json_atomic(path, doc)


def read_heartbeat(path):
    """The heartbeat object, or None when it is missing or damaged (the reader then sees the watcher as absent)."""
    try:
        data = Path(path).read_text(encoding="utf-8")
        doc = spool_mod._strict_json(data)
    except (OSError, ValueError, UnicodeDecodeError):
        return None
    return doc if _valid_heartbeat(doc) else None


def _valid_heartbeat(doc):
    return isinstance(doc, dict) and doc.get("schema_version") == 1 and _finite(doc.get("written_at"))


def health(heartbeat, registrations, now):
    """7.6 for one reader run. A missing or damaged heartbeat is ``watcher-absent`` (never healthy)."""
    out = {"watcher-absent": None, "watcher-never-started": [], "scan-overdue": [], "catch-up-pending": False,
           "account-stuck": []}
    valid = _valid_heartbeat(heartbeat)
    if not valid:
        out["watcher-absent"] = "heartbeat-missing"
    elif now - heartbeat["written_at"] > HEARTBEAT_STALE_S:
        out["watcher-absent"] = "heartbeat-stale"
    listed = set(heartbeat.get("registrations") or []) if valid and isinstance(heartbeat.get("registrations"), list) else set()
    for reg in registrations:
        if reg.get("status") != "active":
            continue
        created = reg.get("registered_at")
        if reg.get("registration") not in listed and (not _finite(created) or now - created > NEVER_STARTED_S):
            out["watcher-never-started"].append(reg.get("registration"))
    if not valid:
        return out
    folders = heartbeat.get("folders") if isinstance(heartbeat.get("folders"), dict) else {}
    for folder, info in sorted(folders.items()):
        scanned = info.get("last_scanned_at") if isinstance(info, dict) else None
        if not _finite(scanned) or now - scanned > SCAN_OVERDUE_S:
            out["scan-overdue"].append(folder)
    out["catch-up-pending"] = heartbeat.get("catch_up_complete") is not True
    accounts = heartbeat.get("accounts") if isinstance(heartbeat.get("accounts"), dict) else {}
    for account, info in sorted(accounts.items()):
        count = info.get("consecutive_timeouts") if isinstance(info, dict) else None
        if isinstance(count, int) and not isinstance(count, bool) and count >= STUCK_TIMEOUTS:
            out["account-stuck"].append(account)
    return out


# ---------------------------------------------------------------------------------------------- reader state

def _load_state(state_dir):
    path = Path(state_dir) / "reader.json"
    try:
        data = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {"schema_version": 1, "delivered_seq": 0, "reader_seq": 0, "pending": [], "episodes": [],
                "posted_once": []}
    doc = spool_mod._strict_json(data)            # ValueError: damaged
    if not isinstance(doc, dict) or set(doc) != set(STATE_KEYS) or doc["schema_version"] != 1:
        raise ValueError("reader state is not closed")
    for key in ("delivered_seq", "reader_seq"):
        if not isinstance(doc[key], int) or isinstance(doc[key], bool) or doc[key] < 0:
            raise ValueError("reader state counter")
    if not all(isinstance(doc[k], list) for k in ("pending", "episodes", "posted_once")):
        raise ValueError("reader state lists")
    return doc


def _save_state(state_dir, doc):
    Path(state_dir).mkdir(parents=True, exist_ok=True)
    spool_mod._write_json_atomic(Path(state_dir) / "reader.json", doc)


def _raise_reader_notices(state, h):
    """Open one R-notice per new episode; close episodes whose condition is gone (so a later one reports again)."""
    wanted = {}
    if h["watcher-absent"]:
        wanted[json.dumps(["watcher-absent"])] = ("watcher-absent", h["watcher-absent"])
    for reg in h["watcher-never-started"]:
        wanted[json.dumps(["watcher-never-started", reg])] = ("watcher-never-started", "no-heartbeat-listing")
    for account in h["account-stuck"]:
        wanted[json.dumps(["account-stuck", account])] = ("account-stuck", "repeated-timeout")
    open_now = [key for key in state["episodes"] if key in wanted]
    for key in sorted(wanted):
        if key in open_now:
            continue
        kind, detail = wanted[key]
        state["reader_seq"] += 1
        state["pending"].append({"seq": "R%d" % state["reader_seq"], "kind": kind, "lane": None, "detail": detail})
        open_now.append(key)
    state["episodes"] = sorted(open_now)


def _authenticated(comments, text, seq, *, ops_task, writer_identity, verify):
    digest = notice_digest(text)
    for comment in comments:
        if comment.get("body") != text:
            continue
        if verify(comment, task=ops_task, principal=writer_identity, notice_seq=seq, notice_digest=digest) is True:
            return True
    return False


def run_reader(*, spool, state_dir, heartbeat, registrations, now, ops_task, port, verify, writer_identity,
               mode=DEFAULT_MODE):
    """One timer run. Returns the board: ``flags`` (set), ``delivered_seq``, ``unknown_kind_refused``, ``health``."""
    if mode not in MODES:
        raise ValueError("unknown reader mode %r" % (mode,))
    board = {"flags": set(), "delivered_seq": 0, "unknown_kind_refused": 0, "health": None}
    try:
        writer = dict(zip(("via", "user_id", "agent_id"), identity_tuple(writer_identity)))
    except ValueError:
        writer = None
        board["flags"].add("ops-undelivered")
    try:
        state = _load_state(state_dir)
    except (OSError, ValueError, UnicodeDecodeError):
        board["flags"].update({"ops-reader-state-unreadable", "ops-undelivered"})
        return board                                           # never repost from a lost position
    h = health(heartbeat, registrations, now)
    board["health"] = h
    for name in ("watcher-absent",):
        if h[name]:
            board["flags"].add(name)
    for name in ("watcher-never-started", "scan-overdue", "account-stuck"):
        if h[name]:
            board["flags"].add(name)
    if h["catch-up-pending"]:
        board["flags"].add("catch-up-pending")
    _raise_reader_notices(state, h)

    queue = []
    try:
        lines = spool.lines()
    except (spool_mod.SpoolUnreadable, OSError):
        lines = []
        board["flags"].add("ops-spool-unreadable")
    refused = 0
    for line in lines:
        if line["seq"] <= state["delivered_seq"]:
            continue
        try:
            spool_mod.check_line(line)
        except spool_mod.SpoolRefused:
            refused += 1                                       # never posted as free text
            queue.append(("skip", line["seq"], None))
            continue
        queue.append(("spool", line["seq"], notice_text(line["seq"], line["kind"], line["lane"], line["detail"])))
    for item in state["pending"]:
        queue.append(("reader", item["seq"], notice_text(item["seq"], item["kind"], item["lane"], item["detail"])))
    try:
        board["unknown_kind_refused"] = spool.unknown_kind_refused + refused
    except spool_mod.SpoolUnreadable:
        board["unknown_kind_refused"] = refused

    def delivered(item):
        source, seq, _ = item
        if source == "reader":
            state["pending"] = [p for p in state["pending"] if p["seq"] != seq]
        else:
            state["delivered_seq"] = seq

    undelivered = [item for item in queue if item[0] != "skip"]
    if ops_task is None or writer is None or mode == "hold" or (mode == "verified" and verify is None):
        if undelivered:
            board["flags"].add("ops-undelivered")
        for item in queue:                                     # refused lines are passed over only in order
            if item[0] == "skip" and item[1] == state["delivered_seq"] + 1:
                delivered(item)
    else:
        for item in queue:
            source, seq, text = item
            if source == "skip":
                delivered(item)
                continue
            try:
                if mode == "once":
                    if text not in state["posted_once"]:
                        port.post(ops_task, text)
                        state["posted_once"].append(text)
                    board["flags"].add("ops-unverified")
                    delivered(item)
                    continue
                comments = port.comments(ops_task)
                if _authenticated(comments, text, seq, ops_task=ops_task, writer_identity=writer, verify=verify):
                    delivered(item)
                    continue
                port.post(ops_task, text)
                comments = port.comments(ops_task)
                if _authenticated(comments, text, seq, ops_task=ops_task, writer_identity=writer, verify=verify):
                    delivered(item)
                    continue
            except Exception:                                  # route down, refused, uncertain, verifier error
                pass
            board["flags"].add("ops-undelivered")
            break                                              # keep the order: nothing after an undelivered one
    board["delivered_seq"] = state["delivered_seq"]
    try:
        _save_state(state_dir, state)
    except OSError:
        board["flags"].add("ops-reader-state-unreadable")
    return board


# ---------------------------------------------------------------------------------------------- 7.1 move input

def _parse_seq(body):
    if not isinstance(body, str) or not body.startswith(NOTICE_PREFIX):
        return None
    return body[len(NOTICE_PREFIX):].split(" ", 1)[0]


def ops_waiting(comments, *, writer_actor, writer_identity, ops_task, ops_coordinator, verify, verify_ack):
    """``waiting_coordinators`` for ``ops_task`` (7.1): {ops_coordinator} while an authenticated notice is open.

    A notice is open when it is an authenticated exact notice (``verify``) and no authenticated acknowledgement
    (``verify_ack``, the 6.2 record) by the ops coordinator comes after it. The writer's own posts never clear. With
    no verifier (production until S1) nothing is open and nothing clears.
    """
    if verify is None or not isinstance(ops_coordinator, str) or not ops_coordinator:
        return frozenset()
    try:
        writer = dict(zip(("via", "user_id", "agent_id"), identity_tuple(writer_identity)))
    except ValueError:
        return frozenset()
    last_notice = None
    last_ack = None
    for comment in sorted(comments, key=lambda c: c["native_order"]):
        body = comment.get("body")
        author = comment.get("author")
        seq = _parse_seq(body)
        if seq is not None and author == writer_actor:
            try:
                ok = verify(comment, task=ops_task, principal=writer, notice_seq=seq,
                            notice_digest=notice_digest(body)) is True
            except Exception:
                ok = False
            if ok:
                last_notice = comment["native_order"]
            continue
        if author == writer_actor or same_activity_actor(author, writer_actor):
            continue
        if not same_activity_actor(author, ops_coordinator) or verify_ack is None:
            continue
        try:
            acked = verify_ack(comment) is True
        except Exception:
            acked = False
        if acked:
            last_ack = comment["native_order"]
    if last_notice is None or (last_ack is not None and last_ack > last_notice):
        return frozenset()
    return frozenset({ops_coordinator})
