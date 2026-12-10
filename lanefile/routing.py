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
JOURNAL_DIR = None

def same_activity_actor(author, owner):
    """briefing.same_activity_actor (briefing.py:1010), both directions; repeated here so work.py need not import
briefing at module load (it imports work lazily)."""
    raise NotImplementedError('kittrial-5bb.678 r4 skeleton: tests first')

def row_comments(row):
    """The export row's native comments as the 5.3 reader sees them: id, body, author and export position."""
    raise NotImplementedError('kittrial-5bb.678 r4 skeleton: tests first')

def _summary(event):
    raise NotImplementedError('kittrial-5bb.678 r4 skeleton: tests first')

def open_for_task(entries, row, *, writer_actor, ack_verify=None):
    """{coordinator: newest open event summary} for one row (5.3 + 5.4)."""
    raise NotImplementedError('kittrial-5bb.678 r4 skeleton: tests first')

def lane_file_waiting(project_dir, rows, *, writer_actor=None, ack_verify=None):
    """``({task: {coordinator: open event}}, diagnostics)`` for one request. An unreadable journal gives NO events
and the diagnostic ``journal-unreadable`` (5.3; the ops notice is the watcher's, 7.1)."""
    raise NotImplementedError('kittrial-5bb.678 r4 skeleton: tests first')

def names(waiting):
    """The coordinators of a ``waiting_coordinators`` value: a mapping or an iterable of actor ids."""
    raise NotImplementedError('kittrial-5bb.678 r4 skeleton: tests first')

def admitted_by_lane_file(waiting, owner):
    """6.5: a row is admitted on ``--mine`` when the owner is a named coordinator (same_activity_actor)."""
    raise NotImplementedError('kittrial-5bb.678 r4 skeleton: tests first')

def lane_file_move(task, waiting, caller):
    """6.3: ``(whose_move, text, 'coordinator')`` for an open task with open lane-file events."""
    raise NotImplementedError('kittrial-5bb.678 r4 skeleton: tests first')

def event_ids_for(waiting, viewer):
    """6.6: the open event ids of ``viewer`` (by same_activity_actor), sorted; [] for no viewer."""
    raise NotImplementedError('kittrial-5bb.678 r4 skeleton: tests first')
