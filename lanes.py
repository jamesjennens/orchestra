#!/usr/bin/env python3
"""One bounded read of the lanes board (kittrial-5bb.263; docs/LANE_BOARD_DESIGN.md section 3).

ONE native export plus the project's session registry, one pass, and NO per-task comment
read: ``work.execute`` has already loaded the export for the ``work`` action, and every row
here is derived from that snapshot and the registry. The aging and the three flags are
computed here once; ``work lanes`` (the client) and the endpoint expose exactly this, so
there is no second implementation of either.

The read is read-only and therefore safe on the contributor route, but the CROSS-LANE view
is an operator/coordinator concern: on the contributor route (``scope='own'``, which the
endpoint passes for a key that is not bound to a configured operator) a caller sees only
its own lane's row. A member of another project sees nothing at all, which
``endpoint.key_project_refusal`` already enforces before any read.

Every row's ``review_state``/``whose_move``/``next_actor`` come from the SAME shared
projection and the SAME decision as the work queue -- ``work.workflow`` and
``work.move_decision`` -- never from a second rule. ``whose_move`` here is the HOLDER's
move (the decision taken with the lane as the caller), so ``'you'`` is the lane that must
act; ``next_actor`` is that same decision's caller-neutral role.
"""
import argparse
from datetime import datetime, timezone

from lane_state import OWN_JOB_DEFAULT_EXPECT, OWN_JOB_EXPECT_MAX_AHEAD, OWN_JOB_STATE, WAITING_ON_STATES

DEFAULT_IDLE_MINUTES = 15
IDLE_MINUTES_MIN, IDLE_MINUTES_MAX = 1, 10080          # one minute .. seven days
LANES_LIMIT_MIN, LANES_LIMIT_MAX = 1, 100
LANES_LIMIT_DEFAULT = 20
#: "who is free": a registered session that holds nothing and wrote within this window.
IDLE_WINDOW_HOURS = 24
#: The open-item kinds the coordinator helper keeps; the prose fallback below uses them.
PROSE_WAIT_ITEMS = ('blocker', 'question', 'dependency')
FLAG_NAMES = ('waiting_too_long', 'expect_by_passed', 'your_move_idle', 'holder_retired', 'waits-unreadable')
#: kittrial-5bb.588 r7: the flag a held task carries when waits.py cannot read it (a comment time that does not
#: parse); the row also carries ``waits_unreadable_reason``, one printable line of at most 240 characters:
#: '<task> comment <cid>: created_at is not ISO-8601', or '<task>: <short reason>' for another ValueError, never the
#: raw value (the shape kittrial-5bb.613 matches on the waiting list).
WAITS_UNREADABLE = 'waits-unreadable'
COVERAGE = ('One lane per registered session name; a task with no lane reads as its assignee actor. '
            'The held row shows its current checkpoint and any declared deadline; active wait '
            'flags use the effective deadline. Inferred true marks a row whose state is not declared. '
            'needs_investigation is a lane-raised fault (reason, since, age) shown until a coordinator '
            'clears it; it changes no move. '
            'Read-only, from one export and the session registry; no per-task comment scan.')


class Parser(argparse.ArgumentParser):
    def error(self, message):
        raise ValueError(message)


def parse_args(args):
    """The arguments of the read. ``--idle-minutes`` is an argument, never a setting."""
    parser = Parser(prog='work lanes', add_help=False)
    parser.add_argument('--idle-minutes', type=int, default=DEFAULT_IDLE_MINUTES, dest='idle_minutes')
    parser.add_argument('--limit', type=int, default=LANES_LIMIT_DEFAULT)
    parser.add_argument('--offset', type=int, default=0)
    parser.add_argument('--json', action='store_true')   # the output is always JSON
    parsed = parser.parse_args(args)
    if not IDLE_MINUTES_MIN <= parsed.idle_minutes <= IDLE_MINUTES_MAX:
        raise ValueError('Invalid lanes read: --idle-minutes must be %d..%d'
                         % (IDLE_MINUTES_MIN, IDLE_MINUTES_MAX))
    if not LANES_LIMIT_MIN <= parsed.limit <= LANES_LIMIT_MAX or parsed.offset < 0:
        raise ValueError('Invalid lanes page: --limit must be %d..%d and --offset must be >= 0'
                         % (LANES_LIMIT_MIN, LANES_LIMIT_MAX))
    return parsed


def moment(value):
    """A timezone-aware UTC datetime for an ISO-8601 string, or ``None``."""
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith(('Z', 'z')):
        text = text[:-1] + '+00:00'
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return None
    return parsed.astimezone(timezone.utc)


def seconds_since(value, now):
    """Whole seconds between an ISO-8601 value and ``now``, or ``None``.

    A value in the future reads 0 (never a negative age); an unreadable value reads
    ``None`` and raises no flag, because nothing is known rather than guessed.
    """
    when = moment(value)
    return None if when is None else max(0, int((now - when).total_seconds()))


def _newest(values):
    found = [value for value in (moment(item) for item in values) if value is not None]
    return max(found) if found else None


def registry_names(registry):
    """``actor -> registered lane name`` from a validated session registry."""
    records = registry.get('records') if isinstance(registry, dict) else None
    return {record['actor']: str(record.get('name') or record['actor'])
            for record in (records or {}).values()
            if isinstance(record, dict) and isinstance(record.get('actor'), str)}


def live_session_actors(registry):
    """Actors whose session record in ``registry`` is present (kittrial-5bb.510)."""
    records = registry.get('records') if isinstance(registry, dict) else None
    return {record['actor']
            for record in (records or {}).values()
            if isinstance(record, dict) and isinstance(record.get('actor'), str) and record['actor']}


def holder_retired(holder, live_sessions=(), project=None, authority_state=None, operators=None, now=None):
    """True when ``holder`` is a disabled agent, an agent no longer granted on ``project``,
    or an actor with no live registration on ``project`` (kittrial-5bb.510).

    When ``authority_state`` could not be read (not a ``dict``), retirement is unknown
    and ``False`` is returned so an unreadable or locked state file never flags live
    web agents or web users as retired.
    """
    if not isinstance(authority_state, dict):
        return False
    if not isinstance(holder, str) or not holder:
        return True
    head = holder.split('/', 1)[0]
    live = set(live_sessions or ())
    import http_authority
    agents = authority_state.get('agents') or {}
    if head in agents:
        agent = agents.get(head)
        if not isinstance(agent, dict) or not agent.get('enabled', False):
            return True
        if project:
            if project not in (agent.get('projects') or []):
                return True
            if not http_authority.account_in_project(authority_state, agent.get('owner'), project):
                return True
        return False
    if holder in live or head in live:
        return False
    if operators and (holder in operators or head in operators):
        return False
    if project:
        users = authority_state.get('users') or {}
        if head in users and http_authority.account_in_project(authority_state, head, project):
            return False
        now_ts = (now.timestamp() if isinstance(now, datetime)
                  else float(now) if isinstance(now, (int, float))
                  else datetime.now(timezone.utc).timestamp())
        for cred in (authority_state.get('credentials') or {}).values():
            if not isinstance(cred, dict) or cred.get('agent_id') or cred.get('revoked'):
                continue
            if cred.get('project_id') != project:
                continue
            expires = cred.get('expires_at')
            if isinstance(expires, (int, float)) and expires <= now_ts:
                continue
            if not http_authority.account_in_project(authority_state, cred.get('user_id'), project):
                continue
            cred_actor = cred.get('actor') or cred.get('user_id')
            if cred_actor in (holder, head):
                return False
    return True


def apply_holder_retired_row(lane, retired):
    """Set or clear ``holder_retired`` on one lane row and its held task entries."""
    if not isinstance(lane, dict):
        return
    held = [entry for entry in (lane.get('held') or []) if isinstance(entry, dict)]
    active = bool(retired and held)
    for entry in held:
        current = [flag for flag in (entry.get('flags') or []) if flag != 'holder_retired']
        if active:
            current.append('holder_retired')
        entry['flags'] = current
    flag_tasks = dict(lane.get('flag_tasks') or {})
    if active:
        flag_tasks['holder_retired'] = [entry['task'] for entry in held if entry.get('task')]
    else:
        flag_tasks.pop('holder_retired', None)
    lane['holder_retired'] = active
    lane['flag_tasks'] = flag_tasks


def flag_retired_holders(board, live_sessions=(), project=None, authority_state=None, operators=None, now=None):
    """Recompute ``holder_retired`` across ``board['items']`` and ``board['flags']``."""
    if not isinstance(board, dict):
        return board
    live = set(live_sessions or ())
    items = [row for row in (board.get('items') or []) if isinstance(row, dict)]
    for lane in items:
        actor = lane.get('actor')
        retired = holder_retired(actor, live_sessions=live, project=project,
                                 authority_state=authority_state, operators=operators, now=now)
        apply_holder_retired_row(lane, retired)
    flags = dict(board.get('flags') or {})
    if not isinstance(authority_state, dict):
        flags['holder_retired'] = 0
        board['holder_retired_unknown'] = True
    else:
        board.pop('holder_retired_unknown', None)
        # ``previous`` is the full-board ``flags['holder_retired']`` count that ``lanes.read``
        # computed across all ``board['total']`` lanes BEFORE slicing ``board['items']`` to
        # the current page's ``limit``. When the board is truncated (``total > len(items)`` or
        # ``next_offset`` is set), ``items`` only holds one page of rows, so ``max(previous,
        # count)`` keeps the full-board count rather than shrinking it to the page's count;
        # only when ``count == 0`` on an untruncated board is the full count reset to 0.
        previous = int(flags.get('holder_retired') or 0)
        count = sum(1 for row in items if row.get('holder_retired'))
        flags['holder_retired'] = max(previous, count)
        if count == 0 and board.get('total', len(items)) == len(items) and board.get('next_offset') is None:
            flags['holder_retired'] = 0
    board['flags'] = flags
    return board


def lane_writes(rows, registry, actor):
    """The newest write by one lane anywhere: any comment plus its registry activity.

    The registry half counts a run start/heartbeat/end and a resume, so a session that
    has only heartbeat activity is still aged correctly.
    """
    stamps = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        for comment in row.get('comments') or []:
            if isinstance(comment, dict) and comment.get('author') == actor:
                stamps.append(comment.get('created_at'))
    for key in ('runs', 'resumes'):
        for item in (registry.get(key) or {}).values():
            if isinstance(item, dict) and item.get('actor') == actor:
                stamps.extend([item.get('started_at'), item.get('last_heartbeat'),
                               item.get('ended_at'), item.get('timestamp')])
    return _newest(stamps)


def declared_state(row, task):
    """The newest usable ``Kind: lane-state-v1`` record on a task.

    ``(record_comment, payload, checkpoint_comment)`` or ``None`` when the task's
    checkpoint carries no usable record (an older checkpoint, or one whose record is
    malformed -- a bad record is skipped, never raised).
    """
    from lane_state import newest
    return newest(row.get('comments') or [], task)


def newest_checkpoint(row):
    """``(payload, comment)`` of the task's newest VALID checkpoint, or ``None``."""
    from briefing import checkpoint_state
    try:
        state = checkpoint_state(row, normalize=False)
    except (ValueError, TypeError, KeyError):
        return None
    return state.get('current')


def inferred_wait(checkpoint_payload):
    """``('waiting-on-coordinator', 'coordinator')`` when prose is all the row has.

    The coordinator helper's own rule, kept ONLY for a checkpoint with no
    ``lane-state-v1`` record: any open item of kind blocker/question/dependency, or
    ``coordinator`` in ``next_action``. It is a guess and the row is marked
    ``inferred: true``, so a reader can always tell declared from guessed.
    """
    if not isinstance(checkpoint_payload, dict):
        return None
    if 'coordinator' in str(checkpoint_payload.get('next_action') or '').lower():
        return ('waiting-on-coordinator', 'coordinator')
    for item in checkpoint_payload.get('open_items') or []:
        if isinstance(item, dict) and item.get('kind') in PROSE_WAIT_ITEMS:
            return ('waiting-on-coordinator', 'coordinator')
    return None


def local_fact(payload):
    """The newest lane-state record's ``local_fact`` (kittrial-5bb.588) as the board shows it: the worker's own
    statement of what it saw locally, clipped to its limits. A fact is NOT a state: it moves no flag or move."""
    from lane_state import LOCAL_FACT_DETAIL_LIMIT, LOCAL_FACT_WHAT_LIMIT
    fact = payload.get('local_fact') if isinstance(payload, dict) else None
    if not isinstance(fact, dict):
        return None
    shown = {'kind': str(fact.get('kind'))[:24], 'what': str(fact.get('what'))[:LOCAL_FACT_WHAT_LIMIT],
             'at': str(fact.get('at'))[:40]}
    if isinstance(fact.get('detail'), str):
        shown['detail'] = fact['detail'][:LOCAL_FACT_DETAIL_LIMIT]
    return shown


def holder_last_write(row, actor):
    """The timestamp text of the holder's newest comment on the task, or the task's own write time."""
    stamps = [comment.get('created_at') for comment in row.get('comments') or []
              if isinstance(comment, dict) and comment.get('author') == actor]
    newest = None
    best = None
    for text in stamps:
        parsed = moment(text)
        if parsed is not None and (newest is None or parsed > newest):
            newest = parsed
            best = text
    if best is not None:
        return best
    fallback = row.get('updated_at') or row.get('created_at')
    return fallback if isinstance(fallback, str) else None


def holder_idle_seconds(row, actor, now):
    """How long this lane has written nothing on a task.

    The newest comment by the holder on the task; when it never wrote one, the task's own
    ``updated_at`` (then ``created_at``) is the age of the hold.
    """
    stamps = [comment.get('created_at') for comment in row.get('comments') or []
              if isinstance(comment, dict) and comment.get('author') == actor]
    newest = _newest(stamps)
    if newest is not None:
        return max(0, int((now - newest).total_seconds()))
    return seconds_since(row.get('updated_at') or row.get('created_at'), now)


#: The longest waits_unreadable_reason (kittrial-5bb.588 r7).
WAITS_UNREADABLE_REASON_LIMIT = 240


def unreadable_wait_reason(row, task):
    """``waits_unreadable_reason`` for a task whose waits waits.py could not read (kittrial-5bb.588 r7).

    '<task> comment <cid>: created_at is not ISO-8601' for the first comment whose ``created_at`` does not parse (as
    activity.parse_moment reads it), else '<task>: waits could not be read'. One printable line of at most
    WAITS_UNREADABLE_REASON_LIMIT characters; the task and comment ids are data, so they are made printable and
    clipped, and the unreadable value itself is never included.
    """
    from activity import parse_moment as activity_moment

    def printable(value, limit):
        return ''.join(ch if ch.isprintable() else '?' for ch in str(value))[:limit]
    comment_id = None
    for comment in row.get('comments') or []:
        if not isinstance(comment, dict):
            continue
        try:
            activity_moment(comment.get('created_at'), 'created_at')
        except (ValueError, TypeError):
            comment_id = comment.get('id')
            break
    name = printable(task, 96)
    if comment_id is None:
        reason = '%s: waits could not be read' % name
    else:
        reason = '%s comment %s: created_at is not ISO-8601' % (name, printable(comment_id, 96))
    return reason[:WAITS_UNREADABLE_REASON_LIMIT]


def held_task(row, task, actor, now, threshold, review=None, error=None, comment_authority=None,
              operators=None, owners=None, authority_state=None, project=None, journal=None,
              comment_caller=None, lane_file=None):
    """One held task's row: the shared review facts plus the server-computed wait state.

    ``lane_file`` (kittrial-5bb.678 6.4) is the task's ``{coordinator: open event}`` from the page's one lane-file
    read; the board passes no caller, so it never says ``you`` for a lane-file event.

    When an active wait is present, ``declared`` means "not inferred" (covers explicit
    ``lane-state-v1`` records and Source 3 delivery/review-request waits, vs ``inferred``
    for prose-only checkpoints). When the episode has a declared ``expect_by``, ``expect_by``
    and ``expect_by_passed`` come from the canonical wait episode in ``waits.py`` (72 h cap,
    never extended); waits with no declared ``expect_by`` keep ``expect_by=None`` on the
    lanes board so ``idle_minutes`` stays the sole threshold there.
    """
    from lane_state import parse_moment
    import waits as waits_mod
    from briefing import same_activity_actor
    if error is not None:
        state = work_state = 'error'
        move, next_actor_value, text = 'unknown', 'operator', error
        contribution, pending_items, redelivered = {}, 0, False
    else:
        review = review or {}
        state = review.get('review_state')
        work_state = review.get('work_state', state)
        contribution = review.get('contribution') or {}
        pending_requests = review.get('pending_requests') or []
        pending_items = len(pending_requests)
        contribution_id = contribution.get('comment_id')
        redelivered = bool(contribution_id) and bool(pending_requests) and all(
            str(pending.get('contribution') or '') != str(contribution_id) for pending in pending_requests)
        from work import claimable, move_decision
        from briefing import assignee_comment_pending
        row_claimable = claimable(row.get('issue_type'), row.get('status'), row.get('assignee'),
                                  contribution.get('comment_id'), state, labels=row.get('labels'))
        # THE one whose-move decision (kittrial-5bb.6). The decision is taken with the
        # LANE as the caller, so whose_move 'you' is the holder's own move; next_actor is
        # that same decision's caller-neutral role.
        move, text, next_actor_value = move_decision(
            state, task, True, pending_items=pending_items, redelivered=redelivered,
            assignee=row.get('assignee'), closed=row.get('status') == 'closed',
            claimable=row_claimable, caller=None, waiting_coordinators=lane_file or (),
            comment_pending=assignee_comment_pending(row, response=review.get('last_response'),
                                                     authority=comment_authority, comment_caller=comment_caller),
            # The shared projection carries the newest hand-back block, and when it
            # applies it made the move the assignee's (kittrial-5bb.343). The lane
            # board passes that SAME block through the ONE decision, so a lane row
            # cannot keep saying the coordinator's move while work/brief/wait say the
            # holder's.
            followon=review.get('followon') if isinstance(review, dict) else None)
    found = declared_state(row, task)
    checkpoint = newest_checkpoint(row)
    declared = found is not None
    wait_state = waiting_on = expect_by = job = None
    not_before = not_before_due = None
    checkpoint_id = None
    since = None
    # kittrial-5bb.588 r7: the lane-state record's names are bound whether or not a record is found, because a
    # waits.py wait from another source can make the row `declared` below on a task with no record at all.
    record_comment = payload = checkpoint_comment = None
    if declared:
        record_comment, payload, checkpoint_comment = found
        checkpoint_id = str(payload.get('checkpoint'))
        since = checkpoint_comment.get('created_at')
        wait_state = payload.get('state')
        waiting_on = payload.get('waiting_on')
        expect_by = payload.get('expect_by')
        job = payload.get('job') if wait_state == OWN_JOB_STATE else None
        # A wake time is the HOLDER's own (kittrial-5bb.509): the writer refuses anybody
        # else's, and the reader takes it only from the lane's own record, so a record by
        # anybody else declares a state but never a timer for this lane. A value that does
        # not parse is skipped, never a failed read.
        value = payload.get('not_before')
        if isinstance(value, str) and value.strip() and record_comment.get('author') == actor:
            try:
                not_before_due = parse_moment(value, 'not_before') <= now
                not_before = value
            except ValueError:
                not_before = not_before_due = None
    elif checkpoint is not None:
        checkpoint_id = str(checkpoint[1].get('id'))
        since = checkpoint[1].get('created_at')
    if checkpoint is not None and same_activity_actor(checkpoint[1].get('author'), actor):
        checkpoint_id = str(checkpoint[1]['id'])

    # Delegate active wait determination to waits.py (ONE canonical implementation, kittrial-5bb.598).
    # Non-waiting declared states ('working', 'idle') and wake timers (not_before) remain above;
    # active wait state, episode origin age, inferred fallback (including 'decision' and all roles),
    # delivery waits, and verdict-cleared wait flags come from waits.py.
    # kittrial-5bb.588 r5: a timestamp waits.py cannot read (a malformed comment) leaves the row on its declared
    # state with no server-computed wait, instead of failing the whole board read.
    try:
        open_waits = waits_mod.task_wait_summary(
            row, task, actor, now, review=None if error is not None else review,
            operators=operators, owners=owners, authority_state=authority_state,
            project=project, journal=journal,
        )
        waits_read = True
        unreadable = None
    except ValueError:
        # r7 (Neon MUST-2): the row stays, marked, never silently clean.
        open_waits, waits_read = [], False
        unreadable = unreadable_wait_reason(row, task)
    if error is None and state in (None, 'none'):
        from work import coordinator_plan_wait
        resolver = waits_mod._AuthorityResolver(project, operators, owners, authority_state)
        plan = coordinator_plan_wait(open_waits, lambda who: resolver.matches(who, 'coordinator'))
        if plan:
            move, text, next_actor_value = move_decision(
                state, task, True, assignee=row.get('assignee'), closed=row.get('status') == 'closed',
                plan_wait=plan, followon=review.get('followon'),
                caller=None, waiting_coordinators=lane_file or (),
            )
    # kittrial-5bb.588 r5: a declared waiting-on-own-job record is the lane's OWN wait, and lane_state alone dates
    # it: the start of its own-job run, the 4 h default and the 24 h cap the writer also enforces. waits.py opens
    # no episode for it (it waits on nobody and must page nobody; like 'working' it ends an open checkpoint
    # wait). A wait waits.py reports for the task from another source (a delivery, an approval, a named review
    # request) does not replace the own-job row: it stays in the waiting list, and the row's whose_move and
    # next_actor still come from the review state, so the coordinator's triggers fire as before (r4 BoardTests).
    own_job = declared and wait_state == OWN_JOB_STATE
    active_wait = None if own_job or not open_waits else open_waits[0]
    inferred_flag = False
    wait_origin_checkpoint = declared_expect_by = None
    if active_wait is not None:
        wait_state = active_wait.get('state') or wait_state
        waiting_on = active_wait.get('waiting_on')
        inferred_flag = bool(active_wait.get('inferred'))
        declared = not inferred_flag
        wait_origin_checkpoint = active_wait.get('origin_checkpoint')
        latest_wait_checkpoint = active_wait.get('latest_checkpoint')
        if latest_wait_checkpoint:
            checkpoint_id = latest_wait_checkpoint
            paired = waits_mod._paired_holder_lane_states(row, task, actor).get(latest_wait_checkpoint)
            if paired is not None and paired[1].get('state') in WAITING_ON_STATES:
                # An unusable date can keep the canonical wait open through its default.
                date = paired[1].get('expect_by')
                if moment(date) is not None:
                    declared_expect_by = date
        if active_wait.get('started_at'):
            since = active_wait['started_at']
        # When the episode has a declared expect_by, take its effective expect_by (72 h cap,
        # never extended) from waits.py so the lanes board and waiting CLI agree. When expect_by
        # was defaulted (no declared expect_by), keep expect_by=None on the lanes board so
        # idle_minutes stays the sole threshold and wait --coordinator sees no extra wakes.
        expect_by = None if active_wait.get('expect_by_defaulted') else active_wait.get('expect_by')
    elif own_job:
        if (payload.get('checkpoint') == checkpoint_id
                and same_activity_actor(record_comment.get('author'), actor)
                and same_activity_actor(checkpoint_comment.get('author'), actor)):
            declared_expect_by = payload.get('expect_by')
        # kittrial-5bb.588 r2 (S4): an own-job wait is dated from the start of its episode, so
        # re-posting it slides neither the 4 h default nor the declared wait's "since".
        from lane_state import own_job_episode_start
        began_with = own_job_episode_start(row.get('comments') or [], task)
        if began_with is not None:
            since = began_with.get('created_at')
    elif waits_read and wait_state in WAITING_ON_STATES:
        # Wait was answered by a qualifying verdict or dropped by a newer holder checkpoint:
        # clear stale waiting flags (kittrial-5bb.598 §1.1 gaps 1-2).
        wait_state = waiting_on = expect_by = None
        declared = False
    age = seconds_since(since, now)
    expect_effective = expect_by
    if own_job and not expect_by:
        # kittrial-5bb.588: a wait on the lane's OWN job with no expect_by is overdue this long
        # after the state began, so the existing expect_by_passed / lane-quiet path fires; nothing new.
        began = moment(since) if isinstance(since, str) else None
        if began is not None:
            expect_effective = (began + OWN_JOB_DEFAULT_EXPECT).isoformat().replace('+00:00', 'Z')
    expect_moment = moment(expect_effective) if isinstance(expect_effective, str) else None
    if own_job and expect_by and expect_moment is not None:
        # kittrial-5bb.588 r3 (expect-by-cap): the writer refuses an own-job expect_by more than a day ahead; one that
        # reached a record anyway (a raw comment) ends the quiet time a day after the episode began, and the board
        # shows the clamped value as expect_by_effective.
        began = moment(since) if isinstance(since, str) else None
        if began is None:
            # r4 (should 2): with no readable start there is nothing to clamp from, so the wait is not quiet
            # at all (not clamped against now, which would slide with every read): the lane reads idle as any
            # undeclared wait does, and expect_by_effective is null.
            expect_moment = None
            expect_effective = None
        elif expect_moment - began > OWN_JOB_EXPECT_MAX_AHEAD:
            expect_moment = began + OWN_JOB_EXPECT_MAX_AHEAD
            expect_effective = expect_moment.isoformat().replace('+00:00', 'Z')
    idle_seconds = holder_idle_seconds(row, actor, now)
    flags = []
    # The own-job wait ages by its (effective) expect_by, not by the idle threshold: a long
    # test run is not "quiet" after fifteen minutes.
    # r7 (Neon MUST-2): when waits.py could not read the task, a declared wait on someone else keeps the flags its
    # own record gives it (its expect_by, and its age from the checkpoint it was written with).
    record_wait = not waits_read and declared and wait_state in WAITING_ON_STATES
    if (active_wait is not None or record_wait) and wait_state in WAITING_ON_STATES \
            and age is not None and age > threshold:
        flags.append('waiting_too_long')
    # Slice 1 (r6) flags a waits.py wait at its expect_by instant; r4's own-job rule keeps that instant quiet
    # (own_job_quiet below) and flags it one second later, so each source keeps its own boundary.
    if (active_wait is not None or record_wait) and expect_moment is not None and expect_moment <= now:
        flags.append('expect_by_passed')
    if own_job and expect_moment is not None and expect_moment < now:
        flags.append('expect_by_passed')
    # kittrial-5bb.588 r2 (m1): a declared own-job wait is not idle before its effective expect_by;
    # after it, your_move_idle and expect_by_passed both fire, through the existing lane-quiet path.
    own_job_quiet = own_job and expect_moment is not None and expect_moment >= now
    if move == 'you' and idle_seconds is not None and idle_seconds > threshold and not own_job_quiet:
        flags.append('your_move_idle')
    if unreadable is not None:
        flags.append(WAITS_UNREADABLE)
    return {
        'task': task,
        'title': str(row.get('title') or '')[:200],
        'review_state': state,
        'work_state': work_state,
        'whose_move': move,
        'next_actor': next_actor_value,
        'next': text,
        'state': wait_state,
        'waiting_on': waiting_on,
        'expect_by': expect_by,
        'declared_expect_by': declared_expect_by,
        'job': job,
        # kittrial-5bb.588 r7: the lane's OWN fact, from its newest record (payload, None without one), whatever
        # decided `declared`: a waits.py wait from another source never adds a fact, and never hides the lane's.
        'local_fact': local_fact(payload),
        'expect_by_effective': expect_effective if wait_state == OWN_JOB_STATE else None,
        'not_before': not_before,
        'not_before_due': not_before_due,
        'timer_due': False,
        'declared': declared,
        'inferred': inferred_flag if active_wait is not None else not declared,
        'checkpoint': checkpoint_id,
        'wait_origin_checkpoint': wait_origin_checkpoint,
        'state_since': since,
        'state_age_seconds': age,
        'no_checkpoint': checkpoint is None,
        'held_age_seconds': seconds_since(row.get('updated_at') or row.get('created_at'), now),
        'holder_last_write_at': holder_last_write(row, actor),
        'holder_last_write_seconds': idle_seconds,
        'flags': flags,
        'waits_unreadable_reason': unreadable,
        'pending_review_items': pending_items,
        'redelivered': redelivered,
        'contribution_id': contribution.get('comment_id') if isinstance(contribution, dict) else None,
    }


def _review(row, task, evidence, revert_map, revert_problems, operators, journal):
    """The shared review projection for one row, or ``(None, message)`` when it is malformed."""
    from work import workflow
    scopes = evidence.get(task)
    try:
        return workflow(row, scopes, operators=operators, reverts=revert_map.get(task, []),
                        journal=journal, invalid_reverts=revert_problems.get(task)), None
    except ValueError as error:
        return None, str(error)[:300]


def read(rows, actor, registry, args, now=None, operators=None, journal=None, scope='all',
         comment_authority=None, project=None, authority_state=None, extra_live_sessions=None,
         comment_caller=None):
    """The bounded lanes page. ``rows`` is the export, ``registry`` the session registry.

    ``scope`` is ``'all'`` on the host route and the bound-key coordinator route, and
    ``'own'`` on the contributor route: ``'own'`` filters the page to the caller's own
    lane before the page is counted and cut, so another lane's row is never read out.
    """
    parsed = parse_args(args)
    if now is None:
        now = datetime.now(timezone.utc)
    threshold = parsed.idle_minutes * 60
    from lane_state import parse_moment
    from lifecycle import integration_evidence
    from review_state import reverts_by_task
    from reserved_comments import is_record_anchor
    from coordination import is_merge_slot
    evidence = {item['id']: item['scopes'] for item in integration_evidence(rows)
                if isinstance(item, dict) and item.get('id')}
    if journal is not None:
        revert_map, revert_problems = reverts_by_task(rows, operators, journal)
    else:
        revert_map, revert_problems = {}, {}
    names = registry_names(registry)
    live_sessions = live_session_actors(registry)
    if extra_live_sessions:
        live_sessions.update(a.strip() for a in extra_live_sessions
                             if isinstance(a, str) and a.strip())
    project_id = project or (journal.name if journal is not None else None)
    # kittrial-5bb.678 (PLAN-678-r7 5.3, 6.1, 6.4): one lane-file read for the page; an event whose coordinator no
    # longer holds coordinate is unrouted (no move).
    from lanefile.routing import lane_file_waiting
    import waits as waits_mod
    resolver_cache = []

    def holds_coordinate(who):
        if comment_authority is not None:
            return comment_authority(who)
        if not resolver_cache:              # built only when an event needs routing
            resolver_cache.append(waits_mod._AuthorityResolver(project_id, operators, (registry or {}).get('owners'),
                                                               authority_state))
        return resolver_cache[0].matches(who, 'coordinator')
    lane_file, _lane_file_diag = lane_file_waiting(journal, [r for r in rows if isinstance(r, dict)],
                                                   holds_coordinate=holds_coordinate)
    from fault_clear import host_journal as fault_journal, open_faults
    faults = open_faults([row for row in rows if isinstance(row, dict)],
                         fault_journal(journal)[0] if journal is not None else None)
    groups = {}
    notice_groups = {}
    from task_assignment import notices as assignment_notices, parse_comment
    for row in rows:
        if not isinstance(row, dict) or not row.get('id') or row.get('malformed'):
            continue
        if row.get('issue_type') in ('event', 'gate') or is_merge_slot(row) or is_record_anchor(row):
            continue
        project_name=journal.name if journal is not None else ''
        involved=set()
        for comment in row.get('comments') or []:
            notice=parse_comment(comment,project=project_name,task=row['id'])
            if notice:involved.update(x for x in (notice['from'],notice['to']) if x)
        for who in involved:
            block=assignment_notices(row,project_name,who)
            if block['total']:
                group=notice_groups.setdefault(who,{'items':[],'total':0})
                group['items'].extend(block['items']);group['total']+=block['total']
        if row.get('status') == 'closed' or not row.get('assignee'):

            continue
        task = str(row['id'])
        holder = row['assignee']
        group = groups.setdefault(holder, [])
        group.append((task, row))
    lanes = []
    from briefing import comment_author_allowed
    if comment_authority is None:
        comment_authority = lambda author: comment_author_allowed(author,operators,(registry or {}).get('owners'))
    for holder, held in groups.items():
        held.sort(key=lambda item: item[0])
        entries = []
        for task, row in held:
            review, error = _review(row, task, evidence, revert_map, revert_problems, operators, journal)
            entries.append(held_task(row, task, holder, now, threshold, review=review, error=error,
                                     comment_authority=comment_authority, operators=operators,
                                     owners=(registry or {}).get('owners'), authority_state=authority_state,
                                     project=project_id, journal=journal, comment_caller=comment_caller,
                                     lane_file=lane_file.get(task)))
        retired = holder_retired(holder, live_sessions=live_sessions, project=project_id,
                                 authority_state=authority_state, operators=operators, now=now)
        if retired:
            for entry in entries:
                if 'holder_retired' not in entry['flags']:
                    entry['flags'].append('holder_retired')
        flags = {}
        for name in FLAG_NAMES:
            named = [entry['task'] for entry in entries if name in entry['flags']]
            if named:
                flags[name] = named
        last_write = lane_writes(rows, registry, holder)
        # A due timer whose lane has not acted (kittrial-5bb.509): the coordinator
        # trigger's own rule, computed here where the lane's newest write anywhere (any
        # task, plus registry activity) is known -- acting on ANY task after the due
        # instant means the lane woke. The grace is the read's idle threshold, the same
        # argument the other flags take. timer_due is not one of FLAG_NAMES: it is the
        # coordinator wait's trigger, not a lane-board flag.
        for entry in entries:
            if not entry.get('not_before'):
                continue
            try:
                wake = parse_moment(entry['not_before'], 'not_before')
            except ValueError:
                continue
            entry['timer_due'] = (wake <= now
                                  and (now - wake).total_seconds() >= threshold
                                  and (last_write is None or last_write < wake))
        lanes.append({
            'lane': names.get(holder, holder),
            'actor': holder,
            'idle': False,
            'held': entries,
            'state': None,
            'waiting_on': None,
            'expect_by': None,
            'inferred': False,
            'state_since': None,
            'state_age_seconds': None,
            'last_write': last_write.isoformat().replace('+00:00', 'Z') if last_write else None,
            'last_write_age_seconds': None if last_write is None else max(0, int((now - last_write).total_seconds())),
            'waiting_too_long': 'waiting_too_long' in flags,
            'expect_by_passed': 'expect_by_passed' in flags,
            'your_move_idle': 'your_move_idle' in flags,
            'holder_retired': 'holder_retired' in flags,
            'flag_tasks': flags,
        })
    # Lanes that hold nothing: every registered session whose newest write anywhere is
    # inside the idle window is listed idle with the age of that write, so "who is free"
    # is answered by the same read.
    window = IDLE_WINDOW_HOURS * 3600
    for holder, name in sorted(names.items()):
        if holder in groups:
            continue
        last_write = lane_writes(rows, registry, holder)
        if last_write is None:
            continue
        age = max(0, int((now - last_write).total_seconds()))
        if age > window:
            continue
        lanes.append({
            'lane': name,
            'actor': holder,
            'idle': True,
            'held': [],
            'state': 'idle',
            'waiting_on': None,
            'expect_by': None,
            'inferred': False,
            'state_since': None,
            'state_age_seconds': None,
            'last_write': last_write.isoformat().replace('+00:00', 'Z'),
            'last_write_age_seconds': age,
            'waiting_too_long': False,
            'expect_by_passed': False,
            'your_move_idle': False,
            'holder_retired': False,
            'flag_tasks': {},
        })
    existing={lane['actor'] for lane in lanes}
    for holder in sorted(set(notice_groups)-existing):
        lanes.append(dict(lane=names.get(holder,holder),actor=holder,idle=False,held=[],
                          state=None,waiting_on=None,expect_by=None,inferred=False,state_since=None,
                          state_age_seconds=None,last_write=None,last_write_age_seconds=None,
                          waiting_too_long=False,expect_by_passed=False,your_move_idle=False,
                          holder_retired=False,flag_tasks={}))
    # A raised fault is shown even for a lane that holds nothing and wrote long ago: it stays
    # until a coordinator clears it, so it must not depend on the lane being otherwise listed.
    existing={lane['actor'] for lane in lanes}
    for holder in sorted(set(faults)-existing):
        lanes.append(dict(lane=names.get(holder,holder),actor=holder,idle=False,held=[],
                          state=None,waiting_on=None,expect_by=None,inferred=False,state_since=None,
                          state_age_seconds=None,last_write=None,last_write_age_seconds=None,
                          waiting_too_long=False,expect_by_passed=False,your_move_idle=False,
                          holder_retired=False,flag_tasks={}))
    for lane in lanes:
        fault = faults.get(lane['actor'])
        if fault is None:
            lane['needs_investigation'] = None
        else:
            raised = moment(fault['since']) if isinstance(fault['since'], str) else None
            lane['needs_investigation'] = dict(
                fault, age_seconds=None if raised is None else max(0, int((now - raised).total_seconds())))
    for lane in lanes:
        holder_notices=notice_groups.get(lane['actor'])
        if holder_notices:
            kept=holder_notices['items'][:20]
            lane['assignment_notices']={'items':kept,'total':holder_notices['total'],
                                        'omitted':max(0,holder_notices['total']-len(kept))}
    # kittrial-5bb.397: each lane carries the count of its worker waits that woke with
    # nothing to act on in the last 24 hours, and the newest one's task and trigger.
    # Additive fields; they are not lane flags and they are not in the coordinator's
    # stable move fields, so no existing row or fingerprint changes because of them.
    if journal is not None:
        import wake_log
        wakes=wake_log.summaries(journal,[lane.get('actor') for lane in lanes],now=now)
        for lane in lanes:
            summary=wakes.get(lane.get('actor')) or wake_log.DEFAULT_SUMMARY
            lane['empty_wakes_24h']=summary.get('empty_wakes_24h',0)
            lane['empty_wake_task']=summary.get('empty_wake_task')
            lane['empty_wake_trigger']=summary.get('empty_wake_trigger')
            lane['empty_wake_at']=summary.get('empty_wake_at')
    else:
        for lane in lanes:
            lane['empty_wakes_24h']=0
            lane['empty_wake_task']=None
            lane['empty_wake_trigger']=None
            lane['empty_wake_at']=None
    if scope == 'own':
        lanes = [row for row in lanes if row['actor'] == actor]
    lanes.sort(key=lambda row: (0 if row['needs_investigation'] else 1, 0 if row['held'] else 1, 0 if row['flag_tasks'] else 1,
                                str(row['lane']), str(row['actor'])))
    page = lanes[parsed.offset:parsed.offset + parsed.limit]
    result = {
        'schema': 'lanes-v1',
        'generated_at': now.astimezone(timezone.utc).isoformat().replace('+00:00', 'Z'),
        'idle_minutes': parsed.idle_minutes,
        'scope': scope,
        'total': len(lanes),
        'items': page,
        'next_offset': parsed.offset + parsed.limit if parsed.offset + parsed.limit < len(lanes) else None,
        'flags': dict({name: sum(1 for row in lanes if row.get(name)) for name in FLAG_NAMES},
                      needs_investigation=sum(1 for row in lanes if row.get('needs_investigation'))),
        'coverage': COVERAGE,
    }
    if not isinstance(authority_state, dict):
        result['holder_retired_unknown'] = True
    return result
