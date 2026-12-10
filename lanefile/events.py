"""What a helper reply means (kittrial-5bb.678 PLAN-678-r7 6.1, 7.2-7.5 and 7.7; round 4).

Pure functions over the reply of ``lane_file_helper`` (one root reply: ``{root, status, identity, files}``; one
discovery reply: ``{root, status, entries, truncated}``) and the watcher's per-registration state.

route                  6.1: the registration decides task and coordinator; never the file name.
baseline, observe      7.3 and 7.4: present-at-staging, new, rewritten, touched, vanished, reappeared, folder-replaced,
                       folder-missing, unreadable (+cause), deferred, late.
deadline_events        7.5: missing-expected or unreadable-at-deadline, once, for a required group.
unregistered_*         7.2: exact (root, name) match against the expect lists; one report per directory identity,
                       name and identity tuple.
StateStore, rebuild    7.7: state kept atomically, rebuilt from the journal; next seq = max journal seq + 1.
WatcherLock            7.7: flock; a second instance is refused; the kernel frees a dead holder's lock.
load_registrations     7.7: a damaged registration gets one damaged-registration notice; the others continue.

Attention kinds: ANSWERS-678-build-r4 Q-R4-2 (every registered expect kind; ``questions`` silent at baseline only).
"""
import fcntl
import json
import os
import re
from datetime import datetime
from pathlib import Path

from lanefile import registry
from lanefile import spool as spool_mod
from lanefile import writer as writer_mod

ATTENTION_KINDS = frozenset(registry.KINDS)
BASELINE_SILENT_KINDS = frozenset({"questions"})
#: 7.2: names and metadata only for these, at depth at most 2.
DISCOVER_PREFIXES = ("DONE-", "BLOCKED-", "QUESTIONS-", "REPORT-")
DISCOVER_SUFFIXES = (".bundle", ".sums")
DISCOVER_ENTRY_CAP = 2000
UNREADABLE_CAUSES = frozenset({"timeout-file", "timeout-account", "oversize", "not-regular", "unreadable-link",
                               "directory"})
RETAINED = frozenset({"identity-changed", "changed-during-read", "abandoned"})
STATE_DIR = ".lane-file-state"       # NOT under .lane-file-events/: the 5.3 reader refuses any other file there
REG_FILE = re.compile(r"(reg-[0-9a-f]{12})\.g([1-9][0-9]{0,8})\.json")


class BaselineIncomplete(Exception):
    """The baseline could not be taken completely: the staging receipt is not released (2.3, 7.3)."""


class StateUnreadable(Exception):
    pass


class AlreadyRunning(Exception):
    pass


def parse_time(text):
    moment = datetime.fromisoformat(text)
    if moment.tzinfo is None:
        raise ValueError("a time needs its zone")
    return moment.timestamp()


def _ident_key(identity):
    return "%s:%s:%s:%s:%s" % (identity["dev"], identity["ino"], identity["size"], identity["mtime_ns"],
                               identity["ctime_ns"])


def _dir_key(identity):
    return "%s:%s" % (identity["dev"], identity["ino"])


# ---------------------------------------------------------------------------------------------- matching

def _name_matches(name, pattern):
    if "*" not in pattern:
        return name == pattern
    head, _, tail = pattern.partition("*")
    return len(name) >= len(head) + len(tail) and name.startswith(head) and name.endswith(tail)


def match_expect(name, expect):
    """The first expect entry whose literal or one-star name matches ``name`` (a basename), or None."""
    for item in expect:
        if _name_matches(name, item["name"]):
            return item
    return None


def discoverable(path):
    """7.2: DONE-*, BLOCKED-*, QUESTIONS-*, REPORT-*, review-*.md, PLAN-*.md, *.bundle, *.sums, SHA256SUMS at
    depth 1 or 2, and out/REPORT*."""
    parts = path.split("/")
    if len(parts) > 2 or any(not p for p in parts):
        return False
    base = parts[-1]
    if len(parts) == 2 and parts[0] == "out" and base.startswith("REPORT"):
        return True
    if base.startswith(DISCOVER_PREFIXES) or base.endswith(DISCOVER_SUFFIXES) or base == "SHA256SUMS":
        return True
    return (base.startswith("review-") or base.startswith("PLAN-")) and base.endswith(".md")


# ---------------------------------------------------------------------------------------------- 6.1 routing

def route(name, registrations, *, holds_coordinate):
    """6.1 for one observed name in a folder: event, unregistered-delivery, ambiguous or unrouted."""
    matches = [r for r in registrations if r.get("status") == "active" and match_expect(name, r["expect"])]
    if not matches:
        return {"outcome": "unregistered-delivery"}
    lowest, shadowed = registry.resolve_event_matches(matches)
    if lowest == "ambiguous":
        return {"outcome": "ambiguous"}
    chosen = [r for r in matches if r["registration"] == lowest][0]
    try:
        holds = holds_coordinate(chosen["coordinator"]) is True
    except Exception:                       # an unreadable membership routes to no one
        holds = False
    if not holds:
        return {"outcome": "unrouted", "registration": lowest}
    return {"outcome": "event", "registration": lowest, "shadowed": shadowed, "task": chosen["task"],
            "coordinator": chosen["coordinator"], "generation": chosen["generation"]}


# ---------------------------------------------------------------------------------------------- 7.3 / 7.4

def _event(kind, name=None, *, attention, **extra):
    out = {"kind": kind, "name": name, "attention": attention}
    out.update(extra)
    return out


def _fresh_state(reg, identity, now):
    return {"registration": reg["registration"], "generation": reg["generation"], "root_identity": identity,
            "files": {}, "last_scan_ok": True, "folder_missing": False, "root_unreadable": None,
            "deadline_reported": False, "baseline_at": now}


def baseline(reg, reply, *, now):
    """7.3: record every present name; a matched deliverable raises present-at-staging. Incomplete: refused."""
    if not isinstance(reply, dict) or reply.get("status") != "ok" or not isinstance(reply.get("files"), list):
        raise BaselineIncomplete("the root reply is not ok")
    if reply.get("identity") != reg["root_identity"]:
        raise BaselineIncomplete("the root identity differs from the registration's")
    state = _fresh_state(reg, reply["identity"], now)
    events = []
    for item in reply["files"]:
        name = item.get("name")
        matched = match_expect(name, reg["expect"]) if isinstance(name, str) else None
        status = item.get("status")
        if status == "digest":
            state["files"][name] = {"identity": item["identity"], "sha256": item["sha256"], "status": "present",
                                    "deferred_since": None, "unreadable": None, "first_seen": now}
            if matched and matched["kind"] not in BASELINE_SILENT_KINDS:
                events.append(_event("present-at-staging", name, attention=True, sha256=item["sha256"],
                                     identity=item["identity"], group=matched["group"]))
        elif matched:
            raise BaselineIncomplete("a matched name has no digest at baseline")
    return state, events


def receipt_allowed(*, baseline_committed, status):
    """2.5 / 7.3: the receipt only after the baseline is committed and the generation is active."""
    return baseline_committed is True and status == "active"


def observe(reg, state, reply, *, now):
    """7.4 for one scan of a registration's root. Returns (new state, events). Only expect-matched names give
    events; other names belong to 7.2."""
    state = json.loads(json.dumps(state))
    events = []
    if not isinstance(reply, dict) or "error" in reply or reply.get("status") not in ("ok", "folder-missing"):
        cause = reply.get("detail") if isinstance(reply, dict) and isinstance(reply.get("detail"), str) else "malformed"
        state["last_scan_ok"] = False
        if state.get("root_unreadable") != cause:
            state["root_unreadable"] = cause
            events.append(_event("unreadable", None, attention=True, cause=cause))
        return state, events
    state["root_unreadable"] = None
    if reply["status"] == "folder-missing":
        state["last_scan_ok"] = False
        if not state.get("folder_missing"):
            state["folder_missing"] = True
            events.append(_event("folder-missing", None, attention=True))
        return state, events
    state["folder_missing"] = False
    state["last_scan_ok"] = True
    if reply.get("identity") != state.get("root_identity"):
        events.append(_event("folder-replaced", None, attention=True))
        state["root_identity"] = reply.get("identity")
    expect_by = parse_time(reg["expect_by"])
    seen = set()
    for item in reply.get("files") or []:
        name = item.get("name") if isinstance(item, dict) else None
        if not isinstance(name, str):
            continue
        matched = match_expect(name, reg["expect"])
        if matched is None:
            continue
        seen.add(name)
        events.extend(_file_step(state, name, item, matched, now, expect_by))
    for name, entry in sorted(state["files"].items()):
        if name in seen or entry["status"] != "present" or match_expect(name, reg["expect"]) is None:
            continue
        entry["status"] = "vanished"
        events.append(_event("vanished", name, attention=False))
    return state, events


def _file_step(state, name, item, matched, now, expect_by):
    entry = state["files"].get(name)
    status = item.get("status")
    attention = matched["kind"] in ATTENTION_KINDS
    group = matched["group"]
    if status == "unchanged":
        if entry is not None:
            entry["unreadable"] = None
        return []
    if status in RETAINED:
        return []
    if status == "budget":
        if entry is None:
            entry = state["files"][name] = {"identity": None, "sha256": None, "status": "deferred",
                                            "deferred_since": None, "unreadable": None, "first_seen": None}
        if entry["deferred_since"] is None:
            entry["deferred_since"] = now
            return [_event("deferred", name, attention=False, group=group)]
        return []
    if status != "digest" or not isinstance(item.get("identity"), dict) or not isinstance(item.get("sha256"), str):
        cause = status if status in UNREADABLE_CAUSES else "malformed"
        cause = "not-regular" if cause == "directory" else cause
        if entry is None:
            entry = state["files"][name] = {"identity": None, "sha256": None, "status": "unreadable",
                                            "deferred_since": None, "unreadable": None, "first_seen": None}
        if entry["unreadable"] == cause:
            return []
        entry["unreadable"] = cause
        return [_event("unreadable", name, attention=True, cause=cause, group=group)]
    identity, sha = item["identity"], item["sha256"]
    detail = {"sha256": sha, "identity": identity, "group": group}
    if entry is None or entry["identity"] is None:
        first = entry is None or entry.get("first_seen") is None
        state["files"][name] = {"identity": identity, "sha256": sha, "status": "present", "deferred_since": None,
                                "unreadable": None, "first_seen": now}
        out = [_event("new", name, attention=attention, **detail)]
        if first and now > expect_by:
            out.append(_event("late", name, attention=True, group=group))
        return out
    before = entry
    was_vanished = before["status"] == "vanished"
    same_content = (before["identity"]["ino"] == identity["ino"] and before["identity"]["dev"] == identity["dev"]
                    and before["identity"]["size"] == identity["size"] and before["sha256"] == sha)
    times_changed = (before["identity"]["mtime_ns"], before["identity"]["ctime_ns"]) != (identity["mtime_ns"],
                                                                                        identity["ctime_ns"])
    state["files"][name] = dict(before, identity=identity, sha256=sha, status="present", deferred_since=None,
                                unreadable=None)
    if was_vanished:
        return [_event("reappeared", name, attention=attention and not same_content, **detail)]
    if not same_content:
        return [_event("rewritten", name, attention=attention, **detail)]
    if times_changed:
        return [_event("touched", name, attention=False, **detail)]
    return []


def prior_for(state):
    """The request's ``prior`` list (4.3, 7.7): present and deferred names, never vanished ones."""
    out = []
    for name, entry in sorted(state["files"].items()):
        if entry["status"] in ("present", "deferred", "unreadable"):
            out.append({"name": name, "identity": entry["identity"], "deferred_since": entry["deferred_since"]})
    return out


# ---------------------------------------------------------------------------------------------- 7.5

def deadline_events(reg, state, *, now):
    """At expect_by, once: missing-expected for a required group with no present member and a successful last
    scan; unreadable-at-deadline if the last scan failed (an unreadable scan cannot prove a file is missing).
    Mutates ``state`` to record that the deadline was reported."""
    if state.get("deadline_reported") or now <= parse_time(reg["expect_by"]):
        return []
    events = []
    groups = sorted({item["group"] for item in reg["expect"] if item["required"] is True})
    for group in groups:
        members = [item for item in reg["expect"] if item["group"] == group]
        present = any(entry["status"] == "present" and match_expect(name, members) is not None
                      for name, entry in state["files"].items())
        if present:
            continue
        if state.get("last_scan_ok"):
            events.append(_event("missing-expected", None, attention=True, group=group))
        else:
            events.append(_event("unreadable-at-deadline", None, attention=True, group=group))
    state["deadline_reported"] = True
    return events


# ---------------------------------------------------------------------------------------------- 7.2

def unregistered_in_folder(registrations, reply):
    """Discoverable names in a registered folder that no registration on that folder expects (exact match)."""
    if not isinstance(reply, dict) or reply.get("status") != "ok":
        return []
    folder = _dir_key(reply["identity"])
    hits = []
    for item in reply.get("files") or []:
        name = item.get("name")
        if not isinstance(name, str) or not discoverable(name):
            continue
        if any(r.get("status") == "active" and match_expect(name, r["expect"]) for r in registrations):
            continue
        identity = item.get("identity")
        key = _ident_key(identity) if isinstance(identity, dict) else "no-identity"
        hits.append({"name": name, "detail": "not-in-expect", "folder_identity": folder,
                     "once_key": ["unregistered-delivery", folder, name, key]})
    return hits


def unregistered_in_discovery(registrations, reply):
    """Discovery hits (depth <= 2 under a scan root): outside every registered folder, ``no-registration``; inside
    one but matched by none of its expect lists, ``not-in-expect``."""
    if not isinstance(reply, dict) or reply.get("status") != "ok":
        return []
    by_folder = {}
    for r in registrations:
        if r.get("status") == "active":
            by_folder.setdefault(_dir_key(r["root_identity"]), []).append(r)
    hits = []
    for entry in reply.get("entries") or []:
        path = entry.get("path")
        if not isinstance(path, str) or not discoverable(path):
            continue
        folder = _dir_key(entry["dir"])
        base = path.rsplit("/", 1)[-1]
        regs = by_folder.get(folder)
        if regs and any(match_expect(base, r["expect"]) for r in regs):
            continue
        detail = "not-in-expect" if regs else "no-registration"
        hits.append({"name": path, "detail": detail, "folder_identity": folder,
                     "once_key": ["unregistered-delivery", folder, path, _ident_key(entry["identity"])]})
    return hits


def spool_hits(spool, hits, *, lane, observed_at):
    """One notice per hit episode. The name is only in the once key's hash input, never on the notice."""
    out = []
    for hit in hits:
        seq = spool.spool("unregistered-delivery", hit["detail"], lane=lane, observed_at=observed_at,
                          folder_identity=hit["folder_identity"], once_key=hit["once_key"])
        out.append(seq)
    return out


def missing_scan_root_once(seen, lane, root):
    """7.2 / D-R2-8: a missing scan root is reported once per lane, not every tick."""
    key = (lane, root)
    if key in seen:
        return False
    seen.add(key)
    return True


# ---------------------------------------------------------------------------------------------- 7.5 / 7.7 state

def event_payload(reg, event, *, seq, writer):
    """The journal payload of one event (5.2 A). The body is the event's facts, never the file's contents."""
    body = {"kind": event["kind"], "name": event.get("name"), "sha256": event.get("sha256"),
            "identity": event.get("identity"), "attention": bool(event["attention"]),
            "cause": event.get("cause"), "group": event.get("group")}
    return writer_mod.build_payload(task=reg["task"], coordinator=reg["coordinator"],
                                    registration=reg["registration"], generation=reg["generation"], seq=seq,
                                    writer=writer, lane=reg["lane"], body=body)


def next_seq(journal, registration):
    """7.5: max(journal seq) + 1 for this registration. A damaged journal raises JournalUnreadable."""
    seqs = [e["payload"]["seq"] for e in journal.entries().values() if e["payload"]["registration"] == registration]
    return max(seqs) + 1 if seqs else 1


def rebuild_state(journal, reg):
    """7.7: the last recorded identity and digest per name, from the journal (intent or committed), by seq."""
    state = _fresh_state(reg, reg["root_identity"], None)
    entries = sorted((e["payload"] for e in journal.entries().values()
                      if e["payload"]["registration"] == reg["registration"]), key=lambda p: p["seq"])
    for payload in entries:
        body = payload["body"]
        if not isinstance(body, dict):
            continue
        name = body.get("name")
        if not isinstance(name, str):
            continue
        if body.get("kind") == "vanished" and name in state["files"]:
            state["files"][name]["status"] = "vanished"
        elif isinstance(body.get("identity"), dict) and isinstance(body.get("sha256"), str):
            state["files"][name] = {"identity": body["identity"], "sha256": body["sha256"], "status": "present",
                                    "deferred_since": None, "unreadable": None, "first_seen": 0}
    return state


class StateStore:
    def __init__(self, project_dir):
        self.directory = Path(project_dir) / STATE_DIR
        self.directory.mkdir(parents=True, exist_ok=True)

    def path(self, reg):
        return self.directory / ("%s.json" % reg["registration"])

    def save(self, reg, state):
        spool_mod._write_json_atomic(self.path(reg), state)

    def load(self, reg):
        try:
            doc = spool_mod._strict_json(self.path(reg).read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        except (OSError, ValueError, UnicodeDecodeError) as error:
            raise StateUnreadable(reg["registration"]) from error
        if not isinstance(doc, dict) or doc.get("registration") != reg["registration"] or \
                not isinstance(doc.get("files"), dict):
            raise StateUnreadable(reg["registration"])
        return doc


class WatcherLock:
    """7.7: flock on <state>/lock (admin.py flock pattern). The kernel releases it when the holder dies."""

    def __init__(self, path):
        self.path = Path(path)
        self._fd = None

    def acquire(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(self.path), os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
            raise AlreadyRunning("another watcher holds the lock")
        self._fd = fd

    def release(self):
        if self._fd is not None:
            os.close(self._fd)
            self._fd = None


REG_SHAPE = {"registration": str, "generation": int, "status": str, "task": str, "coordinator": str, "lane": str,
             "expect": list, "expect_by": str, "root_identity": dict}


def _registration_ok(doc, reg_id, generation):
    if not isinstance(doc, dict) or doc.get("registration") != reg_id or doc.get("generation") != generation:
        return False
    for key, kind in REG_SHAPE.items():
        if not isinstance(doc.get(key), kind) or (kind is int and isinstance(doc.get(key), bool)):
            return False
    if doc["status"] not in ("active", "retired"):
        return False
    try:
        parse_time(doc["expect_by"])
    except ValueError:
        return False
    return all(isinstance(i, dict) and isinstance(i.get("name"), str) and isinstance(i.get("group"), str)
               and isinstance(i.get("required"), bool) and i.get("kind") in registry.KINDS for i in doc["expect"])


def load_registrations(directory, spool, *, observed_at):
    """The latest generation of each registration. A registration with any damaged generation file is refused
    with one ``damaged-registration`` notice (once per episode); the others continue (7.7)."""
    by_reg = {}
    damaged = set()
    for path in sorted(Path(directory).iterdir()):
        found = REG_FILE.fullmatch(path.name)
        if not found:
            continue
        reg_id, generation = found.group(1), int(found.group(2))
        try:
            doc = spool_mod._strict_json(path.read_text(encoding="utf-8"))
        except (OSError, ValueError, UnicodeDecodeError):
            doc = None
        if not _registration_ok(doc, reg_id, generation):
            damaged.add(reg_id)
            continue
        if generation > by_reg.get(reg_id, (0, None))[0]:
            by_reg[reg_id] = (generation, doc)
    for reg_id in sorted(damaged):
        spool.spool("damaged-registration", "registration-damaged", lane=None, registration=reg_id,
                    observed_at=observed_at, once_key=["damaged-registration", reg_id])
    return [doc for reg_id, (_, doc) in sorted(by_reg.items()) if reg_id not in damaged]
