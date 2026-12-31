"""Review/contribution transport and bounded current work queues."""
import external_lanes
import argparse
import functools
import json
from datetime import datetime, timedelta, timezone
import record_json
from claim_limit import actor_holds
from lifecycle import events_by_dimension, integration_evidence, project_facts
from review_state import RECONCILIATION_STATE, next_actor, active_work

CONTRACT_VERSION = 'cli-contract-v1'
WORK_STATES = ['none','awaiting-review','changes-requested','awaiting-integration','held','integrated','reconciliation-needed','legacy-review-ready','withdrawn','superseded','error']
WORK_LIMIT_MIN, WORK_LIMIT_MAX = 1, 100
#: kittrial-5bb.592 r4: `work --whole` returns the queue from --offset in ONE read, up to this many rows (the web
#: service's bound, QUEUE_MAX_PAGES x MAX_PAGE), with next_offset when more remain. Each `work` call re-exports and
#: recomputes the whole project, so the service's ten 100-row pages cost ten processes for one answer.
WORK_WHOLE_MAX = 1000
WORK_OFFSET_MIN = 0

#: Issue types that are project scaffolding or records, never ordinary claimable
#: work (kittrial-5bb.6 deliverable b): an epic is a container, a decision and a
#: gate are records a person must judge, and a job is a tracker-level label rather
#: than a unit of work. `event`, `merge-slot` and the record anchors below are
#: already excluded from the queue for other reasons and stay excluded here.
CLAIMABLE_EXCLUDED_TYPES = ('epic','decision','gate','job','event','merge-slot')
# gt:slot marks a project's merge slot (coordination.MERGE_SLOT_LABEL); the type of
# that row is `task`, so the label is what keeps it out of claimable work and out of
# `ready` (kittrial-5bb.290).
MERGE_SLOT_LABEL = 'gt:slot'

#: A task carrying this LABEL is a decision even when its type is `task`
#: (reference_records.py:480 reads the label as the decision marker). It is never
#: ordinary claimable work, so the label joins the type exclusion (review item 4).
DECISION_LABEL = 'decision'

#: A task carrying one of these LABELS is a requirement RECORD (kittrial-5bb.277):
#: requirement_records.py creates it with `--type task` and the controlled type label
#: `requirement` or `brd-section` (requirement_http.py reads the BRD sections), so
#: neither the type nor the record-anchor check kept it out of the worker queue and a
#: new agent claimed many of them. A requirement record is a readable, visible row
#: that a person edits and an operator accepts -- never a unit of work -- so it is
#: never ordinary claimable work, whatever its status, assignee or contribution.
#: It is deliberately NOT added to reserved_comments.RECORD_ANCHOR_FAMILIES: it must
#: stay a visible row (kittrial-5bb.276 needs a claimed one visible and releasable).
REQUIREMENT_RECORD_LABELS = ('requirement', 'brd-section')


def requirement_record(labels):
    """True when any label marks a requirement record (kittrial-5bb.277).

    Tolerant of None and of non-string entries: a malformed label list must never
    make a requirement row look like claimable work, and must never fail the queue.
    """
    if not isinstance(labels, (list, tuple)):
        return False
    return any(isinstance(label, str) and label in REQUIREMENT_RECORD_LABELS
               for label in labels)


def drop_internal_from_ready(rows):
    """The rows `ready` may offer as work: merge slots and record anchors gone.

    kittrial-5bb.290: a lane applying the usual claim rule to `ready --json` found
    the project's merge slot (P0, label gt:slot) as the only ready row -- every
    contributor write to it is refused by design, and claiming it would jam the
    project's one slot. `work --claimable` already excludes merge slots and record
    anchors; `ready` must agree. A row is dropped when it IS a merge slot (the
    exact id / gt:slot label) or a record anchor (label + v1 record comment).
    A row that carries a record type label but was read WITHOUT comments cannot
    prove it is not an anchor, so it is marked `internal`/`claimable: false`
    rather than offered -- a client can filter on the field without knowing ids.
    Requirement records (`requirement`/`brd-section`) stay visible (kittrial-5bb.277):
    they are not record anchors and not claimable work, but they are real rows.
    """
    from reserved_comments import carries_record_label, hide_records, is_record_anchor
    from coordination import is_merge_slot
    if not isinstance(rows, list):
        return rows
    shown = []
    for row in rows:
        if not isinstance(row, dict):
            shown.append(row)
            continue
        if is_merge_slot(row):
            continue
        if is_record_anchor(row):
            continue
        if carries_record_label(row) and not isinstance(row.get('comments'), list):
            # Label alone is not anchor proof, but without comments it is not
            # disproof either: mark rather than offer (kittrial-5bb.290).
            shown.append(dict(row, internal=True, claimable=False))
            continue
        shown.append(row)
    return shown


#: The dependency types that block a claim. ``parent-child`` and ``related`` do not
#: (kittrial-5bb.293 item 3b: only the blocking type blocks).
BLOCKING_DEPENDENCY_TYPES = frozenset({'blocks', 'blocked-by', 'depends'})


def dependency_ref(dep):
    """(other_id, type, other_status) from one dependency entry, in either native shape.

    ``bd export`` writes ``depends_on_id``/``type`` and no status; ``bd show`` writes
    expanded issues keyed ``id``/``dependency_type`` that DO carry the other end's
    ``status`` (kittrial-5bb.293 rev3/rev4). All three are read so every surface
    answers the same fact, and a single-task view can see the block without a
    snapshot of the other end.
    """
    if not isinstance(dep, dict):
        return None, None, None
    other = dep.get('depends_on_id') or dep.get('id')
    kind = dep.get('type') or dep.get('dependency_type')
    status = dep.get('status') or dep.get('depends_on_status')
    return other, kind, status


def dependency_index(rows):
    """One id -> row map for a snapshot, so per-row checks do not rebuild it."""
    return {r.get('id'): r for r in rows or [] if isinstance(r, dict) and r.get('id')}


def open_dependency_ids(row, rows, index=None):
    """The ids of ``row``'s dependencies whose task is not closed (kittrial-5bb.293).

    A bd dependency (``bd dep``) whose other end is still open blocks the task: it
    must not look claimable. Only the blocking types block (kittrial-5bb.293 item 3b):
    ``parent-child`` and ``related`` do not. ``rows`` is the snapshot the caller
    already holds; ``index`` is its :func:`dependency_index` (built once per snapshot,
    item 2a). A dependency whose task is missing from the snapshot is unknown and is
    NOT counted as open (the claim can still be refused atomically).
    """
    if not isinstance(row, dict):
        return []
    by_id = index if index is not None else (dependency_index(rows) if rows is not None else None)
    open_ids = []
    for dep in row.get('dependencies') or []:
        other_id, kind, dep_status = dependency_ref(dep)
        if kind not in BLOCKING_DEPENDENCY_TYPES:
            continue
        other = by_id.get(other_id) if by_id is not None else None
        if isinstance(other, dict):
            status = other.get('status')
        elif dep_status is not None:
            status = dep_status
        else:
            continue
        if status != 'closed':
            open_ids.append(str(other_id))
    # The order of a row's dependencies is not promised (Rule 23): name them in one order.
    return sorted(open_ids)


def open_dependency_sentence(open_ids):
    """One plain sentence naming the open dependency a claim is refused for."""
    if not open_ids:
        return None
    names = ', '.join('`%s`' % i for i in open_ids[:5])
    more = '' if len(open_ids) <= 5 else ' (and %d more)' % (len(open_ids) - 5)
    return 'Task is blocked by an open dependency: %s%s. Close it first.' % (names, more)


def claimable(issue_type, status, assignee, contribution_id, review_state, record_anchor=False,
              labels=None, open_dependencies=None, claiming='open'):
    """One bounded interpretation of claimable work (kittrial-5bb.6 deliverable b).

    Advisory only: claimability is not a reservation, and an atomic claim can still
    be refused. The same interpretation is used by `work` (the `claimable` row field
    and `--claimable`), by the HTTP agent attention list, by the HTTP claim
    fall-through and by the owner-facing prompt, so none of them can disagree. A row
    is claimable when it is OPEN, unassigned, has no contribution (delivered work
    never looks unclaimed), its review state is none, and it is neither a record
    anchor nor an epic, decision, gate or job -- by TYPE, or by the `decision` LABEL,
    or a requirement record by the `requirement`/`brd-section` LABEL (kittrial-5bb.277),
    which is never claimable whatever its status, assignee or contribution.
    """
    if open_dependencies:
        return False
    # The per-project claiming setting (kittrial-5bb.352): under 'assigned' an
    # unassigned task is never offered as claimable. A row assigned to the caller is
    # already not claimable here (the assignee check below); the claim route separately
    # lets its holder start it.
    if str(claiming or 'open') == 'assigned' and not assignee:
        return False
    if str(issue_type or 'task') in CLAIMABLE_EXCLUDED_TYPES:
        return False
    if record_anchor:
        return False
    if DECISION_LABEL in (labels or ()):
        return False
    # The project's merge slot is an internal record (kittrial-5bb.290): on real bd it
    # is a row of type task with the label gt:slot, so the type alone never excluded
    # it. `ready` drops it (drop_internal_from_ready); the predicate must agree.
    if MERGE_SLOT_LABEL in (labels or ()):
        return False
    if requirement_record(labels):
        return False
    if status!='open':
        return False
    if assignee:
        return False
    if contribution_id:
        return False
    return review_state in (None,'none')

# Common mistakes get a targeted hint instead of argparse's bare "unrecognized
# arguments". Keys are matched as substrings of the parser error message.
MISTAKEN_FLAGS = {
    '--review-state': 'use --state for the review-state filter',
    '--state-name': 'use --state',
    '--assignee': 'use --owner ACTOR or --mine',
    '--task': 'work lists the queue; use "review TASK" for one task',
    '--review': 'work lists the queue; use "review TASK" for one task',
}

# Help is recognised wherever it appears as a standalone token, but not when the
# token before it is an option that takes a value: `work --owner -h` is still the
# option error it has always been, never a help request.
HELP_TOKENS = ('-h', '--help')
VALUE_OPTIONS = {'--owner', '--actor', '--state', '--limit', '--offset', '--handoff-limit',
                 '--handoff-offset', '--file', '-f', '--items-offset', '--items-limit',
                 '--since', '--cursor', '--body-budget', '--ref-limit', '--ref-offset',
                 '--proposal-limit', '--proposal-offset', '--capability-limit', '--capability-offset',
                 '--recent', '--last', '--kind', '--role', '--silent-hours', '--silent-limit', '--silent-offset', '--days',
                 '--stale-offset', '--max-age',
                 '--until', '--reason', '--episode', '--request-id', '--lane', '--model'}

#: At most this many request ids are named per work item (a review record holds at most 20 items).
PENDING_REQUEST_IDS_MAX = 20

#: Bounded author/assignee explanation when independent approval is required.
APPROVAL_WAIT = 'Waiting for somebody else\'s approval of the current contribution.'

# Compact owned-work context, not a recipient or authorization inference.
CHECKPOINT_WAIT_ITEMS_MAX = 3

#: The four values `whose_move` takes on a queue item (kittrial-5bb.249). `'you'` is the
#: calling actor; the two middle values name the party that moves next. It answers the
#: one question the queue's review-state field left a worker to guess.
WHOSE_MOVE = ('you', 'reviewer', 'coordinator', 'unknown')
UNKNOWN_MOVE_TEXT = 'Whose move this is cannot be told from the review state shown here.'


def move_subject(caller, owner=None):
    """The actor whose move a work read answers for (kittrial-5bb.288).

    ``--owner ACTOR`` asks about ACTOR's queue, so its per-row ``whose_move``/``next``
    and its top-level ``your_move`` count are ACTOR's; ``--mine`` and an unfiltered
    scan answer for the caller (there ``next_actor`` names the role instead). This is
    the ONE place that decides it, so the count can never read 0 while a row assigned
    to the subject -- an open task with no checkpoint and no contribution by them --
    is in ``items``. It infers nothing: it only fixes whose queue is being read.
    """
    return caller if owner is None else owner


def _caller_move(state, task, owned, named_reviewer=False, pending_items=0, redelivered=False,
                 way_back=None, followon=None, checkpoint_available=True, open_items=None, respond_route=None,
                 open_items_total=None):
    """`(whose_move, next)`: the caller-relative half of the one whose-move decision.

    Derived only from the review state the
    item already shows plus the facts the row already carries. No title, no comment
    and no actor is read as a claim about intent. The additive
    ``reconciliation-needed`` work state is NOT a review state, so there is no branch
    for it here: a reconciliation row's move stays its review state's move and
    ``next_actor`` comes from the same decision (review item 2/6 removed the branch
    that could never be taken).

    ``followon`` is an APPLYING hand-back block (kittrial-5bb.343). It is the one
    exception to the integrated task being the coordinator's move: an open,
    host-journaled hand-back makes the move the assignee's and quotes the recorded
    text as ``next``, escaped once. ``checkpoint_available`` is whether this
    installation can write the disposition that ends it, so the sentence never
    offers a command that would be refused.

    ``way_back`` is how the sentence tells the caller to read the review state. It
    defaults to the client command ``review TASK``; the HTTP next-actions answer passes
    this task's brief route instead, because a web agent cannot run the client command
    (kittrial-5bb.253 review, item 4). Every other word is the same in both answers.

    ``open_items`` are the blocking items still open (``review_state.open_review_items``). While
    changes are requested the sentence names them and the respond record that answers them
    (kittrial-5bb.431); ``respond_route`` is the task's HTTP route, so a web agent is never told the
    client command. ``open_items_total`` is their true count when ``open_items`` is a cut list (kittrial-5bb.435).
    """
    name = str(task or 'the task')
    try:
        items = int(pending_items or 0)
    except (TypeError, ValueError, OverflowError):
        # An infinite count is not a number either (kittrial-5bb.264 item 5).
        raise ValueError('pending_items must be a number') from None
    items = max(0, items)
    plural = 'item' if items == 1 else 'items'
    back = '`review %s`' % name if way_back is None else way_back
    if named_reviewer and state in ('awaiting-review', 'legacy-review-ready'):
        return 'you', 'This is your review: read %s and record your decision.' % back
    if not owned:
        return 'unknown', UNKNOWN_MOVE_TEXT
    if isinstance(followon, dict) and followon.get('applies'):
        from followon import next_text
        return 'you', next_text(followon, checkpoint_available=checkpoint_available)
    if state == 'changes-requested':
        from review_state import open_items_sentence
        named = open_items_sentence(open_items, name, respond_route, total=open_items_total)
        named = ' ' + named if named else ''
        if redelivered:
            # A revision that supersedes the one the items were filed on is already
            # delivered: only the responses are owed, so the worker does not redeliver
            # again (kittrial-5bb.249 review, item 3b).
            return 'you', ('This is your work now: %d outstanding review %s. Read %s and '
                           'respond to each item: the revision that supersedes this contribution '
                           'has already been delivered.%s' % (items, plural, back, named))
        return 'you', ('This is your work now: %d outstanding review %s. Read %s and respond '
                       'to each item; where an item needs a code change, deliver a new commit '
                       'that supersedes this contribution; the same commit is refused.%s'
                       % (items, plural, back, named))
    if state in ('awaiting-review', 'legacy-review-ready'):
        return 'reviewer', "Nothing is for you to do: the next move is the reviewer's."
    if state in ('awaiting-integration', 'approved'):
        # `approved` is the web service's in-process name for the same state.
        return 'coordinator', "Nothing is for you to do: the next move is the coordinator's."
    if state == 'held':
        # An explicit integration hold, or a positively failed verification
        # (kittrial-5bb.10): the coordinator releases it or records a corrected
        # attestation, so this is not the author's move to guess at. Open requested
        # changes are still owed, though, so when there are any the author's move and the
        # sentence say BOTH facts (item 7) instead of "nothing is for you to do".
        if items:
            return 'you', ('This is your work now: %d outstanding review %s, and the contribution is held '
                           'from integration until the coordinator releases the hold or records a corrected '
                           'verification. Read %s and address each item.' % (items, plural, back))
        return 'coordinator', ("Nothing is for you to do: the contribution is held from integration "
                               "until the coordinator releases the hold or records a corrected "
                               "verification; read %s" % back)
    if state in ('withdrawn', 'superseded') and items:
        return 'you', ('This is your work now: %d outstanding review %s on a final contribution. '
                       'Read %s and deliver a new contribution that answers each item.'
                       % (items, plural, back))
    if state == 'integrated':
        # kittrial-5bb.336: an integrated contribution on a task still open is NOT the
        # assignee's move - it is the coordinator's (close the task, or record what
        # remains). The old 'continue the remaining scope' answer put every
        # integrated-but-open row in the worker's own queue, burying its real work, and
        # nothing on the row can tell remaining scope from finished work - that judgement
        # is the coordinator's, who closed 11 such rows on jjbp while each worker read
        # them as its own.
        return 'coordinator', ('Nothing is for you to do: this contribution is integrated; '
                               'the coordinator closes the task or records what remains of it. '
                               'A coordinator can record what remains as a hand-back that makes it '
                               'the assignee\'s move (and shows here with its text); without a '
                               'recorded hand-back this remains the coordinator\'s move. '
                               'Read %s; if scope you owe remains, say so in a checkpoint and the '
                               'coordinator records it.' % back)
    if state in (None, 'none'):
        return 'you', ('This is your work: no contribution has been delivered yet. Read %s '
                       'for its current state and deliver one.' % back)
    return 'unknown', UNKNOWN_MOVE_TEXT


def move_decision(state, task, owned, named_reviewer=False, pending_items=0, redelivered=False,
                  assignee=None, closed=False, claimable=None, way_back=None, followon=None,
                  checkpoint_available=True, comment_pending=False, open_items=None, respond_route=None,
                  open_items_total=None, plan_wait=None, coordinate=False):
    """THE one whose-move decision (kittrial-5bb.6 review item 2): `(move, next, next_actor)`.

    One function gives all three answers, so no reader can be told one mover by
    ``whose_move`` and another by ``next_actor``:

    * ``whose_move``/``next`` are the worker-facing, caller-relative answer;
      closed tasks excluded from active work get a history-only sentence;
    * ``next_actor`` is the caller-neutral ROLE of that same decision, computed by
      :func:`review_state.next_actor` -- the one projection the ``review`` read and
      the ``brief`` also use -- and is ``'unknown'`` wherever the decision cannot be
      told. It is never null; a malformed row reads ``operator``.

    ``assignee``, ``closed``, ``pending_items`` and ``claimable`` are the row facts
    that role needs. ``comment_pending`` adds the assignee attention decision without
    changing the evidence-only review projection; checkpointing restores its role.

    ``followon`` is an APPLYING hand-back block (kittrial-5bb.343); it is the ONE
    branch that holds an integrated task's assignee move until resolved, and it forces
    ``next_actor`` to ``'assignee'`` from the same decision.

    ``way_back`` is the reference the sentence tells the caller to follow, passed through
    to :func:`_caller_move`; it changes no word of the decision (kittrial-5bb.253 review,
    item 4).
    """
    if not active_work('closed' if closed else 'open', state, pending_items):
        return ('unknown', 'This task is closed; its review and lifecycle records remain in history.',
                next_actor(state, assignee, closed, pending_items=pending_items, claimable=claimable))
    applied=isinstance(followon,dict) and followon.get('applies')
    if plan_wait and not applied and not closed and state in (None, 'none'):
        way = way_back or ('history ' + task + ' --recent 10')
        return ('you' if coordinate else 'coordinator',
                'The coordinator owes a plan answer. Read ' + way + '.', 'coordinator')
    if (comment_pending and not applied and not closed and assignee
            and not (named_reviewer and not owned)
            and state not in ('none', 'changes-requested', 'error')):
        way = way_back or ('history ' + task + ' --recent 10')
        recipient = 'your' if owned else "the assignee's"
        text = ('New task comments need ' + recipient + ' attention; read ' + way
                + ' and record the next step.')
        return ('you' if owned else 'unknown', text, 'assignee')
    move, text = _caller_move(state, task, owned, named_reviewer, pending_items, redelivered,
                             way_back=way_back, followon=followon,
                             checkpoint_available=checkpoint_available,
                             open_items=open_items, respond_route=respond_route,
                             open_items_total=open_items_total)
    if applied:
        return move, text, 'assignee'
    return move, text, next_actor(state, assignee, closed, pending_items=pending_items,
                                  claimable=claimable)


def review_move(state, task, owned, named_reviewer=False, pending_items=0, redelivered=False,
                way_back=None, followon=None, checkpoint_available=True, comment_pending=False, assignee=None,
                open_items=None, respond_route=None, open_items_total=None):
    """`(whose_move, next)`: one plain sentence from the shared move decision.

    The public two-answer shape (kittrial-5bb.249), unchanged. The decision it comes
    from is :func:`move_decision`, which yields ``next_actor`` as well.
    """
    move, text, _ = move_decision(state, task, owned, named_reviewer, pending_items, redelivered,
                                  way_back=way_back, followon=followon,
                                  checkpoint_available=checkpoint_available, comment_pending=comment_pending,
                                  assignee=assignee, open_items=open_items, respond_route=respond_route,
                                  open_items_total=open_items_total)
    return move, text


def project_coordinators(authority, authority_state, project):
    """The project's coordinators as the lane board counts them (kittrial-5bb.663 A, factored from queue).

    The operators plus the project's ``coordinator`` and ``owner`` members. The board and the
    lane-state writer (``waiting_on_actor``) both call this, so they name the same coordinator.
    """
    from waits import _http_project_role_members
    return set(authority.operators) | _http_project_role_members(authority_state, project, ('coordinator', 'owner'))


def named_move(row, review, role, plan_wait, coordinator, coordinator_allowed):
    """Provide a named destination only when it matches the effective role."""
    verdict = None
    recipient = None
    due_at = None
    source = None
    if role == 'assignee':
        recipient = row.get('assignee')
        pending = review.get('pending_requests') or []
        if pending:
            verdict = pending[-1]
            source = verdict.get('request')
    elif role == 'coordinator':
        recipient = coordinator
        if plan_wait:
            target = plan_wait['waiting_on']
            if target != 'coordinator':
                recipient = target
            due_at = plan_wait['expect_by']
            source = plan_wait['episode_id']
        else:
            verdict = review.get('approval_move') if review.get('review_state') in (
                'awaiting-integration', 'approved', 'held',
            ) else None
            if verdict:
                source = verdict['source']
                named = verdict.get('next_actor_id')
                if named and coordinator_allowed(named):
                    recipient = named
    elif role == 'reviewer':
        invitations = review.get('pending_review_requests') or []
        if len(invitations) == 1:
            recipient = invitations[0].get('reviewer')
            source = invitations[0].get('request') or invitations[0].get('comment_id')
        elif not invitations:
            recipient = coordinator
            if recipient:
                response = review.get('last_response') or {}
                delivery = review.get('contribution') or {}
                response_id = response.get('comment_id')
                delivery_id = delivery.get('comment_id')
                source = (response_id if delivery_id and response.get('contribution') == delivery_id
                          else delivery_id)
    result = {}
    if verdict is not None:
        if verdict.get('next_actor_id') == recipient and recipient:
            due_at = verdict.get('due_at')
        if not due_at:
            result['move_needs_triage'] = True
    if recipient:
        result['next_actor_id'] = recipient
    if due_at:
        result['due_at'] = due_at
    if source:
        result['move_source'] = source
    return result


def coordinator_plan_wait(open_waits, coordinator_allowed):
    return next((entry for entry in open_waits
                 if entry.get('page_eligible')
                 and entry.get('source') in ('lane-state-v1', 'checkpoint-open-items', 'checkpoint-next-action')
                 and entry['state'] == 'waiting-on-coordinator'
                 and (not entry['role_has_no_members'] if entry['waiting_on'] == 'coordinator'
                      else coordinator_allowed(entry['waiting_on']))), None)


#: kittrial-5bb.750: how long an approval may stand before an unintegrated task alerts the coordinator.
INTEGRATION_ALERT_SECONDS = 24 * 60 * 60


def approval_time(row, review):
    """The standing approval's own timestamp text, or None.

    The ``approval_move`` timestamp where the backend gives one, else the ``created_at`` of the comment
    it names. Never the contribution's time: a caller that wants that fallback applies it itself.
    """
    approval = review.get('approval_move') or {}
    stamp = approval.get('timestamp')
    if not stamp and approval.get('source'):
        for comment in row.get('comments') or []:
            if isinstance(comment, dict) and str(comment.get('id') or '') == str(approval['source']):
                return comment.get('created_at')
    return stamp


def integration_overdue(row, review, now, terminal_statuses=None):
    """``(due_moment, due_iso)`` once an approval has stood unintegrated for 24 h, else None (kittrial-5bb.750).

    ``workflow_state`` is the raw state, which already leaves out a held, withdrawn or re-requested
    revision. The integration evidence is the effective one, so a revert of the last pass restores the alert.
    A task in a terminal status never alerts: ``terminal_statuses`` is the project's list as the waits read
    it (None, and only None: their default), and ``closed`` is always terminal.
    """
    from waits import TERMINAL_STATUSES, _parse_moment
    ended = ('closed', *(TERMINAL_STATUSES if terminal_statuses is None else terminal_statuses))
    if row.get('status') in ended or review.get('workflow_state') != 'awaiting-integration':
        return None
    evidence = review.get('integration') or {}
    if evidence.get('matches_contribution') and evidence.get('fact') == 'passed':
        return None
    approved_at = _parse_moment(approval_time(row, review))
    if approved_at is None:
        return None
    try:
        due = approved_at + timedelta(seconds=INTEGRATION_ALERT_SECONDS)
    except OverflowError:
        return None
    if now >= due:
        return due, due.astimezone(timezone.utc).isoformat().replace('+00:00', 'Z')
    return None


def coordinator_move(row, review, role, named, now, coordinator, coordinator_allowed, terminal_statuses=None):
    """The named move of the coordinator, for ``deadline_attention`` (kittrial-5bb.750), or None.

    It is ``named`` itself when the move is already the coordinator's. A post-approval comment makes it the
    assignee's, so the approval's move is then computed afresh, only for an approval overdue for integration.
    """
    if role == 'coordinator':
        return named
    if integration_overdue(row, review, now, terminal_statuses):
        return named_move(row, review, 'coordinator', None, coordinator, coordinator_allowed)
    return None


def deadline_attention(row, review, role, named, waits, resolver, now, checkpoint_data=None,
                       coordinator_named=None, terminal_statuses=None):
    """Group deadline reasons on this task and preserve any active deferral.

    ``coordinator_named`` is :func:`coordinator_move`'s answer. While ``integration-overdue`` holds, the item
    is the coordinator's and is judged from that move, whoever ``role`` says is next (kittrial-5bb.750).
    """
    from briefing import same_activity_actor
    from lane_state import due_moment, newest, parse_moment
    from waits import _parse_moment
    reasons = []
    due = []
    overdue = integration_overdue(row, review, now, terminal_statuses)
    if overdue:
        named = coordinator_named or (named if role == 'coordinator' else {})
        role = 'coordinator'
    if named.get('move_needs_triage'):
        reasons.append('verdict-metadata-missing')
    if named.get('due_at'):
        stamp = due_moment(named['due_at'])
        if now >= stamp:
            reasons.append('move-overdue')
            due.append((stamp, named['due_at']))
    if overdue:
        reasons.append('integration-overdue')
        due.append(overdue)
    for wait in waits:
        if not wait.get('page_eligible') or not wait['overdue']:
            continue
        if 'wait-overdue' not in reasons:
            reasons.append('wait-overdue')
        if wait['expect_by']:
            due.append((_parse_moment(wait['expect_by']), wait['expect_by']))
        if wait['source'] != 'delivery-awaiting-review' or not review.get('contribution'):
            continue
        contribution = review['contribution']
        reviewers = tuple(req['reviewer'] for req in review.get('pending_review_requests') or [])
        started = _parse_moment(contribution.get('timestamp'))
        marker = 'Review started: ' + contribution['comment_id']
        acknowledged = any(
            isinstance(comment, dict)
            and isinstance(comment.get('text'), str) and comment['text'].strip() == marker
            and started is not None and _parse_moment(comment.get('created_at')) is not None
            and _parse_moment(comment['created_at']) >= started
            and not same_activity_actor(comment.get('author'), row.get('assignee'))
            and resolver.matches(comment.get('author'), 'reviewer', pending_reviewers=reviewers)
            for comment in row.get('comments') or []
        )
        if not acknowledged:
            reasons.append('review-start-overdue')
    if not reasons:
        return None
    result = {'task': row['id'], 'role': role, 'recipient': named.get('next_actor_id'),
              'source': named.get('move_source'), 'due_at': min(due)[1] if due else None, 'reasons': reasons}
    if role == 'assignee' and isinstance(checkpoint_data, dict) and checkpoint_data.get('current'):
        comment, payload, checkpoint = newest(row.get('comments') or [], row['id']) or (None, {}, None)
        latest = checkpoint_data['current'][1]
        if (comment and checkpoint['id'] == latest['id']
                and same_activity_actor(comment.get('author'), result['recipient'])
                and same_activity_actor(checkpoint.get('author'), result['recipient'])
                and payload.get('defer_reason') and payload.get('not_before')):
            try:
                until = parse_moment(payload['not_before'], 'not_before')
            except ValueError:
                return result
            if now < until:
                result['deferral'] = {'until': payload['not_before'], 'reason': payload['defer_reason']}
    return result


def attention_for(item, actor, coordinator=False):
    recipient = item.get('recipient')
    reasons = set(item['reasons'])
    if 'verdict-metadata-missing' in reasons and coordinator:
        return True
    if 'review-start-overdue' in reasons and coordinator:
        return True
    if 'integration-overdue' in reasons and coordinator:
        return True
    if recipient:
        return actor_holds(recipient, actor)
    return coordinator and item['role'] in ('coordinator', 'reviewer')


def deadline_order(item):
    from waits import _parse_moment
    stamp = _parse_moment(item.get('due_at'))
    return stamp or datetime.max.replace(tzinfo=timezone.utc), item.get('project', ''), item.get('task') or item['note']


def owed_sort_key(item):
    """kittrial-5bb.664 (Q5): oldest first by the age stamp, then project and task; nulls last.

    Not ``deadline_order``: that sorts by due date, which is not the age.
    """
    from waits import _parse_moment
    stamp = _parse_moment(item.get('since'))
    return (stamp is None, stamp or datetime.max.replace(tzinfo=timezone.utc),
            item.get('project') or '', item.get('task') or '')


def owed_stamp(*stamps):
    """kittrial-5bb.664 (Q3): the first present timestamp of those given (the wait's start, then the move's)."""
    return next((stamp for stamp in stamps if stamp), None)


def owed_due(expect_by, due_at):
    """kittrial-5bb.664 (Q4): the earlier of the wait's ``expect_by`` and the move's ``due_at``; None if neither."""
    from waits import _parse_moment
    known = [(_parse_moment(value), value) for value in (expect_by, due_at)
             if value and _parse_moment(value) is not None]
    return min(known)[1] if known else None


def owed_by_move(named, actor):
    """kittrial-5bb.664: the named move's recipient is ``actor`` (the comparison the waits reader already uses)."""
    from briefing import same_activity_actor
    recipient = named.get('next_actor_id')
    return bool(recipient) and same_activity_actor(recipient, actor)


OWED_WAIT_PAGE_MAX = 3


def _is_nonneg_int_or_null(value):
    return value is None or (isinstance(value, int) and not isinstance(value, bool) and value >= 0)


def _check_wait_records(where, read, problems):
    if where not in read:
        return
    value = read[where]
    if not isinstance(value, list):
        problems.append('%s must be a list of records naming a task' % where)
        return
    for record in value:
        if not isinstance(record, dict) or not isinstance(record.get('task'), str) or not record.get('task'):
            problems.append('%s must be a list of records naming a task' % where)
            continue
        for key in ('started_at', 'expect_by', 'waiting_on', 'waiting_on_actor', 'episode_id'):
            field = record.get(key)
            if field is not None and not isinstance(field, str):
                problems.append('%s record %r: %s must be a string or null' % (where, record.get('task'), key))
        age = record.get('age_seconds')
        if age is not None and (isinstance(age, bool) or not isinstance(age, int)):
            problems.append('%s record %r: age_seconds must be an integer or null' % (where, record.get('task')))


def owed_wait_page_problems(read):
    """kittrial-5bb.664 r5 (R4-1, R4-2): type-check one raw waiting page BEFORE iterating or advancing."""
    if not isinstance(read, dict):
        return ['the waiting read must be an object']
    problems = []
    for key in ('items', 'stale'):
        _check_wait_records(key, read, problems)
    for key in ('unreadable', 'unreadable_tasks'):
        if key in read:
            value = read[key]
            if not isinstance(value, list) or any(not isinstance(entry, dict) for entry in value):
                problems.append('%s must be a list of objects' % key)
    for key in ('total', 'stale_count', 'aged_out_count', 'next_offset', 'stale_next_offset'):
        if not _is_nonneg_int_or_null(read.get(key)):
            problems.append('%s must be a non-negative integer or null' % key)
    if 'count_drift' in read and not isinstance(read['count_drift'], bool):
        problems.append('count_drift must be a boolean')
    return problems


def owed_wait_pages(read_page, page=100, max_pages=OWED_WAIT_PAGE_MAX):
    """kittrial-5bb.664 r4/r5 (Codex R3-6, R4-1..R4-3): every page of both age groups of ``waiting --on-me``.

    ``waits.read`` lists unknown-start waits first (waits.py ``compute_waits`` order) and cuts each
    age group at ``--limit``; one page can therefore hold a hundred undated waits ahead of one dated
    16-day wait. Owed reads on with ``--offset`` / ``--stale-offset`` until both groups are exhausted
    or ``max_pages`` pages were read, and returns ONE read-shaped dict whose uncovered pages still
    show in ``next_offset`` / ``stale_next_offset`` / the counts (and ``count_drift`` when a later
    page's ``total`` or ``stale_count`` differs from page 1's), so ``merge_owed_project`` reports
    the project as truncated honestly. Every raw page is type-checked before iterating or advancing;
    a malformed page stops paging immediately and is returned verbatim so ``merge_owed_project``
    stages ``unexpected_shape``. ``read_page(args)`` runs one read and may raise.
    """
    merged = None
    first_total = None
    first_stale_count = None
    offset = 0
    stale_offset = 0
    for _ in range(max_pages):
        args = ['--on-me', '--limit', str(page), '--offset', str(offset), '--stale-offset', str(stale_offset)]
        read = read_page(args)
        if owed_wait_page_problems(read):
            return read
        next_offset = read.get('next_offset')
        stale_next = read.get('stale_next_offset')
        if merged is None:
            # The counts (total, stale_count, aged_out_count) and the notes are whole-read values:
            # page 1's validated raw counts anchor drift detection (None vs 0 is drift, R5-1);
            # next_offset/stale_next_offset track the last page.
            first_total = read.get('total')
            first_stale_count = read.get('stale_count')
            merged = dict(read, items=list(read.get('items') or []), stale=list(read.get('stale') or []))
        else:
            merged['items'].extend(read.get('items') or [])
            merged['stale'].extend(read.get('stale') or [])
            if read.get('total') != first_total or read.get('stale_count') != first_stale_count:
                merged['count_drift'] = True
            if (read.get('aged_out_count') or 0) > (merged.get('aged_out_count') or 0):
                merged['aged_out_count'] = read.get('aged_out_count')
            for key in ('unreadable', 'unreadable_tasks'):
                if read.get(key):
                    merged[key] = list(merged.get(key) or []) + list(read[key])
            merged['next_offset'] = next_offset
            merged['stale_next_offset'] = stale_next
        if next_offset is None and stale_next is None:
            return merged
        # An exhausted group is asked for a page past its end (empty), never the same page twice.
        offset = next_offset if next_offset is not None else max(merged.get('total') or 0, read.get('total') or 0, offset)
        stale_offset = (stale_next if stale_next is not None
                        else max(merged.get('stale_count') or 0, read.get('stale_count') or 0, stale_offset))
    return merged


def owed_lane_by_task(open_waits):
    """kittrial-5bb.664 r4 (Q1, owed-only): ``{task: lane actor}`` from the open lane-state waits.

    The newest open ``lane-state-v1`` wait of a task names the actor its holder waits on: the lane's
    ``waiting_on_actor`` when it carries one, else its ``waiting_on`` when that is an actor id rather
    than a role word. A role-word lane, or no lane-state wait, names nobody and gets no entry.
    """
    from lane_state import ROLES
    newest = {}
    for wait in open_waits:
        if not isinstance(wait, dict) or wait.get('source') != 'lane-state-v1' or not wait.get('task'):
            continue
        tid = str(wait['task'])
        key = (str(wait.get('started_at') or ''), str(wait.get('episode_id') or ''))
        if tid not in newest or key > newest[tid][0]:
            newest[tid] = (key, wait)
    lanes = {}
    for tid, (_key, wait) in newest.items():
        named = wait.get('waiting_on_actor')
        if not (isinstance(named, str) and named):
            target = wait.get('waiting_on')
            named = target if isinstance(target, str) and target and target not in ROLES else None
        if named:
            lanes[tid] = named
    return lanes


def owed_shape_problems(wread, named):
    """kittrial-5bb.664 r4/r5 (Codex R3-1, R4-1, R4-2): every field the merge consumes, checked before use."""
    problems = owed_wait_page_problems(wread)
    if not isinstance(named, dict):
        problems.append('the named read must be an object')
        return problems
    if 'items' in named:
        named_items = named['items']
        if not isinstance(named_items, list):
            problems.append('named items must be a list of records naming a task')
        else:
            for item in named_items:
                if not isinstance(item, dict) or not isinstance(item.get('task'), str) or not item.get('task'):
                    problems.append('named items must be a list of records naming a task')
                    continue
                for key in ('owed_by', 'waiting_on', 'source', 'since', 'due_at'):
                    value = item.get(key)
                    if value is not None and not isinstance(value, str):
                        problems.append('named record %r: %s must be a string or null' % (item.get('task'), key))
    for key in ('unreadable', 'unreadable_tasks'):
        if key in named:
            value = named[key]
            if not isinstance(value, list) or any(not isinstance(entry, dict) for entry in value):
                problems.append('named %s must be a list of objects' % key)
    for key in ('named_due', 'lane_by_task'):
        if key in named:
            value = named[key]
            if not isinstance(value, dict):
                problems.append('%s must be an object' % key)
            elif any(not isinstance(k, str) or (v is not None and not isinstance(v, str)) for k, v in value.items()):
                problems.append('%s entries must map task strings to strings or null' % key)
    return problems


def merge_owed_project(pid, now, wread, named, *, actor=None):
    """kittrial-5bb.664: merge one project's wait half and named-move half.

    Returns ``(entries, unreadable, truncated)``:
    - Consolidates by ``(project, task)`` before sorting and paging (F5): lane precedence (Q1:
      ``waiting_on_actor`` > ``wait`` > ``named_move``), oldest applicable start, earliest parseable
      due (Q4), covering multiple wait episodes and overlap between separate HTTP reads.
    - Includes stale waits (> ``STALE_DAYS``) and sets ``truncated`` honestly whenever fresh pages,
      stale pages, ``aged_out_count``, or cross-page ``count_drift`` are uncovered (F6, R4-3).
    - Computes ``overdue`` from the effective ``due_at``, keeping unknown-start handling (F7).
    - Emits ``owed_by='waiting_on_actor'`` when the lane's ``waiting_on_actor`` names the caller (F8).
    - Collects both hard-unreadable tasks and scoped tolerant-recovery advisories as ``{task, reason}``
      (no titles or note text) so callers surface them in ``unavailable`` (F2).
    - kittrial-5bb.664 r4/r5 (R3-1, R4-1, R4-2): a malformed field in either half raises ValueError
      before anything is consumed; the caller stages the project as a failure.
    - kittrial-5bb.664 r4 (Q1, owed-only): the task's lane actor (``named['lane_by_task']``) decides
      for every wait the ``--on-me`` read returned on that task.
    """
    from briefing import same_activity_actor
    from waits import _parse_moment

    problems = owed_shape_problems(wread, named)
    if problems:
        raise ValueError('Malformed owed read: ' + '; '.join(problems[:5]))

    fresh_items = list(wread.get('items') or [])
    stale_items = list(wread.get('stale') or [])
    wait_items = fresh_items + stale_items
    truncated = (
        (wread.get('total') or 0) > len(fresh_items)
        or wread.get('next_offset') is not None
        or (wread.get('stale_count') or 0) > len(stale_items)
        or wread.get('stale_next_offset') is not None
        or (wread.get('aged_out_count') or 0) > 0
        or bool(wread.get('count_drift'))
    )

    named_due = dict(named.get('named_due') or {})
    lane_by_task = dict(named.get('lane_by_task') or {}) if actor is not None else {}
    named_items = list(named.get('items') or [])
    for item in named_items:
        if isinstance(item, dict) and item.get('task') and item.get('due_at'):
            tid = str(item['task'])
            named_due[tid] = owed_due(named_due.get(tid), item.get('due_at'))

    waits_by_task = {}
    for wait in wait_items:
        if not isinstance(wait, dict) or not wait.get('task'):
            continue
        waits_by_task.setdefault(str(wait['task']), []).append(wait)

    def _wait_owed_by(w):
        la = w.get('waiting_on_actor')
        if isinstance(la, str) and la and (actor is None or same_activity_actor(la, actor)):
            return 'waiting_on_actor'
        return 'wait'

    def _wait_rank(w):
        tier = 0 if _wait_owed_by(w) == 'waiting_on_actor' else 1
        stamp = _parse_moment(w.get('started_at'))
        return (
            tier,
            stamp is None,
            stamp or datetime.max.replace(tzinfo=timezone.utc),
            str(w.get('episode_id') or ''),
            str(w.get('waiting_on') or ''),
        )

    entries = []
    seen_tasks = set()
    for tid, group in waits_by_task.items():
        seen_tasks.add(tid)
        lane_actor = lane_by_task.get(tid)
        if isinstance(lane_actor, str) and lane_actor and not same_activity_actor(lane_actor, actor):
            # Q1 (owed-only): the lane names someone else, so nothing on this task is owed to the
            # caller, whichever wait the addressee test admitted. Its named row is dropped with it.
            continue
        has_actor_wait = any(_wait_owed_by(w) == 'waiting_on_actor' for w in group)
        applicable = [w for w in group if _wait_owed_by(w) == 'waiting_on_actor'] if has_actor_wait else group
        applicable.sort(key=_wait_rank)
        winner = applicable[0]
        owed_by = _wait_owed_by(winner)
        since_str = winner.get('started_at')
        since_dt = _parse_moment(since_str)
        eff_due = named_due.get(tid)
        for w in applicable:
            eff_due = owed_due(eff_due, w.get('expect_by'))
        due_dt = _parse_moment(eff_due)
        unknown_start = (since_dt is None) or bool(winner.get('timestamp_unparseable'))
        if unknown_start:
            overdue = True
            age_seconds = None
        else:
            overdue = bool(due_dt is not None and now >= due_dt)
            age_seconds = (
                winner.get('age_seconds')
                if winner.get('age_seconds') is not None
                else max(0, int((now - since_dt).total_seconds()))
            )
        entries.append(dict(
            project=pid,
            task=tid,
            owed_by=owed_by,
            waiting_on=winner.get('waiting_on'),
            source=winner.get('episode_id'),
            since=since_str,
            age_seconds=age_seconds,
            due_at=eff_due,
            overdue=overdue,
        ))

    named_by_task = {}
    for item in named_items:
        if not isinstance(item, dict) or not item.get('task'):
            continue
        tid = str(item['task'])
        if tid in seen_tasks:
            continue
        named_by_task.setdefault(tid, []).append(item)

    def _named_rank(item):
        stamp = _parse_moment(item.get('since'))
        return (
            stamp is None,
            stamp or datetime.max.replace(tzinfo=timezone.utc),
            str(item.get('source') or ''),
        )

    for tid, group in named_by_task.items():
        group.sort(key=_named_rank)
        winner = group[0]
        since_dt = _parse_moment(winner.get('since'))
        eff_due = named_due.get(tid)
        for item in group:
            eff_due = owed_due(eff_due, item.get('due_at'))
        due_dt = _parse_moment(eff_due)
        entries.append(dict(
            winner,
            project=pid,
            task=tid,
            owed_by='named_move',
            due_at=eff_due,
            age_seconds=(max(0, int((now - since_dt).total_seconds())) if since_dt else None),
            overdue=bool(due_dt is not None and now >= due_dt),
        ))

    seen = set()
    unreadable = []
    advisory_sources = (
        list(named.get('unreadable') or [])
        + list(named.get('unreadable_tasks') or [])
        + list(wread.get('unreadable') or [])
        + list(wread.get('unreadable_tasks') or [])
    )
    for wait in wait_items:
        if isinstance(wait, dict) and wait.get('waits_unreadable_reason'):
            advisory_sources.append({
                'task': wait.get('task') or '',
                'reason': wait.get('waits_unreadable_reason'),
            })
    for entry in advisory_sources:
        if not isinstance(entry, dict):
            continue
        tid = str(entry.get('task') or '')
        reason = str(entry.get('reason') or entry.get('waits_unreadable_reason') or 'unreadable')
        key = tid if tid else ('', reason)
        if key in seen:
            continue
        seen.add(key)
        unreadable.append({'task': tid, 'reason': reason})
    return entries, unreadable, truncated


def owed_snapshot_rows(rows, actor, project, now, *, operators=None, owners=None, authority_state=None,
                       journal=None, comment_authority=None, provenance_writes=True):
    """The named-move half of owed-to-me on canonical export rows (kittrial-5bb.664 r2).

    Mirrors ``InProcessBackend.owed_snapshot``: reads every open task (not only overdue ones), skips
    tasks with an open wait (Q1: lane decides), records ``named_due`` for every readable open task (Q4),
    and returns ``{'items', 'named_due', 'unreadable'}``.
    """
    from briefing import checkpoint_state, same_activity_actor
    from coordination import is_merge_slot
    from reserved_comments import is_record_anchor
    from review_state import next_actor, reverts_by_task
    from waits import (_AuthorityResolver, load_frozen_ledger, project_event_times,
                       project_terminal_statuses, task_waits_recovering, unreadable_wait_reason)
    authority = _AuthorityResolver(project, operators, owners, authority_state)
    is_coord = authority.matches(actor, 'coordinator')
    coordinators = project_coordinators(authority, authority_state, project)
    single = next(iter(coordinators)) if len(coordinators) == 1 else None
    coordinator_allowed = comment_authority or (lambda who: authority.matches(who, 'coordinator'))
    now = now if now is not None else datetime.now(timezone.utc)
    wait_terminal_statuses = project_terminal_statuses(journal)
    wait_ledger = load_frozen_ledger(journal)
    wait_event_times = project_event_times(rows)
    page_events = events_by_dimension(rows)
    evidence = {r['id']: r['scopes'] for r in integration_evidence(rows, events=page_events)}
    revert_map, revert_problems = reverts_by_task(rows, operators, journal)
    items = []
    named_due = {}
    lane_by_task = {}
    unreadable = []
    unreadable_tasks = []
    for row in rows:
        if not isinstance(row, dict):
            unreadable.append({'task': '', 'reason': 'unparseable_issue_row'})
            continue
        if row.get('malformed'):
            if record_json.selected(row, ['gt:slot'], ['event', 'gate']) or is_record_anchor(row):
                continue
            unreadable.append({'task': str(row.get('id') or ''), 'reason': row.get('error') or 'Malformed issue row'})
            continue
        if row.get('issue_type') in ('event', 'gate') or is_merge_slot(row) or is_record_anchor(row):
            continue
        if not row.get('id'):
            unreadable.append({'task': '', 'reason': 'unparseable_issue_row'})
            continue
        if row.get('status') in wait_terminal_statuses:
            continue
        tid = str(row['id'])
        try:
            review = workflow(row, evidence.get(row['id']), operators=operators,
                              reverts=revert_map.get(row['id'], []), journal=journal,
                              invalid_reverts=revert_problems.get(row['id']), followon={},
                              provenance_writes=provenance_writes)
            state = review['review_state']
        except ValueError:
            unreadable.append({'task': tid, 'reason': 'review_state_unreadable'})
            continue
        pending = review.get('pending_requests') or []
        role = next_actor(state, row.get('assignee'), False, pending_items=len(pending))
        try:
            checkpoint_data = checkpoint_state(row, normalize=False)
        except (ValueError, TypeError, KeyError, StopIteration):
            checkpoint_data = {'current': None, 'invalid': True, 'history': []}
        try:
            open_waits, _episodes, damaged = task_waits_recovering(
                row, project, now, authority, review=review, ledger=wait_ledger,
                checkpoint_data=checkpoint_data, terminal_statuses=wait_terminal_statuses,
                event_times=wait_event_times)
        except ValueError:
            unreadable.append({'task': tid, 'reason': unreadable_wait_reason(row, tid)})
            continue
        plan = coordinator_plan_wait(open_waits, coordinator_allowed) if state == 'none' else None
        if plan is not None:
            role = 'coordinator'
        named = named_move(row, review, role, plan, single, coordinator_allowed)
        named_due[tid] = named.get('due_at')
        lane_by_task.update(owed_lane_by_task(open_waits))
        move_owed = owed_by_move(named, actor)
        if damaged:
            holder = row.get('assignee')
            if (is_coord or move_owed or (holder and (
                    same_activity_actor(holder, actor) or authority.caller_owns_lane(actor, holder)))):
                unreadable_tasks.append({'task': tid, 'reason': damaged})
        if open_waits or not move_owed:
            continue
        # Q3: move's source timestamp: approval comment's created_at, else current contribution's timestamp.
        stamp = owed_stamp(approval_time(row, review), (review.get('contribution') or {}).get('timestamp'))
        items.append(dict(task=tid, owed_by='named_move', waiting_on=None,
                          source=named.get('move_source'), since=stamp, due_at=named.get('due_at')))
    return {'items': items, 'named_due': named_due, 'unreadable': unreadable,
            'unreadable_tasks': unreadable_tasks, 'lane_by_task': lane_by_task}


def owed(rows, actor, registry, args, *, operators=None, owners=None, authority_state=None, journal=None,
         lanes_scope='all', project='', comment_authority=None, identity_names=None,
         provenance_writes=True, attention_service=False, now=None):
    """kittrial-5bb.664 (B) r2: endpoint ``owed`` read for one project (CLI ``client.py owed`` and
    service-internal ``--named-only`` snapshot).

    kittrial-5bb.664 r4 (Q11): owed honours a bare actor-id lane (Q1, through ``lane_by_task``) while
    ``waiting --on-me`` does not; the lane actor alone is owed the task, since its earliest addressed wait.
    """
    if help_requested(args):
        return help_payload('owed')
    parser = Parser(add_help=False)
    parser.add_argument('--actor')
    parser.add_argument('--limit', type=int, default=50)
    parser.add_argument('--json', action='store_true')
    parser.add_argument('--named-only', action='store_true', help=argparse.SUPPRESS)
    a = parser.parse_args(args)
    now = now if now is not None else datetime.now(timezone.utc)
    if a.named_only:
        if not attention_service:
            raise ValueError('The private owed-snapshot read requires the coordination service')
        return owed_snapshot_rows(rows, actor, project, now, operators=operators, owners=owners,
                                  authority_state=authority_state, journal=journal,
                                  comment_authority=comment_authority, provenance_writes=provenance_writes)
    if a.actor is not None and a.actor != actor:
        raise ValueError('owed lists only the caller; another actor has no owed list here')
    if not 1 <= a.limit <= 100:
        raise ValueError('Invalid owed page: --limit must be 1..100')
    from waits import read as waits_read
    wread = owed_wait_pages(lambda args: waits_read(
        rows, actor, registry, args, operators=operators, journal=journal, scope=lanes_scope,
        project=project, authority_state=authority_state, identity_names=identity_names, now=now))
    if owed_wait_page_problems(wread):
        # kittrial-5bb.664 r6 (R5-2): keep the first detected page failure without a redundant named read.
        return {'actor': actor, 'items': [],
                'unavailable': [{'project': project, 'reason': 'unexpected_shape'}],
                'truncated': False, 'complete': False, 'next_cursor': None}
    named = owed_snapshot_rows(rows, actor, project, now, operators=operators, owners=owners,
                               authority_state=authority_state, journal=journal,
                               comment_authority=comment_authority, provenance_writes=provenance_writes)
    try:
        entries, project_unreadable, project_truncated = merge_owed_project(project, now, wread, named, actor=actor)
    except ValueError:
        # kittrial-5bb.664 r4 (R3-1): a malformed read is named, not raised.
        return {'actor': actor, 'items': [],
                'unavailable': [{'project': project, 'reason': 'unexpected_shape'}],
                'truncated': False, 'complete': False, 'next_cursor': None}
    entries.sort(key=owed_sort_key)
    from overdue_inbox import inactive, undelivered
    marks = (authority_state or {}).get('wake_undelivered') or {}
    wake_rows = (authority_state or {}).get('wake_requests') or {}
    for entry in entries:
        mark = undelivered(marks, project, actor, entry['task'])
        if mark:
            entry['undelivered'] = mark
        if inactive(wake_rows, project, actor, entry['task']):
            entry['inactive'] = True
    unavailable = ([{'project': project, 'reason': 'unreadable_tasks', 'tasks': project_unreadable}]
                   if project_unreadable else [])
    truncated = project_truncated or len(entries) > a.limit
    return {
        'actor': actor,
        'items': entries[:a.limit],
        'unavailable': unavailable,
        'truncated': truncated,
        'complete': not truncated and not unavailable,
        'next_cursor': None,
    }


def is_redelivery(contribution_id, open_requests):
    """Whether every open review item was filed on an earlier contribution.

    A superseding redelivery that has not been answered: the current contribution
    replaces the one the items were filed on, so only the responses are owed
    (kittrial-5bb.249 review, item 3b). ONE rule, used by the ``work`` projection and
    by the in-process backend (kittrial-5bb.264 item 4).
    """
    return (bool(contribution_id) and bool(open_requests) and
            all(str(item.get('contribution') or '') != str(contribution_id)
                for item in open_requests))


def quoted_checkpoint_text(value):
    """One checkpoint line, safe inside the sentence's double quotes.

    A raw backslash is doubled first; ``briefing.plain_text`` then escapes the C0/C1
    controls (DEL included), the Unicode line/paragraph separators and the bidi controls,
    exactly as the rest of the answer does. The double quote and a newline are escaped
    last, so the quoted text cannot close the quote or start a second line that reads as
    a move of its own (kittrial-5bb.249 review, item 1).
    """
    from briefing import plain_text
    text = plain_text(str(value or '').replace('\\', '\\\\'))
    # A raw TAB is kept by plain_text on purpose (kittrial-5bb.264 item 1): escape it
    # here too, with the quote and the newline.
    return text.replace('"', '\\"').replace('\n', '\\n').replace('\t', '\\t')


def checkpoint_wait_move_text(state):
    """The RAW text of the first blocker/dependency entry the caller recorded.

    ``None`` when there is no current checkpoint or it lists no blocker/dependency. The
    sentence escapes this raw text exactly once (kittrial-5bb.253 review, item 2);
    ``checkpoint_wait``'s own projection is already escaped for display, so quoting THAT
    would escape a control twice.
    """
    if not isinstance(state, dict) or state.get('invalid') or state.get('current') is None:
        return None
    payload = state['current'][0] if state['current'] else None
    found = [entry for entry in (payload or {}).get('open_items') or []
             if isinstance(entry, dict) and entry.get('kind') in ('blocker', 'dependency')]
    if not found:
        return None
    return {'text': found[0].get('text'), 'more': max(0, len(found) - 1)}


def waiting_move(blocker_text):
    """`next` for a caller whose own current checkpoint records a blocker or dependency.

    What is known is the caller's own record, never an inferred person (kittrial-5bb.219):
    the sentence says the caller recorded a blocker or dependency and quotes that blocker
    or dependency entry itself, escaped so it cannot read as a move. It does NOT quote the
    checkpoint's next action, which read as if that were the blocker (kittrial-5bb.253
    review, item 2). The move is still the caller's own: the row keeps ``whose_move``
    'you' and stays in ``your_move`` (kittrial-5bb.249 review, item 1).
    """
    text = blocker_text.get('text') if isinstance(blocker_text, dict) else blocker_text
    if not text:
        return None
    # Bound the quote and say when there is more than one entry (kittrial-5bb.264 item 7).
    more = ''
    if isinstance(blocker_text, dict) and blocker_text.get('more'):
        more = ' and %d more' % int(blocker_text['more'])
    quoted = quoted_checkpoint_text(text)
    if len(quoted) > 600:
        quoted = quoted[:600] + '...'
    return ('You recorded a blocker or dependency in your own checkpoint: "%s"%s.'
            % (quoted, more))


def checkpoint_wait(row, actor, state, delivered=False):
    """Project the caller's latest validated checkpoint from the existing parse.

    A later checkpoint by someone else makes this explicitly historical. Review
    delivery likewise keeps the authored context without turning it into work.
    No transport reads or checkpoint writes are performed here.
    """
    result = dict(status='unknown', checkpoint=None, author=None, is_current=None,
                  active=None, items=[], total=None, omitted=None, next_action=None)
    if not actor_holds(row.get('assignee'), actor):
        result.update(status='not-owned', active=False)
        return result
    if state is None or state['invalid']:
        return result
    comments = {str(c.get('id')): c for c in row.get('comments') or [] if isinstance(c, dict)}
    own = [(cid, p) for cid, p in state['history']
           if actor_holds(comments.get(str(cid), {}).get('author'), actor)]
    if not own:
        result.update(status='none', is_current=False, active=False, total=0, omitted=0)
        return result
    from briefing import clip, plain_text
    cid, p = own[-1]
    current = state['current'] is not None and str(state['current'][1]['id']) == str(cid)
    items = [item for item in p['open_items'] if item['kind'] in ('blocker', 'dependency')]
    bounded = lambda value, limit: clip(plain_text(value), limit)
    result.update(status='recorded', checkpoint=cid, author=actor, is_current=current,
                  active=current and bool(items) and not delivered and row.get('status') != 'closed',
                  items=[dict(id=item['id'], kind=item['kind'],
                              text=bounded(item['text'], 400), source=bounded(item['source'], 240))
                         for item in items[:CHECKPOINT_WAIT_ITEMS_MAX]],
                  total=len(items), omitted=max(0, len(items)-CHECKPOINT_WAIT_ITEMS_MAX),
                  next_action=bounded(p['next_action'], 600))
    return result


def help_requested(args):
    """True when args ask for help; side-effect free for every command."""
    for index, token in enumerate(args):
        if token in HELP_TOKENS and not (index and args[index - 1] in VALUE_OPTIONS):
            return True
    return False

def help_payload(action='work'):
    """Machine-readable help returned through the normal JSON envelope on exit 0."""
    usage = {
        'work': 'work [--mine | --owner ACTOR] [--state STATE] [--claimable] [--limit N | --whole] [--offset N] '
                '[--handoff-limit N] [--handoff-offset N] [--ref-limit N] [--ref-offset N] [--json]'
                ' | work lanes [--idle-minutes N] [--limit N] [--offset N] [--json]'
                ' | work summary TASK [TASK ...] [--json]',
        'owed': 'owed [--actor ME] [--limit N] [--json]',
        'review': 'review TASK [--rounds | --file payload.json]',
        'handoff': 'handoff TASK --file payload.json',
        'brief': 'brief TASK [--items-offset N] [--items-limit N] [--full] [--json]',
        'history': 'history TASK [--limit N | --recent N | --last N] [--since TIME] '
                   '[--since-checkpoint | --since-my-checkpoint] [--kind comment|event] [--cursor TOKEN] '
                   '[--body-budget BYTES]',
        'checkpoint': 'checkpoint TASK --file checkpoint.json [--json] | checkpoint TASK --provenance | checkpoint TASK --verify | checkpoint TASK --latest [--provenance] | checkpoint TASK --directions [--offset N] [--limit N]',
        'waiting': 'waiting [--on-me | --all | --role ROLE] [--silent-hours N] [--limit N] [--offset N] [--silent-limit N] [--silent-offset N] [--stale-offset N] [--max-age N] [--json] | waiting --metrics [--days N] [--json] | waiting snooze TASK --until ISO8601 --reason TEXT [--episode ID] [--request-id ID] [--json]',
        'scores': 'scores [--days N|all] [--lane ACTOR] [--model MODEL] [--limit N] [--offset N] [--json] | scores assess TASK --file payload.json | scores void TASK --file payload.json',
    }
    payload = {'schema_version': 1, 'contract': CONTRACT_VERSION, 'command': action,
               'usage': usage.get(action, action),
               'options': help_options(action),
               'exit_codes': {'0': 'result or help JSON on stdout',
                              '2': 'validation/transport error on stderr; stdout is not written'}}
    if action == 'owed':
        # kittrial-5bb.664 r4 (Q11): the two surfaces differ on purpose, so nobody reads it as a bug.
        payload['notes'] = [
            'A bare actor-id lane (a lane whose waiting_on names one actor) is honoured by owed and by '
            'GET /v1/me/owed only: that actor alone is owed the task, since the earliest wait on it '
            'addressed to them. waiting --on-me keeps the base addressee rule and lists every wait '
            'addressed to the caller on that task. A waiting_on_actor field is honoured by both.',
        ]
    if action == 'work':
        import lanes
        payload['limits'] = {
            'limit': '%d..%d' % (WORK_LIMIT_MIN, WORK_LIMIT_MAX),
            'whole': 'up to %d rows in one read' % WORK_WHOLE_MAX,
            'offset': '>= %d' % WORK_OFFSET_MIN,
            'handoff-limit': '%d..%d' % (WORK_LIMIT_MIN, WORK_LIMIT_MAX),
            'handoff-offset': '>= %d' % WORK_OFFSET_MIN,
            'ref-limit': '%d..%d' % (WORK_LIMIT_MIN, WORK_LIMIT_MAX),
            'ref-offset': '>= %d' % WORK_OFFSET_MIN,
            'proposal-limit': '%d..%d' % (WORK_LIMIT_MIN, WORK_LIMIT_MAX),
            'proposal-offset': '>= %d' % WORK_OFFSET_MIN,
            'capability-limit': '%d..%d' % (WORK_LIMIT_MIN, WORK_LIMIT_MAX),
            'capability-offset': '>= %d' % WORK_OFFSET_MIN,
            'lanes-idle-minutes': '%d..%d (work lanes; the threshold is an argument of the read, not a '
                                  'setting)' % (lanes.IDLE_MINUTES_MIN, lanes.IDLE_MINUTES_MAX),
            'lanes-limit': '%d..%d (work lanes)' % (lanes.LANES_LIMIT_MIN, lanes.LANES_LIMIT_MAX),
            'summary-tasks': '1..100 distinct task IDs (work summary)',
            'summary-next-action': '500 characters; omitted characters counted',
            'summary-author': '96 characters; omitted characters counted',
        }
        payload['output'] = {
            'task_summary': 'work summary returns schema_version and items in requested order; each item has task, found, status, checkpoint, last_post and coverage. Hidden and unknown task IDs have identical missing items. No checkpoint means unknown open items, never zero. checkpoint.state is a usable declared lane state or unknown; native task status is separate.',
            'top_level': ['owner', 'total', 'your_move', 'items', 'next_offset', 'coverage', 'attention', 'guidance'],
            'guidance': 'guidance: the project\'s current standing guidance version (kittrial-5bb.99), '
                        'with present, version (null for unbound text), set_at, set_by (null when the audit record does not bind to '
                        'the text), repaired_by and repaired_at (only when a same-text repair kept that setter), '
                        'unbound (true when the text is withheld), previous_version, the calling '
                        'actor\'s acknowledged state and attention (true when guidance is set, or cannot be '
                        'read, and this actor has not acknowledged the current version); next_action names '
                        '`guidance get`, or, for unbound text, says the guidance is being repaired by the '
                        'operator and that the withheld text must not be followed. '
                        'A project with no guidance reads as present: false, never an error.',
            'attention': 'attention.reference_matches: accepted reference entries that match your own '
                         'in-progress tasks by title, keys only, at most 3 per task and 10 tasks, with a count '
                         'of matching drafts; attention.reference_review: project-wide reference catalog counts (expired, '
                         'due_soon, unset = draft-only entries, acceptance_inert, malformed, total), always; '
                         'items only for an approver (an actor on the deployment operator allowlist), '
                         'paged by --ref-limit/--ref-offset; task filters never hide it. '
                         'attention.proposal_queue: the contributed requirement proposal queue, in the agent '
                         'attention shape (state, summary, counts, actions, truncated, computed_at) plus items '
                         'and next_offset; counts always, items only for an actor on the deployment operator '
                         'allowlist, paged by --proposal-limit/--proposal-offset; proposal text appears only as '
                         'a bounded excerpt with trust. '
                         'attention.capability_index:the capability index in the agent attention shape '
                         '(state, summary, counts, actions, truncated, computed_at) plus items and next_offset; '
                         'counts (drifted, reported_only, unverified_stale, alias_pending, draft_pending, '
                         'malformed, total) always, items only for an actor on the deployment operator '
                         'allowlist, paged by --capability-limit/--capability-offset',
            'item_identity': 'items[].task is the native task ID; items[].contribution_id is the '
                             'contribution comment ID, not a Git commit or latest_comment_id',
            'item_move': 'items[].whose_move is you, reviewer, coordinator or unknown, relative to the '
                         'actor the queue is read for: the caller on --mine and an unfiltered scan, and '
                         'ACTOR on --owner ACTOR (kittrial-5bb.288). An open task assigned to that '
                         'actor with no checkpoint and no contribution by them is their move. '
                         'items[].next is one plain sentence saying the same in words, and '
                         'quotes the blocker or dependency entry of that actor\'s own checkpoint when '
                         'it records one (no person is inferred; the move stays theirs). '
                         'Items where the move is that actor\'s sort first; top-level your_move '
                         'carries their count for the filtered queue. Nothing is inferred from a title, a '
                         'comment or an actor name.',
            'item_select': 'items[].next_actor is the next-action actor as a ROLE (assignee, reviewer, '
                           'coordinator, operator, anyone, none, unknown) from the SAME decision that '
                           'gives items[].whose_move -- whose_move is the caller-relative answer, '
                           'next_actor the caller-neutral role of it, and next_actor is unknown wherever '
                           'whose_move cannot be told. It is deliberately separate from items[].owner '
                           '(the assignee) and is never a person, and it is never null: a malformed row '
                           'reads operator. items[].work_state is review_state, or '
                           'reconciliation-needed when the shared projection found recorded evidence that '
                           'must be reconciled first; items[].reconciliation_needed is true exactly for '
                           'those rows and items[].reconciliation_reasons name the mismatch (a lagging '
                           'lifecycle-scope commit or disagreeing integration facts) and clear nothing. '
                           'items[].claimable is the bounded claimability answer (open, unassigned, no '
                           'contribution, and not an epic, decision, gate or job by type or by the '
                           '`decision` label, nor a requirement record carrying the `requirement` or '
                           '`brd-section` label, nor a record anchor); `--claimable` lists only those '
                           'rows. items[].requirement_record says whether the row IS such a requirement '
                           'record: it stays visible, but is never claimable work (kittrial-5bb.277). '
                           'Advisory: claimability is not a reservation.',
            'item_fields': ['task', 'title', 'owner', 'status', 'review_state', 'whose_move', 'next',
                            'next_actor', 'work_state', 'reconciliation_needed', 'reconciliation_reasons',
                            'claimable', 'requirement_record', 'redelivered', 'open_review_items',
                            'open_review_items_total',
                            'contribution_id',
                            'commit', 'pending_review_items', 'pending_change_requests', 'open_items',
                            'blocking_items', 'checkpoint_at', 'newer_activity', 'checkpoint_wait',
                            'assignee_comment_pending',
                            'pending_handoff_requests',
                            'pending_handoff_total', 'pending_handoff_next_offset', 'lifecycle',
                            'lifecycle_scope', 'lifecycle_matches_contribution', 'error',
                            'deployed_delivery', 'deployed_delivery_is_current_contribution',
                            'workflow_state', 'integration', 'integration_disagreements',
                            'integration_warnings', 'review_request', 'review_requests',
                            'newer_activity_marker', 'newer_activity_fields',
                            'wait_newer_activity_marker',
                            'newer_activity_by_others', 'newer_activity_own',
                            'newer_activity_coverage', 'unresolved_directions', 'wake_summary',
                            'recommended', 'recommended_by', 'contribution_author'],
            'lanes': 'work lanes is the lanes board (kittrial-5bb.263, docs/LANE_BOARD_DESIGN.md): ONE '
                     'export plus the session registry, one row per lane keyed by the session\'s '
                     'registered name (a task with no lane reads as its assignee actor), bounded with '
                     'total/items/next_offset like this queue. Each holding row carries its held tasks '
                     '(id, title, review_state, whose_move, next_actor, work_state) and the declared '
                     'state/waiting_on/expect_by of the newest usable Kind: lane-state-v1 record with the '
                     'age of the checkpoint it names and the age of the lane\'s newest write anywhere; '
                     'inferred true marks a row whose state is not declared. Three flags are carried: '
                     'waiting_too_long (a waiting state older than --idle-minutes), expect_by_passed (a '
                     'declared expect_by in the past) and your_move_idle (the holder\'s own move with no '
                     'write for longer than the threshold). Lanes that hold nothing and wrote within 24 '
                     'hours are listed idle with the age of that write. --idle-minutes is an argument of '
                     'the read (default 15), not an installation setting. The contributor route shows a '
                     'caller only its own lane\'s row.',
        }
    elif action == 'review':
        payload['operations'] = ['read (review TASK)', 'rounds (review TASK --rounds)',
                                 'contribute', 'request-changes', 'respond', 'approve',
                                 'withdraw', 'request-review', 'resolve-item', 'decline-review',
                                 'recommend', 'attest', 'hold', 'release-hold']
        from run_evidence import REVIEW_FIELDS, STAMP
        payload['notes'] = [
            'Run evidence (kittrial-2lqz), beside optional_fields: ' + '; '.join(
                '%s takes %s' % (name, ', '.join(sorted(REVIEW_FIELDS[name] - {STAMP}))) for name in ('contribute', 'approve')) +
            '. run_evidence is {run_id, tested_sha, file_sha256} of a test-results-v1 file attached to the task; '
            'run_evidence_override is {record: OVERRIDE, reason}, for a listed operator, over SSH only.',
            'Contribution payloads use contribution = the contribution record comment_id, '
            'never a Git SHA and never latest_comment_id.',
            'A JSON file attachment is required for every operation except read and rounds.',
            'review carry TASK --bundle ABSOLUTE-PATH --base COMMIT --summary TEXT [--lane LANE] '
            '[--head COMMIT] [--repository URL] [--supersede-approved] is a command of client.py, not an '
            'operation: it writes the contribute payload for a delivered Git bundle (docs REVIEWS, '
            'structured contribution delivery).',
            'review TASK --rounds is a read-only, newest-first projection of the existing review '
            'chain. It shares the effective review-state projection with review TASK and never '
            'writes a record. Rounds and their items, attestations and holds are bounded; omission '
            'counts and coverage.proved make truncation or malformed history explicit.',
            'recommend records a reviewer\'s advice to approve the CURRENT contribution: '
            '{schema_version, operation, operation_id, task, contribution, commit, verdict: approve, '
            'summary, items}. It is never an approval, never changes whether approval is allowed, and '
            'takes no `previous`. Not for the contribution\'s author or the task\'s assignee; only while '
            'the contribution awaits review. The newest one by the same actor replaces their earlier one.',
            'A request-changes item may carry severity blocking or note (absent means blocking); '
            'only a blocking item holds up approval. Each pending/note item also carries the '
            'request-changes summary that asked for it.',
            'withdraw (author or coordinator, with reason) or request-review (naming a reviewer) '
            'is additive; older kits refuse the unknown operation rather than misreading it.',
            'Writing the new shapes (withdraw, request-review, resolve-item, decline-review, attest, '
            'hold, release-hold, an item severity, a request-changes summary) is refused unless this '
            'installation has review_workflow_writes on; readers here understand them either way. An '
            'operator turns it on with `admin.py review-writes on --actor OPERATOR`.',
            'attest records what a VERIFIER actually observed, kept separate from the declared '
            'delivery: {schema_version, operation, operation_id, task, previous, contribution, '
            'verdict: verified|failed|unknown, commit, base_commit, method, reason} plus optional '
            'sha256 and bytes. Only a listed verifier or a listed operator may attest, never the '
            'contribution\'s author, the task\'s assignee or their party. The operation itself reads '
            'no bundle, computes no hash and runs no git: on the host `admin.py attest-delivery` '
            'reads the bundle file, computes its SHA-256 and byte count, lists its heads and writes '
            'the record from what it found. A verified verdict is refused unless the observed commit '
            'is the declared delivered tip, the base is the declared base, and a bundle matches the '
            'declared SHA-256 with a positive byte count; an unreachable remote is recorded as '
            'unknown with its reason, never as a pass, and unknown does not hold.',
            'hold sets an explicit integration hold ({contribution, reason}) and release-hold '
            'clears exactly one open hold ({contribution, hold, reason}, hold = the hold record '
            'comment_id). Only a listed operator may set or release one; both are audited, and a '
            'hold survives retries and new revisions until it is explicitly released. An APPROVED '
            'contribution with an open hold (or a failed attestation) reads held, never '
            'awaiting-integration; a revision still awaiting review stays in the reviewers\' queue '
            'with the hold shown. attest, hold and release-hold are host-only: the web route '
            'refuses them.',
            'A text field over its limit is refused with the field, its length and the limit; for a '
            'review item or a resolution the error also names which one (its index and id). The limits '
            'are listed in `limits`.',
        ]
        import review_recommendations
        payload['limits'] = dict(review_workflow_limits(), **review_recommendations.help_limits())
        # kittrial-5bb.515: the fields each operation accepts beyond its required set. A writer that wants to
        # use one reads this first (the web service writes approval_basis only when it is listed for approve).
        import review_workflow
        payload['optional_fields'] = review_workflow.help_optional_fields()
        payload['rounds_limits'] = {
            'rounds / items per round': '20 / 50',
            'attestations / holds per round': '10 / 10',
            'rounds text / evidence pointer': '<= 200 / <= 240 characters',
        }
    elif action == 'handoff':
        payload['operations'] = ['transfer (from_actor/to_actor)', 'request', 'disposition']
        payload['notes'] = ['A JSON file attachment is required; payload.task must equal TASK.']
        import handoff
        payload['limits'] = handoff.help_limits()
    elif action in ('brief', 'history', 'checkpoint'):
        import briefing
        payload['limits'] = briefing.help_limits(action)
        payload['notes'] = briefing.help_notes(action)
    return payload

def review_workflow_limits():
    import review_workflow
    return review_workflow.help_limits()


def help_options(action):
    common = [
        {'flag': '--json', 'description': 'accepted for consistency; structured output is always JSON'},
        {'flag': '-h, --help', 'description': 'return this help as JSON on stdout with exit code 0'},
    ]
    if action == 'work':
        return [
            {'flag': '--mine', 'description': 'show only tasks owned by the requesting actor (malformed rows remain visible)'},
            {'flag': '--owner ACTOR', 'description': 'show only tasks owned by ACTOR (mutually exclusive with --mine; malformed rows remain visible)'},
            {'flag': '--state STATE', 'description': 'filter by the review state the row SHOWS: ' + ', '.join(WORK_STATES)
                                                      + ' (reconciliation-needed selects rows whose recorded evidence must '
                                                        'be reconciled, whatever review state they show). held means an '
                                                        'APPROVED contribution is held: an unapproved revision under a '
                                                        'hold still shows its own awaiting-review/changes-requested state, '
                                                        'with the hold shown on the row'},
            {'flag': '--claimable', 'description': 'bounded claimable-work view: open, unassigned, no contribution, '
                                                   'excluding epics, decisions, gates, jobs, tasks labelled decision, '
                                                   'requirement records (the requirement/brd-section labels) '
                                                   'and record anchors'},
            {'flag': '--limit N', 'description': 'page size %d..%d (default 20)' % (WORK_LIMIT_MIN, WORK_LIMIT_MAX)},
            {'flag': '--whole', 'description': 'one read of the queue from --offset, up to %d rows, with next_offset '
                                               'when more remain (instead of --limit; for a reader that needs the '
                                               'whole queue, such as the web service)' % WORK_WHOLE_MAX},
            {'flag': '--offset N', 'description': 'page offset >= %d (default 0)' % WORK_OFFSET_MIN},
            {'flag': '--handoff-limit N', 'description': 'pending handoff requests per task %d..%d (default 20)' % (WORK_LIMIT_MIN, WORK_LIMIT_MAX)},
            {'flag': '--handoff-offset N', 'description': 'pending handoff offset >= %d (default 0)' % WORK_OFFSET_MIN},
            {'flag': '--ref-limit N', 'description': 'reference attention items per page %d..%d (default 20)' % (WORK_LIMIT_MIN, WORK_LIMIT_MAX)},
            {'flag': '--ref-offset N', 'description': 'reference attention offset >= %d (default 0)' % WORK_OFFSET_MIN},
            {'flag': '--proposal-limit N', 'description': 'proposal queue items per page %d..%d (default 20)' % (WORK_LIMIT_MIN, WORK_LIMIT_MAX)},
            {'flag': '--proposal-offset N', 'description': 'proposal queue offset >= %d (default 0)' % WORK_OFFSET_MIN},
            {'flag': '--capability-limit N', 'description': 'capability attention items per page %d..%d (default 20)' % (WORK_LIMIT_MIN, WORK_LIMIT_MAX)},
            {'flag': '--capability-offset N', 'description': 'capability attention offset >= %d (default 0)' % WORK_OFFSET_MIN},
            {'flag': '--attention', 'description': 'include the caller’s current overdue and verdict-triage items'},
            *common,
        ]
    if action == 'owed':
        return [
            {'flag': '--actor ME', 'description': 'the caller actor (another actor is refused)'},
            {'flag': '--limit N', 'description': 'page size 1..100 (default 50)'},
            *common,
        ]
    if action == 'review':
        return [
            {'flag': 'TASK', 'description': 'task to read, or the task a payload applies to'},
            {'flag': '--rounds', 'description': 'read up to 20 newest review rounds, with at most 50 items, 10 attestations and 10 holds per round; read-only'},
            {'flag': '--file payload.json', 'description': 'transport a contribution/review payload as text'},
            *common,
        ]
    if action == 'handoff':
        return [
            {'flag': 'TASK', 'description': 'task to hand off or disposition'},
            {'flag': '--file payload.json', 'description': 'transport a handoff payload as text'},
            *common,
        ]
    if action == 'brief':
        return [
            {'flag': 'TASK', 'description': 'task to brief'},
            {'flag': '--items-offset N', 'description': 'unresolved-item page offset >= 0 (default 0)'},
            {'flag': '--items-limit N', 'description': 'unresolved items per page 1..10 (default 5)'},
            {'flag': '--full', 'description': 'add a bounded full_context block (title, owner, intent, acceptance, position, next action) with the characters the compact read clipped per field and the characters the block cap removed'},
            *common,
        ]
    if action == 'history':
        return [
            {'flag': 'TASK', 'description': 'task whose snapshot-bound history is paged'},
            {'flag': '--limit N', 'description': 'oldest-first entries per page 1..20 (default 5)'},
            {'flag': '--recent N / --last N', 'description': 'page the same snapshot newest-first; N 1..20 is the page size for that direction (the same option under two spellings); an empty selection answers total_entries 0'},
            {'flag': '--since TIME', 'description': 'only entries at or after this timezone-aware instant (inclusive)'},
            {'flag': '--since-checkpoint', 'description': 'only entries after the NEWEST VALID CHECKPOINT, BY ANYONE (the activity it did not incorporate); the answer names its author, time, coverage and unverified count'},
            {'flag': '--since-my-checkpoint', 'description': 'the same read based on this actor\'s own newest valid checkpoint'},
            {'flag': '--kind comment|event', 'description': 'only entries of this kind'},
            {'flag': '--cursor TOKEN', 'description': 'continue the exact snapshot page, direction, kind and checkpoint boundary'},
            {'flag': '--body-budget N', 'description': 'encoded body bytes per page 256..8000 (default 4000)'},
            *common,
        ]
    if action == 'checkpoint':
        return [
            {'flag': 'TASK', 'description': 'task the checkpoints belong to'},
            {'flag': '--file checkpoint.json', 'description': 'transport the checkpoint payload as text'},
            {'flag': '--provenance', 'description': 'read the current bounded provenance and activity cursor without writing; with --latest, return the record\'s retained digest map instead of counts'},
            {'flag': '--latest', 'description': 'read only the newest valid checkpoint record (identity, commit, branch, text, items, coverage and provenance COUNTS)'},
            {'flag': '--directions', 'description': 'read full digests for outstanding directions, including outside the stored windows'},
            {'flag': '--offset N / --limit N', 'description': '--directions page: offset >= 0, limit 1..100 (default 50)'},
            {'flag': '--verify', 'description': 'classify current entries using newest retained evidence in linked checkpoint order without writing'},
            {'flag': '--json', 'description': 'accepted in any position; the saved checkpoint is always returned as JSON'},
            {'flag': '-h, --help', 'description': 'return this help as JSON on stdout with exit code 0'},
        ]
    if action == 'waiting':
        return [
            {'flag': '--on-me', 'description': 'show the waits addressed to you exactly (your actor, a reviewer name on a pending request, or a live role you hold) (plus silent lanes if you coordinate or own them); --role or --all for the broader authority view'},
            {'flag': '--all', 'description': 'show all open waits and silent lanes in scope (oldest first)'},
            {'flag': '--role ROLE', 'description': 'filter waits by waited-on role or actor id'},
            {'flag': '--silent-hours N', 'description': 'silent-lane inactivity threshold in hours 1..168 (default 4)'},
            {'flag': '--metrics', 'description': 'compute read-time daily wait metrics (closed tasks included; off default reads)'},
            {'flag': '--days N', 'description': 'UTC days window for --metrics 1..90 (default 14)'},
            {'flag': '--limit N', 'description': 'waits per page 1..200 (default 50)'},
            {'flag': '--offset N', 'description': 'waits page offset >= 0 (default 0)'},
            {'flag': '--silent-limit N', 'description': 'silent lanes per page 1..200 (defaults to --limit)'},
            {'flag': '--silent-offset N', 'description': 'silent lanes page offset >= 0 (default 0)'},
            {'flag': '--stale-offset N', 'description': 'stale waits page offset >= 0 (default 0): a wait older than 14 days, or without a readable start, is listed under stale, oldest first, not in items'},
            {'flag': '--max-age N', 'description': 'list only waits at most N hours old (1..8760); older waits are dropped and counted in aged_out_count. Default: the waiting_max_age_hours config value, else no bound'},
            {'flag': '--request-id ID', 'description': 'idempotency key for waiting snooze retries (requires a principal-bound SSH key)'},
            *common,
        ]
    if action == 'scores':
        return [
            {'flag': '--days N|all', 'description': 'window in days 1..365 or all (default 30)'},
            {'flag': '--lane ACTOR', 'description': 'filter scores to one lane actor'},
            {'flag': '--model MODEL', 'description': 'filter scores to one model or model family'},
            {'flag': '--limit N', 'description': 'rows per page 1..100 (default 50)'},
            {'flag': '--offset N', 'description': 'page offset >= 0 (default 0)'},
            {'flag': 'assess TASK --file payload.json', 'description': 'record an independent claim check (Kind: score-assessment-v1); no office codes, client data, credentials or personal matters in any record'},
            {'flag': 'void TASK --file payload.json', 'description': 'append a void record for an assessment (Kind: score-assessment-void-v1)'},
            *common,
        ]
    return common

class Parser(argparse.ArgumentParser):
    def error(self,message):
        hint=next((text for flag,text in MISTAKEN_FLAGS.items() if flag in message),None)
        raise ValueError(message+('; hint: '+hint if hint else ''))

def approval_wait(state, task, actor, assignee, author, independent_approval=False,
                  owners=None, named_reviewer=False, move_text=None):
    """Caller-relative waiting text, using the same next move as the work queue."""
    if state != 'awaiting-review' or not author:
        return None
    from review_workflow import same_party
    if independent_approval and actor and (
            same_party(actor,author,owners) or (assignee and same_party(actor,assignee,owners))):
        return APPROVAL_WAIT
    if move_text is not None:
        return move_text
    return review_move(state,task,bool(actor) and actor==assignee,named_reviewer)[1]


def workflow(issue,scopes=None,operators=None,reverts=None,journal=None,invalid_reverts=None,
             actor=None,independent_approval=False,owners=None,followon=None,
             provenance_writes=True):
    from review_state import project as reviewed
    result=reviewed(issue,scopes,operators,reverts,journal,invalid_reverts)
    # Additive (kittrial-5bb.115): the standing reviewer recommendations for the current
    # contribution. They sit beside the review chain and change nothing in it; every
    # reader (review, brief, work) gets them from this one place.
    from review_recommendations import block as recommendations
    result.update(recommendations(issue,result,journal=journal))
    if journal is not None and isinstance(result.get('contribution'),dict) and result['contribution'].get('comment_id'):
        from pathlib import Path
        import review_standards
        jpath=Path(journal)
        std_store=review_standards.HostStandardsStore(jpath,jpath.name,shared_loader=review_standards.host_shared_loader_for(jpath))
        if std_store.inspect_register_raw()[0]!='none':
            cid=str(result['contribution']['comment_id'])
            ccommit=result['contribution'].get('commit')
            so=review_standards.read_signoff_for_contribution(
                std_store,cid,expected_commit=ccommit,
                approve_operation_id=review_standards.find_approve_operation_id(issue,cid),
                issue=issue)
            if so is not None:
                result['sign_off']=so
    from review_workflow import author_key
    named=bool(actor) and any(author_key(r.get('reviewer'))==author_key(actor)
                             for r in result.get('pending_review_requests') or [])
    result['approval_requires_other_party']=bool(independent_approval)
    result['waiting_for_approval']=approval_wait(result.get('review_state'),issue.get('id'),actor,
        issue.get('assignee'),(result.get('contribution') or {}).get('author'),
        independent_approval,owners,named)
    # The coordinator's recorded hand-back (kittrial-5bb.343). ONE applicability
    # function decides it, from the same projection and the task's lifecycle
    # evidence; the block is additive and an applying one makes the shared
    # next_actor the assignee's. A caller that already evaluated a whole page
    # passes ``followon`` so the host journal is not re-read per task.
    if followon is None and journal is not None:
        import followon as followon_records
        followon=followon_records.evaluate(issue,result,scopes or [],project=journal)
    if isinstance(followon,dict) and followon.get('block') is not None:
        result['followon']=followon['block']
        if followon.get('applies'):
            result['next_actor']='assignee'
    return result


def _read_request_journal(request_dir):
    """Validate the handoff request journal once: (pending records, malformed-file errors)."""
    journal_requests = []
    journal_errors = []
    if request_dir and request_dir.is_dir():
        request_files = sorted(request_dir.glob('*.json'))
        if len(request_files) > 1000:
            raise ValueError('Handoff request journal exceeds bounded queue coverage')
        for request_file in request_files:
            try:
                from handoff import read_journal_json, validate_request_record
                request = read_journal_json(request_file)
                validate_request_record(request)
                journal_requests.append(request)
            except (OSError, json.JSONDecodeError, ValueError, TypeError) as exc:
                journal_errors.append({'path': request_file.name, 'error': str(exc)[:300]})
    return journal_requests, journal_errors


def attention_queue(rows, actor, args, *, claiming_state, owner, subject, operators=None, journal=None,
                    provenance_writes=True, comment_authority=None, owners=None, authority_state=None,
                    project_id=None, request_dir=None, bound=None):
    """The Agents page's light projection over rows the caller already holds (kittrial-5bb.596 r3 F2).

    The same review/claimability/checkpoint facts the full queue projects, but only the fields the
    agents page's attention reads. Every active row is considered and sorted in the queue's own
    ``(whose_move, review state, task)`` order, then only the displayed page builds the heavier
    checkpoint fields; a page with rows past its bound reports the true ``total`` and ``next_offset``
    so a truncated read is never reported complete and never writes a partial index (r4, M1). The
    full ``work`` read is unchanged (it calls :func:`queue`).
    """
    a = args
    from lifecycle import events_by_dimension, integration_evidence
    page_events = events_by_dimension(rows)
    evidence = {r['id']: r['scopes'] for r in integration_evidence(rows, events=page_events)}
    from review_state import reverts_by_task, OPEN_ITEMS_MAX, open_review_items
    revert_map, revert_problems = reverts_by_task(rows, operators, journal)
    from reserved_comments import is_record_anchor
    from coordination import is_merge_slot
    from briefing import (checkpoint_state, newer_comment_by_other, assignee_comment_pending,
                          checkpoint_snapshot, checkpoint_queue_fields, comment_author_allowed, snapshot_index)
    authority = comment_authority or (lambda author: comment_author_allowed(author, operators, owners))
    journal_name = journal.name if journal is not None else (project_id or '')
    dep_index = dependency_index(rows)
    task_rows = {row['id']: row for row in rows if isinstance(row, dict) and row.get('id')}
    snap_index = snapshot_index(rows)
    _journal_requests, journal_errors = _read_request_journal(request_dir)
    page_size = WORK_WHOLE_MAX if a.whole else a.limit
    items = []
    checkpoint_states = {}
    attention_snapshots = {}
    attention_selections = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        if row.get('malformed'):
            rid = row.get('id')
            if not rid:
                continue
            if record_json.selected(row, ['gt:slot'], ['event', 'gate']) or is_record_anchor(row):
                continue
            if a.state and a.state != 'error':
                continue
            items.append({'task': rid, 'title': str(row.get('title', ''))[:200], 'owner': None,
                          'status': 'unknown', 'review_state': 'error', 'claimable': False,
                          'contribution_id': None, 'commit': None, 'pending_review_items': 0,
                          'open_items': None, 'blocking_items': None, 'checkpoint_at': None,
                          'newer_activity': None, 'pending_change_requests': [], 'assignee_comment_pending': False,
                          'redelivered': False, 'open_review_items': [], 'open_review_items_total': 0,
                          'pending_review_requests': [], 'recommended_by': [], 'contribution_author': None,
                          'all_assignment_notices': [], 'assignment_notices': {}, 'whose_move': 'unknown'})
            continue
        if row.get('issue_type') in ('event', 'gate') or is_merge_slot(row):
            continue
        if is_record_anchor(row):
            continue
        if not row.get('id'):
            continue
        task_reverts = revert_map.get(row['id'], [])
        task_scopes = evidence.get(row['id'])
        try:
            review = workflow(row, task_scopes, operators=operators, reverts=task_reverts, journal=journal,
                              invalid_reverts=revert_problems.get(row['id']), followon={},
                              provenance_writes=provenance_writes)
            state = review['review_state']
        except ValueError:
            review = {}
            state = 'error'
        select_state = state
        if journal_errors:
            state = 'error'
            review = dict(review, work_state='error', next_actor='operator',
                          reconciliation_needed=False, reconciliation_reasons=[])
        if state == 'error' and not review.get('next_actor'):
            review = dict(review, work_state='error', next_actor='operator',
                          reconciliation_needed=False, reconciliation_reasons=[])
        closed_open_item = bool(review.get('pending_requests'))
        if not active_work(row.get('status'), select_state, closed_open_item):
            continue
        if a.state:
            if a.state == RECONCILIATION_STATE:
                if not review.get('reconciliation_needed'):
                    continue
            elif a.state == 'error':
                if select_state != 'error' and state != 'error':
                    continue
            elif a.state != select_state:
                continue
        contribution = review.get('contribution') or {}
        pending_requests = review.get('pending_requests', [])
        pending_items = len(pending_requests)
        pending_change_requests = []
        for pending in pending_requests:
            if pending.get('request') not in pending_change_requests:
                pending_change_requests.append(pending.get('request'))
        contribution_id = contribution.get('comment_id')
        redelivered = is_redelivery(contribution_id, pending_requests)
        review_items_open = open_review_items(pending_requests)
        row_open_deps = open_dependency_ids(row, rows, index=dep_index)
        row_claimable = claimable(row.get('issue_type'), row.get('status'), row.get('assignee'),
                                  contribution_id, state, record_anchor=is_record_anchor(row),
                                  labels=row.get('labels'), open_dependencies=row_open_deps,
                                  claiming=claiming_state['claiming'])
        checkpoint_at = None
        newer_activity = None
        try:
            checkpoint_data = checkpoint_state(row, normalize=False)
            checkpoint_states[row['id']] = checkpoint_data
            latest_checkpoint = checkpoint_data['current']
            open_items = len(latest_checkpoint[0]['open_items']) if latest_checkpoint else 0
            blocking_items = sum(item['kind'] in ('blocker', 'dependency')
                                 for item in latest_checkpoint[0]['open_items']) if latest_checkpoint else 0
            if latest_checkpoint:
                checkpoint_at = latest_checkpoint[1].get('created_at')
                newer_activity = newer_comment_by_other(row, latest_checkpoint[1])
        except (ValueError, TypeError, KeyError, StopIteration):
            checkpoint_data = None
            open_items = None
            blocking_items = None
        full = None
        try:
            full = checkpoint_snapshot(rows, row, checkpoint_data or checkpoint_state(row, normalize=False),
                                       index=snap_index)
            attention_snapshots[row['id']] = full
        except (ValueError, TypeError, KeyError, StopIteration):
            full = None
        comment_pending = (assignee_comment_pending(row, checkpoint_data, review.get('last_response'), full=full,
                                                    selection_cache=attention_selections, authority=authority,
                                                    comment_caller=None)
                           if state != 'error' else False)
        review_requests = [{'request': r.get('request'), 'reviewer': r.get('reviewer'),
                            'contribution': r.get('contribution'), 'summary': r.get('summary'),
                            'author': r.get('author'), 'timestamp': r.get('timestamp')}
                           for r in (review.get('pending_review_requests') or [])
                           if subject is not None and author_key(r.get('reviewer')) == author_key(subject)]
        review_request = bool(review_requests) and not (subject and actor_holds(row.get('assignee'), subject))
        move, _move_text, _role = move_decision(
            state, row['id'], bool(subject) and actor_holds(row.get('assignee'), subject),
            named_reviewer=review_request, pending_items=pending_items, redelivered=redelivered,
            assignee=row.get('assignee'), closed=row.get('status') == 'closed', claimable=row_claimable,
            followon=None, checkpoint_available=provenance_writes, comment_pending=comment_pending,
            open_items=review_items_open, plan_wait=None, coordinate=False)
        if journal is not None:
            from task_assignment import notices as assignment_notices
            all_notices = assignment_notices(row, journal_name, None, limit=5)
            all_items = all_notices['items']
        else:
            all_items = []
        item = {
            'task': row['id'], 'title': str(row.get('title', ''))[:200], 'owner': row.get('assignee'),
            'status': row.get('status'), 'review_state': state, 'claimable': row_claimable,
            'contribution_id': contribution_id, 'commit': contribution.get('commit'),
            'pending_review_items': pending_items,
            'open_items': open_items, 'blocking_items': blocking_items,
            'checkpoint_at': checkpoint_at, 'newer_activity': newer_activity,
            'pending_change_requests': pending_change_requests[:PENDING_REQUEST_IDS_MAX],
            'assignee_comment_pending': comment_pending, 'redelivered': redelivered,
            'open_review_items': [{'request': i['request'], 'item': i['item']} for i in review_items_open[:OPEN_ITEMS_MAX]],
            'open_review_items_total': len(review_items_open),
            'pending_review_requests': [{'request': r.get('request'), 'reviewer': r.get('reviewer'),
                                         'contribution': r.get('contribution'), 'summary': r.get('summary'),
                                         'author': r.get('author'), 'timestamp': r.get('timestamp')}
                                        for r in (review.get('pending_review_requests') or [])[:20]],
            'recommended_by': [entry['author'] for entry in review.get('recommendations') or []],
            'contribution_author': (review.get('contribution') or {}).get('author'),
            'all_assignment_notices': all_items,
            'assignment_notices': {},
            'whose_move': move,
        }
        items.append(item)
    priority = {'changes-requested': 0, 'error': 1, 'awaiting-review': 2, 'legacy-review-ready': 2,
                'awaiting-integration': 3, 'held': 3}
    items.sort(key=lambda r: (0 if r['whose_move'] == 'you' else 1, priority.get(r['review_state'], 4), r['task']))
    page_items = items[a.offset:a.offset + page_size]
    for item in page_items:
        task = item['task']
        row = task_rows.get(task, {})
        fields = checkpoint_queue_fields(rows, row, checkpoint_states.get(task), provenance_writes=provenance_writes,
                                         full=attention_snapshots.get(task), selection_cache=attention_selections,
                                         index=snap_index)
        item.update(fields)
    return {'owner': owner, 'total': len(items), 'items': page_items,
            'next_offset': a.offset + page_size if a.offset + page_size < len(items) else None,
            'coverage': 'Fresh current view; light agents-page projection (kittrial-5bb.596 r3 F2).'}

def queue(rows,actor,args,request_dir=None, operators=None, reverts=None, scopes=None, journal=None,
          reference_attention=False, verifiers=None,independent_approval=False,owners=None,provenance_writes=True,
          identity_names=None,comment_authority=None,comment_caller=None,authority_state=None,now=None,
          attention_service=False, project_id=None, attention_bound=None):
    """One page of the work queue.

    ``reverts`` and ``scopes`` are PER TASK: each is a mapping of task id to that
    task's validated host-issued revert records / lifecycle integration scopes.
    ``None`` (the normal case) means the page resolves each task itself, once:
    ``scopes`` comes from the lifecycle evidence and ``reverts`` from
    ``review_state.reverts_by_task``, which reads the host
    ``.integration-reverts/`` journal under ``journal`` a single time for the whole
    page (kittrial-5bb.52 P3: the arguments used to be applied to every row and
    the per-task revert scan was O(rows) and repeated per row).

    ``reference_attention`` adds the project-level ``attention.reference_review``
    block (.41 7.1) for the `work` command; the HTTP queue and render do not ask for
    it (My work is a later slice).
    """
    if help_requested(args):return help_payload('work')
    parser=Parser(add_help=False)
    group=parser.add_mutually_exclusive_group();group.add_argument('--mine',action='store_true');group.add_argument('--owner')
    parser.add_argument('--state',choices=WORK_STATES)
    parser.add_argument('--claimable',action='store_true')
    # kittrial-5bb.592 r4 (codexrev S1): --limit and --whole exclude each other through argparse itself, so an
    # abbreviation argparse accepts ('--lim') is refused as the full spelling is.
    page=parser.add_mutually_exclusive_group()
    page.add_argument('--limit',type=int,default=20);page.add_argument('--whole',action='store_true')
    parser.add_argument('--offset',type=int,default=0)
    parser.add_argument('--handoff-limit',type=int,default=20);parser.add_argument('--handoff-offset',type=int,default=0)
    parser.add_argument('--ref-limit',type=int,default=20);parser.add_argument('--ref-offset',type=int,default=0)
    parser.add_argument('--proposal-limit',type=int,default=20);parser.add_argument('--proposal-offset',type=int,default=0)
    parser.add_argument('--capability-limit',type=int,default=20);parser.add_argument('--capability-offset',type=int,default=0)
    parser.add_argument('--attention',action='store_true')
    parser.add_argument('--wake-candidates',action='store_true', help=argparse.SUPPRESS)
    parser.add_argument('--json',action='store_true')  # output is always JSON; accepted for consistency
    a=parser.parse_args(args)
    if a.wake_candidates and not attention_service:
        raise ValueError('The private wake-candidates read requires the coordination service')
    # The per-project claiming setting (kittrial-5bb.352). Read FRESH from the project
    # directory on every queue read: it lives outside the tracker, so the tracker read
    # cache (keyed on the dolt commit) would never see a setting change. No project
    # directory means the default, today's `open`.
    claiming_state={'claiming':'open','set_by':None,'set_at':None,'set_via':None,
                    'previous':None,'history':[]}
    if journal is not None:
        from claiming import read as read_claiming
        claiming_state=read_claiming(journal)
    claiming_mode=claiming_state['claiming']
    from lifecycle_voids import Snapshot, snapshot
    if journal is not None and not isinstance(rows,Snapshot):
        rows=snapshot(rows,journal)
    if a.whole:
        page_size=WORK_WHOLE_MAX
    else:
        page_size=a.limit
    if not WORK_LIMIT_MIN<=a.limit<=WORK_LIMIT_MAX or a.offset<WORK_OFFSET_MIN or not WORK_LIMIT_MIN<=a.handoff_limit<=WORK_LIMIT_MAX or a.handoff_offset<WORK_OFFSET_MIN:
        raise ValueError('Invalid work page: --limit and --handoff-limit must be %d..%d; '
                         '--offset and --handoff-offset must be >= %d' % (WORK_LIMIT_MIN,WORK_LIMIT_MAX,WORK_OFFSET_MIN))
    if not WORK_LIMIT_MIN<=a.proposal_limit<=WORK_LIMIT_MAX or a.proposal_offset<WORK_OFFSET_MIN:
        raise ValueError('Invalid work page: --proposal-limit must be %d..%d and --proposal-offset >= %d'
                         % (WORK_LIMIT_MIN,WORK_LIMIT_MAX,WORK_OFFSET_MIN))
    if not WORK_LIMIT_MIN<=a.capability_limit<=WORK_LIMIT_MAX or a.capability_offset<WORK_OFFSET_MIN:
        raise ValueError('Invalid work page: --capability-limit must be %d..%d and --capability-offset >= %d'
                         % (WORK_LIMIT_MIN,WORK_LIMIT_MAX,WORK_OFFSET_MIN))
    if not WORK_LIMIT_MIN<=a.ref_limit<=WORK_LIMIT_MAX or a.ref_offset<WORK_OFFSET_MIN:
        raise ValueError('Invalid work page: --ref-limit must be %d..%d and --ref-offset >= %d'
                         % (WORK_LIMIT_MIN,WORK_LIMIT_MAX,WORK_OFFSET_MIN))
    if reverts is not None and not isinstance(reverts,dict):
        raise ValueError('reverts must be a mapping of task id to that task\'s validated revert records')
    if scopes is not None and not isinstance(scopes,dict):
        raise ValueError('scopes must be a mapping of task id to that task\'s integration scopes')
    owner=actor if a.mine else a.owner
    # kittrial-5bb.288: the move is the QUEUE's, not the connection's. `--owner ACTOR`
    # is ACTOR's queue, so an open task assigned to ACTOR on which ACTOR never posted
    # reads `whose_move` 'you' and counts in `your_move`; `--mine` answers for the
    # caller; an unfiltered scan keeps the caller-relative answer and `next_actor`.
    subject=move_subject(actor,owner)
    if attention_bound is not None:
        return attention_queue(rows, actor, a, claiming_state=claiming_state, owner=owner, subject=subject,
                               operators=operators, journal=journal, provenance_writes=provenance_writes,
                               comment_authority=comment_authority, owners=owners,
                               authority_state=authority_state, project_id=project_id, request_dir=request_dir,
                               bound=attention_bound)
    journal_requests,journal_errors=_read_request_journal(request_dir)
    # kittrial-5bb.339: the classified-events walk is computed ONCE for the whole
    # page and shared by every lifecycle reader (it was paid four times per read on
    # jjbp: 2.1 s of the 4.5 s join).
    page_events=events_by_dimension(rows)
    facts={r['id']:r for r in project_facts(rows,events=page_events)}
    evidence={r['id']:r['scopes'] for r in integration_evidence(rows,events=page_events)}
    items=[]
    checkpoint_states={}
    attention_snapshots={}
    attention_selections={}
    from waits import (_AuthorityResolver, _http_project_role_members, _task_episodes_and_waits, load_frozen_ledger,
                       project_event_times, project_terminal_statuses)
    project = project_id or (journal.name if journal is not None else '')
    authority = _AuthorityResolver(project, operators, owners, authority_state)
    coordinators = project_coordinators(authority, authority_state, project)
    coordinator = next(iter(coordinators)) if len(coordinators) == 1 else None
    coordinator_allowed = comment_authority or (lambda who: authority.matches(who, 'coordinator'))
    now = now if now is not None else datetime.now(timezone.utc)
    wait_ledger = None
    # kittrial-5bb.644 r5: the waiting read's G1 terminal statuses and G2 event times, on this path too.
    wait_terminal_statuses = project_terminal_statuses(journal)
    wait_event_times = None
    deadlines = []
    candidates = []
    wake_complete = True
    from review_state import is_integration_warning, reverts_by_task
    if reverts is None:
        revert_map,revert_problems=reverts_by_task(rows,operators,journal)
    else:
        revert_map,revert_problems=reverts,{}
    # The host follow-on journal (kittrial-5bb.343) is read ONCE for the whole page,
    # exactly like the revert journal, and separately from the export rows: the
    # journal lives outside the tracker, so a journal write does not move the export
    # and this read is never served from a cache keyed on it.
    import followon as followon_records
    followon_host=followon_records.host_journal(journal) if journal is not None else ({},[])
    from reserved_comments import is_record_anchor
    from review_workflow import author_key
    from coordination import is_merge_slot
    # Index the final lifecycle snapshot once for both attention and the
    # displayed checkpoint fields, including unassigned tasks.
    from briefing import snapshot_index
    snap_index = snapshot_index(rows)
    dep_index=dependency_index(rows)
    malformed_named=[]
    unparseable_count=0
    for row in rows:
        if not isinstance(row,dict):
            unparseable_count+=1
            continue
        if row.get('malformed'):
            rid=row.get('id')
            if rid:
                if rid not in malformed_named:malformed_named.append(rid)
            else:
                unparseable_count+=1
                continue
            if record_json.selected(row, ['gt:slot'], ['event','gate']):continue
            if is_record_anchor(row):continue
            if a.state and a.state!='error':continue
            items.append({'open_items':None,'checkpoint_at':None,'newer_activity':None,
                          'pending_change_requests':[],
                          'task':rid,'title':str(row.get('title',''))[:200],'owner':None,
                          'status':'unknown','review_state':'error',
                          'contribution_id':None,'commit':None,'pending_review_items':0,
                          'pending_handoff_requests':[],
                          'pending_handoff_total':0,
                          'pending_handoff_next_offset':None,
                          'lifecycle':{},'lifecycle_scope':{},
                          'lifecycle_matches_contribution':None,
                          'deployed_delivery':None,
                          'deployed_delivery_is_current_contribution':None,
                          'deployed_live':'unknown',
                          'integration':None,'workflow_state':None,'error':row.get('error') or 'Malformed issue row',
                          'review_request':False,'review_requests':[],
                          'recommended':False,'recommended_by':[],
                          'integration_disagreements':[],'integration_warnings':[],
                          'newer_activity_marker':None,'newer_activity_fields':None,
                          'wait_newer_activity_marker':None,
                          'newer_activity_by_others':None,'newer_activity_own':None,
                          'newer_activity_coverage':None,'unresolved_directions':None,
                          'wake_summary':None,
                          'waiting_for_approval':None,
                          'approval_requires_other_party':bool(independent_approval),
                          # A malformed row shows no validated review state, so whose move it
                          # is stays unknown rather than guessed (kittrial-5bb.249).
                          'whose_move':'unknown','next':UNKNOWN_MOVE_TEXT,
                          # A malformed row is never claimable and carries no next-action actor
                          # beyond the operator who must repair it (kittrial-5bb.6).
                          'claimable':False,'requirement_record':False,'work_state':'error','next_actor':'operator',
                          # A malformed row has no validated contribution, so it is never
                          # a redelivery (kittrial-5bb.264 item 2).
                          'redelivered':False,'open_review_items':[],'open_review_items_total':0,
                          'reconciliation_needed':False,'reconciliation_reasons':[]})
            continue
        # The merge slot is an internal record (kittrial-5bb.113): on real bd it is a
        # row of type task, so the type alone never excluded it.
        if row.get('issue_type') in ('event','gate') or is_merge_slot(row):continue
        # Record anchors (kittrial-5bb.64) are never work, whatever their status.
        if is_record_anchor(row):continue
        if not row.get('id'):
            unparseable_count+=1
            continue
        task_reverts=revert_map.get(row['id'],[])
        task_scopes=evidence.get(row['id']) if scopes is None else scopes.get(row['id'])
        try:review=workflow(row,task_scopes,operators=operators,reverts=task_reverts,journal=journal,
                            invalid_reverts=revert_problems.get(row['id']),followon={},
                            provenance_writes=provenance_writes);state=review['review_state'];error=None
        except ValueError as e:review={};state='error';error=str(e)[:300]
        # The ONE applicability decision for this task (kittrial-5bb.343), from the
        # review projection just made and the page's single fresh journal read. An
        # applying hand-back makes the move the assignee's in the same shared review
        # block the `review` read returns.
        task_followon=None
        if review and journal is not None:
            try:
                task_followon=followon_records.evaluate(row,review,task_scopes or [],host=followon_host)
            except (ValueError,TypeError,KeyError):
                task_followon=None
            if task_followon and task_followon.get('block') is not None:
                review=dict(review,followon=task_followon['block'])
                if task_followon.get('applies'):
                    review=dict(review,next_actor='assignee')
        # The state main decided the closed-row rule and `--state` on: the validated state
        # BEFORE the journal override (kittrial-5bb.6 review item 1). The override changes
        # what the row SHOWS; it never moves the row into another queue, and it never
        # exempts a closed row from the closed-row rule.
        select_state=state
        if journal_errors:
            # A malformed handoff journal makes THIS row's review state an error, and the
            # row's other facts must say the same thing (kittrial-5bb.6 review item 3a):
            # the override happens before the selection facts are derived, so
            # work_state/next_actor never disagree with the state the row shows.
            state='error';error='Malformed handoff journal: '+json.dumps(journal_errors[:10],sort_keys=True)
            review=dict(review,work_state='error',next_actor='operator',
                        reconciliation_needed=False,reconciliation_reasons=[])
            # An error row does not claim a hand-back's move (kittrial-5bb.343):
            # the malformed journal makes the whole row an operator's to repair.
            task_followon=None
            review.pop('followon',None)
        if state=='error' and not review.get('next_actor'):
            # A malformed contribution-review chain (the ValueError above) reads error
            # too, and error is an operator's to repair: next_actor is never null
            # (kittrial-5bb.6 review item 2).
            review=dict(review,work_state='error',next_actor='operator',
                        reconciliation_needed=False,reconciliation_reasons=[])
        # The filterable selection state (kittrial-5bb.6): `reconciliation-needed` when the
        # shared projection found recorded evidence that must be reconciled, else the
        # effective review state. `review_state` itself is unchanged.
        work_state=review.get('work_state',state)
        from task_assignment import notices as assignment_notices
        notices=assignment_notices(row,journal.name if journal is not None else '',actor)
        coordinator_candidate = False
        if owner is not None and not actor_holds(row.get('assignee'), owner):

            # A first-class review request (kittrial-5bb.94 item 4) puts the task in
            # the NAMED reviewer's queue even though they are not its assignee.
            named=[request for request in (review.get('pending_review_requests') or [])
                   if author_key(request.get('reviewer'))==author_key(owner)]
            if not named and not (a.mine and notices['total']):
                if a.mine and (state == 'none' or a.attention) and coordinator_allowed(owner):
                    coordinator_candidate = True
                else:
                    continue
        # The named review requests OF THE SUBJECT: on `--mine` the caller's own, and on
        # `--owner ACTOR` ACTOR's (the queue that read answers for; kittrial-5bb.288), so a
        # row that is in the queue only because they were named says so and their move is
        # named (kittrial-5bb.94 item 4).
        review_requests=[{'request':request.get('request'),'reviewer':request.get('reviewer'),
                          'contribution':request.get('contribution'),'summary':request.get('summary'),
                          'author':request.get('author'),'timestamp':request.get('timestamp')}
                         for request in (review.get('pending_review_requests') or [])
                         if subject is not None and author_key(request.get('reviewer'))==author_key(subject)]
        review_request=bool(review_requests) and not (subject and actor_holds(row.get('assignee'), subject))
        # The integration overlay's warnings (kittrial-5bb.52): the owner decision
        # keeps any-pass-wins, and a host-issued revert is always surfaced, so both
        # the disagreement and the revert warning travel with the row.
        disagreements=review.get('integration_disagreements') or []
        integration_warnings=[w for w in review.get('warnings') or [] if is_integration_warning(w)]
        fact=facts.get(row['id'],{}).get('facts',{})
        # Closing a task clears review and integration queue entries (kittrial-5bb.210;
        # awaiting-review already did so under kittrial-5bb.94
        # item 1): the record stays in history and `review TASK` still reports it,
        # but a closed task is no longer offered to a reviewer. Outstanding
        # requested changes and a malformed
        # history stay visible: closure is not acceptance, and a broken chain must
        # still be surfaced. A WITHDRAWN (or superseded) contribution with a
        # blocking item still open stays visible for the same reason as
        # changes-requested: the item is actionable work although the revision is
        # final (kittrial-5bb.110 item 4).
        closed_open_item = bool(review.get('pending_requests'))
        if not active_work(row.get('status'), select_state, closed_open_item):
            continue
        if a.state:
            # `--state` keeps its meaning on main for every value that existed there: it
            # filters on the state main computed BEFORE the journal override, so a row the
            # journal turned into a shown error is still found under the state main showed
            # (kittrial-5bb.6 review item 1). Two additive cases: `error` additionally finds
            # the overridden rows, and `reconciliation-needed` selects the rows whose
            # recorded evidence must be reconciled.
            if a.state==RECONCILIATION_STATE:
                if not review.get('reconciliation_needed'):continue
            elif a.state=='error':
                if select_state!='error' and state!='error':continue
            elif a.state!=select_state:continue
        contribution=review.get('contribution') or {}
        scope=facts.get(row['id'],{}).get('scope') or {}
        # Name the delivery a passed deployed fact belongs to, and whether it is
        # the task's current contribution (a release can ship a superseded
        # revision). Additive fields (kittrial-5bb.95). A superseded release reads
        # deployed=unknown, so the delivery is None and `deployed_live` says why
        # (kittrial-5bb.107 rev2 item 2).
        deployed_scope=scope if (fact.get('deployed') or {}).get('value')=='passed' else None
        # The four values stay PLAIN STRINGS clipped to 160 characters, the shape the
        # field shipped with a version ago (rev2 item 6.1), so an oversized release_id
        # still cannot pass through unclipped.
        from briefing import clip
        deployed_delivery=None if deployed_scope is None else {key:str(deployed_scope.get(key) or '')[:160] for key in ('release_id','environment','source_commit','integration_commit')}
        deployed_current=None if (deployed_scope is None or not contribution.get('commit')) else deployed_scope.get('source_commit','').lower()==contribution['commit'].lower()
        deployed_live=facts.get(row['id'],{}).get('live','unknown')
        handoff_requests=[{'request_id':request['request_id'],'from_actor':request['from_actor'],
                           'to_actor':request['to_actor'],'requester':request['requester'],
                           'reason':request['reason']}
                          for request in journal_requests
                          if request.get('task')==row['id'] and request.get('status')=='pending']
        handoff_total=len(handoff_requests)
        handoff_requests=handoff_requests[a.handoff_offset:a.handoff_offset+a.handoff_limit]
        # (The malformed handoff journal was turned into this row's error state BEFORE the
        # selection facts above, so review_state, work_state and next_actor cannot disagree
        # -- kittrial-5bb.6 review item 3a. The closed-row rule and `--state` were decided
        # on `select_state`, the state before that override, exactly as main does -- item 1.)
        # Additive (kittrial-5bb.114): what an agent's attention read needs from this one
        # read. `open_items` is the number of open items in the task's latest valid
        # checkpoint (0 with none, None when its checkpoint history cannot be read);
        # `checkpoint_at` is when that checkpoint was written; `newer_activity` says
        # whether a comment from another native actor was written after it, so a blocked
        # task with nothing new can be left alone; `pending_change_requests` names the
        # request-changes records still unresolved.
        checkpoint_at=None;newer_activity=None
        try:
            from briefing import checkpoint_state, newer_comment_by_other
            checkpoint_states[row['id']]=checkpoint_state(row,normalize=False)
            latest_checkpoint=checkpoint_states[row['id']]['current']
            open_items=len(latest_checkpoint[0]['open_items']) if latest_checkpoint else 0
            blocking_items=sum(item['kind'] in ('blocker','dependency')
                               for item in latest_checkpoint[0]['open_items']) if latest_checkpoint else 0
            if latest_checkpoint:
                checkpoint_at=latest_checkpoint[1].get('created_at')
                # The lane-state record written WITH this checkpoint (same author, naming this
                # checkpoint) is part of the checkpoint, not a later write by another actor: it
                # must not wake the task (kittrial-5bb.263 review). A record naming an older
                # checkpoint, or by another author, is ordinary activity and still wakes it.
                # ONE implementation, which brief's `activity` block reads too (kittrial-5bb.354).
                newer_activity=newer_comment_by_other(row,latest_checkpoint[1])
        except (ValueError,TypeError,KeyError,StopIteration):
            open_items=None;blocking_items=None;checkpoint_at=None;newer_activity=None
        pending_change_requests=[]
        for pending in review.get('pending_requests',[]):
            if pending.get('request') not in pending_change_requests:pending_change_requests.append(pending.get('request'))
        pending_requests=review.get('pending_requests',[])
        pending_items=len(pending_requests)
        # A superseding redelivery that has not been answered: every open item was filed on a
        # contribution the current one replaces, so only the responses are owed
        # (kittrial-5bb.249 review, item 3b).
        contribution_id=contribution.get('comment_id')
        redelivered=is_redelivery(contribution_id, pending_requests)
        # The blocking items still open, named by the row and its sentence until a respond answers
        # each (kittrial-5bb.431): a revision or a plain comment leaves them open.
        from review_state import OPEN_ITEMS_MAX, open_review_items
        review_items_open=open_review_items(pending_requests)        # every one: the sentence counts them all
        # The one bounded claimability answer for this row (kittrial-5bb.6 deliverable b).
        # It is computed before the move because next_actor needs it: an unassigned,
        # undelivered row may name `anyone` only when somebody could actually take it.
        row_open_deps=open_dependency_ids(row,rows,index=dep_index)
        row_claimable=claimable(row.get('issue_type'),row.get('status'),row.get('assignee'),
                                contribution.get('comment_id'),state,
                                record_anchor=is_record_anchor(row),labels=row.get('labels'),
                                open_dependencies=row_open_deps,claiming=claiming_mode)
        # Whose move it is, one plain sentence saying so, and the caller-neutral ROLE of
        # that same decision -- ONE call, so a row can never name one mover and deny
        # another (kittrial-5bb.6 review item 2). Derived from the validated review state
        # this row already shows; no further read. `owned` is the SUBJECT's (kittrial-
        # 5bb.288): an open task assigned to the subject with no contribution and no
        # checkpoint by them reads `you` and counts in `your_move`.
        from briefing import assignee_comment_pending, checkpoint_snapshot, comment_author_allowed
        checkpoint_data = checkpoint_states.get(row['id'])
        full = None
        if state != 'error' and row.get('status') != 'closed' and row.get('assignee'):
            try:
                full = checkpoint_snapshot(rows, row, checkpoint_data, index=snap_index)
                attention_snapshots[row['id']] = full
            except (ValueError, TypeError, KeyError, StopIteration):
                pass
        comment_pending = assignee_comment_pending(row, checkpoint_data,
                                                   review.get('last_response'), full=full,
                                                   selection_cache=attention_selections,
                                                   authority=comment_authority or (lambda author: comment_author_allowed(author,operators,owners)),
                                                   comment_caller=comment_caller) if state != 'error' else False
        plan_wait = None
        open_waits = []
        episodes = []
        wait_read = True
        if row.get('status') != 'closed' and (a.attention or a.wake_candidates or
                (state == 'none' and checkpoint_data and checkpoint_data.get('history'))):
            if wait_ledger is None:
                wait_ledger = load_frozen_ledger(journal)
            if wait_event_times is None:
                wait_event_times = project_event_times(rows)
            try:
                open_waits, episodes = _task_episodes_and_waits(
                    row, project, now, authority, review=review, ledger=wait_ledger,
                    checkpoint_data=checkpoint_data, snapshot=full,
                    terminal_statuses=wait_terminal_statuses, event_times=wait_event_times,
                )
            except (ValueError, TypeError, KeyError):
                wait_read = False
            if state == 'none':
                plan_wait = coordinator_plan_wait(open_waits, coordinator_allowed)
        move,move_text,role=move_decision(state,row['id'],bool(subject) and actor_holds(row.get('assignee'), subject),
                                          named_reviewer=review_request,pending_items=pending_items,
                                          redelivered=redelivered,assignee=row.get('assignee'),
                                          closed=row.get('status')=='closed',claimable=row_claimable,
                                          followon=task_followon.get('block') if task_followon else None,
                                          checkpoint_available=provenance_writes, comment_pending=comment_pending,
                                          open_items=review_items_open, plan_wait=plan_wait,
                                          coordinate=bool(plan_wait and coordinator_allowed(subject)))
        named = named_move(row, review, role, plan_wait, coordinator, coordinator_allowed)
        if plan_wait is not None and role == 'coordinator':
            named['plan_answer_pending'] = True
        own_coordinator_move = (a.mine and a.attention and role == 'coordinator'
                                and coordinator_allowed(owner) and actor_holds(named.get('next_actor_id'), owner))
        if a.attention:
            # kittrial-5bb.748: a decision's own due-date item, a second item beside any move or wait item.
            # Appended BEFORE the keep condition below, which stays unchanged: a coordinator's `--mine
            # --attention` lists the item for a row it does not hold, and the row never pads its work items.
            # It precedes the move or wait item appended below; InProcessBackend.deadline_snapshot keeps the
            # same order, so a deadline_order tie cuts the same item at the 1,000 bound (r2 BR-1).
            import decision_due
            decision_item = decision_due.attention(row, now)
            if decision_item and (attention_service or attention_for(decision_item, actor, coordinator_allowed(actor))):
                deadlines.append(decision_item)
        if coordinator_candidate and not (plan_wait or own_coordinator_move
                                          or (a.attention and named.get('move_needs_triage'))
                                          or (a.attention and coordinator_allowed(owner)
                                              and integration_overdue(row, review, now, wait_terminal_statuses))):
            continue
        if own_coordinator_move and not plan_wait:
            move = 'you'
            move_text = 'This is your coordinator move. Read review ' + row['id'] + '.'
        if a.wake_candidates and wait_read:
            from wake_delivery import task_move
            assignment = assignment_notices(row, project, None, limit=1)['items'] if role == 'assignee' else []
            candidate = task_move(project, row, role, named, review, plan_wait, episodes,
                                  assignment[0]['comment_id'] if assignment else None)
            if candidate:
                candidates.append(candidate)
        elif a.wake_candidates:
            wake_complete = False
        if not a.attention and set(named) == {'next_actor_id'}:
            named = {}
        if a.attention:
            entry = deadline_attention(row, review, role, named, open_waits, authority, now, checkpoint_data,
                                       coordinator_named=coordinator_move(row, review, role, named, now,
                                                                          coordinator, coordinator_allowed,
                                                                          wait_terminal_statuses),
                                       terminal_statuses=wait_terminal_statuses)
            if entry and (attention_service or attention_for(entry, actor, coordinator_allowed(actor))):
                deadlines.append(entry)
        # A standing hold (or a failed attestation) is shown BESIDE the state the row
        # already reads (kittrial-5bb.10 item 7): a revision still awaiting review stays in
        # the reviewers' queue, and an author with open requested changes is told the
        # changes are owed AND that the contribution is held, rather than "nothing is for
        # you to do". The `held` state's own sentence already says it.
        if (state != 'held' or comment_pending) and (review.get('holds') or review.get('verification') == 'failed'):
            from review_workflow import integration_hold_sentence
            hold_sentence=integration_hold_sentence(review)
            if hold_sentence and hold_sentence not in move_text:
                move_text=move_text+' Integration hold: '+hold_sentence+'.'
        # DISPLAY ONLY (kittrial-5bb.333): the stored assignee is the actor id and is NOT
        # interpreted here. `owner_name` is the actor's display name, added so a reader sees
        # NAME (ACTOR id) now that an assignment stores the actor id; it never feeds an
        # ownership or move decision.
        row_owner=row.get('assignee')
        owner_name=(identity_names or {}).get(row_owner) if isinstance(row_owner,str) and row_owner else None
        items.append({**({'assignment_notices':notices} if notices['total'] else {}),
                      'open_items':open_items,'blocking_items':blocking_items,
                      'checkpoint_at':checkpoint_at,'newer_activity':newer_activity,
                      'pending_change_requests':pending_change_requests[:PENDING_REQUEST_IDS_MAX],
                      'task':row['id'],'title':str(row.get('title',''))[:200],'owner':row_owner,'status':row.get('status'),'review_state':state,
                      **({'owner_name':owner_name} if owner_name and owner_name!=row_owner else {}),
                      'assignee_comment_pending':comment_pending,
                      'whose_move':move,'next':move_text,
                      # Additive (kittrial-5bb.343): the newest recorded hand-back and
                      # whether it applies, so a reader sees why an unjournalled or
                      # ended record does not move the task. Present only when the
                      # task carries a follow-on comment.
                      **({'followon':task_followon['block']} if task_followon and task_followon.get('block') is not None else {}),
                      # Additive selection facts (kittrial-5bb.6), all from the one shared
                      # projection: the next-action ROLE (never the assignee field), the
                      # filterable work state, the reconciliation signal with its mismatching
                      # facts, and whether a claim could actually take this row.
                      'next_actor':role,'work_state':work_state,**named,
                      'reconciliation_needed':bool(review.get('reconciliation_needed')),
                      'reconciliation_reasons':review.get('reconciliation_reasons') or [],
                      'claimable':row_claimable,
                      # Additive (kittrial-5bb.277): whether this row IS a requirement record,
                      # from the same labels, so the Tasks page and work list can mark it plainly.
                      # It stays a visible row; only claimability (above) changes.
                      'requirement_record':requirement_record(row.get('labels')),
                      # Additive (kittrial-5bb.433): what an assigned requirement record asks of its
                      # assignee, from the record's own ledger (requirement_records.assigned_state):
                      # accepted with nothing pending is not work, so My work leaves it out.
                      'requirement_state':(__import__('requirement_records').assigned_state(row,operators)
                                           if requirement_record(row.get('labels')) else None),
                      # Additive (kittrial-5bb.253 item 1): the same fact the sentence above
                      # used, carried on the row so the HTTP agent builders can hand it to
                      # the one helper instead of re-deriving it without it.
                      'redelivered':redelivered,
                      # Additive (kittrial-5bb.431): the open blocking items, [{request, item}]
                      # in filing order, cut to 20; [] once each is answered. The total is taken
                      # before the cut (kittrial-5bb.435).
                      'open_review_items':[{'request':i['request'],'item':i['item']} for i in review_items_open[:OPEN_ITEMS_MAX]],
                      'open_review_items_total':len(review_items_open),
                      'contribution_id':contribution.get('comment_id'),'commit':contribution.get('commit'),'pending_review_items':pending_items,
                      'pending_handoff_requests':handoff_requests,
                      'pending_handoff_total':handoff_total,
                      'pending_handoff_next_offset':a.handoff_offset+a.handoff_limit if a.handoff_offset+a.handoff_limit<handoff_total else None,
                      'lifecycle':{k:v['value'] for k,v in fact.items()},'lifecycle_scope':scope,
                      # ORIGINAL meaning: the NEWEST scope shown in `lifecycle`/`lifecycle_scope`
                      # names the current contribution. The ANY-scope answer is additive as
                      # `integration.matches_contribution`.
                      'lifecycle_matches_contribution':None if not contribution else scope.get('source_commit','').lower()==contribution['commit'].lower(),
                      'deployed_delivery':deployed_delivery,
                      'deployed_delivery_is_current_contribution':deployed_current,
                      'deployed_live':deployed_live,
                      'integration':review.get('integration'),'workflow_state':review.get('workflow_state'),'error':error,
                      # Additive (kittrial-5bb.94 item 4): the caller's open review
                      # requests, and whether this row is in their queue because they
                      # were NAMED rather than because they own the task.
                      'review_request':review_request,'review_requests':review_requests,
                      # Additive (kittrial-5bb.637): bounded full list of open pending review
                      # requests on this task (unfiltered by caller, omitted when empty to preserve
                      # backward-compatible v1 item shape) and connected assignment notices so HTTP
                      # /v1/agents/me/next & /wait can route named review requests to workers, scope
                      # reviewer queues (.606), and wake reassigned workers to stop.
                      **({'pending_review_requests':[{'request':r.get('request'),'reviewer':r.get('reviewer'),
                                                      'contribution':r.get('contribution'),'summary':r.get('summary'),
                                                      'author':r.get('author'),'timestamp':r.get('timestamp')}
                                                     for r in (review.get('pending_review_requests') or [])[:20]]}
                         if (review.get('pending_review_requests') or []) else {}),
                      **({'all_assignment_notices':all_notices['items']}
                         if (all_notices := (assignment_notices(row,journal.name,None,limit=5)
                                             if journal is not None else {'items':[]}))['items'] else {}),
                      # Additive (kittrial-5bb.115): a reviewer recommends approving the current
                      # contribution and nobody has decided yet; and who recommends it.
                      'recommended':bool(review.get('recommended')),
                      'recommended_by':[entry['author'] for entry in review.get('recommendations') or []],
                      # Additive (kittrial-5bb.115 review): who delivered the current contribution, so a
                      # reader that knows people (the web service) can apply its person rule to a row.
                      'contribution_author':(review.get('contribution') or {}).get('author'),
                      # Additive (kittrial-5bb.52): the integration disagreement entries
                      # naming both facts and both scopes, and their rendered warnings.
                      'integration_disagreements':disagreements,'integration_warnings':integration_warnings,
                      'approval_requires_other_party':bool(independent_approval),
                      'waiting_for_approval':approval_wait(state,row['id'],actor,row.get('assignee'),
                          contribution.get('author'),independent_approval,owners,review_request,
                          review_move(state,row['id'],bool(subject) and actor_holds(row.get('assignee'),subject),
                              named_reviewer=review_request,pending_items=pending_items,
                              redelivered=redelivered)[1] if comment_pending else move_text)})
        # Additive (kittrial-5bb.210 F0): the void snapshot's per-dimension reason is carried
        # on the row so a reader can say WHY a lifecycle dimension reads the way it does. Kept
        # BESIDE this lane's held state, not instead of it: a voided dimension and a hold are
        # independent facts (kittrial-5bb.10 merge-forward-onto-24c9d0f).
        reasons = {dim: state['reason'] for dim, state in fact.items() if state.get('reason')}
        if reasons:
            items[-1]['lifecycle_reasons'] = reasons
        # Additive (kittrial-5bb.10 item 7): a standing hold (or a verifier's reading) is
        # shown on the row even when the row stays in the reviewers' or the author's queue,
        # so a held revision is still reviewable AND says it is held. Present only when it
        # carries something, so a chain without one reads exactly as before.
        if review.get('holds'):
            items[-1]['holds']=[h['comment_id'] for h in review['holds']]
        if review.get('verification'):
            items[-1]['verification']=review['verification']
    from briefing import checkpoint_queue_fields, coordinator_checkpoint_fields
    task_rows={row['id']:row for row in rows if isinstance(row,dict) and row.get('id')}
    # The bounded claimable-work view (kittrial-5bb.6 deliverable b): filter to the rows
    # the one bounded predicate calls claimable. The page bounds below are unchanged.
    if a.claimable:
        items=[item for item in items if item['claimable']]
    # Reconcile EVERY row's checkpoint wait BEFORE the sort and the count, not only the rows
    # on this page (kittrial-5bb.249 review, item 2a): `checkpoint_states` is already parsed
    # for all rows, so the move and `your_move` are the queue's, never the page's. The
    # heavier per-row checkpoint fields stay on the displayed page below.
    for item in items:
        item['checkpoint_wait']=checkpoint_wait(task_rows.get(item['task'],{}),subject,
            checkpoint_states.get(item['task']),
            delivered=bool(item['contribution_id']) or item['review_state'] not in (None,'none'))
        # (kittrial-5bb.219 addition c, revised for kittrial-5bb.249 item 1 and kittrial-5bb.253
        # item 2) Where the SUBJECT's own current checkpoint (the caller's on --mine, the
        # owner's on --owner; kittrial-5bb.288) records a blocker or dependency, `next` quotes
        # that blocker or dependency ENTRY itself (its raw text, escaped once) and says no
        # person was inferred. The move stays the subject's: `whose_move` is not rewritten
        # and the row stays in `your_move`.
        if (item['checkpoint_wait'].get('active') and item['next_actor'] == 'assignee'
                and not item.get('assignee_comment_pending')):
            wait_text=waiting_move(checkpoint_wait_move_text(checkpoint_states.get(item['task'])))
            if wait_text:
                item['next']=wait_text
    priority={'changes-requested':0,'error':1,'awaiting-review':2,'legacy-review-ready':2,'awaiting-integration':3,'held':3}
    # Items where the next move is the CALLER's sort first (kittrial-5bb.249); inside each
    # group the review-state order above is unchanged, so a revision request still leads
    # the caller's own undelivered work.
    items.sort(key=lambda r:(0 if r['whose_move']=='you' else 1,priority.get(r['review_state'],4),r['task']))
    coverage='Fresh current view; structured review takes precedence over legacy review-ready labels. Lifecycle facts remain independent; malformed handoff journals are surfaced as errors.'
    if malformed_named:
        coverage+=' Malformed issue rows: %s.'%(', '.join(malformed_named))
    if unparseable_count:
        coverage+=' %d unparseable issue row(s).'%unparseable_count
    result={'owner':owner,'total':len(items),'items':items[a.offset:a.offset+page_size],'next_offset':a.offset+page_size if a.offset+page_size<len(items) else None,
            'coverage':coverage}
    if a.attention:
        deadlines.sort(key=deadline_order)
        bound = 1000 if attention_service else a.offset + a.limit
        start = 0 if attention_service else a.offset
        result['deadline_attention'] = {'items': deadlines[start:bound], 'total': len(deadlines),
                                        'complete': not attention_service or len(deadlines) <= bound,
                                        'next_offset': bound if not attention_service and bound < len(deadlines) else None}
        if not attention_service:
            from overdue_inbox import inactive, undelivered
            marks = (authority_state or {}).get('wake_undelivered') or {}
            wake_rows = (authority_state or {}).get('wake_requests') or {}
            for entry in result['items'] + result['deadline_attention']['items']:
                task = entry.get('task')
                mark = undelivered(marks, project, actor, task)
                if mark:
                    entry['undelivered'] = mark
                if inactive(wake_rows, project, actor, task):
                    entry['inactive'] = True
    if a.wake_candidates:
        result['wake_candidates'] = {'items': candidates[:1000],
                                     'complete': wake_complete and not unparseable_count and len(candidates) <= 1000}
    # Additive (kittrial-5bb.352): the project's claiming setting this page was built
    # with, and the sentence an empty listing carries under `assigned` so a reader (and
    # the Bridge's empty-list message) can say why nothing is offered.
    result['claiming']=claiming_mode
    if claiming_state.get('warning'):
        result['claiming_warning']=claiming_state['warning']
    if claiming_mode=='assigned' and not result['total']:
        from claiming import EMPTY_SENTENCE
        result['empty_message']=EMPTY_SENTENCE
    # A closed task stays out of the actionable queue. Its durable assignment
    # notice still reaches both holders as bounded metadata beside that queue.
    if a.mine and journal is not None:
        from task_assignment import notices as assignment_notices
        closed_notices=[];closed_notice_total=0
        for row in rows:
            if (not isinstance(row,dict) or row.get('malformed') or row.get('status')!='closed'
                    or row.get('issue_type') in ('event','gate') or is_merge_slot(row) or is_record_anchor(row)):
                continue
            block=assignment_notices(row,journal.name,actor)
            closed_notices.extend(block['items']);closed_notice_total+=block['total']
        if closed_notice_total:
            kept=closed_notices[:20]
            result['assignment_notices']={'items':kept,'total':closed_notice_total,
                'omitted':max(0,closed_notice_total-len(kept)),
                'coverage':'Closed-task notices only; no task is reopened or offered for action. Read brief/history for omitted notices.'}
    # .1 adds the remaining checkpoint attention fields for the displayed page only; this is
    # separate from the review/handoff/HTTP queue fields and parses only displayed tasks.
    for item in result['items']:
        task = item['task']
        if task not in task_rows:
            continue
        row, state, full = task_rows[task], checkpoint_states.get(task), attention_snapshots.get(task)
        if comment_caller is None:
            item.update(checkpoint_queue_fields(rows,row,state,provenance_writes=provenance_writes,
                                                full=full,selection_cache=attention_selections,index=snap_index))
        else:
            item.update(coordinator_checkpoint_fields(rows,row,comment_caller,state,full,attention_selections,
                                                       snap_index=snap_index))
    # The count of the QUEUE's items where the next move is the caller's, from the same
    # reconciled rows the sort used, so every page reports the same number
    # (kittrial-5bb.249 review, item 2a).
    own_move=sum(1 for item in items if item['whose_move']=='you')
    result={'owner':result['owner'],'total':result['total'],
            'your_move':{'count':own_move,'text':'%d of your tasks need your action'%own_move},
            **{key:value for key,value in result.items() if key not in ('owner','total')}}
    if journal is not None:
        # The standing guidance channel (kittrial-5bb.99): every work queue page
        # carries the current guidance version, so a worker that only runs `work`
        # still sees that the coordinator's guidance changed. A project with no
        # guidance reads as present: false, never an error.
        from guidance import brief_block
        result['guidance']=brief_block(journal,actor)
    warnings=[]
    for item in items:
        for warning in item['integration_warnings']:
            if warning not in warnings:warnings.append(warning)
    if warnings:warnings.sort();result['warnings']=warnings
    if journal_errors:
        result['journal_errors']=journal_errors
        result['coverage']=result['coverage']+' Journal validation completed before task filters; errors apply to this entire page.'
    if reference_attention:
        # Project-wide and computed regardless of the task filters; one malformed
        # entry is counted, never fails the queue (.41 7.3).
        from reference_records import work_attention
        result['attention']={'reference_review':work_attention(rows,actor,operators,limit=a.ref_limit,
                                                               offset=a.ref_offset)}
        # Accepted entries that match the caller's own in-progress tasks, keys only, from
        # the same export (kittrial-5bb.98). One bad entry never fails the queue.
        from reference_records import work_matches
        from reserved_comments import is_record_anchor as anchor
        result['attention']['reference_matches']=work_matches(
            rows,[row for row in rows if isinstance(row,dict) and row.get('assignee')==actor
                  and row.get('issue_type') not in ('event','gate','merge-slot') and not anchor(row)],operators)
        # The contributed requirement proposal queue (.58 5.1, kittrial-5bb.68): also
        # project-wide, from the same export, and one bad proposal never fails the queue.
        from proposal_records import work_attention as proposal_attention
        result['attention']['proposal_queue']=proposal_attention(
            rows,actor,operators,journal.name if journal is not None else '',project=journal,
            limit=a.proposal_limit,offset=a.proposal_offset)
        # The capability index (.60 section 8, kittrial-5bb.76): also project-wide and
        # from the same export, trust derivation included; one bad entry never fails it.
        from capability_records import work_attention as capability_attention
        result['attention']['capability_index']=capability_attention(
            rows,actor,operators,journal.name if journal is not None else '',verifiers=verifiers,project=journal,
            limit=a.capability_limit,offset=a.capability_offset)
    return result

def _scores_coordinators(operators, authority_state, project_name, authority_clock=None):
    """Whose void of any assessment the fold honours in ``project_name`` (kittrial-5bb.650.4).

    The host's operators; the project's owners and coordinators by role and its superusers, each
    an account that still coordinates there (``http_authority.still_coordinates``: a disabled
    one has no standing, Slice 1 r5 review, item 2); and the agents whose coordinator grant is
    in effect. The grant and the credential behind it are judged on the clock the request's
    descriptor carries (``authority_clock``, the service's ``(now, raw_now)``: the fold answers
    as the service that sent the request judges, not on a clock of the endpoint's own), the
    host clock alone where the request carries none, as the endpoint's own ``decide`` does.
    The actor a request names is never in this set for being named: who may WRITE a void by
    another party's standing is the live caller alone (``execute``, below). The fold asks for this
    set for one thing alone, a void record of an older kit that carries no evidence, which is
    judged live as it was; a record written with its evidence keeps the validity it had when it
    was written, whatever became of the grant, the role, the account or the key since
    (kittrial-5bb.669).
    """
    import time
    from http_authority import coordinator_grant_holders, still_coordinates
    coords = {name for name in (operators or ()) if isinstance(name, str) and name}
    if isinstance(authority_state, dict):
        memberships = (authority_state.get('memberships') or {}).get(project_name) or {}
        if isinstance(memberships, dict):
            for uid, role in memberships.items():
                if role in ('owner', 'coordinator') and isinstance(uid, str) \
                        and still_coordinates(authority_state, {'user_id': uid}, project_name):
                    coords.add(uid)
        users = authority_state.get('users') or {}
        if isinstance(users, dict):
            for uid, user in users.items():
                if isinstance(user, dict) and user.get('superuser') and isinstance(uid, str) \
                        and still_coordinates(authority_state, {'user_id': uid}, project_name):
                    coords.add(uid)
        # The grant lives with the project (``coordinator_grants``) and is judged live, as the
        # service judges it (Slice 1 r5, review item 1): a revoked grant, a lowered account or a
        # lapsed credential ends the standing at the next WRITE, as a membership does (a void
        # already written keeps the evidence of its moment, kittrial-5bb.669).
        now, raw_now = authority_clock if authority_clock is not None else (None, None)
        now = time.time() if now is None else now
        coords |= coordinator_grant_holders(authority_state, project_name, now,
                                            raw_now if raw_now is not None else time.time())
    return coords


def lazy_owners(owners):
    """``owners`` as a zero-argument reader that calls a callable once, on first use and not before.

    A score's same-party check needs the project's actor -> principal map; a write that carries no
    score must not read the session registry at all (kittrial-5bb.650.4 r9, review item 1). With
    ``coordinator_writes`` or ``independent_approval`` on and a damaged registry, an eager read
    refused every review write, where main refuses only the writes whose own rule needs the map:
    a listed operator's approval is written without a registry read.
    """
    cache=[]
    def read():
        if not cache:
            cache.append(owners() if callable(owners) else (owners or {}))
        return cache[0]
    return read


def pin_tool_model(payload,std_extracted):
    """(tool, model) of a contribution's standards pin. kittrial-5bb.668: a carried contribution's model is the builder
    lane's LISTED model family, labelled as listed, never the carrier's declaration (C4)."""
    carried=payload.get('carried_for')
    if isinstance(carried,dict) and isinstance(carried.get('model_family'),str):
        return 'listed for lane %s'%carried['lane'],carried['model_family']
    return std_extracted.get('declared_tool'),std_extracted.get('declared_model')


def scores_nudges(authority_state, project_name):
    """The project's stalled-prompt nudges as the fold and the cache's context digest read them
    (kittrial-5bb.650.4): the five fields a nudge is judged and keyed by, and nothing else.

    The ONE normalization of a nudge record for a scores read, on the endpoint and in the web
    service alike, so a snapshot is cached under the same nudges it was folded with. A document
    that holds no list for the project has none.
    """
    held = authority_state.get('nudges') if isinstance(authority_state, dict) else None
    raw = held.get(project_name) if isinstance(held, dict) else None
    return [
        {'actor': n.get('lane') or n.get('actor'), 'reason': n.get('reason'),
         'created_at': n.get('created_at'), 'project_id': n.get('project_id', project_name),
         'id': n.get('id')}
        for n in (raw if isinstance(raw, list) else ()) if isinstance(n, dict)
    ]


def scores_fold_context(authority_state, project_name, operators, authority_clock=None):
    """The fold's non-tracker inputs for ``project_name``, as a scores read hands them to
    ``agent_scores`` (kittrial-5bb.650.4 Slice 2): ``authority_state``, the project's ``nudges``,
    the ``coordinators`` set and the host's ``operators`` (kittrial-5bb.669), in the shape
    ``cached_project_scores`` and ``read_warm_project_scores`` take them.

    The brief's warm read is judged by the same digest a scores read caches under, so it must be
    handed the same inputs. Whoever asks builds them from the same sources as the fold: the
    authority document the fold judged, the host's operators and the request's clock.
    """
    return {'authority_state': authority_state,
            'nudges': scores_nudges(authority_state, project_name),
            'coordinators': _scores_coordinators(operators, authority_state, project_name, authority_clock),
            'operators': operators}


def _wake_agent_id(actor, agents):
    """Resolve an agent ID from a lane actor or credential sub-label ('<agent_id>/<label>').

    Reuses the namespace-head rule of ``claim_limit.actor_holds`` and ``lanes.holder_retired``.
    """
    if not isinstance(actor, str) or not actor:
        return None
    head = actor.split('/', 1)[0]
    if not actor_holds(actor, head):
        return None
    return head if isinstance(agents.get(head), dict) else None


def _wake_row_project_eligible(row, rec, authority_state, project_id, http_authority):
    """Whether a held lane row is currently eligible in ``project_id`` for wake enrichment (R20-02).

    Uses ``lanes.py``'s ``holder_retired`` signal plus current project grant / owner membership;
    a disabled agent that is STILL granted in ``project_id`` keeps ``agent-disabled`` reporting.
    """
    if project_id:
        if project_id not in (rec.get('projects') or ()):
            return False
        if not http_authority.account_in_project(authority_state, rec.get('owner'), project_id):
            return False
    retired = bool(row.get('holder_retired') or 'holder_retired' in (row.get('flag_tasks') or {}))
    if retired and (not project_id or rec.get('enabled', False)):
        return False
    return True


def _enrich_coordinator_lanes_wake(lanes_payload, authority_state, wake_status_root, wake_context=None, project_id=None):
    """Fold NOT AWAKE held-task web agents into ``lanes_payload`` inside the ONE canonical wait read (kittrial-5bb.637 r14/r15)."""
    if not isinstance(lanes_payload, dict) or not isinstance(authority_state, dict) or wake_status_root is None:
        return lanes_payload
    items = lanes_payload.get('items') or []
    agents = authority_state.get('agents') or {}
    if not items or not isinstance(agents, dict):
        return lanes_payload
    held_web = [row.get('actor') for row in items
                if isinstance(row, dict) and row.get('held')
                and _wake_agent_id(row.get('actor'), agents) is not None]
    if not held_web:
        return lanes_payload
    import math
    import time
    import http_authority
    import wake_status
    store = wake_status.WakeStatusStore(wake_status_root)
    ctx = wake_context if isinstance(wake_context, dict) else {}
    has_service_writes = isinstance(wake_context, dict) and isinstance(wake_context.get('last_write_at'), dict)
    wall_now = time.time()
    expiry_now = ctx.get('now') if http_authority._finite_clock(ctx.get('now')) else wall_now
    raw_now = ctx.get('raw_now') if http_authority._finite_clock(ctx.get('raw_now')) else wall_now
    credential_ttl = (ctx.get('credential_ttl')
                      if http_authority._finite_clock(ctx.get('credential_ttl')) else (30 * 86400))
    raw_writes = ctx.get('last_write_at') if has_service_writes else {}
    writes = {k: v for k, v in raw_writes.items() if isinstance(k, str) and isinstance(v, str)}
    raw_seen = ctx.get('last_seen_at') if isinstance(ctx.get('last_seen_at'), dict) else {}
    seen_map = {k: v for k, v in raw_seen.items() if isinstance(k, str) and isinstance(v, str)}
    creds_all = (authority_state.get('credentials') or {}).values() if isinstance(authority_state.get('credentials'), dict) else ()
    changed = False
    enriched = []
    for row in items:
        if not isinstance(row, dict) or not row.get('held'):
            enriched.append(row)
            continue
        actor = row.get('actor')
        aid = _wake_agent_id(actor, agents)
        rec = agents.get(aid) if aid is not None else None
        if not isinstance(rec, dict) or not _wake_row_project_eligible(row, rec, authority_state, project_id, http_authority):
            enriched.append(row)
            continue
        sidecar = store.read(aid)
        if not isinstance(sidecar, dict) or sidecar.get('client_kind') != 'vscode-bridge':
            enriched.append(row)
            continue
        creds = []
        for raw in creds_all:
            if not isinstance(raw, dict) or raw.get('agent_id') != rec.get('id'):
                continue
            expires = raw.get('expires_at')
            cap = http_authority.credential_expiry_cap(raw)
            eff_exp = expires
            if cap is not None and type(expires) is not bool and isinstance(expires, (int, float)) and math.isfinite(expires):
                eff_exp = min(float(expires), cap)
            working = http_authority.credential_live(
                raw, expiry_now, raw_now, credential_ttl=credential_ttl,
            )
            c_item = {'id': raw.get('id'), 'working': working, 'revoked': bool(raw.get('revoked')), 'expires_at': eff_exp}
            if raw.get('revoked_at') is not None:
                c_item['revoked_at'] = raw.get('revoked_at')
            creds.append(c_item)
        persisted_seen = rec.get('last_seen_at')
        observed_seen = seen_map.get(aid)
        effective_seen = persisted_seen
        if observed_seen is not None:
            obs_dt = wake_status._parse_iso(observed_seen)
            per_dt = wake_status._parse_iso(persisted_seen)
            if obs_dt is not None and (per_dt is None or obs_dt >= per_dt):
                effective_seen = observed_seen
        snap = {
            'id': rec['id'],
            'enabled': bool(rec.get('enabled')),
            'disabled_at': rec.get('disabled_at'),
            'last_credential_ended_at': rec.get('last_credential_ended_at'),
            'last_credential_end_unknown': bool(rec.get('last_credential_end_unknown')),
            'last_seen_at': effective_seen,
            'credentials': creds,
        }
        # Rule 6 (server-detected copilot-no-response) depends on the HTTP service's in-memory
        # last_write_at map; without wake_context (CLI wait), skip rule 6 while keeping rules 1-5
        # (disabled, key deadlines, explicit Bridge reasons, watch-off, auto-wake-disabled, heartbeat).
        # Designed residual (kittrial-5bb.637 Opus r16 N-1): because standalone CLI wait cannot see
        # the service's in-memory writes, a genuinely silent agent after a wake is detected by the
        # HTTP coordinator wait (with wake_context), not by standalone CLI wait.
        has_act = has_service_writes and any(
            isinstance(e, dict) and e.get('whose_move') in ('holder', 'you') for e in (row.get('held') or [])
        )
        ev = wake_status.evaluate(
            snap, sidecar, now=raw_now, has_actionable_work=has_act,
            last_write_at=writes.get(aid),
        )
        if ev.get('wake_state') == 'not-awake':
            updated = dict(row)
            updated['agent_not_awake'] = True
            updated['wake_reason'] = ev.get('wake_reason')
            updated['not_awake_since'] = ev.get('not_awake_since')
            enriched.append(updated)
            changed = True
        else:
            enriched.append(row)
    return dict(lanes_payload, items=enriched) if changed else lanes_payload


def _gate_may_be_left_out(function):
    """``ci_gate=None`` says that the gate could not be read; a caller that leaves the argument out says nothing
    (kittrial-2lqz, B-4). The published signature keeps its default of None, so the two are told apart here."""
    @functools.wraps(function)
    def call(*args,**options):
        from run_evidence import _NOT_PASSED
        options.setdefault('ci_gate',_NOT_PASSED)
        return function(*args,**options)
    return call


@_gate_may_be_left_out
def execute(path,actor,action,args,attachments,run,*,operators=None,verifiers=None,review_writes=None,
            independent_approval=False,coordinator_writes=False,owners=None,verified_web_authority=False,
            lanes_scope='all',provenance_writes=True,identity_names=None,comment_authority=None,
            authority_state=None,git_observation=None,standards_context=None,rows=None,attention_service=False,
            attention_bound=None, own_actors=None,nudges=None,
            full=False,budget_seconds=None,coordinate_standing=None,authority_clock=None,
            attention_now=None,waiting_now=None,ci_gate=None,external_builder=False,known_names=None,
            wake_status_root=None,wake_context=None,owed_actor=None):
    """``independent_approval``, ``coordinator_writes`` and ``owners`` are the slices
    6 and 7 settings and the project's actor -> principal map (kittrial-5bb.197),
    supplied by the endpoint; all default OFF/absent, so nothing changes for an
    installation that configures nothing. ``owners`` may be a callable, so the
    registry is read only when a rule needs it. ``verified_web_authority`` says the configured
    web authority verified an owner, coordinator, or agent with the project grant
    (kittrial-5bb.199, kittrial-5bb.209).

    ``lanes_scope`` is the route's lanes isolation (kittrial-5bb.263): ``'all'`` on the
    host route and the bound-key coordinator route, ``'own'`` for a bound key whose actor
    is not a configured operator, so a lane sees only its own board row. It defaults to
    ``'all'``, so every existing caller is unchanged.

    ``coordinate_standing`` (kittrial-5bb.650.4 Slice 1 r5 review, item 1; kittrial-5bb.669) is
    the standing the LIVE caller of a score-assessment void writes its void under, decided by the
    endpoint from the request's descriptor (``http_authority.coordinate_standing``:
    ``{'kind', 'holder', 'credential_id'}``), and ``authority_clock`` the clocks that descriptor
    carries, ``(now, raw_now)``, for the fold's judgement of grants and for the evidence's time.
    ``operators`` (the host's) is an input of the scores read beside them: a recorded operator
    un-void reverses a void for a read under the host's operators alone.

    ``waiting_now`` (kittrial-5bb.644 r3) is the clock of the ``waiting`` read when the
    caller has one: the 14-day cut that moves a wait to the stale group reads it, so a
    test that dates its rows against a fixed clock gives that clock here instead of
    depending on the wall-clock date. ``None`` (every server and CLI caller) reads the
    wall clock."""
    # Help is recognised anywhere as a standalone token and never touches the
    # native export, the coordination lock or an attachment.
    if help_requested(args):
        return help_payload(action)
    if action in ('review','handoff'):
        # Structured output is already JSON; accept the flag consistently with brief/show/work.
        args=[token for token in args if token!='--json']
    scores_sub=None
    if action=='scores':
        if args[:1] in (['assess'],['void']):
            scores_sub=args[0]
            args=[token for token in args[1:] if token!='--json']
        else:
            import agent_scores
            parsed=agent_scores.parse_read_args(args)
            from read_cache import cached_export_rows
            from reserved_comments import RECORD_ANCHOR_LABELS
            from lifecycle import host_snapshot
            def _load_score_rows():
                raw=cached_export_rows(path.parent.parent, path, run)
                classified=record_json.classify(raw,run,sorted(RECORD_ANCHOR_LABELS)+['gt:slot'],['event','gate'])
                return host_snapshot(classified, run=run, project=path)
            coordinators=_scores_coordinators(operators,authority_state,path.name,
                                              authority_clock=authority_clock)
            try:
                report=agent_scores.cached_project_scores(
                    path.parent.parent, path, run, days=parsed['days'], scope=lanes_scope,
                    actor=actor, own_actors=own_actors, authority_state=authority_state,
                    nudges=nudges, coordinators=coordinators, rows_loader=_load_score_rows,
                    budget_seconds=budget_seconds, operators=operators)
            except agent_scores.ScoresBudgetExceeded:
                # The caller's work budget ran out before every task was folded: the project was
                # NOT read within it, and the answer says so instead of a report that is short.
                return {'budget_exceeded':True,'project':path.name,'budget_seconds':budget_seconds}
            # ``full`` (the cross-project roll-up): the whole report, which the caller merges
            # before paging; otherwise one page of this project's report.
            return agent_scores.filter_scores(report, lane=parsed['lane'], model=parsed['model'],
                                              limit=parsed['limit'], offset=parsed['offset'],full=full)
    if action in ('work','owed','wait','waiting'):
        summary_ids = None
        if action == 'work' and args[:1] == ['summary']:
            from work_summary import parse_args as summary_args
            summary_ids = summary_args(args[1:])
        if action == 'waiting':
            from waits import parse_args as waits_parse_args
            waits_parse_args(args)
        # kittrial-5bb.339: the export rows come from the generation-keyed cache when
        # the tracker has not committed since they were parsed (a write IS visible to
        # the next read: every write commits, so the key moves and the cache misses).
        # kittrial-5bb.592 r5: ``rows`` given (the Agents page's direct read) skip ONLY the export read, and never
        # touch the export cache (a partial set must not be cached as the project's export). Everything below is
        # the same code over them.
        if rows is None:
            from read_cache import cached_export_rows
            rows=cached_export_rows(path.parent.parent, path, run)
        else:
            rows=list(rows)
        from reserved_comments import RECORD_ANCHOR_LABELS
        rows=record_json.classify(rows,run,sorted(RECORD_ANCHOR_LABELS)+['gt:slot'], ['event','gate'])
        if summary_ids is not None:
            from work_summary import read as summary_read
            return summary_read(rows, summary_ids, project=path.name)
        from lifecycle import host_snapshot
        rows=host_snapshot(rows, run=run, project=path)
        if action=='waiting':
            from waits import read as waits_read
            from sessions import read_registry
            return waits_read(rows,actor,read_registry(path),args,operators=operators,
                              journal=path,scope=lanes_scope,project=path.name,
                              authority_state=authority_state,identity_names=identity_names,
                              now=waiting_now)
        if action=='owed':
            from sessions import read_registry
            return owed(rows,owed_actor if owed_actor is not None else actor,read_registry(path),args,operators=operators,owners=owners,
                        authority_state=authority_state,journal=path,lanes_scope=lanes_scope,
                        project=path.name,comment_authority=comment_authority,
                        identity_names=identity_names,provenance_writes=provenance_writes,
                        attention_service=attention_service,now=attention_now)
        if action=='wait':
            # The blocking wait's ONE read per poll (kittrial-5bb.285). The export is already
            # in hand: the worker form needs no further read, and the coordinator form's lane
            # board (kittrial-5bb.263) is derived from the SAME export, so a poll is one cheap
            # read - never an export per form and never a read per task.
            from waiting import parse_read_args as wait_read_args, worker_view, coordinator_view
            parsed=wait_read_args(args)
            if parsed.coordinator:
                from lanes import read as lanes_read, LANES_LIMIT_MAX
                from sessions import read_registry
                comment_caller=actor if parsed.comments_others else None
                lanes_payload=lanes_read(rows,actor,read_registry(path),
                                         ['--idle-minutes',str(parsed.idle_minutes),
                                          '--limit',str(LANES_LIMIT_MAX)],
                                         operators=operators,journal=path,scope=lanes_scope,comment_authority=comment_authority,
                                         project=path.name,authority_state=authority_state,
                                         comment_caller=comment_caller)
                lanes_payload=_enrich_coordinator_lanes_wake(lanes_payload,authority_state,wake_status_root,wake_context=wake_context,project_id=path.name)
                queue_payload=queue(rows,actor,['--limit',str(WORK_LIMIT_MAX)],path/'.handoff-requests',
                                    operators=operators,journal=path,reference_attention=False,
                                    verifiers=verifiers,independent_approval=independent_approval,
                                    owners=owners,provenance_writes=provenance_writes,
                                    identity_names=identity_names,comment_authority=comment_authority,
                                    comment_caller=comment_caller,authority_state=authority_state)
                pointers=None
                if parsed.comments_others:
                    from waiting import comment_pointers
                    pointers=comment_pointers(rows,actor)
                return coordinator_view(queue_payload.get('items') or [],lanes_payload,pointers)
            queue_payload=queue(rows,actor,['--mine','--limit',str(WORK_LIMIT_MAX)],path/'.handoff-requests',
                                operators=operators,journal=path,reference_attention=False,
                                verifiers=verifiers,independent_approval=independent_approval,
                                owners=owners,provenance_writes=provenance_writes,
                                identity_names=identity_names,comment_authority=comment_authority,
                                authority_state=authority_state)
            # The guidance acknowledgement is the caller's move too (kittrial-5bb.325): the
            # shared block carries the one item, and it joins the rows this projection
            # filters, so a worker waiting on `wait` WAKES for a new guidance version and
            # the fingerprint changes with the version (and again when the ack clears it).
            move_rows=list(queue_payload.get('items') or [])
            guidance_item=(queue_payload.get('guidance') or {}).get('item')
            if isinstance(guidance_item,dict):
                move_rows.append(guidance_item)
            view=worker_view(move_rows,claiming=queue_payload.get('claiming'),
                             empty_message=queue_payload.get('empty_message'))
            # kittrial-5bb.397: the SAME read also records an empty wake (a fingerprint
            # change with no row of the caller's move) in the project's bounded host log.
            # It is best effort: observe never raises, and its warnings are additive.
            from wake_log import observe as wake_observe
            warnings=wake_observe(path,actor,parsed.since,view,queue_payload.get('items') or [])
            if warnings:
                view['warnings']=warnings
            return view
        if args[:1]==['lanes']:
            # The lanes board (kittrial-5bb.263) reads the SAME export this action already
            # loaded, plus the project's session registry: one pass, no per-task comment
            # read. Its flags and aging live in lanes.py only. Preserve the host VOID
            # snapshot so lane eligibility uses the same classified lifecycle evidence.
            from lanes import read as lanes_read
            from sessions import read_registry
            return lanes_read(rows,actor,read_registry(path),args[1:],operators=operators,
                              journal=path,scope=lanes_scope,comment_authority=comment_authority,
                              project=path.name,authority_state=authority_state)
        return queue(rows,actor,args,path/'.handoff-requests', operators=operators, journal=path,
                     reference_attention=True, verifiers=verifiers,
                     independent_approval=independent_approval,owners=owners,
                     provenance_writes=provenance_writes,identity_names=identity_names,comment_authority=comment_authority,
                     authority_state=authority_state,attention_service=attention_service,now=attention_now,
                     **({'attention_bound': attention_bound} if attention_bound is not None else {}))
    if len(args) not in (1,2):raise ValueError('Use review TASK [--rounds | --file payload.json] or handoff TASK --file payload.json')
    task=args[0]
    if action=='review' and (len(args)==1 or args[1:]==['--rounds']):
        from briefing import task_row
        from lifecycle import read_event_rows
        rows=read_event_rows(run)
        from lifecycle import host_snapshot
        rows=host_snapshot(rows, run=run, project=path)
        issue=task_row(rows,task)
        from review_state import scopes_for
        scopes=scopes_for(rows,task)
        if args[1:]==['--rounds']:
            from review_rounds import read
            return read(issue,scopes,operators=operators,journal=path)
        result=workflow(issue,scopes,operators=operators,journal=path,
                        actor=actor,independent_approval=independent_approval,owners=owners,
                        provenance_writes=provenance_writes)
        # kittrial-5bb.750 (C3 extended, D06): the merge gate's own answer for this task, from
        # the function merge-acquire decides with, so this read and the gate cannot disagree.
        import merge_gate
        result['merge_gate']=merge_gate.read_block(issue,operators,path,
                                                   independent_approval=independent_approval,owners=owners)
        return result
    if len(args)!=2 or not args[1].startswith('@attachment:'):raise ValueError('A JSON file attachment is required')
    item=attachments.get(args[1].partition(':')[2],{})
    if not isinstance(item,dict) or item.get('flag') not in ('--file','-f') or not isinstance(item.get('text'),str):raise ValueError('Invalid attachment')
    from export_requirements import _unique
    payload=record_json.loads(item['text'],object_pairs_hook=_unique)
    if not isinstance(payload,dict) or payload.get('task')!=task:raise ValueError('Payload task mismatch')
    if action=='handoff':
        from handoff import execute as handoff
        if payload.get('operation')=='request':
            from handoff import request as handoff_request
            return handoff_request(path,actor,payload)
        if payload.get('operation')=='disposition':
            from handoff import disposition as handoff_disposition
            return handoff_disposition(path,actor,payload,run)
        return handoff(path,actor,payload,run)
    if action=='scores':
        import agent_scores
        from lifecycle import read_event_rows, host_snapshot
        rows=host_snapshot(read_event_rows(run), run=run, project=path)
        if scores_sub=='assess':
            score_owners=lazy_owners(owners)
            std_ctx=standards_context or {}
            extra_same_party=std_ctx.get('score_same_party_with_actor') or std_ctx.get('same_party_with_actor')
            from review_workflow import same_party as _rw_same_party
            def _independent_pair(left, right):
                if _rw_same_party(left, right, score_owners()):
                    return False
                if callable(extra_same_party) and extra_same_party(right):
                    return False
                return True
            # The registry is read by _independent_pair when the same-party check runs, and not
            # before: execute_assessment never reads ``owners`` when ``independent_check`` is
            # given, and its earlier refusals (a malformed payload, the assessor scoring their own
            # work) need none (kittrial-5bb.650.4 r10, review item assess-still-eager).
            return agent_scores.execute_assessment(
                rows, task, actor, payload, run, independent_check=_independent_pair, owners=None)
        # A void by a caller who is not the assessor is written only when the LIVE caller holds
        # ``coordinate`` (Slice 1 r5 review, item 1), and it is written with the authority
        # evidence of that moment (kittrial-5bb.669): the fold reads the evidence as it stands and
        # never the live authority again, so a grant taken back, an account lowered or a key
        # rotated afterwards moves no score, and a new key restores nothing. The evidence names
        # the standing the endpoint decided the request's descriptor may stand as
        # (``coordinate_standing``: the account of a session by role, the agent of a granted
        # agent's credential through that credential), under the clock the descriptor carries, or
        # else a host operator by the host's own standing, under the host clock. Nobody else's
        # standing is lent to the write, and the actor the request names is credited for nothing:
        # an owner's worker credential, whose actor reads as the owner's, voids by nobody's
        # standing.
        import time
        _judged, raw = authority_clock if authority_clock is not None else (None, None)
        at = raw if raw is not None else time.time()
        if isinstance(coordinate_standing, dict):
            write_set = set()
            if coordinate_standing.get('holder'):
                kind = coordinate_standing.get('kind')
                if kind != 'agent-self':
                    write_set.add(coordinate_standing['holder'])
                authority = agent_scores.void_authority(
                    kind, coordinate_standing['holder'],
                    credential_id=coordinate_standing.get('credential_id'), project=path.name, at=at)
            else:
                authority = None
        else:
            write_set = {name for name in (operators or ()) if isinstance(name, str) and name}
            authority = agent_scores.operator_authority(actor, operators, path.name, at=at)
        return agent_scores.execute_void(rows, task, actor, payload, run, coordinators=write_set,
                                         authority=authority)
    from lifecycle import read_event_rows
    rows=read_event_rows(run)
    from lifecycle import host_snapshot
    rows=host_snapshot(rows, run=run, project=path)
    import agent_scores
    import review_standards
    payload_no_score,_=agent_scores.strip_score_fields(payload)
    cleaned_payload,std_extracted=review_standards.strip_standards_fields(payload_no_score)
    # kittrial-5bb.680 (G2): missing/None ci_gate fails closed on approve; never means 'off'.
    # kittrial-2lqz (B-4): and on contribute, which must name its tests where the gate is required.
    # A gate argument that was left out refuses an approve as before; a contribute then has no gate to answer to.
    from run_evidence import _NOT_PASSED
    if ((cleaned_payload.get('operation')=='approve' and ci_gate in (None,_NOT_PASSED))
            or (cleaned_payload.get('operation')=='contribute' and ci_gate is None)):
        raise ValueError('%s refused: project CI gate configuration was not supplied; a missing gate fails closed'
                         %cleaned_payload['operation'])
    std_store=review_standards.HostStandardsStore(path,path.name,shared_loader=review_standards.host_shared_loader_for(path))
    reg_status,_,_=std_store.inspect_register_raw()
    op=cleaned_payload.get('operation')
    matches=[row for row in rows if row.get('id')==task and row.get('issue_type')!='event']
    issue_row=matches[0] if len(matches)==1 else None
    # The owners are read when a score's same-party check first needs them, not here (lazy_owners).
    score_owners=lazy_owners(owners)
    std_ctx=standards_context or {}
    extra_score_same_party=std_ctx.get('score_same_party_with_actor') or std_ctx.get('same_party_with_actor')
    from review_workflow import same_party as _rw_same_party_score
    def _score_independent(left, right):
        if _rw_same_party_score(left, right, score_owners()):
            return False
        if callable(extra_score_same_party) and extra_score_same_party(right):
            return False
        return True
    has_piggyback=(any(k in payload and payload[k] is not None for k in agent_scores.SCORE_TOP_FIELDS)
                   or (isinstance(payload.get('items'), list)
                       and any(isinstance(i, dict) and i.get(agent_scores.CLAIM_TAG) not in (None, False)
                               for i in payload['items'])))
    piggyback_assess=None
    if has_piggyback:
        if op not in ('request-changes', 'approve', 'recommend'):
            raise ValueError('Score assessment fields are only supported on request-changes, approve, and recommend')
        cid=cleaned_payload.get('contribution')
        subject_author=None
        if issue_row is not None and isinstance(cid, str):
            for comment in issue_row.get('comments') or ():
                if isinstance(comment, dict) and str(comment.get('id'))==cid:
                    subject_author=str(comment.get('author') or '')
                    break
        if subject_author:
            piggyback_assess=agent_scores.piggyback_assessment_payload(
                payload, task, cid, subject_author, cleaned_payload.get('operation_id'),
                assessor_model=std_extracted.get('declared_model'))
            if piggyback_assess is not None and not _score_independent(actor, subject_author):
                raise ValueError('Score assessment refused: %s and %s are the same party; nothing was written.'
                                 % (actor, subject_author))
    if reg_status=='none' and std_extracted.get('declared_model') is not None and op in agent_scores.REVIEW_OPERATIONS:
        agent_scores.review_model_payload(
            task, 'pending-comment', op, std_extracted['declared_model'],
            cleaned_payload.get('operation_id') or 'pending-op',
            declared_tool=std_extracted.get('declared_tool'))
    def _emit_score_siblings(res):
        if not isinstance(res, dict):
            return res
        if (reg_status=='none' and std_extracted.get('declared_model') is not None
                and op in agent_scores.REVIEW_OPERATIONS and res.get('comment_id')):
            rm_payload=agent_scores.review_model_payload(
                task, str(res['comment_id']), op, std_extracted['declared_model'],
                cleaned_payload.get('operation_id'),
                declared_tool=std_extracted.get('declared_tool'))
            res['review_model']=agent_scores.execute_review_model(rows, task, actor, rm_payload, run)
        if piggyback_assess is not None:
            res['score_assessment']=agent_scores.execute_assessment(
                rows, task, actor, piggyback_assess, run,
                independent_check=_score_independent, owners=score_owners())
        return res
    if reg_status=='none':
        if cleaned_payload.get('operation')=='recommend':
            # A reviewer's recommendation (kittrial-5bb.115) is a record beside the review
            # chain: it has its own writer and never passes through the chain's.
            from review_recommendations import execute as recommend
            return _emit_score_siblings(recommend(rows,task,actor,cleaned_payload,run,operators=operators,journal=path))
        from review_workflow import execute as review
        result=review(rows,task,actor,cleaned_payload,run, operators=operators, journal=path,
                      review_writes=review_writes, independent_approval=independent_approval,
                      external_builder=external_builder, lanes=lambda: external_lanes.load(path),
                      known_names=known_names,
                      coordinator_writes=coordinator_writes, owners=owners, verified_web_authority=verified_web_authority,
                      verifiers=verifiers, identity_names=identity_names,
                      move_coordinator=comment_authority, ci_gate=ci_gate)
        if cleaned_payload.get('operation')=='request-changes':
            # Retry repairs a label update interrupted after the durable review comment.
            run(['update',task,'--remove-label','review-ready','--json'])
        return _emit_score_siblings(result)

    if reg_status=='active':
        std_store.reconcile_or_clean_staged(rows)

    from review_workflow import execute as review, listed_operator_actor, project as rw_project, same_party
    owners_map=owners() if callable(owners) else (owners or {})
    std_ctx=standards_context or {}
    extra_same_party=std_ctx.get('same_party_with_actor')
    extra_pair_same_party=std_ctx.get('same_party_pair')
    active_person_checker=std_ctx.get('active_person_checker')

    def _same_party_actor(cand):
        if same_party(actor,cand,owners_map):
            return True
        if callable(extra_same_party) and extra_same_party(cand):
            return True
        return False

    def _same_party_pair(left,right):
        if same_party(left,right,owners_map):
            return True
        if callable(extra_pair_same_party) and extra_pair_same_party(left,right):
            return True
        return False

    op=cleaned_payload.get('operation')
    matches=[row for row in rows if row.get('id')==task and row.get('issue_type')!='event']
    issue_row=matches[0] if len(matches)==1 else None

    if op=='recommend':
        from review_recommendations import execute as recommend, validate as rec_validate, _records as rec_records
        rec_validate(cleaned_payload,task)
        staged_rec=None
        if issue_row is not None and reg_status=='active':
            existing_recs,_=rec_records(issue_row)
            is_exact_retry=any(
                stored['operation_id']==cleaned_payload['operation_id']
                and stored==cleaned_payload and comment['author']==actor
                for _,stored,comment in existing_recs
            )
            if not is_exact_retry:
                rstate=rw_project(issue_row,operators,path)
                contrib=rstate.get('contribution') or {}
                if (contrib.get('comment_id')==cleaned_payload.get('contribution')
                        and str(contrib.get('commit') or '').lower()==cleaned_payload['commit'].lower()):
                    valid_ids=review_standards.collect_valid_item_ids_for_contribution(
                        issue_row,contrib['comment_id'],cleaned_payload)
                    staged_rec=review_standards.validate_and_stage_recommendation_checks(
                        std_store,contribution=contrib,operation_id=cleaned_payload['operation_id'],
                        actor=actor,actor_user_id=std_ctx.get('actor_user_id'),issue=issue_row,
                        extracted_fields=std_extracted,valid_item_ids=valid_ids,
                        same_party_with_actor=_same_party_actor,same_party_pair=_same_party_pair,
                        git_observation=git_observation,
                        active_person_checker=active_person_checker)
        try:
            rec_res=recommend(rows,task,actor,cleaned_payload,run,operators=operators,journal=path)
        except BaseException:
            if staged_rec is not None:
                review_standards._safe_unlink(
                    path/'.standards'/'recommendations',
                    'op-%s.staged.json'%cleaned_payload['operation_id'])
            raise
        if staged_rec is not None:
            committed_rec=dict(staged_rec,status='committed',recommendation_id=rec_res['comment_id'])
            std_store.commit_recommendation(cleaned_payload['operation_id'],rec_res['comment_id'],committed_rec)
        else:
            chk_st,chk_bundle=std_store.read_recommendation_checks(
                rec_res['comment_id'],cleaned_payload['operation_id'])
            if chk_st=='ok' and isinstance(chk_bundle,dict) and chk_bundle.get('status')=='staged':
                committed_rec=dict(chk_bundle,status='committed',recommendation_id=rec_res['comment_id'])
                std_store.commit_recommendation(cleaned_payload['operation_id'],rec_res['comment_id'],committed_rec)
        return _emit_score_siblings(rec_res)

    if op=='contribute':
        if reg_status=='active':
            review_standards.validate_declared_tool_model(
                std_extracted.get('declared_tool'),std_extracted.get('declared_model'))
        result=review(rows,task,actor,cleaned_payload,run, operators=operators, journal=path,
                      review_writes=review_writes, independent_approval=independent_approval,
                      external_builder=external_builder, lanes=lambda: external_lanes.load(path),
                      known_names=known_names,
                      coordinator_writes=coordinator_writes, owners=owners, verified_web_authority=verified_web_authority,
                      verifiers=verifiers, identity_names=identity_names,
                      move_coordinator=comment_authority, ci_gate=ci_gate)
        if reg_status=='active' and result.get('comment_id'):
            stamped=dict(cleaned_payload)
            if isinstance(cleaned_payload.get('carried_for'),dict):
                stamped['carried_for']=external_lanes.lookup(external_lanes.load(path),cleaned_payload['carried_for']['lane'])
            tool,model=pin_tool_model(stamped,std_extracted)
            review_standards.record_contribution_pin(
                std_store,result['comment_id'],cleaned_payload['commit'],
                declared_tool=tool,declared_model=model)
        return _emit_score_siblings(result)

    if op=='request-changes':
        if issue_row is not None and reg_status=='active':
            rstate=rw_project(issue_row,operators,path)
            contrib=rstate.get('contribution') or {}
            if contrib.get('comment_id')==cleaned_payload.get('contribution'):
                cid=str(contrib['comment_id'])
                ccommit=str(contrib['commit']).lower()
                eff_git_obs=(git_observation if isinstance(git_observation,dict)
                             and git_observation.get('contribution_id') in (None,cid)
                             and git_observation.get('commit') in (None,ccommit) else None)
                raw_commit_obs=std_store.read_commit_observation(ccommit)
                commit_obs=review_standards.filter_commit_observation_for_evaluation(
                    raw_commit_obs,issue=issue_row,contribution=contrib,
                    extra_actors=(actor,std_ctx.get('actor_user_id')),
                    same_party_with_actor=_same_party_actor,same_party_pair=_same_party_pair)
                review_standards.validate_declared_tool_model(
                    std_extracted.get('declared_tool'),std_extracted.get('declared_model'))
                if std_extracted.get('checks') is not None:
                    pinned_ver,pinned_shared,_=review_standards.resolve_pinned_version(std_store,contrib)
                    reg=review_standards.resolve_effective_register(
                        std_store,version=pinned_ver,shared_version_override=pinned_shared,
                        active_person_checker=active_person_checker,
                        include_signoff_warnings=False)
                    if reg['status']=='active':
                        git_obs=eff_git_obs or {}
                        git_tree_avail=bool(git_obs.get('tree_available'))
                        git_timed_out=bool(git_obs.get('inspect_timed_out') or git_obs.get('lock_timed_out'))
                        tree_avail=git_tree_avail
                        tree_files=dict(git_obs.get('tree_files') or {})
                        tree_recorders=None
                        if not tree_avail and commit_obs and isinstance(commit_obs.get('tree_files'),dict):
                            tree_avail=True
                            tree_files=dict(commit_obs['tree_files'])
                            tree_recorders=dict(commit_obs.get('tree_files_recorders') or {})
                        valid_ids=review_standards.collect_valid_item_ids_for_contribution(
                            issue_row,cid,cleaned_payload)
                        review_standards.validate_reviewer_checks(
                            std_extracted['checks'],effective_rules=reg['effective_rules'],
                            commit=ccommit,contribution_id=cid,valid_item_ids=valid_ids,
                            tree_available=tree_avail,tree_files=tree_files,
                            commit_obs=commit_obs,tree_recorders=tree_recorders,
                            git_timed_out=git_timed_out and not git_tree_avail)
        result=review(rows,task,actor,cleaned_payload,run, operators=operators, journal=path,
                      review_writes=review_writes, independent_approval=independent_approval,
                      external_builder=external_builder, lanes=lambda: external_lanes.load(path),
                      known_names=known_names,
                      coordinator_writes=coordinator_writes, owners=owners, verified_web_authority=verified_web_authority,
                      verifiers=verifiers, identity_names=identity_names,
                      move_coordinator=comment_authority, ci_gate=ci_gate)
        run(['update',task,'--remove-label','review-ready','--json'])
        return _emit_score_siblings(result)

    if op=='approve' and issue_row is not None:
        rstate=rw_project(issue_row,operators,path)
        contrib=rstate.get('contribution') or {}
        op_id=cleaned_payload.get('operation_id')
        already_landed=(review_standards._is_valid_identity(op_id)
                        and review_standards.has_approve_operation_id(issue_row,cleaned_payload.get('contribution'),op_id))
        staged_signoff=None
        if (not already_landed
                and not (coordinator_writes and not verified_web_authority
                         and not listed_operator_actor(actor,operators,owners))
                and review_standards._is_valid_identity(op_id)
                and not rstate.get('pending_requests')
                and not rstate.get('withdrawal')
                and isinstance(contrib,dict)
                and contrib.get('comment_id')==cleaned_payload.get('contribution')
                and cleaned_payload.get('previous')==rstate.get('latest_comment_id')):
            ccommit=str(contrib.get('commit') or '').lower()
            eff_git_obs=(git_observation if isinstance(git_observation,dict)
                         and git_observation.get('contribution_id') in (None,contrib['comment_id'])
                         and git_observation.get('commit') in (None,ccommit) else None)
            from review_recommendations import _standing as rec_standing
            standing_recs=[]
            for _,r_payload,r_comment in rec_standing(issue_row,rstate):
                r_author=r_comment['author']
                if _same_party_pair(r_author,contrib.get('author')):
                    continue
                if issue_row.get('assignee') and _same_party_pair(r_author,issue_row.get('assignee')):
                    continue
                standing_recs.append({
                    'comment_id':str(r_comment['id']),
                    'author':r_author,
                    'contribution':r_payload['contribution'],
                    'commit':r_payload['commit'],
                    'operation_id':r_payload['operation_id'],
                })
            valid_ids=review_standards.collect_valid_item_ids_for_contribution(
                issue_row,contrib['comment_id'],cleaned_payload)
            staged_signoff=review_standards.evaluate_approval_signoff(
                std_store,task_id=task,issue=issue_row,contribution=contrib,
                operation_id=op_id,actor=actor,
                actor_user_id=std_ctx.get('actor_user_id'),
                actor_owner_person=std_ctx.get('actor_owner_person') or owners_map.get(actor),
                actor_via=std_ctx.get('actor_via','host'),
                extracted_fields=std_extracted,valid_item_ids=valid_ids,
                standing_recommendations=standing_recs,
                same_party_with_actor=_same_party_actor,
                same_party_with_recommender=_same_party_pair,
                same_party_pair=_same_party_pair,
                git_observation=eff_git_obs,
                active_person_checker=active_person_checker)
            if staged_signoff is not None:
                std_store.stage_signoff(contrib['comment_id'],op_id,staged_signoff)
        try:
            result=review(rows,task,actor,cleaned_payload,run, operators=operators, journal=path,
                          review_writes=review_writes, independent_approval=independent_approval,
                          external_builder=external_builder, lanes=lambda: external_lanes.load(path),
                          known_names=known_names,
                          coordinator_writes=coordinator_writes, owners=owners, verified_web_authority=verified_web_authority,
                          verifiers=verifiers, identity_names=identity_names,
                          move_coordinator=comment_authority, ci_gate=ci_gate)
        except BaseException:
            if staged_signoff is not None:
                review_standards._safe_unlink(
                    path/'.standards'/'signoffs',
                    review_standards._signoff_staged_filename(contrib['comment_id'],op_id))
            raise
        cid_done=str(cleaned_payload.get('contribution') or '')
        if staged_signoff is not None:
            final_so=dict(staged_signoff,status='committed',approval_comment_id=result.get('comment_id'))
            std_store.commit_signoff(cid_done,op_id,final_so)
            result['sign_off']=final_so
            if final_so.get('would_have_refused'):
                wlist=list(result.get('warnings') or [])
                wlist.append('Standards gate (warn mode) would have refused in block mode: '
                             +'; '.join(final_so['would_have_refused']))
                result['warnings']=wlist
        elif cid_done and review_standards._is_valid_identity(op_id):
            exp_commit=contrib.get('commit') if contrib.get('comment_id')==cid_done else None
            existing_so=review_standards.read_signoff_for_contribution(
                std_store,cid_done,expected_commit=exp_commit,
                approve_operation_id=op_id,issue=issue_row,strict_operation_id=True)
            if existing_so is not None:
                if existing_so.get('status')=='staged':
                    existing_so=dict(existing_so,status='committed',approval_comment_id=result.get('comment_id'))
                    std_store.commit_signoff(cid_done,op_id,existing_so)
                result['sign_off']=existing_so
        return _emit_score_siblings(result)

    result=review(rows,task,actor,cleaned_payload,run, operators=operators, journal=path,
                  review_writes=review_writes, independent_approval=independent_approval,
                  external_builder=external_builder, lanes=lambda: external_lanes.load(path),
                  known_names=known_names,
                  coordinator_writes=coordinator_writes, owners=owners, verified_web_authority=verified_web_authority,
                  verifiers=verifiers, identity_names=identity_names,
                  move_coordinator=comment_authority, ci_gate=ci_gate)
    if op=='request-changes':
        # Retry repairs a label update interrupted after the durable review comment.
        run(['update',task,'--remove-label','review-ready','--json'])
    return _emit_score_siblings(result)
