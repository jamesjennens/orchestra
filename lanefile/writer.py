"""Trusted writer: intent, then comment, then commit (jjbp-j02.678 PLAN-678-r7 section 5).

Every event is an intent file first (5.2 A), then one native comment authored by the writer (5.2 B),
then the intent is rewritten as committed with the comment's id and export position (5.2 C). The
reader gives an event effect only when every check of 5.3 holds. The comment path is a port (the
kit's native comment run, wired later); the journal is files in a directory under the project.
"""
import hashlib
import json
import os
import re
from pathlib import Path

from requirements import canonical_bytes

PREFIX = "Kind: lane-file-event-v1\n"
EVENT_NAME = re.compile(r"[0-9a-f]{64}\.json")
ENTRY_KEYS = frozenset({"state", "payload", "written_at", "observed_at"})
COMMITTED_KEYS = ENTRY_KEYS | {"comment_id", "native_order"}
PAYLOAD_KEYS = frozenset({"task", "coordinator", "registration", "generation", "seq", "writer", "lane", "body"})


class JournalUnreadable(Exception):
    pass


def build_payload(**fields):
    if set(fields) != PAYLOAD_KEYS:
        raise ValueError("a payload has exactly the fields %s" % sorted(PAYLOAD_KEYS))
    return dict(fields)


def canonical_record(payload):
    return canonical_bytes(payload).decode("utf-8")


def comment_body(payload):
    return PREFIX + canonical_record(payload)


def event_id(payload):
    return hashlib.sha256(canonical_bytes(payload)).hexdigest()


class Journal:
    def __init__(self, directory):
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True)

    def _path(self, event):
        return self.directory / ("%s.json" % event)

    def _write_atomic(self, path, data):
        tmp = path.with_name(path.name + ".tmp")
        fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.write(fd, data)
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(str(tmp), str(path))

    def write_intent(self, payload, *, written_at, observed_at):
        event = event_id(payload)
        path = self._path(event)
        if path.exists():
            return event                                # a retry: the same intent, the same id
        entry = {"state": "intent", "payload": payload, "written_at": written_at, "observed_at": observed_at}
        self._write_atomic(path, json.dumps(entry, sort_keys=True).encode("utf-8"))
        return event

    def entries(self):
        """Every journal entry as {event_id: entry}, with the 5.3 shape checks. Any damage raises JournalUnreadable
        (round 4: used to rebuild the watcher's state and its next seq on start, 7.5 and 7.7)."""
        if not self.directory.exists():
            return {}
        out = {}
        for path in sorted(self.directory.iterdir()):
            if not EVENT_NAME.fullmatch(path.name):
                raise JournalUnreadable("unexpected file in the journal")
            try:
                entry = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError) as error:
                raise JournalUnreadable("unreadable entry") from error
            if not isinstance(entry, dict) or entry.get("state") not in ("intent", "committed"):
                raise JournalUnreadable("entry state")
            allowed = COMMITTED_KEYS if entry["state"] == "committed" else ENTRY_KEYS
            if set(entry) != allowed or not isinstance(entry["payload"], dict) or set(entry["payload"]) != PAYLOAD_KEYS:
                raise JournalUnreadable("entry shape")
            if event_id(entry["payload"]) + ".json" != path.name:
                raise JournalUnreadable("entry name is not its payload hash")
            out[path.name[:-5]] = entry
        return out

    def read_entry(self, event):
        return json.loads(self._path(event).read_text(encoding="utf-8"))

    def _write_intent_state(self, event, entry):
        self._write_atomic(self._path(event), json.dumps(entry, sort_keys=True).encode("utf-8"))

    def reconcile(self, port, event, writer_actor, task):
        """5.5: look for the writer's comment first; post only if it is absent; then commit (5.2 C)."""
        entry = self.read_entry(event)
        if entry["state"] == "committed":
            return entry
        body = comment_body(entry["payload"])
        found = [c for c in port.comments(task) if c["body"] == body and c["author"] == writer_actor]
        if found:
            comment_id, native_order = found[0]["comment_id"], found[0]["native_order"]
        else:
            comment_id, native_order = port.post(task, body, writer_actor)
        committed = dict(entry, state="committed", comment_id=comment_id, native_order=native_order)
        self._write_atomic(self._path(event), json.dumps(committed, sort_keys=True).encode("utf-8"))
        return committed


def lane_file_open(journal, task, port, writer_actor):
    """5.3: return ({coordinator: [event records]}, diagnostics, unreadable). An unreadable journal gives no events."""
    diagnostics = {"pending-commit": [], "journal-conflict": [], "position-mismatch": [], "comment-missing": [],
                   "other-task": []}
    if not journal.directory.exists():
        return {}, diagnostics, False
    entries = {}
    for path in sorted(journal.directory.iterdir()):
        if not EVENT_NAME.fullmatch(path.name):
            return {}, diagnostics, True
        try:
            entry = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}, diagnostics, True
        if not isinstance(entry, dict) or entry.get("state") not in ("intent", "committed"):
            return {}, diagnostics, True
        allowed = COMMITTED_KEYS if entry["state"] == "committed" else ENTRY_KEYS
        if set(entry) != allowed or not isinstance(entry["payload"], dict) or set(entry["payload"]) != PAYLOAD_KEYS:
            return {}, diagnostics, True
        if event_id(entry["payload"]) + ".json" != path.name:
            return {}, diagnostics, True
        entries[path.name[:-5]] = entry
    by_coordinator = {}
    comments = port.comments(task)
    for event, entry in sorted(entries.items()):
        payload = entry["payload"]
        if entry["state"] == "intent":
            diagnostics["pending-commit"].append(event)
            continue
        if payload["task"] != task or payload["writer"] != writer_actor:
            diagnostics["other-task"].append(event)
            continue
        match = [c for c in comments if c["comment_id"] == entry["comment_id"]]
        if not match:
            diagnostics["comment-missing"].append(event)
            continue
        comment = match[0]
        if comment["body"] != comment_body(payload):
            diagnostics["journal-conflict"].append(event)
            continue
        if comment["native_order"] != entry["native_order"]:
            diagnostics["position-mismatch"].append(event)
            continue
        by_coordinator.setdefault(payload["coordinator"], []).append(
            {"event_id": event, "generation": payload["generation"], "registration": payload["registration"],
             "seq": payload["seq"], "body": payload["body"]})
    return by_coordinator, diagnostics, False
