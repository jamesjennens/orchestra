#!/usr/bin/env python3
"""The reserved ``Kind: lane-state-v1`` record (kittrial-5bb.263).

One small JSON object written beside a checkpoint in the same act, as
``docs/LANE_BOARD_DESIGN.md`` section 1 specifies: ``schema_version`` (1), ``task``,
``checkpoint`` (the comment id of the checkpoint written with it), ``state``,
``waiting_on`` and ``expect_by``. It is deliberately NOT part of the checkpoint object:
``briefing.checkpoint_problems`` builds a closed field set, and it stays closed. The
checkpoint writer pops the optional sibling ``lane_state`` key out of the payload file
before that check, so nothing existing grows a key and no older reader has to know this
record to keep reading and re-checkpointing a task.

Two properties follow from the separate form and are both tested:

* the prefix is in :data:`reserved_comments.RESERVED`, so a contributor's raw
  ``comments add`` can never write one, while the checkpoint writer posts it through the
  internal run path that also writes the checkpoint; and
* the kind is deliberately not in ``reserved_comments.RECORD_COMMENT_FAMILIES`` and
  anchors no row, so every surface -- an older kit included -- reads the comment as
  ordinary text and shows it in ``history``.

Every rule refuses rather than coerces: no person is inferred, no actor is turned into a
role, and a past ``expect_by`` is accepted (and flagged on read, ``expect_by_passed``)
while only an unparseable one is refused.

``not_before`` (kittrial-5bb.509) is the holder's own wake time: a strictly future
moment, at most :data:`NOT_BEFORE_MAX_AHEAD` ahead, set only by the task's holder (a
coordinator asks the holder in a comment; the checkpoint writer refuses anybody else's).
Both rules are WRITE-time rules, taken against an injected clock, so a READ stays
time-independent: the moment ``not_before`` has passed the record is still usable, and
only an unparseable value is refused on read exactly as ``expect_by`` is. A later record
without the field clears the timer.
"""
import json
import re
from datetime import datetime, timedelta, timezone

from field_limits import check_text

import record_json
from requirements import canonical_bytes
from reserved_comments import LANE_STATE_PREFIX as PREFIX, _reserved_prefix_view

SCHEMA_VERSION = 1
#: The declared states. The four ``waiting-*`` values are the waiting states
#: (:data:`WAITING_STATES`). Three of them wait on someone else (:data:`WAITING_ON_STATES`):
#: ``waiting_on`` is required with those and refused with any other state.
#: ``waiting-on-own-job`` (kittrial-5bb.588) waits on the worker's OWN job (a test run, a
#: build): it requires ``job`` instead, refuses ``waiting_on``, and is never a question for
#: the coordinator.
OWN_JOB_STATE = 'waiting-on-own-job'
STATES = ('working', 'waiting-on-coordinator', 'waiting-on-review', 'waiting-on-user', OWN_JOB_STATE,
          'idle', 'needs-investigation')
#: Every state that is a wait (nudges, lane aging and the board count all four).
WAITING_STATES = tuple(state for state in STATES if state.startswith('waiting-'))
#: The waits that name somebody else: these, and only these, need ``waiting_on``.
WAITING_ON_STATES = tuple(state for state in WAITING_STATES if state != OWN_JOB_STATE)
#: The roles ``waiting_on`` may name instead of an actor id. The flag keys off the role;
#: an actor id is shown beside it and is never converted into a role by guessing.
ROLES = ('coordinator', 'reviewer', 'user')
#: kittrial-5bb.663 (A): the roles the checkpoint writer resolves to one actor. ``user`` is not
#: resolved (ruling Q4): no record field names the human a lane waits on.
ACTOR_ROLES = ('coordinator', 'reviewer')
#: The warning week, measured from the switch's flip time in its audit record (ruling Q5).
ACTOR_WEEK = timedelta(days=7)
#: The off-state message, DEFER-style (like DEFER_WRITE_OFF below): the rollback limit is named.
ACTOR_WRITE_OFF = (
    'waiting_on_actor_writes is OFF (the installation default): no waiting_on_actor is written and a lane '
    'names its role word as today. An older kit refuses a record that carries waiting_on_actor (unknown '
    'fields), so enable it only after the rollback target reads the field.'
)
#: The bound shared with every other actor-shaped field in the kit (field_limits).
WAITING_ON_LIMIT = 96
CHECKPOINT_LIMIT = 128
#: An actor id as the endpoint and the session registry accept one.
ACTOR = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.@/-]{0,95}')

#: ``needs-investigation`` (kittrial-5bb.398) is an out-of-band process-fault flag, not a wait:
#: it carries a required one-line ``reason`` and an optional ``about_task``, refuses
#: ``waiting_on``, and stays shown on the lane board until a coordinator clears it
#: (fault_clear.py). The reason is untrusted text: bounded here, escaped when shown.
FAULT_STATE = 'needs-investigation'
REASON_LIMIT = 300
#: ``job`` (kittrial-5bb.588): one printable line naming the worker's own job, untrusted
#: text like ``reason``: bounded here, escaped when shown.
JOB_LIMIT = 120
#: With no ``expect_by`` a ``waiting-on-own-job`` is overdue this long after the state began.
OWN_JOB_DEFAULT_EXPECT = timedelta(hours=4)
#: kittrial-5bb.588 r3 (expect-by-cap): an own-job ``expect_by`` is at most this far after the record is written,
#: as ``not_before`` is bounded, so a lane that died mid-wait is flagged within a day. A later value is refused at
#: write; one that reached a record anyway is clamped on the board to this long after the episode began.
OWN_JOB_EXPECT_MAX_AHEAD = timedelta(hours=24)
TASK_ID = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,160}')

#: ``local_fact`` (kittrial-5bb.588): what the worker saw LOCALLY (its job finished, a time reached, a file
#: appeared). It rides in the lane-state record, never in the checkpoint object, so an older kit that does not know
#: it refuses only this record (the board shows no declared state) and the checkpoint chain stays readable. It is
#: only the worker's statement: it changes no review state and no lifecycle fact. Allowed with ANY state. Closed object.
LOCAL_FACT_KINDS = ('job-finished', 'job-failed', 'job-partial', 'time-reached', 'file-seen')
LOCAL_FACT_KEYS = ('kind', 'what', 'at', 'detail')
LOCAL_FACT_WHAT_LIMIT = 160
LOCAL_FACT_DETAIL_LIMIT = 300
LOCAL_FACT_AT = re.compile(
    r'\d{4}-\d{2}-\d{2}[Tt]\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:[Zz]|[+-]\d{2}:?\d{2})\Z')

REQUIRED_FIELDS = ('schema_version', 'task', 'state')
#: ``checkpoint`` is NOT sent in the request: the writer sets it to the comment id it
#: publishes, which is the only way the record can be guaranteed to name the task's
#: newest checkpoint at write time. ``waiting_on`` and ``expect_by`` are optional by
#: rule. ``reason`` and ``about_task`` belong to ``needs-investigation`` only, ``job`` to
#: ``waiting-on-own-job`` only, ``local_fact`` allows any state, and ``defer_reason`` needs ``not_before``.
#: Older records omit fields they did not use. The schema version stays 1.
OPTIONAL_FIELDS = ('checkpoint', 'waiting_on', 'expect_by', 'not_before', 'reason', 'about_task', 'job', 'local_fact',
                   'defer_reason', 'waiting_on_actor')
FIELDS = REQUIRED_FIELDS + OPTIONAL_FIELDS

#: A ``not_before`` may be set at most this far ahead (kittrial-5bb.509): a wake time is
#: a short commitment, not a calendar. The bound is named in the refusal.
NOT_BEFORE_MAX_AHEAD = timedelta(days=14)
#: The shape a ``not_before`` must have at WRITE: a full ISO-8601 time with seconds and
#: an offset. The blocking wait parses the value back to the second to cap its sleep, so
#: a value without seconds is a date-and-minute, not a wake time. Read stays structural
#: (``parse_moment`` only), so an older foreign record without seconds stays usable.
NOT_BEFORE_SHAPE = re.compile(
    r'\d{4}-\d{2}-\d{2}[Tt ]\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:[Zz]|[+-]\d{2}:?\d{2})\Z')


def parse_moment(value, label='expect_by'):
    """A timezone-aware ISO-8601 time, or raise. A PAST moment is a moment.

    The same reading ``activity.parse_moment`` gives every other time in the kit: a
    trailing ``Z`` is accepted as ``+00:00``, a naive value is refused because a wait
    state with no offset cannot be aged, and nothing else is guessed.
    """
    if not isinstance(value, str) or not value.strip():
        raise ValueError('%s must be ISO-8601 with an offset, such as 2026-10-12T04:00:00+00:00' % label)
    text = value.strip()
    if text.endswith(('Z', 'z')):
        text = text[:-1] + '+00:00'
    try:
        moment = datetime.fromisoformat(text)
    except ValueError:
        raise ValueError('%s is not ISO-8601 with an offset: %r' % (label, value)) from None
    if moment.tzinfo is None or moment.utcoffset() is None:
        raise ValueError('%s must carry a timezone offset or Z, so the wait can be aged: %r' % (label, value))
    try:
        return moment.astimezone(timezone.utc)
    except OverflowError:
        raise ValueError('%s is out of representable UTC range: %r' % (label, value)) from None


def due_moment(value, label='due_at'):
    """Validate a bounded deadline independently of any caller's clock."""
    if not isinstance(value, str) or len(value) > 40 or not re.fullmatch(
        r'\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:Z|[+-]\d{2}:\d{2})', value, re.ASCII
    ):
        raise ValueError('%s must be an ISO-8601 timestamp with an offset' % label)
    try:
        return parse_moment(value, label)
    except (ValueError, OverflowError):
        raise ValueError('%s must be an ISO-8601 timestamp with an offset' % label) from None


def _waiting_on_problems(value):
    if not isinstance(value, str) or not value.strip():
        return ['Invalid lane state: waiting_on must be a role (%s) or an actor id' % ', '.join(ROLES)]
    if len(value) > WAITING_ON_LIMIT:
        return ['Invalid lane state: waiting_on is longer than %d characters' % WAITING_ON_LIMIT]
    if value in ROLES or ACTOR.fullmatch(value):
        return []
    if not value.isprintable():
        return ['Invalid lane state: waiting_on must be a role (%s) or an actor id, not text with control '
                'characters' % ', '.join(ROLES)]
    return ['Invalid lane state: waiting_on must be a role (%s) or an actor id; %r is neither, and this kit '
            'infers no person' % (', '.join(ROLES), value)]


def display_reason(value):
    """A fault reason made safe to show: clipped to the limit before and after escaping, every non-printable character
    (newline, control, bidirectional override) written as an escape, never executed or folded
    into the surrounding line. The recorded text is never trusted to have been checked."""
    text = str(value if value is not None else '')[:REASON_LIMIT]
    shown = ''.join(ch if ch.isprintable() else ch.encode('unicode_escape').decode('ascii') for ch in text)
    return shown[:REASON_LIMIT]


def display_job(value):
    """A job line made safe to show: clipped, every non-printable character written as an escape."""
    text = str(value if value is not None else '')[:JOB_LIMIT]
    shown = ''.join(ch if ch.isprintable() else ch.encode('unicode_escape').decode('ascii') for ch in text)
    return shown[:JOB_LIMIT]


def _job_problems(value):
    if not isinstance(value, str) or not value.strip():
        return ['Invalid lane state: job must be one line of text naming your own job']
    if len(value) > JOB_LIMIT:
        return ['Invalid lane state: job is longer than %d characters' % JOB_LIMIT]
    if not value.isprintable():
        return ['Invalid lane state: job must be one line without newlines, control or direction characters']
    return []


def local_fact_problems(value):
    """Every problem with a ``local_fact`` object, as lane-state sentences."""
    if not isinstance(value, dict):
        return ['Invalid lane state: local_fact must be an object with kind, what and at (and optionally detail)']
    found = []
    unknown = sorted(str(key)[:40] for key in set(value) - set(LOCAL_FACT_KEYS))
    missing = [key for key in ('kind', 'what', 'at') if key not in value]
    if unknown:
        found.append('Invalid lane state: local_fact unknown fields: ' + ', '.join(unknown[:10]))
    if missing:
        found.append('Invalid lane state: local_fact missing fields: ' + ', '.join(missing))
    if 'kind' in value:
        try:
            known = value['kind'] in LOCAL_FACT_KINDS
        except TypeError:
            known = False
        if not known:
            found.append('Invalid lane state: local_fact.kind must be one of ' + ', '.join(LOCAL_FACT_KINDS))
    for key, limit in (('what', LOCAL_FACT_WHAT_LIMIT), ('detail', LOCAL_FACT_DETAIL_LIMIT)):
        if key not in value:
            continue
        try:
            check_text(value[key], 'local_fact.' + key, limit)
            # kittrial-5bb.588 r2 (m2): both texts are one printable line. str.isprintable refuses
            # every control (C0 with newline and tab, DEL, C1), format characters (bidi overrides
            # and isolates) and line/paragraph separators.
            if not value[key].isprintable():
                raise ValueError('local_fact.%s must be one line without newlines, control or direction '
                                 'characters' % key)
        except ValueError as error:
            found.append(str(error))
    if 'at' in value:
        moment = value['at']
        if not isinstance(moment, str) or not LOCAL_FACT_AT.fullmatch(moment.strip()):
            found.append('Invalid lane state: local_fact.at must be ISO-8601 with seconds and an offset, such as '
                         '2026-11-05T17:30:00Z')
        else:
            try:
                parse_moment(moment.strip(), 'local_fact.at')
            except ValueError:
                found.append('Invalid lane state: local_fact.at is not a real time')
    return found


def display_local_fact(value):
    """The one line a surface shows for a stored local_fact: ``Observed locally: <what> (<kind>) at <at>``.

    Untrusted text: clipped to its limit and every non-printable character written as an escape."""
    if not isinstance(value, dict):
        return None

    def safe(item, limit):
        shown = str(item if item is not None else '')[:limit]
        return ''.join(ch if ch.isprintable() else ch.encode('unicode_escape').decode('ascii') for ch in shown)
    return 'Observed locally: %s (%s) at %s' % (safe(value.get('what'), LOCAL_FACT_WHAT_LIMIT),
                                                 safe(value.get('kind'), 24), safe(value.get('at'), 40))


def _reason_problems(value):
    if not isinstance(value, str) or not value.strip():
        return ['Invalid lane state: reason must be one line of text saying what needs investigating']
    if len(value) > REASON_LIMIT:
        return ['Invalid lane state: reason is longer than %d characters' % REASON_LIMIT]
    if not value.isprintable():
        return ['Invalid lane state: reason must be one line without newlines, control or direction '
                'characters']
    return []


def _waiting_on_actor_problems(payload):
    value = payload['waiting_on_actor']
    if not (isinstance(payload.get('state'), str) and payload.get('state') in WAITING_ON_STATES
            and payload.get('waiting_on') in ACTOR_ROLES):
        return ['Invalid lane state: waiting_on_actor is refused unless waiting_on is a coordinator or reviewer '
                'role word in a waiting state; it names the one actor that role resolved to']
    if not isinstance(value, str) or not ACTOR.fullmatch(value):
        return ['Invalid lane state: waiting_on_actor must be an actor id']
    return []


def resolve_waiting_on_actor(payload, candidates):
    """``(actor, None)`` when the role word resolves to exactly one actor.

    ``(None, sentence)`` when it names no single actor (zero or two-plus candidates); the
    sentence says what to write instead. ``(None, None)`` when the record names no role this
    rule resolves (an actor id, ``user``, or no waiting state). ``candidates`` maps ``coordinator``
    and ``reviewer`` to the actor ids the caller found.
    """
    if not isinstance(payload, dict) or payload.get('state') not in WAITING_ON_STATES:
        return None, None
    role = payload.get('waiting_on')
    if role not in ACTOR_ROLES:
        return None, None
    found = sorted(set(str(who) for who in ((candidates or {}).get(role) or []) if who))
    if len(found) == 1:
        return found[0], None
    if role == 'coordinator':
        if not found:
            detail = 'this project has no coordinator'
        else:
            detail = 'this project has %d coordinators' % len(found)
        return None, ("waiting_on 'coordinator' names no single actor (%s); write waiting_on as the actor id "
                      "you are waiting on, not the role word." % detail)
    if not found:
        detail = 'the open review request has no invited reviewer'
    else:
        detail = 'the open review request has %d invited reviewers' % len(found)
    return None, ("waiting_on 'reviewer' names no single actor (%s); write waiting_on as that reviewer's actor "
                  "id, or ask the coordinator to invite one." % detail)


def actor_write_rule(flip_at, now):
    """``'silent'``, ``'warn'`` or ``'refuse'`` for a record that names no single actor, with the switch on.

    The week runs from ``flip_at``, the switch's flip time from its audit record. Before a known
    flip nothing is said (ruling Q5, kittrial-5bb.663 r2 cx10). An unreadable flip time (``None``)
    never refuses: it warns. The comparison is on the elapsed time, so a flip near the end of the
    calendar does not overflow when a week is added to it.
    """
    if flip_at is None or now is None:
        return 'warn'
    if now < flip_at:
        return 'silent'
    return 'refuse' if now - flip_at >= ACTOR_WEEK else 'warn'


def apply_waiting_on_actor(payload, candidates, *, enabled, flip_at=None, now=None):
    """``(payload, warnings)``: the one entry the checkpoint writers call for ``waiting_on_actor``.

    A request may not carry the field (the writer sets it). With the switch off nothing is added
    and nothing is warned or refused. With it on, a resolved role gets the field beside its role
    word; an unresolved one warns inside the week and is refused after it.
    """
    if 'waiting_on_actor' in payload:
        raise ValueError('waiting_on_actor is written by the checkpoint writer; omit it from the request')
    if not enabled:
        return payload, []
    actor, sentence = resolve_waiting_on_actor(payload, candidates)
    if actor is not None:
        return dict(payload, waiting_on_actor=actor), []
    if sentence is None:
        return payload, []
    rule = actor_write_rule(flip_at, now)
    if rule == 'refuse':
        raise ValueError(sentence)
    if rule == 'silent':
        return payload, []
    return payload, [sentence]


def problems(payload, task, checkpoint=None, now=None, began=None):
    """Every problem with one lane-state payload, in order, so one refusal names them all.

    ``checkpoint`` is the comment id of the checkpoint this record is written with. When
    it is ``None`` the record is being validated BEFORE that write (the id does not exist
    yet), so the field may be absent or present; the writer compares a supplied value to
    the id it publishes and refuses a mismatch, which is the "it is not the task's newest
    at write time" rule. When ``checkpoint`` is given, the field must be present and equal.

    ``now`` is the WRITE-time clock (kittrial-5bb.509). ``None`` -- the read path, and
    ``newest`` with it -- checks ``not_before`` structurally only, so a record whose wake
    time has passed stays usable; the writer passes a clock and the future-and-bounded
    rules apply. Tests inject ``now``; only the writers supply the real clock.

    ``began`` (kittrial-5bb.588 r4) is when the own-job wait this record continues began
    (:func:`own_job_write_began`); the 24-hour cap on its ``expect_by`` is measured from
    it, the instant the board clamps from. ``None`` measures from ``now``.
    """
    if not isinstance(payload, dict):
        return ['Invalid lane state: expected a JSON object']
    found = []
    unknown = sorted(set(payload) - set(FIELDS))
    missing = sorted(field for field in REQUIRED_FIELDS if field not in payload)
    if unknown:
        found.append('Invalid lane state: unknown fields: ' + ', '.join(unknown))
    if missing:
        found.append('Invalid lane state: missing fields: ' + ', '.join(missing))
    if 'schema_version' in payload and (type(payload['schema_version']) is not int
                                        or payload['schema_version'] != SCHEMA_VERSION):
        found.append('Invalid lane state: schema_version must be integer %d' % SCHEMA_VERSION)
    if 'task' in payload and payload['task'] != task:
        found.append('Invalid lane state: task mismatch (the record names %r, this checkpoint is on %r)'
                     % (payload.get('task'), task))
    state = payload.get('state')
    if 'state' in payload and state not in STATES:
        found.append('Invalid lane state: state must be one of ' + ', '.join(STATES))
    if 'checkpoint' in payload:
        value = payload['checkpoint']
        if checkpoint is None:
            # The request may not assert it: the writer knows the id only once it has
            # published the checkpoint, and the record must name the newest at write time.
            found.append('Invalid lane state: checkpoint is written by the checkpoint writer (the comment id '
                         'the same act publishes); omit it from the request and the writer sets it')
        elif not isinstance(value, str) or not value.strip() or len(value) > CHECKPOINT_LIMIT:
            found.append('Invalid lane state: checkpoint must be the comment id of the checkpoint written '
                         'with this record')
        elif value != checkpoint:
            found.append('Invalid lane state: checkpoint names %r, not the checkpoint this write just '
                         'published; the checkpoint write is the only writer, so a record cannot name '
                         'another checkpoint' % (value,))
    elif checkpoint is not None:
        found.append('Invalid lane state: checkpoint is missing; the writer sets it to the checkpoint it '
                     'publishes')
    waiting_on = payload.get('waiting_on')
    if state == OWN_JOB_STATE:
        if waiting_on is not None:
            found.append('Invalid lane state: waiting_on is refused when state is %r; you wait on your own '
                         'job, so name it in job' % state)
        if 'job' not in payload:
            found.append('Invalid lane state: job is required when state is %r' % state)
        else:
            found.extend(_job_problems(payload['job']))
    elif 'job' in payload:
        found.append('Invalid lane state: job is refused when state is %r; it belongs to %r'
                     % (state, OWN_JOB_STATE))
    if state == OWN_JOB_STATE:
        pass
    elif isinstance(state, str) and state in WAITING_ON_STATES:
        if waiting_on is None:
            found.append('Invalid lane state: waiting_on is required when state is %r' % state)
        else:
            found.extend(_waiting_on_problems(waiting_on))
    elif waiting_on is not None:
        found.append('Invalid lane state: waiting_on is refused when state is %r; it names who is waited on '
                     'and is required only with a waiting state' % (state,))
    if 'waiting_on_actor' in payload:
        found.extend(_waiting_on_actor_problems(payload))
    if state == FAULT_STATE:
        if 'reason' not in payload:
            found.append('Invalid lane state: reason is required when state is %r' % state)
        else:
            found.extend(_reason_problems(payload['reason']))
        if 'about_task' in payload and (not isinstance(payload['about_task'], str)
                                        or not TASK_ID.fullmatch(payload['about_task'])):
            found.append('Invalid lane state: about_task must be a task id')
        if 'not_before' in payload:
            # A fault is not a wait (kittrial-5bb.398); a wake time belongs to a lane that
            # waits, and a raised fault is cleared by a coordinator, not by a timer.
            found.append('Invalid lane state: not_before is refused when state is %r; a fault '
                         'is not a wait' % state)
    else:
        for name in ('reason', 'about_task'):
            if name in payload:
                found.append('Invalid lane state: %s is refused when state is %r; it belongs to %r'
                             % (name, state, FAULT_STATE))
    if 'local_fact' in payload:
        found.extend(local_fact_problems(payload['local_fact']))
    if 'defer_reason' in payload:
        if 'not_before' not in payload:
            found.append('Invalid lane state: defer_reason needs not_before')
        else:
            found.extend(problem.replace('reason', 'defer_reason') for problem in _reason_problems(payload['defer_reason']))
    if 'expect_by' in payload:
        try:
            expected = parse_moment(payload['expect_by'])
        except ValueError as error:
            found.append('Invalid lane state: ' + str(error))
        else:
            start = began if began is not None else now
            if start is not None and payload.get('state') == OWN_JOB_STATE \
                    and expected - start > OWN_JOB_EXPECT_MAX_AHEAD:
                hours = int(OWN_JOB_EXPECT_MAX_AHEAD.total_seconds() // 3600)
                found.append('Invalid lane state: expect_by of a %s wait is more than %d hours ahead of the '
                             "wait's start: it must be within %d hours after this wait began (%s). A repost does "
                             'not restart the wait; to wait longer, end it with another state (for example '
                             'working) and declare a new wait'
                             % (OWN_JOB_STATE, hours, hours, start.isoformat().replace('+00:00', 'Z')))
    if 'not_before' in payload:
        try:
            moment = parse_moment(payload['not_before'], 'not_before')
        except ValueError as error:
            found.append('Invalid lane state: ' + str(error))
        else:
            if now is not None and not NOT_BEFORE_SHAPE.fullmatch(str(payload['not_before']).strip()):
                found.append('Invalid lane state: not_before must be a full ISO-8601 time with '
                             'seconds and an offset, such as 2026-11-05T17:30:00Z')
            elif now is not None:
                if moment <= now:
                    found.append('Invalid lane state: not_before must be strictly in the future, '
                                 'so the lane has something to wake for')
                elif moment - now > NOT_BEFORE_MAX_AHEAD:
                    found.append('Invalid lane state: not_before is more than %d days ahead; a '
                                 'wake time is set at most %d days out'
                                 % (NOT_BEFORE_MAX_AHEAD.days, NOT_BEFORE_MAX_AHEAD.days))
    return found


def validate(payload, task, checkpoint=None, now=None, began=None):
    """Return ``payload`` when it is a valid lane-state record for ``task``, else raise."""
    found = problems(payload, task, checkpoint, now=now, began=began)
    if found:
        raise ValueError('; '.join(found))
    return payload


def is_record(text):
    """True when a comment body is a ``Kind: lane-state-v1`` record, lookalikes included.

    The BOM/CRLF view is the same one the reserved-prefix guard uses, so a body that is a
    lookalike is recognised here too (it can never be written raw in the first place).
    """
    if not isinstance(text, str):
        return False
    return any(view.startswith(PREFIX) for view in (text, _reserved_prefix_view(text)))


def parse(text):
    """The payload object of a lane-state-v1 body, or ``None``.

    ``None`` means "not this record" or "this record is malformed": a reader drops an
    unusable record exactly as it drops an invalid checkpoint from the linked chain, so
    one bad comment never fails the whole read.
    """
    if not is_record(text):
        return None
    try:
        # record_json.loads: a comment body is other people's text, so it is read through
        # the same bounded guard every other record comment uses (a too-deep one raises,
        # and this drops it like an invalid checkpoint rather than failing the whole read).
        payload = record_json.loads(_reserved_prefix_view(text)[len(PREFIX):])
    except (RecursionError, TypeError, ValueError):
        return None
    return payload if isinstance(payload, dict) else None


def _stamp(comment):
    value = comment.get('created_at') if isinstance(comment, dict) else None
    return str(value or '')


def newest(comments, task):
    """``(record_comment, payload, checkpoint_comment)`` for the newest USABLE record.

    Usable means: the body parses, every field is valid for this task, and the checkpoint
    it names is a comment on this task -- so a record can never be shown beside a
    checkpoint it does not belong to. Malformed or unusable records are skipped, never
    raised, and so are needs-investigation records: a fault is its own channel (fault_clear)
    and is never the task's declared wait state; ``None`` means the task carries no usable record (an older checkpoint).
    """
    usable, comments = _usable(comments, task)
    if not usable:
        return None
    _, _, comment, payload = usable[-1]
    checkpoint = next(item for item in comments if str(item.get('id')) == payload['checkpoint'])
    return comment, payload, checkpoint


def own_job_episode_start(comments, task):
    """The checkpoint comment that began the newest record's own-job EPISODE (kittrial-5bb.588 r2, S4).

    An episode is the unbroken run of ``waiting-on-own-job`` records by one author on this task, read
    newest first. Re-posting the wait (a retrying wrapper, a re-checkpoint) does not restart its clock;
    a record of any other state, or by another author, ends the run. This is the rule .598 states for
    every wait, applied here to own-job only. ``None`` when the newest usable record is not an own-job wait.
    """
    usable, comments = _usable(comments, task)
    if not usable or usable[-1][3].get('state') != OWN_JOB_STATE:
        return None
    # r3 (note 1): a repost under a sub-label of the same actor (A/sub1) is the same author; r4 (note 1): so is
    # a sibling sub-label (A/sub1, then A/sub2). See same_episode_actor.
    author = usable[-1][2].get('author')
    first = usable[-1]
    for row in reversed(usable[:-1]):
        if row[3].get('state') != OWN_JOB_STATE or not same_episode_actor(row[2].get('author'), author):
            break
        first = row
    return next(item for item in comments if str(item.get('id')) == first[3]['checkpoint'])


def same_episode_actor(first, second):
    """Whether two record authors are one actor for an own-job episode (kittrial-5bb.588 r3 note 1, r4 note 1).

    The claim namespace rule every activity comparison uses (``briefing.same_activity_actor``: a parent
    and its sub-label), and also two sub-labels of one root (``A/sub1`` and ``A/sub2``). That is the safe
    direction: treating siblings as one actor keeps the episode's first start, so the clock never restarts
    early. A shared prefix without the slash (``A`` and ``Ax``) is still another actor.
    """
    from briefing import same_activity_actor
    if same_activity_actor(first, second):
        return True
    if not isinstance(first, str) or not isinstance(second, str) or '/' not in first or '/' not in second:
        return False
    return first.split('/', 1)[0] == second.split('/', 1)[0] != ''


def own_job_write_began(history, actor, now):
    """When the own-job wait that a new record by ``actor`` continues began (kittrial-5bb.588 r4, should 1).

    ``history`` is the task's usable lane records, oldest first, as ``(author, state, checkpoint_created_at)``.
    A new own-job record continues the newest unbroken run of own-job records by the same actor, so the run's
    first record dates it; otherwise it starts a new wait, at ``now``. A start that cannot be read gives
    ``now``: the board then treats the wait as not quiet (lanes.py), so the record is never quiet for long.
    """
    began = now
    for author, state, created_at in reversed(list(history or ())):
        if state != OWN_JOB_STATE or not same_episode_actor(author, actor):
            break
        try:
            began = parse_moment(created_at)
        except (TypeError, ValueError):
            return now
    return began


def native_history(comments, task):
    """The ``history`` of :func:`own_job_write_began` from a task's native comments."""
    usable, comments = _usable(comments, task)
    created = {str(item.get('id')): item.get('created_at') for item in comments}
    return [(row[2].get('author'), row[3].get('state'), created.get(row[3].get('checkpoint'))) for row in usable]


def _usable(comments, task):
    """``(records, comments)``: the usable records as ``(stamp, index, comment, payload)``, oldest first."""
    comments = [comment for comment in (comments or []) if isinstance(comment, dict)]
    ids = {str(comment.get('id')) for comment in comments if comment.get('id') is not None}
    usable = []
    for index, comment in enumerate(comments):
        payload = parse(comment.get('text'))
        if payload is None:
            continue
        named = payload.get('checkpoint')
        if not isinstance(named, str) or named not in ids:
            continue
        if problems(payload, task, named):
            continue
        if payload.get('state') == FAULT_STATE:
            continue
        usable.append((_stamp(comment), index, comment, payload))
    usable.sort(key=lambda row: (row[0], row[1]))
    return usable, comments


DEFER_WRITE_OFF = (
    'lane_state_defer_writes is off (the installation default). Omit defer_reason to keep the '
    'lane state readable by older kits. Enable it only after the rollback target reads the field.'
)


def defer_writes_enabled(root):
    """Read the operator's opt-in for writing deferral reasons. Readers always accept them."""
    from admin import deployment_document
    marker = root / 'deployment.private.json'
    return marker.is_file() and deployment_document(marker).get('lane_state_defer_writes') is True


def check_defer_write(payload, defer_writes):
    if 'defer_reason' in payload and not defer_writes:
        raise ValueError(DEFER_WRITE_OFF)


def record(payload, task, checkpoint, now=None):
    """The validated record dict that is written, with ``checkpoint`` set to the id."""
    written = dict(payload)
    written['checkpoint'] = checkpoint
    validate(written, task, checkpoint, now=now)
    return written


def body(payload, task, checkpoint, now=None):
    """The exact comment body the checkpoint writer posts for one lane-state record."""
    return PREFIX + canonical_bytes(record(payload, task, checkpoint, now=now)).decode()


def caller_fields(record_):
    """A lane-state record without ``waiting_on_actor``: the fields the caller authored (kittrial-5bb.663 r2 cx05)."""
    return {key: value for key, value in record_.items() if key != 'waiting_on_actor'}


def ensure(run, comments, actor, task, payload, checkpoint, now=None, *, defer_writes=False, resolve=None):
    """The lane-state record for this checkpoint, written now if it is not already there.

    A retry of a checkpoint request that was already recorded (``save_checkpoint``'s
    reconciled path) must not publish a second lane-state record, and a crash between the
    two writes leaves none: this completes it. Identity is the writing actor, the checkpoint
    it names and the fields the CALLER authored (``waiting_on_actor`` is the writer's and is
    not compared): an exact retry returns the stored record whatever the current policy would
    resolve to. A retry that would REVISE the caller's fields of an already-published
    checkpoint is refused, because a record is written only with its own checkpoint and names
    the newest checkpoint at that moment.

    ``resolve`` is called only when a record must be written, and returns the payload with its
    writer-derived field, so the resolution (and its refusal) happens only when it is needed and
    before the write. ``now`` is the write-time clock for ``not_before`` (kittrial-5bb.509).
    """
    wanted = record(payload, task, checkpoint, now=now)
    for comment in comments or []:
        if not isinstance(comment, dict) or comment.get('author') != actor:
            continue
        existing = parse(comment.get('text'))
        if existing is None or existing.get('checkpoint') != checkpoint:
            continue
        if caller_fields(existing) == caller_fields(wanted):
            return {'comment_id': str(comment.get('id')), 'reconciled': True}
        raise ValueError('The checkpoint was already published with a different lane state; a lane-state '
                         'record is written only with its own checkpoint and is never revised on a retry. '
                         'Write the change with a NEW checkpoint instead')
    if resolve is not None:
        payload = resolve()
        wanted = record(payload, task, checkpoint, now=now)
    check_defer_write(wanted, defer_writes)
    result = json.loads(run(['comments', 'add', task, body(payload, task, checkpoint), '--json']))
    return {'comment_id': str(result['id']), 'reconciled': False}
