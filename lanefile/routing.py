"""Lane-file routing into the move input (kittrial-5bb.678 PLAN-678-r7 5.4, 6.3-6.7; round 4).

``lane_file_waiting`` is the ONE reader per request (5.3, 6.5): it reads the project's event journal once and, for every
task row of the already-loaded export, returns ``{coordinator: newest open event}``. The result is carried on each work
row as ``lane_file_waiting`` (JSON), so every ``move_decision`` call site, the ``--mine`` prefilter and the coordinator
wait consume the same answer without another read.

Acknowledgement (5.4) needs the 6.2 authority record, which is deferred to S1 (decision .696). ``ack_verify`` is that
check; production passes none, so NO comment acknowledges and events stay open (the plan's own "until the kit change
lands" rule; the board says ``ack-unverified``).

``WRITER_ACTOR`` is deployment configuration (G6: the ``lane-file-watch`` actor is created at deploy). Until it is named
it is None and no event counts (fail closed), like ``_ops_task_for`` (Q-R3-4). This is the swap point.
"""
from claim_limit import actor_holds

from lanefile import writer as writer_mod

WRITER_ACTOR = None
JOURNAL_DIR = ".lane-file-events"


def same_activity_actor(author, owner):
    """briefing.same_activity_actor (briefing.py:1010), both directions; repeated here so work.py need not import
    briefing at module load (it imports work lazily)."""
    return actor_holds(author, owner) or actor_holds(owner, author)


def row_comments(row):
    """The export row's native comments as the 5.3 reader sees them: id, body, author and export position."""
    out = []
    for position, comment in enumerate(row.get("comments") or []):
        if isinstance(comment, dict):
            out.append({"comment_id": comment.get("id"), "body": comment.get("text") or "",
                        "author": comment.get("author"), "native_order": position, "raw": comment})
    return out


def _summary(event):
    body = event.get("body") if isinstance(event.get("body"), dict) else {}
    return {"event_id": event["event_id"], "lane": event.get("lane"), "kind": body.get("kind"),
            "name": body.get("name"), "sha256": body.get("sha256"), "native_order": event["native_order"]}


def open_for_task(entries, row, *, writer_actor, ack_verify=None):
    """{coordinator: newest open event summary} for one row (5.3 + 5.4)."""
    task = row.get("id")
    comments = row_comments(row)
    by_coordinator, _diagnostics = writer_mod.open_events_for_task(entries, task, comments, writer_actor)
    out = {}
    for coordinator, events in sorted(by_coordinator.items()):
        cleared_to = -1
        if ack_verify is not None:
            for comment in comments:
                author = comment["author"]
                if author == writer_actor or same_activity_actor(author, writer_actor or ""):
                    continue                                   # the writer's own posts never acknowledge
                if not same_activity_actor(author, coordinator):
                    continue
                try:
                    verified = ack_verify(comment["raw"], task=task, coordinator=coordinator) is True
                except Exception:                              # an unreadable record acknowledges nothing
                    verified = False
                if verified:
                    cleared_to = max(cleared_to, comment["native_order"])
        still_open = [e for e in events if e["native_order"] > cleared_to]
        if still_open:
            newest = max(still_open, key=lambda e: (e["native_order"], e["seq"]))
            out[coordinator] = _summary(newest)
            out[coordinator]["event_ids"] = sorted(e["event_id"] for e in still_open)
    return out


def lane_file_waiting(project_dir, rows, *, writer_actor=None, ack_verify=None, holds_coordinate=None):
    """``({task: {coordinator: open event}}, diagnostics)`` for one request. An unreadable journal gives NO events
    and the diagnostic ``journal-unreadable`` (5.3; the ops notice is lanefile.writer.check_and_report, 7.1).

    ``holds_coordinate`` is the read-time recipient check (5.3, 6.1): an event whose coordinator no longer holds
    ``coordinate`` is ``unrouted`` (diagnostic), never a move. No check, or a check that raises, routes nothing."""
    writer_actor = WRITER_ACTOR if writer_actor is None else writer_actor
    diagnostics = {"journal-unreadable": False, "ack-unverified": ack_verify is None, "unrouted": []}
    if project_dir is None or writer_actor is None:
        return {}, diagnostics
    journal = writer_mod.Journal.__new__(writer_mod.Journal)        # read only: never creates the directory
    from pathlib import Path
    journal.directory = Path(project_dir) / JOURNAL_DIR
    try:
        entries = journal.entries()
    except writer_mod.JournalUnreadable:
        diagnostics["journal-unreadable"] = True
        return {}, diagnostics
    if not entries:
        return {}, diagnostics
    out = {}
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("id"), str) or row.get("status") == "closed":
            continue
        found = open_for_task(entries, row, writer_actor=writer_actor, ack_verify=ack_verify)
        for coordinator in sorted(found):
            try:
                holds = holds_coordinate is not None and holds_coordinate(coordinator) is True
            except Exception:
                holds = False
            if not holds:
                del found[coordinator]
                diagnostics["unrouted"].append([row["id"], coordinator])
        if found:
            out[row["id"]] = found
    return out, diagnostics


def names(waiting):
    """The coordinators of a ``waiting_coordinators`` value: a mapping or an iterable of actor ids."""
    if not waiting:
        return []
    return sorted(c for c in waiting if isinstance(c, str) and c)


def admitted_by_lane_file(waiting, owner):
    """6.5: a row is admitted on ``--mine`` when the owner is a named coordinator (same_activity_actor)."""
    return bool(owner) and any(same_activity_actor(owner, c) for c in names(waiting))


def lane_file_move(task, waiting, caller):
    """6.3: ``(whose_move, text, 'coordinator')`` for an open task with open lane-file events."""
    coordinators = names(waiting)
    you = caller is not None and any(same_activity_actor(caller, c) for c in coordinators)
    parts = []
    if isinstance(waiting, dict):
        for coordinator in coordinators:
            event = waiting[coordinator] if isinstance(waiting[coordinator], dict) else {}
            sha = event.get("sha256")
            what = event.get("name") or event.get("kind") or "a lane-file event"
            lane = event.get("lane") or "a lane"
            parts.append("lane %s reported %s%s" % (lane, what, " (sha256 %s...)" % sha[:12] if isinstance(sha, str) else ""))
    said = "; ".join(parts) if parts else "a lane-file event is open on %s" % task
    owner = ", ".join(coordinators)
    return ("you" if you else "coordinator",
            "%s; the next move is %s's. Read history %s --recent 10." % (said, owner, task), "coordinator")


def event_ids_for(waiting, viewer):
    """6.6: the open event ids of ``viewer`` (by same_activity_actor), sorted; [] for no viewer."""
    if viewer is None or not isinstance(waiting, dict):
        return []
    ids = set()
    for coordinator, event in waiting.items():
        if same_activity_actor(viewer, coordinator) and isinstance(event, dict):
            ids.update(event.get("event_ids") or [event.get("event_id")])
    return sorted(i for i in ids if isinstance(i, str))
