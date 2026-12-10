"""Trusted writer: intent, then comment, then commit (jjbp-j02.678 PLAN-678-r7 section 5).

Every event is an intent file first (5.2 A), then one native comment authored by the writer (5.2 B),
then the intent is rewritten as committed with the comment's id and export position (5.2 C). The
reader gives an event effect only when every check of 5.3 holds. The comment path is a port (the
kit's native comment run, wired later); the journal is files in a directory under the project.
"""
import contextlib
import fcntl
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
    """``<project>/.lane-file-events/<event_id>.json``. Round 4 (section 5 audit): every write is under the project's
    coordination lock (the same ``.coordination.lock`` file and exclusive flock as endpoint.held_coordination_lock,
    5.2), and the atomic write's temp file lives in ``<project>/.lane-file-events.tmp/``, never in the journal
    directory, so an interrupted write cannot make the 5.3 reader refuse the journal."""

    def __init__(self, directory):
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True)

    @property
    def project(self):
        return self.directory.parent

    @contextlib.contextmanager
    def locked(self):
        with open(self.project / ".coordination.lock", "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)

    def _path(self, event):
        return self.directory / ("%s.json" % event)

    def _write_atomic(self, path, data):
        tmpdir = self.project / (self.directory.name + ".tmp")
        tmpdir.mkdir(mode=0o700, exist_ok=True)
        tmp = tmpdir / (path.name + ".tmp")
        try:
            os.unlink(str(tmp))                         # a stale temp file or a planted link: never written through
        except FileNotFoundError:
            pass
        fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        try:
            os.write(fd, data)
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(str(tmp), str(path))
        dirfd = os.open(str(self.directory), os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        try:
            os.fsync(dirfd)
        finally:
            os.close(dirfd)

    def write_intent(self, payload, *, written_at, observed_at):
        event = event_id(payload)
        path = self._path(event)
        with self.locked():
            if path.exists():
                return event                            # a retry: the same intent, the same id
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
        """5.5: look for the writer's comment first; post only if it is absent; then commit (5.2 C). Under the
        project lock, so two reconcilers cannot both post."""
        with self.locked():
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

    def reconcile_all(self, port, writer_actor):
        """5.5, on start and on each tick: every intent once, in seq order, under its original generation. One
        failure does not stop the others; it stays an intent and is retried next time. A damaged journal raises
        JournalUnreadable before anything is posted. Returns the events committed by this pass."""
        intents = sorted(((entry["payload"]["seq"], event, entry["payload"]["task"])
                          for event, entry in self.entries().items() if entry["state"] == "intent"))
        done = []
        for _seq, event, task in intents:
            try:
                self.reconcile(port, event, writer_actor, task)
            except Exception:                           # the intent stays; nothing has effect until committed
                continue
            done.append(event)
        return done


def lane_file_open(journal, task, port, writer_actor):
    """5.3: return ({coordinator: [event records]}, diagnostics, unreadable). An unreadable journal gives no events."""
    try:
        entries = journal.entries()
    except JournalUnreadable:
        return {}, _diagnostics(), True
    if not entries:
        return {}, _diagnostics(), False
    by_coordinator, diagnostics = open_events_for_task(entries, task, port.comments(task), writer_actor)
    return by_coordinator, diagnostics, False


def _diagnostics():
    return {"pending-commit": [], "journal-conflict": [], "position-mismatch": [], "comment-missing": [],
            "other-task": []}


def open_events_for_task(entries, task, comments, writer_actor):
    """The 5.3 checks for one task over an already-parsed journal (round 4: the journal is read ONCE per request
    by the routing reader, lanefile/routing.py, and each task is checked here). ``writer_actor`` None counts nothing."""
    diagnostics = _diagnostics()
    by_coordinator = {}
    for event, entry in sorted(entries.items()):
        payload = entry["payload"]
        if entry["state"] == "intent":
            if payload.get("task") == task:
                diagnostics["pending-commit"].append(event)
            continue
        if payload["task"] != task:
            continue
        if writer_actor is None or payload["writer"] != writer_actor:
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
             "seq": payload["seq"], "body": payload["body"], "native_order": entry["native_order"],
             "lane": payload["lane"]})
    return by_coordinator, diagnostics


def check_and_report(journal, spool, *, observed_at):
    """5.3 / 7.1: True when the journal is unreadable, with ONE ``journal-unreadable`` notice per episode on the ops
    spool (the notice does not depend on the journal, so a damaged journal cannot hide it). A spool failure does not
    change the answer."""
    key = ["journal-unreadable", journal.project.name]
    try:
        journal.entries()
    except JournalUnreadable:
        try:
            spool.spool("journal-unreadable", "journal-damaged", lane=None, observed_at=observed_at, once_key=key)
        except Exception:
            pass
        return True
    try:
        spool.end_episode(key)
    except Exception:
        pass
    return False


class RunCommentPort:
    """5.2 B: the native comment through the kit's in-process run path (briefing.save_checkpoint's
    ``run(['comments','add',task,body,'--json'])``), which the raw-request check does not see. ``run`` is the kit
    run closure already bound to the writer's actor; a post for any other author is refused before any write, and a
    stored author other than the writer is an error (no commit follows)."""

    def __init__(self, run, writer_actor):
        self.run = run
        self.writer_actor = writer_actor

    def comments(self, task):
        rows = json.loads(self.run(["show", task, "--json"]))
        row = rows[0] if isinstance(rows, list) and rows else rows
        out = []
        for position, comment in enumerate((row or {}).get("comments") or []):
            out.append({"comment_id": str(comment.get("id")), "body": comment.get("text") or "",
                        "author": comment.get("author"), "native_order": position})
        return out

    def post(self, task, body, author):
        if author != self.writer_actor:
            raise ValueError("the port posts as the writer only")
        result = json.loads(self.run(["comments", "add", task, body, "--json"]))
        if isinstance(result, list) and len(result) == 1:
            result = result[0]
        if not isinstance(result, dict) or result.get("author") != self.writer_actor or not result.get("id"):
            raise ValueError("the stored comment is not the writer's")
        comment_id = str(result["id"])
        for comment in self.comments(task):
            if comment["comment_id"] == comment_id:
                return comment_id, comment["native_order"]
        raise ValueError("the posted comment is not in the task's export")
