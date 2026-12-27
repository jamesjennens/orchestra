#!/usr/bin/env python3
"""The one live-authority and operation-identity boundary shared by the HTTP service
and the canonical endpoint.

Two decisions in ``docs/HTTP_TRANSPORT_DESIGN.md`` are implemented here once and used
from both sides of the process seam:

* **Live authority** (:func:`decide`). Given a durable authority document and a
  request descriptor (token type, principal, project, capability), it derives the
  capability set from *current* state: session/credential validity, the issuer's live
  membership and role, and the credential's scopes. A worker credential can never
  hold more authority than its issuer currently holds, so membership removal or
  demotion stops that credential immediately. ``http_auth.Service`` uses this
  function for every route; ``endpoint.py`` calls it again immediately before the
  canonical effect, under the same cross-process lock (:func:`file_lock`) the HTTP
  service takes to persist authority changes. The authority document and lock are
  :class:`AuthorityConfig` values passed by the trusted HTTP service as endpoint
  launch arguments; they are never read from the request body. A revocation that
  commits first is therefore observed before the effect; a mutation that starts first
  completes.
* **Operation identity** (:class:`OperationJournal` + :func:`run_guarded`). Every
  canonical mutation carries a deterministic ``operation_id``, and the identity binds
  the authenticated principal and route as well as the request body. The endpoint
  reserves the identity durably *before* the effect and records the response envelope
  *with* it, inside the canonical coordination lock and the authority lock. A retry
  after a lost response replays the recorded envelope instead of repeating the effect;
  an identity reused by a different principal is a clean conflict; a retry whose first
  attempt never committed can still proceed after the reservation is released.
  Uncertainty is preserved, never converted into a duplicate: an exception that is not
  proven pre-effect keeps the reservation and reports ``124``. A refusal (bad
  attachment, task mismatch, malformed payload) raised before the effect's first
  native write through the injected runner is proven pre-effect: the identity is
  released and the real error keeps the canonical ``rc=2`` message. Identity
  retention is a **time-only**, tombstoned receipt policy: a committed receipt is
  replayable for its whole window and is compacted to a durable tombstone only once
  that window has genuinely closed, an uncertain reservation stays live (and fails
  closed) for the long window. Expiry and replay decisions use a *trusted* clock that
  holds a sudden forward step for :data:`JOURNAL_SUSPECT_SETTLE_SECONDS` before
  accepting it (see "Trusted clock" below); rows are stamped with the raw clock and
  reclaim/compaction run only while the clock is not suspect. Neither the byte budget
  nor the tombstone count can evict a live
  identity: the size is *reported* by :meth:`OperationJournal.stats` (and
  ``admin.py journal``) instead. Reclaim never *drops* an identity: the store is a
  SQLite database with one indexed row per identity, and an oversized response is kept
  as a digest instead of a body. The only admission bound is the live-identity count:
  when the journal genuinely cannot hold one more live identity the mutation fails
  closed (``124``, :class:`JournalFull`) with the pre-existing store untouched, so an
  exact retry is refused as expired rather than re-executed.

Trusted clock
-------------
Each store persists five values in its ``meta`` table: ``high_water`` (the largest raw
clock ever observed by a write; it never decreases), ``suspect`` (bool), ``anchor`` (the
``high_water`` at the moment suspicion began), ``suspect_since`` (the raw clock when
suspicion began) and ``jump_credit`` (a non-decreasing running total, in seconds, of
every suspect forward step). Every write transaction observes the raw clock ``now``
(:func:`clock_advance`):

* ``high_water`` unset: ``high_water = now``, not suspect.
* ``step = now - high_water > JOURNAL_MAX_SKEW_SECONDS`` (a step of more than 24 h):
  the store becomes suspect and ``jump_credit += step``. The first such step records
  ``anchor = high_water``; a further big step restarts ``suspect_since`` (and adds its
  own step to the credit) but keeps the original anchor.
* otherwise, a suspect store whose clock has run for
  :data:`JOURNAL_SUSPECT_SETTLE_SECONDS` (1 h) since the step is cleared: the step is
  accepted as real time.
* always ``high_water = max(high_water, now)``. A backward step is never suspect and
  never changes the credit.

``trusted_now`` is ``now`` when not suspect and, while suspect, only the time elapsed
since the step, counted from the anchor: ``clamp(anchor + (now - suspect_since),
anchor, anchor + max_skew)`` (:func:`clock_trusted`). It is used for every expiry and
replay-window decision, on the read path (evaluated against the transition the next
write would make, so a read before the first write after a jump is already protected)
and on the write path, and by ``http_auth.RecordStore`` too. Rows are stamped with the
RAW clock: a future stamp left by a later-corrected jump only lengthens that row's
retention. Receipt reclaim (committed -> tombstone after the replay window, uncertain ->
tombstone after the long window) runs only while the store is not suspect, against the
raw clock; its worst case after an accepted jump is an exact retry refused as expired
(``rc=2``), never a re-execution.

**Tombstones age on the confirmed timeline.** A tombstone records ``aged_from =
reclaimed_at - jump_credit`` (the credit at the moment it was reclaimed) and is deleted
only when ``aged_from < now - jump_credit - JOURNAL_TOMBSTONE_SECONDS``, i.e. when its
age *excluding every suspect forward step since it was reclaimed* exceeds the horizon.
Tombstone ageing therefore never consumes unconfirmed forward time: an accepted jump
extends retention by the jump length, and an idle gap of more than 24 h (a weekend)
extends it by the gap, which is safe. :meth:`OperationJournal.reset_high_water` never
reduces the credit.

**Client retry contract.** An exact retry sent no more than
:data:`JOURNAL_RETRY_HORIZON_SECONDS` (``JOURNAL_TOMBSTONE_SECONDS -
JOURNAL_MAX_SKEW_SECONDS``, 29 days) after the original attempt replays, reports
``124`` or is refused as expired (``rc=2``) - it is never re-executed - **as long as
the total uncredited forward clock error stays below** ``JOURNAL_MAX_SKEW_SECONDS``
(24 h). A forward step of 24 h or less is never suspect and never credited, and such
steps compose: several false steps just under 24 h with no correction age tombstones
early by their sum (three false +23 h steps re-execute retries about 28.4-29.1 days
old). Keep the host clock disciplined (NTP); after finding and correcting a clock that
ran ahead, run ``admin.py journal PROJECT --reset-high-water`` to re-arm detection.
Tombstones already aged out during the error are not restored, so retries of those
identities are outside the guarantee. An older retry is unsupported: its tombstone may
have been aged out and the effect may run again. Use a fresh ``operation_id`` after
reconciling instead. The service-local HTTP routes (credential issue, account/project
create, membership changes) have no canonical journal behind them: their guarantee is
the HTTP idempotency record's window (``http_auth.IDEMPOTENCY_TTL_SECONDS``, 24 h),
kept on the same confirmed timeline by ``http_auth.RecordStore``.

**Sparse projects.** A project whose writes are always more than 24 h apart credits
every gap, so its ``jump_credit`` grows at about real time and its (few) tombstones
effectively never age out. That is safe - the retention cost is one small row per
identity - and it ends as soon as writes fall within 24 h of each other.

Effect: after an idle weekend the first write is suspect for one hour, with the
trusted clock held near the anchor (receipts older than their window may still replay
instead of being refused - harmless), then normal operation resumes with no operator
action. While consecutive writes stay more than 24 h apart the store stays suspect:
reclaim pauses and old receipts keep replaying until two writes fall within 24 h and an
hour passes. During a forward jump a 60-second-old receipt replays and an uncertain
reservation reports ``124``. **Residual risk:** a jump that persists for longer than
the settle period is accepted: receipts still inside their real window may then be
compacted to tombstones and an exact retry is refused as expired; no identity inside
the retry horizon is deleted and nothing is re-executed. A jump that is corrected
leaves ``high_water`` in the future, so the store stays suspect (trusted clock held at
the anchor, reclaim paused) for about the length of the jump, and a later repeat of the
same jump would not be detected again; after correcting a clock run ``admin.py journal
PROJECT --reset-high-water`` (``high_water = now``, clears suspicion, keeps the credit)
to re-arm detection.

Nothing here imports ``fcntl`` at module import time, so the same module imports on a
Windows workstation and a Linux office host.
"""
import hashlib
import json
import math
import os
import platform
import re
import sqlite3
import stat
import struct
import sys
import tempfile
import threading
import time
import urllib.parse
from collections import namedtuple
from contextlib import contextmanager
from pathlib import Path

SCHEMA_VERSION = 1

# ------------------------------------------------------- operation journal bounds
#: Hard capacity of one project's *live* operation journal, in entries. Revision 8
#: makes this the *only* admission bound: retention is by time, so a live identity is
#: never evicted to make room (not for the byte budget and not for the tombstone
#: budget), and the journal refuses a mutation with ``124`` only when the live
#: identities genuinely cannot hold one more. Tombstones never count against it, so
#: accumulated tombstones can never block a write.
JOURNAL_LIMIT = 100000
#: How long an *uncertain* reservation (``in_progress``/``unknown``) stays live. This
#: is the long-lived window: such an identity may correspond to a committed native
#: effect whose outcome was never observed, so it is retained (and an exact retry
#: reports uncertainty) until an operator reconciles it or this window closes.
JOURNAL_RETENTION_SECONDS = 7 * 24 * 60 * 60
#: How long a *committed* receipt keeps its replayable response envelope. This is a
#: time-only retention window: for the whole of it an exact retry REPLAYS the recorded
#: envelope, and only once it has genuinely closed (against the trusted clock) is the
#: record compacted to a tombstone and an exact retry refused as expired, never re-run.
JOURNAL_COMMITTED_RETENTION_SECONDS = 24 * 60 * 60
#: How long a compact tombstone (operation id + request hash + principal) keeps
#: refusing a retry of a reclaimed identity. A tombstone is the durable replacement
#: for "the record was dropped", so reclaim never turns a duplicate into a new effect.
JOURNAL_TOMBSTONE_SECONDS = 30 * 24 * 60 * 60
#: Advisory size for the compact tombstone set. It is *reported only*
#: (``stats()['over_tombstones']``): it never stops reclaim, never drops a tombstone and
#: never blocks a write. Tombstone retention is by time alone
#: (:data:`JOURNAL_TOMBSTONE_SECONDS`); ``--prune-before`` is the explicit operator
#: override.
JOURNAL_TOMBSTONE_LIMIT = 100000
#: A raw-clock step larger than this since the last write (``now - high_water``) makes
#: the store *suspect* (see "Trusted clock" in the module docstring). While suspect the
#: trusted clock is capped at ``anchor + JOURNAL_MAX_SKEW_SECONDS`` and reclaim and
#: tombstone deletion do not run.
JOURNAL_MAX_SKEW_SECONDS = 24 * 60 * 60
#: How long the raw clock must keep running after a suspect step before the step is
#: accepted and suspicion clears on the next write.
JOURNAL_SUSPECT_SETTLE_SECONDS = 60 * 60
#: The client retry contract: an exact retry no older than this after the original
#: attempt is never re-executed, provided the total uncredited forward clock error
#: (forward steps of 24 h or less that were not real elapsed time) stays below
#: ``JOURNAL_MAX_SKEW_SECONDS``. An older retry is unsupported.
JOURNAL_RETRY_HORIZON_SECONDS = JOURNAL_TOMBSTONE_SECONDS - JOURNAL_MAX_SKEW_SECONDS
#: Largest serialized response envelope retained for replay. A larger envelope is
#: recorded by digest only, so a retry reports uncertainty instead of a truncated
#: result.
MAX_ENVELOPE_BYTES = 65536
#: Reported byte budget for one project's retained journal payload, summed over live
#: entries and tombstones (``OperationJournal.stats()['bytes']``). Revision 8 reports it
#: (``over_bytes``, ``admin.py journal``) instead of enforcing it by eviction: the byte
#: budget can never compact an in-window receipt or drop a live tombstone. The
#: admission bound is :data:`JOURNAL_LIMIT`; disk exhaustion is the platform's.
MAX_JOURNAL_BYTES = 8 * 1024 * 1024
#: On-disk schema of the journal store. The live store is a SQLite database
#: (:data:`JOURNAL_FILENAME`); a legacy JSON document (:data:`LEGACY_JOURNAL_FILENAME`)
#: is read transparently and imported in the same transaction that creates the schema,
#: guarded by the persisted ``legacy_migrated`` marker. Schema 5 added the persisted
#: trusted-clock state; schema 6 adds ``jump_credit``, the ``aged_from`` tombstone column
#: and the ``(state, aged_from)`` index (replacing ``(state, reclaimed_at)``). An older
#: store is upgraded (columns, backfill, index, clock state) in one transaction on first
#: open, and an up-to-date store runs no DDL or backfill on open.
JOURNAL_SCHEMA = 6
#: The live operation-journal store, one SQLite database per project directory.
JOURNAL_FILENAME = '.http-operations.sqlite3'
#: The pre-revision-7 JSON journal document, kept only as a one-time migration source.
LEGACY_JOURNAL_FILENAME = '.http-operations.json'


def journal_path(project_dir):
    """The live operation-journal store for one project directory."""
    return Path(project_dir) / JOURNAL_FILENAME


# --------------------------------------------------------------- trusted clock
#: The ``meta`` keys of the persisted trusted-clock state.
CLOCK_KEYS = ('high_water', 'suspect', 'anchor', 'suspect_since', 'jump_credit')


def _float_or_none(value):
    try:
        return float(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def clock_state(connection):
    """Read the persisted trusted-clock state from a store's ``meta`` table."""
    values = {}
    for row in connection.execute(
            'SELECT key, value FROM meta WHERE key IN (?, ?, ?, ?, ?)', CLOCK_KEYS):
        values[row[0]] = row[1]
    high = _float_or_none(values.get('high_water'))
    suspect = _float_or_none(values.get('suspect'))
    return {'high_water': high if high is not None and high > 0 else None,
            'suspect': bool(suspect),
            'anchor': _float_or_none(values.get('anchor')),
            'suspect_since': _float_or_none(values.get('suspect_since')),
            'jump_credit': _float_or_none(values.get('jump_credit')) or 0.0}


def clock_advance(state, now, max_skew=JOURNAL_MAX_SKEW_SECONDS,
                  settle=JOURNAL_SUSPECT_SETTLE_SECONDS):
    """The trusted-clock state after a write observes the raw clock ``now``.

    Pure function (see "Trusted clock" in the module docstring): the write path persists
    the result with :func:`clock_persist`; the read path evaluates it without persisting,
    so a read that precedes the first write after a jump is already protected.
    """
    now = float(now)
    high = state.get('high_water')
    suspect = bool(state.get('suspect'))
    anchor = state.get('anchor')
    since = state.get('suspect_since')
    credit = float(state.get('jump_credit') or 0.0)
    if high is None:
        return {'high_water': now, 'suspect': False, 'anchor': None, 'suspect_since': None,
                'jump_credit': credit}
    step = now - high
    if step > max_skew:
        if not suspect or anchor is None:
            anchor = high
        suspect = True
        since = now
        # Every suspect forward step is credited when it is observed, so tombstone
        # ageing never consumes it (see "Tombstones age on the confirmed timeline").
        credit += step
    elif suspect and since is not None and now - since >= settle:
        suspect, anchor, since = False, None, None
    return {'high_water': max(high, now), 'suspect': suspect,
            'anchor': anchor if suspect else None,
            'suspect_since': since if suspect else None,
            'jump_credit': credit}


def clock_trusted(state, now, max_skew=JOURNAL_MAX_SKEW_SECONDS):
    """The trusted clock: ``now`` when not suspect.

    While suspect only the time elapsed since the step counts, from the anchor:
    ``clamp(anchor + (now - suspect_since), anchor, anchor + max_skew)``. A receipt
    written just before a jump therefore still replays during it.
    """
    if state.get('suspect') and state.get('anchor') is not None:
        anchor = float(state['anchor'])
        since = state.get('suspect_since')
        elapsed = float(now) - float(since) if since is not None else 0.0
        return min(max(anchor + elapsed, anchor), anchor + max_skew)
    return float(now)


def clock_persist(connection, state):
    """Write the trusted-clock state inside the caller's open transaction."""
    for key in CLOCK_KEYS:
        value = state.get(key)
        if key == 'suspect':
            value = 1 if value else 0
        if value is None:
            connection.execute('DELETE FROM meta WHERE key = ?', (key,))
        else:
            connection.execute('INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)',
                               (key, value))


def clock_report(state):
    """The operator-visible clock fields (``stats()``/``admin.py journal``)."""
    return {'high_water': state.get('high_water') or 0.0,
            'suspect': bool(state.get('suspect')),
            'anchor': state.get('anchor'),
            'suspect_since': state.get('suspect_since'),
            'jump_credit': float(state.get('jump_credit') or 0.0),
            'clock_skewed': bool(state.get('suspect'))}

# --------------------------------------------------------------- capability model
CAP_READ = 'read'
CAP_TASKS = 'tasks.write'
CAP_CHECKPOINTS = 'checkpoints.write'
CAP_REVIEWS = 'reviews.write'
CAP_FEEDBACK = 'feedback.write'
CAP_APPROVE = 'reviews.approve'
#: Submit or revise a contributed requirement proposal (.58 slice 1b, kittrial-5bb.70).
#: Contributors and owners hold it, and the `proposals` credential scope grants it, so a
#: member or an agent can propose. Triage and decisions need CAP_APPROVE, which no
#: credential ever holds.
CAP_PROPOSALS = 'proposals.write'
#: Post a message in a project room (kittrial-5bb.385, rooms slice 1). Contributor,
#: coordinator and owner roles hold it; it is deliberately NOT in SCOPE_CAPABILITIES, so
#: no agent credential can hold it: agents cannot post in this slice.
CAP_ROOMS_POST = 'rooms.post'
#: Make and re-issue interview links (kittrial-5bb.672, interview links slice 1). A project's
#: coordinators and owners hold it; it is deliberately NOT in SCOPE_CAPABILITIES and NOT in
#: GRANT_CAPABILITIES, so no agent credential ever holds it, whatever grant it carries: an
#: interview link is a way into a project for a person outside it, and only a person's session
#: makes one.
CAP_INTERVIEWS_INVITE = 'interviews.invite'
#: Propose or revise reference and capability records (.201 slice 5, kittrial-5bb.213).
#: Contributors, coordinators and owners hold it, and the `tasks` credential scope grants it.
CAP_RECORDS = 'records'
#: What a project's coordinator may do beyond approving (slice 1b of docs/WEB_COORDINATOR_DESIGN.md,
#: kittrial-5bb.209). Web merge-slot acquire/release use it; lifecycle facts follow separately.
CAP_COORDINATE = 'coordinate'
#: Recording a release over the web (kittrial-5bb.378): an owner holds it, a
#: coordinator does not, and an agent holds it only while the project's release
#: grant names it and its account is still an owner. A release is a decision, not a
#: coordination step, so ``coordinate`` alone never deploys.
CAP_RELEASE = 'release'
CAP_PROJECT_ADMIN = 'project.admin'
CAP_PROJECT_CREATE = 'project.create'
CAP_ACCOUNTS_ADMIN = 'accounts.admin'
#: Creating a project ON THE HOST from the web interface (kittrial-5bb.118 part 2): a
#: superuser, or an account a superuser granted it to, within the grant's limit.
CAP_PROJECT_HOST_CREATE = 'project.host-create'
#: The canonical project name (``admin.validate_name``); only such ids are host projects.
CANONICAL_PROJECT_NAME = re.compile(r'[a-z][a-z0-9]{1,23}')
GRANT_LIMIT_MAX = 100
GRANT_LIMIT_DEFAULT = 5
#: Personal agent management. It is deliberately NOT project-scoped: every
#: authenticated session may manage the agents it owns, while no worker/agent
#: credential ever holds it (an agent cannot create or widen another identity).
CAP_AGENTS = 'agents.manage'
#: An agent credential's authority over its OWN record (kittrial-5bb.302): it may lower
#: its own claim limit, and nothing else. Deliberately not project-scoped and never held
#: by a session or a worker credential: the route that needs it takes no target agent id
#: at all, so it can only ever reach the caller's own record.
CAP_AGENT_SELF = 'agent.self'
#: The lane nudge carrier (kittrial-5bb.415): list, claim and answer the nudge requests of the
#: carrier's own account. Held by no role and by no scope but ``nudges``, which is never combined.
CAP_NUDGE_CARRY = 'nudge.carry'
NUDGES_SCOPE = 'nudges'
#: Dedicated project standards verifier credential (kittrial-5bb.570): records commit/CI
#: observations only, never combined with other scopes, and receives no baseline read or grant.
CAP_STANDARDS_VERIFY = 'standards.verify'
VERIFY_SCOPE = 'verify'
#: Fenced scopes (kittrial-5bb.607): a credential that carries one is kept where an older kit's credential
#: lookup cannot find it (``fenced_credentials`` in the state file), so on an older kit it answers 401 and reads
#: nothing. It is an agent credential's alone, never combined with another scope, and holds no baseline read and
#: no grant: only its own scope's capabilities, and only on the fenced routes (``http_service.FENCED_ROUTES``).
#: ``rooms`` grants only ``rooms.post`` (VERIFIED condition 4); rooms slice 3 adds its capabilities to the same
#: frozenset, and its review checks that none of them reads tasks, boards or comments.
ROOMS_SCOPE = 'rooms'
#: kittrial-5bb.674 (INTERVIEW_LINKS_DESIGN 2.6, Q2 of 2026-12-07): a per-interview credential's scope. Fenced like
#: rooms, never in SCOPE_CAPABILITIES (so never issued by an ordinary path) and holding no project capability.
INTERVIEW_SCOPE = 'interview'
FENCED_SCOPES = frozenset({ROOMS_SCOPE, INTERVIEW_SCOPE})

ROLES = ('viewer', 'contributor', 'coordinator', 'owner')
RANK = {'viewer': 0, 'contributor': 1, 'coordinator': 2, 'owner': 3}

SCOPE_CAPABILITIES = {
    'read': frozenset({CAP_READ}),
    'tasks': frozenset({CAP_TASKS}),
    'records': frozenset({CAP_RECORDS}),
    'checkpoints': frozenset({CAP_CHECKPOINTS}),
    'reviews': frozenset({CAP_REVIEWS}),
    'feedback': frozenset({CAP_FEEDBACK}),
    # .58's agent-proposal scope: recognised since slice 0 (kittrial-5bb.64), it grants
    # the proposal write capability since slice 1b (kittrial-5bb.70).
    'proposals': frozenset({CAP_PROPOSALS}),
    # The nudge carrier's whole authority (kittrial-5bb.415). Alone on its credential, never a
    # project capability and never the baseline read (``credential_capabilities``).
    NUDGES_SCOPE: frozenset({CAP_NUDGE_CARRY}),
    # Dedicated project standards verifier authority (kittrial-5bb.570). Alone on a project
    # credential, never combined, never on an agent, and never grants baseline read.
    VERIFY_SCOPE: frozenset({CAP_STANDARDS_VERIFY}),
    # kittrial-5bb.607: fenced; see FENCED_SCOPES.
    ROOMS_SCOPE: frozenset({CAP_ROOMS_POST}),
}
CREDENTIAL_SCOPES = tuple(sorted(SCOPE_CAPABILITIES))

ROLE_CAPABILITIES = {
    'viewer': frozenset({CAP_READ}),
    'contributor': frozenset({CAP_READ, CAP_TASKS, CAP_RECORDS, CAP_CHECKPOINTS, CAP_REVIEWS,
                              CAP_FEEDBACK, CAP_PROPOSALS, CAP_ROOMS_POST}),
    # Between contributor and owner: approves and coordinates; does not administer the
    # project (members, worker credentials, archive and the audit stay the owner's).
    'coordinator': frozenset({CAP_READ, CAP_TASKS, CAP_RECORDS, CAP_CHECKPOINTS, CAP_REVIEWS,
                              CAP_FEEDBACK, CAP_PROPOSALS, CAP_ROOMS_POST, CAP_INTERVIEWS_INVITE,
                              CAP_APPROVE, CAP_COORDINATE}),
    'owner': frozenset({CAP_READ, CAP_TASKS, CAP_RECORDS, CAP_CHECKPOINTS, CAP_REVIEWS,
                        CAP_FEEDBACK, CAP_PROPOSALS, CAP_ROOMS_POST, CAP_INTERVIEWS_INVITE,
                        CAP_APPROVE, CAP_COORDINATE, CAP_PROJECT_ADMIN, CAP_RELEASE}),
}
#: What the coordinator grant adds to an agent's credential in the project of the grant.
GRANT_CAPABILITIES = frozenset({CAP_APPROVE, CAP_COORDINATE, CAP_RECORDS})
#: What the release grant adds (kittrial-5bb.378): the one capability, and only while
#: the agent's account still holds ``project.admin`` there. ``release`` is deliberately
#: absent from a role's coordinator capabilities and from every credential scope.
RELEASE_GRANT_CAPABILITIES = frozenset({CAP_RELEASE})
CREDENTIAL_FORBIDDEN_CAPABILITIES = frozenset({CAP_APPROVE, CAP_PROJECT_ADMIN,
                                               CAP_PROJECT_CREATE, CAP_ACCOUNTS_ADMIN,
                                               CAP_AGENTS, CAP_RELEASE, CAP_INTERVIEWS_INVITE})
ALL_CAPABILITIES = frozenset(ROLE_CAPABILITIES['owner'] | {CAP_PROJECT_CREATE,
                                                           CAP_ACCOUNTS_ADMIN,
                                                           CAP_AGENTS})

#: The longest a credential's STORED expiry is honoured for after the most recent
#: LEGITIMATE WRITE, ON READ (kittrial-5bb.294 item 4): 366 days, the same ceiling the
#: ``--agent-credential-days`` setting allows. Issuance and every extension stamp the
#: write in ``agent_written_raw``, so effective expiry is
#: ``min(stored expiry, agent_written_raw + 366 days)``. A record written before the field
#: existed falls back to its issuance stamp, so it still caps. A store whose expiry was
#: hand-edited to years reads as capped here, so the web service and the canonical
#: endpoint both refuse it once the last legitimate write is older than this, whatever the
#: store says. The field sits in the same store as the expiry and is exactly as editable:
#: this stops careless or stale edits, not a host user who can rewrite the state. A read
#: never rewrites the store.
CREDENTIAL_MAX_AGE_DAYS = 366
CREDENTIAL_MAX_AGE_SECONDS = CREDENTIAL_MAX_AGE_DAYS * 86400
CREDENTIAL_TTL_SECONDS = 30 * 86400

#: The 401 at credential expiry names who can act (kittrial-5bb.294 item 2) and says
#: nothing about any other credential: no id, secret, label or count. A revocation keeps
#: reading as a revocation.
CREDENTIAL_EXPIRED_MESSAGE = (
    "Credential expired. An owner can extend an agent credential before it expires; "
    "after it expires the owner's account or a superuser issues a new secret.")
CREDENTIAL_REVOKED_MESSAGE = (
    "Credential revoked. The owner's account or a superuser issues a new secret.")


def credential_issued_raw(credential):
    """The credential's raw issuance instant, or ``None`` when it carries no readable stamp.

    ``agent_issued_raw`` is the agent key's real issue time (the older kit's fixed raw-age
    cap makes it the field to read); ``issued_raw`` is the worker/default30 stamp. A
    hand-edited non-number reads as no stamp rather than crashing a read.
    """
    for key in ('agent_issued_raw', 'issued_raw'):
        value = credential.get(key)
        if _finite_clock(value):
            return float(value)
    return None


def credential_written_raw(credential):
    """The credential's most recent legitimate-write instant, or ``None``.

    Issuance and every extension record this raw-clock stamp, so it is what the 366-day
    read cap is measured from. A missing, hand-edited non-number or non-finite value
    reads as no stamp: :func:`credential_expiry_cap` then falls back to the issuance
    stamp rather than failing open.
    """
    value = credential.get('agent_written_raw')
    return float(value) if _finite_clock(value) else None


def credential_expiry_cap(credential):
    """The latest instant a credential's stored expiry may be honoured, or ``None``.

    Measured from the most recent LEGITIMATE WRITE (:func:`credential_written_raw`):
    issuance, or the last extension. A record without that field - one written before it
    existed - falls back to its issuance stamp so it still caps. ``None`` means neither
    stamp is readable, so nothing is capped: a record from before either stamp existed
    keeps the reader it always had.
    """
    written = credential_written_raw(credential)
    if written is None:
        written = credential_issued_raw(credential)
    return None if written is None else written + CREDENTIAL_MAX_AGE_SECONDS


def credential_age_expired(credential, moment):
    """Whether a credential is past the 366-day read cap (kittrial-5bb.294 item 4).

    The cap is measured from the most recent legitimate write, not the first issuance
    (:func:`credential_expiry_cap`), so an owner's latest extension always buys the full
    configured lifetime. ``moment`` is the caller's decision clock, which is never
    earlier than the raw clock, so this can only ever refuse early: a hand-edited store
    expiry of years is never honoured beyond the cap.
    """
    cap = credential_expiry_cap(credential)
    if cap is None:
        return False
    try:
        return float(moment) >= cap
    except (TypeError, ValueError, OverflowError):
        return True


def credential_stored_expired(credential, moment):
    """Whether the credential's own stored ``expires_at`` has passed; fail closed.

    A missing, non-numeric or unreadable value counts as expired, exactly as the previous
    ``credential.get('expires_at', 0) <= moment`` intent, without the ``TypeError`` a
    hand-edited ``null`` used to raise.
    """
    expires = credential.get('expires_at', 0)
    if type(expires) is bool or not isinstance(expires, (int, float)):
        return True
    try:
        return float(moment) >= float(expires)
    except (TypeError, ValueError, OverflowError):
        return True


class AuthorityDenied(Exception):
    """A clean, redacted authorization failure that carries its HTTP status."""

    def __init__(self, status, code, message, detail=None):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.detail = detail


def deny(status, code, message, detail=None):
    return AuthorityDenied(status, code, message, detail)


def actor_person(state, actor):
    """The account behind an exact agent id, otherwise its attribution label."""
    agent = state['agents'].get(actor) if isinstance(actor, str) else None
    return agent['owner'] if isinstance(agent, dict) and agent.get('owner') else actor


def namespace_holds(namespace, name):
    """The existing folded worker namespace rule, shared across the seam."""
    if not (isinstance(namespace, str) and namespace and isinstance(name, str) and name):
        return False
    namespace, name = namespace.casefold(), name.casefold()
    return name == namespace or name.startswith(namespace.rstrip('/') + '/')


def worker_namespace_key(project_id, name):
    """Candidate bucket for a worker namespace and the names it can hold."""
    return project_id, name.split('/', 1)[0].casefold()


def actor_parties(state, actor, project_id=None, *, worker_credential_ids=None):
    """Full attribution policy of an HTTP actor, including historical issuers.

    Callers hold the service's state lock or the configured live-authority lock.
    Grant/role/expiry changes do not rewrite whose work an old actor belongs to.
    An ambiguous worker namespace belongs to every issuer; ambiguity can only
    refuse more approvals. This is the same policy used by HTTP approval.
    A page index supplies candidate IDs. Resolve them from live state and still
    check the full namespace, since a bucket can include unrelated sub-labels.
    """
    person = actor_person(state, actor)
    if not isinstance(actor, str) or not actor:
        return {person}
    head = actor.split('/', 1)[0]
    agent = state['agents'].get(head)
    if isinstance(agent, dict) and agent.get('owner'):
        return {agent['owner']}
    if head in state['users']:
        return {head}
    if project_id is None:
        return {person}
    credentials = state['credentials']
    if worker_credential_ids is None:
        candidates = credentials.values()
    else:
        ids = worker_credential_ids.get(worker_namespace_key(project_id, actor), ())
        candidates = (credentials.get(cid) for cid in ids)
    issuers = {credential['user_id'] for credential in candidates
               if isinstance(credential, dict) and not credential.get('agent_id')
               and credential.get('project_id') == project_id
               and namespace_holds(credential.get('actor'), actor)}
    return issuers or {person}


# ------------------------------------------------- by-agent approval (kittrial-5bb.438/.519/.560)
#
# The one decision of whether a project's ``agent_approval`` setting lets a coordinator agent
# approve work its PARTY rule refused. Pure functions over the service state document: the HTTP
# service calls them under ``store.lock``, the endpoint under the live-authority lock, so both
# sides of the process seam answer from one source. Callers hold the lock.

#: How an agent holding the coordinator grant is judged when it approves (kittrial-5bb.438).
#: ``by-agent``, the default: it may approve the work of ANOTHER personal agent of the same
#: person, and work under a worker credential only that person has held (a name no other account
#: has held, or ``ACCOUNT/label`` below the person's account id: kittrial-5bb.519); its own work
#: (its sub-labels included), its person's bare account id and a name another account has held
#: stay refused.
#: ``by-person``: the strict rule of kittrial-5bb.209, every agent of a person is one party.
AGENT_APPROVAL_MODES = ('by-agent', 'by-person')
AGENT_APPROVAL_DEFAULT = 'by-agent'

#: The answer of :func:`by_agent_approval`. ``refusal`` is None when ``allowed``, otherwise one of
#: :data:`BY_AGENT_REFUSALS`. ``basis`` is ``'agent'``, ``'worker-credential'`` or None. ``target`` is
#: the name that decided a refusal and ``role`` whether it was the ``'author'`` or the
#: ``'assignee'`` (both None for ``strict`` and ``no-grant``). ``sub_worker``: a ``same-agent``
#: target is a sub-label of the agent (``agent/x``).
ByAgentDecision = namedtuple('ByAgentDecision', 'allowed basis refusal target role sub_worker')
BY_AGENT_REFUSALS = ('strict', 'no-grant', 'same-agent', 'held-assignee', 'shared-name', 'account-id',
                     'own-party')


def agent_approval_mode(state, project_id):
    """The project's agent-approval setting: ``{'mode', 'set_by', 'set_at', 'set_by_display_name'}``.

    Absent is the default (``by-agent``, nobody set it). A record of any other shape reads as the
    strict ``by-person`` with ``damaged`` true: a damaged setting never lets more through.
    """
    stored = state.get('agent_approval')
    entry = stored.get(project_id) if isinstance(stored, dict) else None
    if 'agent_approval' not in state or (isinstance(stored, dict) and project_id not in stored):
        return {'mode': AGENT_APPROVAL_DEFAULT, 'set_by': None, 'set_at': None,
                'set_by_display_name': None}
    if not isinstance(entry, dict) or entry.get('mode') not in AGENT_APPROVAL_MODES:
        return {'mode': 'by-person', 'set_by': None, 'set_at': None, 'set_by_display_name': None,
                'damaged': True}
    set_by = entry.get('set_by') if isinstance(entry.get('set_by'), str) else None
    if set_by:
        users = state.get('users') if isinstance(state.get('users'), dict) else {}
        user = users.get(set_by)
        display = (user.get('display_name') if isinstance(user, dict) else None) or set_by
    else:
        display = None
    return {'mode': entry['mode'], 'set_by': set_by,
            'set_at': entry.get('set_at') if isinstance(entry.get('set_at'), str) else None,
            'set_by_display_name': display}


def _finite_clock(value):
    """Whether ``value`` is a finite real number usable as a decision clock (not a bool, NaN or inf)."""
    if type(value) is bool or not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def agent_credential_expired(credential, now, raw_now, *, legacy_ttl=CREDENTIAL_TTL_SECONDS):
    """Apply the agent's stored deadline, read cap and real lifetime on the two clocks.

    Legacy credentials without an explicit raw deadline still use their issuance
    stamp and the legacy TTL. A record that predates both uses its stored deadline.
    """
    expires = credential.get('expires_at')
    if not _finite_clock(now) or not _finite_clock(expires) or now >= expires or \
            credential_age_expired(credential, now):
        return True
    if 'agent_raw_expires_at' in credential:
        raw_expires = credential['agent_raw_expires_at']
        return not _finite_clock(raw_expires) or not _finite_clock(raw_now) or raw_now >= raw_expires
    issued = credential.get('issued_raw')
    if issued is None:
        return False
    return (not _finite_clock(issued) or not _finite_clock(raw_now) or
            not _finite_clock(legacy_ttl) or raw_now - issued >= legacy_ttl)


def credential_live(credential, now, raw_now=None, *, credential_ttl=CREDENTIAL_TTL_SECONDS):
    """Whether ``credential`` still works as the HTTP service judges it (kittrial-5bb.637 r15).

    ``now`` is the monotone decision clock (``_expiry_now``); ``raw_now`` is the raw host
    clock (``_raw_now``). Mirrors :meth:`http_auth.AuthService._credential_live` and
    :func:`agent_grant_effective`: revoked, suspended (kittrial-5bb.607), past the 366-day
    read cap, unreadable/non-finite clocks or deadlines, past stored ``expires_at`` on the
    monotone clock, past ``agent_raw_expires_at`` on the raw clock, or past legacy
    ``issued_raw + credential_ttl`` on the raw clock all fail closed (``False``).
    """
    if not isinstance(credential, dict) or credential.get('revoked') or credential.get('suspended') or not _finite_clock(now):
        return False
    if credential_age_expired(credential, now):
        return False
    if credential.get('agent_id') and 'agent_raw_expires_at' in credential:
        expires = credential.get('expires_at')
        raw_expires = credential['agent_raw_expires_at']
        if not _finite_clock(expires) or not _finite_clock(raw_expires) or not _finite_clock(raw_now):
            return False
        return float(now) < float(expires) and float(raw_now) < float(raw_expires)
    if not _finite_clock(credential.get('expires_at')) or credential_stored_expired(credential, now):
        return False
    issued_raw = credential.get('issued_raw')
    if issued_raw is not None:
        if not _finite_clock(issued_raw) or not _finite_clock(raw_now) or not _finite_clock(credential_ttl):
            return False
        if float(raw_now) - float(issued_raw) >= float(credential_ttl):
            return False
    return True


def agent_grant_effective(state, agent_id, project_id, now, raw_now=None, *, credential_ids=None,
                          legacy_ttl=CREDENTIAL_TTL_SECONDS):
    """Whether a live credential of the agent may approve in the project at ``now``: it holds the
    coordinator grant there and its account is a coordinator or an owner (kittrial-5bb.209).

    ``now`` is the caller's expiry clock (the service's ``_expiry_now``); ``raw_now`` the raw host
    clock (``_raw_now``). Count only the agent owner's credentials that have an
    effective approval capability on those clocks. When supplied, ``credential_ids``
    selects candidate records from the live map.
    """
    if not _finite_clock(now):
        return False
    agents = state.get('agents') if isinstance(state.get('agents'), dict) else {}
    users = state.get('users') if isinstance(state.get('users'), dict) else {}
    credentials = state.get('credentials') if isinstance(state.get('credentials'), dict) else {}
    agent = agents.get(agent_id) if isinstance(agent_id, str) else None
    if not isinstance(agent, dict) or not agent.get('enabled') or \
            project_id not in (agent.get('projects') or []):
        return False
    owner_id = agent.get('owner')
    owner = users.get(owner_id) if isinstance(owner_id, str) else None
    if not isinstance(owner, dict) or owner.get('disabled'):
        return False
    candidates = (credentials.values() if credential_ids is None
                  else (credentials.get(credential_id) for credential_id in credential_ids))
    for credential in candidates:
        if not isinstance(credential, dict) or credential.get('agent_id') != agent_id or \
                credential.get('user_id') != owner_id:
            continue
        try:
            if CAP_APPROVE in credential_capabilities(state, credential, owner, project_id,
                                                       now=now, raw_now=raw_now, legacy_ttl=legacy_ttl):
                return True
        except AuthorityDenied:
            continue
    return False


def other_agent_of_same_person(state, agent_id, name):
    """Whether ``name`` was written by ANOTHER personal agent of the account that owns ``agent_id``.

    A name belongs to an agent when its first segment is that agent's id (``agent`` and ``agent/x``
    are one actor). The approving agent itself, its account, a worker credential's name and any
    name of no agent record are not another agent: they answer False, and stay judged by party.
    """
    if not isinstance(name, str) or not name or not isinstance(agent_id, str) or not agent_id:
        return False
    head = name.split('/', 1)[0]
    agents = state.get('agents') if isinstance(state.get('agents'), dict) else {}
    mine, other = agents.get(agent_id), agents.get(head)
    return (head.casefold() != agent_id.casefold() and isinstance(mine, dict) and isinstance(other, dict)
            and isinstance(mine.get('owner'), str) and other.get('owner') == mine['owner'])


def worker_credential_of_same_person(state, agent_id, name, project_id, *, worker_credential_ids=None):
    """Whether ``name`` was written under a WORKER CREDENTIAL of the account that owns ``agent_id`` (kittrial-5bb.519).

    True only when the record shows the name is a worker credential's of that one account O, and
    nothing else could have written it:

    * a name whose head is neither an account nor an agent id: the issuers of the project's worker
      credentials whose namespace holds the name are exactly {O}. The set is the one
      :func:`actor_parties` computes, working, revoked or expired credentials alike, so a name O
      revoked and issued again stays one issuer, and a name another account held once stays
      shared (False);
    * ``O/label`` with a non-empty label: a session writes exactly its account id, an agent only
      its own id, and a worker credential only inside its namespace, so only O's own credential
      issued with no name can write below O's account id.

    False for everything else: the bare account id (O's own session writes it too), a shared name,
    the agent itself or any agent id, another account's names, and a name no credential record holds
    (a name of the host route).
    """
    if not all(isinstance(value, str) and value for value in (agent_id, name, project_id)):
        return False
    head, _, label = name.partition('/')
    agents = state.get('agents') if isinstance(state.get('agents'), dict) else {}
    users = state.get('users') if isinstance(state.get('users'), dict) else {}
    mine = agents.get(agent_id)
    owner = mine.get('owner') if isinstance(mine, dict) else None
    if not isinstance(owner, str) or not owner or head in agents or head.casefold() == agent_id.casefold():
        return False
    if head == owner:
        return bool(label)
    if head in users:
        return False
    return actor_parties(state, name, project_id, worker_credential_ids=worker_credential_ids) == {owner}


def independent_of(state, names, target, project_id, *, worker_credential_ids=None):
    """Whether EVERY one of ``names`` is of another party than ``target``, by full attribution.

    The service's ``_independent_all(names, [target], project, True)``: ``full`` makes the
    service's ``actor_parties`` this module's :func:`actor_parties` whatever the installation
    setting says. Names that are not non-empty text are left out; an empty or non-text target
    takes no party, so every name is independent of it.
    """
    names = [name for name in names if isinstance(name, str) and name]
    taken = (actor_parties(state, target, project_id, worker_credential_ids=worker_credential_ids)
             if isinstance(target, str) and target else set())
    return all(not (actor_parties(state, name, project_id, worker_credential_ids=worker_credential_ids) & taken)
               for name in names)


def by_agent_approval(state, project_id, approver, author, assignee, now, names=None, raw_now=None, *,
                      credential_ids=None, worker_credential_ids=None, legacy_ttl=CREDENTIAL_TTL_SECONDS):
    """Whether the project's by-agent setting lets agent ``approver`` approve work its party rule refused.

    Asked only once the plain party rule has refused an agent approver. In order:

    1. the setting is not ``by-agent`` (``by-person``, or a damaged record): ``strict``;
    2. ``approver`` is not an agent whose coordinator grant is effective at ``now`` and ``raw_now``
       (:func:`agent_grant_effective`): ``no-grant``;
    3. the author, then the assignee. One that is not text, or that every one of ``names`` (the
       names the approver acts under; default just ``approver``) is independent of, is skipped.
       Another agent of the same person passes with basis ``agent``; a worker credential only that
       person held passes with basis ``worker-credential``. Otherwise the refusal says why:
       ``same-agent`` (the agent or a sub-label of it), ``held-assignee``, ``shared-name``,
       ``account-id`` (the person's bare account id) or ``own-party``;
    4. allowed, with the basis (None when neither target needed one).
    """
    if agent_approval_mode(state, project_id)['mode'] != 'by-agent':
        return ByAgentDecision(False, None, 'strict', None, None, False)
    agent_id = approver if isinstance(approver, str) else ''
    if not agent_id or not agent_grant_effective(state, agent_id, project_id, now, raw_now,
                                                credential_ids=credential_ids, legacy_ttl=legacy_ttl):
        return ByAgentDecision(False, None, 'no-grant', None, None, False)
    names = [approver] if names is None else list(names)
    basis = None
    for target, role in ((author, 'author'), (assignee, 'assignee')):
        if not isinstance(target, str) or not target or independent_of(
                state, names, target, project_id, worker_credential_ids=worker_credential_ids):
            continue
        # The basis is the DELIVERING author's whenever the author is of the approver's party; the assignee
        # decides it only when the author is independent (kittrial-5bb.515 r2: the author comes first, so the
        # first basis found stands; carried here by candidate 1112a when .560 moved this loop).
        if other_agent_of_same_person(state, agent_id, target):
            basis = basis or 'agent'
            continue
        if worker_credential_of_same_person(state, agent_id, target, project_id,
                                            worker_credential_ids=worker_credential_ids):
            basis = basis or 'worker-credential'
            continue
        head = target.split('/', 1)[0]
        if head.casefold() == agent_id.casefold():
            return ByAgentDecision(False, None, 'same-agent', target, role, '/' in target)
        if role == 'assignee':
            kind = 'held-assignee'
        elif len(actor_parties(state, target, project_id, worker_credential_ids=worker_credential_ids)) > 1:
            kind = 'shared-name'
        elif _bare_account_id_of(state, agent_id, target):
            kind = 'account-id'
        else:
            kind = 'own-party'
        return ByAgentDecision(False, None, kind, target, role, False)
    return ByAgentDecision(True, basis, None, None, None, False)


def recorded_by_agent_approval(state, project_id, approver, author, assignee, now, raw_now=None):
    """:func:`by_agent_approval` for an approval already RECORDED under the name ``approver`` (kittrial-5bb.560).

    What integration asks, from the present state: the approve route judged the agent
    ``principal.agent_id`` under the names ``[actor, account]``; a recorded approval carries only
    the actor name, so the agent is the record of its first segment and the account is that
    agent's owner, the account its credential is issued to. A name of no agent record, or a
    ``now`` that is not a finite number, is refused (``no-grant``/``strict``): never a guessed
    clock. ``raw_now`` is the raw host clock an agent key's raw deadline is judged against.
    """
    if not _finite_clock(now):
        return ByAgentDecision(False, None, 'strict', None, None, False)
    head = approver.split('/', 1)[0] if isinstance(approver, str) and approver else ''
    agents = state.get('agents') if isinstance(state.get('agents'), dict) else {}
    agent = agents.get(head) if head else None
    if not isinstance(agent, dict):
        return ByAgentDecision(False, None, 'no-grant', None, None, False)
    names = [approver] + ([agent['owner']] if isinstance(agent.get('owner'), str) and agent['owner'] else [])
    return by_agent_approval(state, project_id, head, author, assignee, now, names=names, raw_now=raw_now)


def _bare_account_id_of(state, agent_id, name):
    """Whether ``name`` is exactly the account id of the person who owns ``agent_id``."""
    agents = state.get('agents')
    mine = agents.get(agent_id) if isinstance(agents, dict) else None
    return isinstance(mine, dict) and isinstance(mine.get('owner'), str) and name == mine['owner']


def authority_request(principal, project_id, capability, *, now=None, raw_now=None):
    """Build the durable-identity descriptor for one principal/capability decision.

    ``raw_now`` is the service's raw host clock for agent credential expiry and for
    web-lifecycle integration's approval check (kittrial-5bb.560 r2).
    """
    descriptor = {'via': principal.via, 'user_id': principal.user_id,
                  'credential_id': principal.credential_id,
                  'session_hash': principal.session_hash,
                  'project': project_id, 'capability': capability,
                  'now': now}
    if raw_now is not None:
        descriptor['raw_now'] = raw_now
    return descriptor


def credential_capabilities(state, credential, issuer, project_id, *, now=None, raw_now=None,
                            legacy_ttl=CREDENTIAL_TTL_SECONDS):
    """Scopes capped by the issuer's *current* membership role.

    A superuser issuer has global authority, so the cap is only the credential's own
    scope set; every other issuer must still be a current member, and a demotion
    immediately narrows the credential. Agent credentials confer capabilities only
    while live on the caller's trusted clocks.
    """
    if credential.get('agent_id') and (credential.get('revoked') or
            agent_credential_expired(credential, now, raw_now, legacy_ttl=legacy_ttl)):
        return frozenset()
    scopes = list(credential.get('scopes') or [])
    if is_interviewer_credential(state, credential):
        # kittrial-5bb.674 (I6): a flagged interviewer agent holds no project capability, whatever its credential
        # lists: its only route is its own interview's, decided by interview_decision, never by these capabilities.
        return frozenset()
    if NUDGES_SCOPE in scopes:
        # A carrier's credential reads no task, board or comment and holds no project capability,
        # whatever else is on it (a mixed list is damage and fails closed).
        return frozenset()
    if VERIFY_SCOPE in scopes:
        # A verifier credential holds ONLY standards.verify, never on an agent, never combined,
        # never baseline read, and only while its issuer still holds coordinator/owner (or superuser).
        if scopes != [VERIFY_SCOPE] or credential.get('agent_id'):
            return frozenset()
        if issuer.get('superuser'):
            return frozenset({CAP_STANDARDS_VERIFY})
        role = state.get('memberships', {}).get(project_id, {}).get(issuer['id'])
        if role is None:
            raise deny(403, 'forbidden',
                       'The credential issuer is no longer a member of this project')
        if role in ('coordinator', 'owner'):
            return frozenset({CAP_STANDARDS_VERIFY})
        return frozenset()
    fenced = FENCED_SCOPES.intersection(credential.get('scopes') or [])
    if len(fenced) > 1:
        return frozenset()                      # two fenced scopes on one record is damage: nothing (kittrial-5bb.674)
    if fenced:
        # kittrial-5bb.607: a fenced credential holds its own scope's capabilities and nothing else: no baseline
        # read and no coordinator or release grant, whatever else a damaged record lists beside it. The issuer's
        # role still bounds it, as for any credential.
        own = frozenset().union(*(SCOPE_CAPABILITIES.get(scope, frozenset()) for scope in fenced)) \
            - CREDENTIAL_FORBIDDEN_CAPABILITIES
        if issuer.get('superuser'):
            return own
        role = state.get('memberships', {}).get(project_id, {}).get(issuer['id'])
        if role is None:
            raise deny(403, 'forbidden', 'The credential issuer is no longer a member of this project')
        return frozenset(cap for cap in own if cap in ROLE_CAPABILITIES.get(role, frozenset()))
    caps = {CAP_READ}
    for scope in credential.get('scopes') or []:
        caps |= SCOPE_CAPABILITIES.get(scope, frozenset())
    caps -= CREDENTIAL_FORBIDDEN_CAPABILITIES
    if issuer.get('superuser'):
        return frozenset(caps | coordinator_grant_capabilities(state, credential, project_id, ROLE_CAPABILITIES['owner'])
                         | release_grant_capabilities(state, credential, project_id, ROLE_CAPABILITIES['owner']))
    role = state.get('memberships', {}).get(project_id, {}).get(issuer['id'])
    if role is None:
        raise deny(403, 'forbidden',
                   'The credential issuer is no longer a member of this project')
    held = ROLE_CAPABILITIES.get(role, frozenset())
    return frozenset({cap for cap in caps if cap in held}
                     | coordinator_grant_capabilities(state, credential, project_id, held)
                     | release_grant_capabilities(state, credential, project_id, held))


def is_interviewer_agent(agent):
    """Whether an agent record is live-flagged as an interviewer (kittrial-5bb.674)."""
    return isinstance(agent, dict) and agent.get('interviews') is True


def _agent_is_interviewer(state, agent_id):
    agents = state.get('agents') if isinstance(state, dict) else None
    return is_interviewer_agent(agents.get(agent_id) if isinstance(agents, dict) and agent_id else None)


def coordinator_grant(state, project_id, agent_id):
    """The coordinator grant of one agent in one project, or None.

    Kept with the PROJECT, not on any credential (an agent's scopes sit on its credential,
    one list for all its projects, set by its own account): ``coordinator_grants[project]
    [agent] = {'granted_by', 'granted_at'}``, written by an owner of that project or a
    superuser. A record of any other shape is no grant: the check fails closed. A stored grant of
    an agent live-flagged as an interviewer is no grant either (kittrial-5bb.674 r2).
    """
    if _agent_is_interviewer(state, agent_id):
        return None
    grants = state.get('coordinator_grants')
    grant = (grants.get(project_id) or {}).get(agent_id) if isinstance(grants, dict) and \
        isinstance(grants.get(project_id), dict) else None
    if not isinstance(grant, dict) or not isinstance(grant.get('granted_by'), str):
        return None
    return grant


def coordinator_grant_capabilities(state, credential, project_id, held):
    """What the grant adds to this credential here: approving and coordinating, or nothing.

    Only for an agent's credential, only in the project of the grant, and only while the
    agent's account itself holds them there (``held``: it is a coordinator or an owner of
    the project, or a superuser). It is the one place where "a credential never approves"
    is lifted. Read from the present state on every decision, by the web service and again
    by the endpoint before it writes: removing the grant, lowering the account's role or
    taking the agent out of the project ends it at the next request. So does the ISSUER
    losing the right to issue it (:func:`grant_issuer_holds`, kittrial-5bb.410).
    """
    agent_id = credential.get('agent_id')
    grant = coordinator_grant(state, project_id, agent_id) if agent_id else None
    if grant is None or not grant_issuer_holds(state, project_id, grant):
        return frozenset()
    return frozenset(cap for cap in GRANT_CAPABILITIES if cap in held)


def coordinator_grant_holders(state, project_id, now, raw_now=None):
    """The agents whose coordinator grant in ``project_id`` is in effect at ``now``.

    Who holds a grant is read from the project's record (``coordinator_grants[project][agent]``)
    and each one is judged by :func:`agent_grant_effective` on the caller's clocks: enabled and
    in the project, its account a coordinator or an owner, a live credential, the issuer still
    entitled. The scores fold uses this set to decide whose void of an assessment stands
    (kittrial-5bb.650.4 Slice 1 r5, review item 1), in the web service and again at the endpoint,
    so a revoked grant, a lowered account or a lapsed credential ends the standing at the next
    read, as a person's membership does. Anything unreadable is no grant.
    """
    grants = state.get('coordinator_grants') if isinstance(state, dict) else None
    grants = grants.get(project_id) if isinstance(grants, dict) else None
    holders = set()
    for agent_id in (grants if isinstance(grants, dict) else {}):
        if isinstance(agent_id, str) and agent_id and \
                agent_grant_effective(state, agent_id, project_id, now, raw_now):
            holders.add(agent_id)
    return holders


def account_in_project(state, user_id, project_id):
    """Whether this account is NOW an enabled superuser or a member of the project (kittrial-5bb.415 r2).

    A carrier credential carries no role, so its reach is cut off with the account's membership, as
    ``credential_capabilities`` cuts off every other credential. Anything unreadable is no.
    """
    users = state.get('users') if isinstance(state, dict) and isinstance(state.get('users'), dict) else {}
    user = users.get(user_id)
    if not isinstance(user, dict) or user.get('disabled'):
        return False
    if user.get('superuser'):
        return True
    members = state.get('memberships') if isinstance(state.get('memberships'), dict) else {}
    project = members.get(project_id)
    return isinstance(project, dict) and project.get(user_id) in ROLE_CAPABILITIES


def still_coordinates(state, requested_by, project_id):
    """Whether the requester of a stored nudge may coordinate in this project NOW (kittrial-5bb.415).

    ``requested_by`` is the record's ``{kind, user_id, agent_id}``. A person: an enabled account
    that is a superuser or holds ``coordinate`` in the project. An agent: it is enabled and still
    granted the project, its account is enabled and holds ``coordinate`` there, and its coordinator
    grant is effective (:func:`grant_issuer_holds`) -- the rule ``decide`` applies to its credential.
    An automatic nudge (``kind == 'auto'``, kittrial-5bb.514): the project's ``auto_nudge`` setting
    is still enabled. Anything unreadable is no.
    """
    if not isinstance(state, dict) or not isinstance(requested_by, dict):
        return False
    if requested_by.get('kind') == 'auto':
        projects = state.get('projects') if isinstance(state.get('projects'), dict) else {}
        if project_id not in projects:
            return False
        settings = state.get('auto_nudge') if isinstance(state.get('auto_nudge'), dict) else {}
        entry = settings.get(project_id)
        return isinstance(entry, dict) and entry.get('enabled') is True
    users = state.get('users') if isinstance(state.get('users'), dict) else {}
    user = users.get(requested_by.get('user_id'))
    if not isinstance(user, dict) or user.get('disabled'):
        return False
    if user.get('superuser'):
        held = ROLE_CAPABILITIES['owner']
    else:
        members = state.get('memberships') if isinstance(state.get('memberships'), dict) else {}
        role = (members.get(project_id) or {}).get(user.get('id')) if isinstance(members.get(project_id), dict) else None
        held = ROLE_CAPABILITIES.get(role, frozenset())
    if requested_by.get('kind') != 'agent':
        return CAP_COORDINATE in held
    agent = (state.get('agents') or {}).get(requested_by.get('agent_id'))
    if not isinstance(agent, dict) or not agent.get('enabled') or project_id not in (agent.get('projects') or []):
        return False
    if agent.get('owner') != user.get('id'):
        return False
    grant = coordinator_grant(state, project_id, agent['id']) if agent.get('id') else None
    return grant is not None and grant_issuer_holds(state, project_id, grant) and CAP_COORDINATE in held


def coordinate_standing(state, request, project):
    """The standing the LIVE caller of a score-assessment void writes its void under, or ``None``
    (kittrial-5bb.650.4 Slice 1 r5 review, item 1; the evidence shape of kittrial-5bb.669).

    ``request`` is the request the web service sent the endpoint, carrying its ``authority``
    descriptor, and ``project`` the project the write is for. The caller must hold ``coordinate``
    there NOW, as :func:`decide` judges it on the descriptor's own clock: the session of an
    owner, a coordinator or a superuser, or an agent credential whose coordinator grant is in
    effect. What is answered is the authority evidence the void is written with
    (``agent_scores.void_authority``, which adds the project and the time): ``{'kind': 'role',
    'holder': <account>, 'credential_id': None}`` for the account of the session, ``{'kind':
    'agent-grant', 'holder': <agent>, 'credential_id': <credential>}`` for the agent of the
    credential (:func:`descriptor_principal_actor`), never the actor the request names: a worker
    credential of a person's never coordinates and is refused here, whatever name it sends. The
    fold reads that evidence as it stands and never asks the live authority again, so the
    standing is judged once, here, at the write. A request without a descriptor for this project
    (the host route) has no standing; the host's operators are the host's. Anything unreadable is
    no standing. A descriptor vouches for its writer only where the endpoint was launched with
    the authority store, so the endpoint asks this on the web route alone: on the host route a
    request's block is the caller's own writing (Opus's r6 review, r8).
    """
    descriptor = request.get('authority') if isinstance(request, dict) else None
    if not isinstance(descriptor, dict) or request.get('project') != project \
            or descriptor.get('project') != project:
        return None
    try:
        decide(state, dict(descriptor, capability=CAP_COORDINATE))
    except AuthorityDenied:
        return None
    if descriptor.get('via') == 'session':
        user = descriptor.get('user_id')
        return {'kind': 'role', 'holder': user, 'credential_id': None} if isinstance(user, str) and user else None
    credential = None
    if isinstance(state, dict) and descriptor.get('credential_id'):
        credential = (state.get('credentials') or {}).get(descriptor.get('credential_id'))
    agent = credential.get('agent_id') if isinstance(credential, dict) else None
    if not (isinstance(agent, str) and agent):
        return None
    return {'kind': 'agent-grant', 'holder': agent, 'credential_id': descriptor.get('credential_id')}


def descriptor_principal_actor(state, descriptor):
    """The account of a session descriptor, the agent of an agent credential's, else ``None``.

    A worker credential of a person's is nobody's agent and gets nothing here: the standing to
    void is never the account's for a name the account's worker credential sends (Slice 1 r5
    review, item 1). The account is read from the descriptor, as :func:`decide` reads the role
    and ``http_actor_denial`` reads the name the actor may carry.
    """
    if not isinstance(descriptor, dict):
        return None
    if descriptor.get('via') == 'session':
        user = descriptor.get('user_id')
        return user if isinstance(user, str) and user else None
    credential = None
    if isinstance(state, dict) and descriptor.get('credential_id'):
        credential = (state.get('credentials') or {}).get(descriptor.get('credential_id'))
    agent = credential.get('agent_id') if isinstance(credential, dict) else None
    return agent if isinstance(agent, str) and agent else None


def descriptor_clock(descriptor):
    """``(now, raw_now)``: the clocks a descriptor carries, each a finite number or ``None``.

    The service stamps its monotone expiry clock on every descriptor it sends and its raw host
    clock on some. A fold at the endpoint judges a grant and a credential on the clock the
    descriptor carries, as the service that sent it judges them (Slice 1 r5 review, item 2); a
    value that is not a finite number is no clock.
    """
    if not isinstance(descriptor, dict):
        return None, None

    def finite(value):
        return value if _finite_clock(value) else None
    return finite(descriptor.get('now')), finite(descriptor.get('raw_now'))


def release_grant(state, project_id, agent_id):
    """The release grant of one agent in one project, or None (kittrial-5bb.378).

    Stored with the PROJECT beside ``coordinator_grants``:
    ``release_grants[project][agent] = {'granted_by', 'granted_at'}``. Only an owner
    (or a superuser) writes it, and a record of any other shape is no grant: the check
    fails closed. It is not a credential scope and never appears on a worker credential. A stored
    grant of an agent live-flagged as an interviewer is no grant (kittrial-5bb.674 r2).
    """
    if _agent_is_interviewer(state, agent_id):
        return None
    grants = state.get('release_grants')
    grant = (grants.get(project_id) or {}).get(agent_id) if isinstance(grants, dict) and \
        isinstance(grants.get(project_id), dict) else None
    if not isinstance(grant, dict) or not isinstance(grant.get('granted_by'), str):
        return None
    return grant


def grant_issuer_holds(state, project_id, grant):
    """Whether the person who wrote ``grant`` may still write it in this project (kittrial-5bb.410).

    A grant is rooted in a person and checked at use: it counts only while its issuer
    (``granted_by``) is an enabled account that is a superuser or holds ``project.admin``
    here (an owner), the people who may write a coordinator or release grant at all. An
    issuer that is missing, disabled, demoted or removed ends it at the next request, and
    re-promoting the issuer restores it: the record is never rewritten. Anything this
    function cannot read fails closed.
    """
    issuer_id = grant.get('granted_by') if isinstance(grant, dict) else None
    users = state.get('users') if isinstance(state, dict) else None
    issuer = users.get(issuer_id) if isinstance(users, dict) and isinstance(issuer_id, str) else None
    if not isinstance(issuer, dict) or issuer.get('disabled'):
        return False
    if issuer.get('superuser'):
        return True
    members = state.get('memberships')
    members = members.get(project_id) if isinstance(members, dict) else None
    role = members.get(issuer_id) if isinstance(members, dict) else None
    return CAP_PROJECT_ADMIN in ROLE_CAPABILITIES.get(role, frozenset())


def dormant_grants(state):
    """Every coordinator or release grant on record whose issuer no longer may give it (kittrial-5bb.410).

    Read-only, for the pre-deploy check (``http_service.py --list-dormant-grants``): such a
    grant has no effect from this release on, and an owner may give it afresh. Each item is
    ``{kind, project, agent, granted_by, why}``; ``why`` is ``issuer-missing``,
    ``issuer-disabled`` or ``issuer-not-owner`` (neither a superuser nor an owner here).
    """
    users = state.get('users') if isinstance(state.get('users'), dict) else {}
    found = []
    for kind, key in (('coordinator', 'coordinator_grants'), ('release', 'release_grants')):
        projects = state.get(key)
        for project_id in sorted(projects) if isinstance(projects, dict) else []:
            held = projects[project_id]
            for agent_id in sorted(held) if isinstance(held, dict) else []:
                grant = held[agent_id]
                if not isinstance(grant, dict) or not isinstance(grant.get('granted_by'), str):
                    continue
                if grant_issuer_holds(state, project_id, grant):
                    continue
                issuer = users.get(grant['granted_by'])
                why = ('issuer-missing' if not isinstance(issuer, dict) else
                       'issuer-disabled' if issuer.get('disabled') else 'issuer-not-owner')
                found.append({'kind': kind, 'project': project_id, 'agent': agent_id,
                              'granted_by': grant['granted_by'], 'why': why})
    return found


def release_grant_capabilities(state, credential, project_id, held):
    """What a project's release grant adds to this agent credential here, or nothing.

    The release grant is narrower than the coordinator grant: it adds only
    :data:`CAP_RELEASE`, only for an agent's credential, and only while the agent's own
    account still holds ``project.admin`` in this project (owner, or a superuser). A
    coordinator's account does not carry it, so demoting the owner to coordinator ends
    the agent's release authority at the next request (the adversarial case in
    kittrial-5bb.378). Read live by the web service and again by the endpoint.
    """
    agent_id = credential.get('agent_id')
    grant = release_grant(state, project_id, agent_id) if agent_id else None
    if grant is None or not grant_issuer_holds(state, project_id, grant):
        return frozenset()
    if CAP_PROJECT_ADMIN not in held:
        return frozenset()
    return frozenset(RELEASE_GRANT_CAPABILITIES)


#: Who may write and accept a project's own requirements on the web (kittrial-5bb.278,
#: slice 10). A signed-in member needs one of these current roles; an agent needs the
#: project's coordinator grant beside its own account holding coordinate here.
REQUIREMENT_EDITOR_ROLES = ('owner', 'coordinator')

#: Said to everyone who may not edit a project's requirements, whatever name they sent.
#: It names the rule and the people who can act; it never names the operator allowlist,
#: which is not consulted on this path at all.
REQUIREMENT_EDITOR_REFUSED = (
    "Editing a project's requirements needs its owner or a coordinator: a signed-in "
    "member with the coordinator or owner role, or an agent holding the project's "
    "coordinator grant.")


def requirement_editor(state, project_id, request):
    """``{'account_id', 'agent_id', 'grant', 'role'}`` of a project's requirement editor.

    A project's coordinator edits, accepts, withdraws and supersedes requirements on the
    web exactly as its owner does (kittrial-5bb.278; owner decision 01a13b6f allows
    self-acceptance). Two shapes are accepted, both read from LIVE state on every call:

    * a signed-in person whose current membership of the project is ``owner`` or
      ``coordinator`` (the membership is required, as it always has been here: a superuser
      who is not a member of the project is not its requirements editor);
    * an agent credential whose agent holds the project's coordinator grant while the
      credential's own human account still holds ``coordinate`` there. The account named
      in the record stays that human account (the party owner decision 11(ii) settled);
      the agent and its grant are recorded beside it in the service audit. That account's
      authority is read from its own membership, exactly as the session shape above reads
      it: superuser is not membership of a project, so the agent of a superuser who is not
      a member of this project is refused just as that superuser's own session is
      (kittrial-5bb.318 item 3; slice 10 said "refuse both").

    The grant counts only while its issuer still may give it (:func:`grant_issuer_holds`,
    kittrial-5bb.410).

    Anything else is denied with :data:`REQUIREMENT_EDITOR_REFUSED`. No operator
    allowlist is read here: the host commands keep their own.

    ``request`` is an :func:`authority_request` descriptor (or the ``authority`` block the
    service sends the canonical endpoint), so both the web service and the endpoint judge
    the same fields.
    """
    if not isinstance(state, dict):
        raise deny(401, 'unauthenticated', 'Service authority state is unavailable')
    via = request.get('via')
    user_id = request.get('user_id')
    if not isinstance(user_id, str) or not user_id:
        raise deny(401, 'unauthenticated', 'Authentication required')
    if via == 'session':
        user = state.get('users', {}).get(user_id)
        if not isinstance(user, dict) or user.get('disabled'):
            raise deny(401, 'unauthenticated', 'Authentication is no longer valid')
        # The project's own membership is what counts here, exactly as before this slice:
        # a superuser who is not a member of the project is not its requirements editor.
        # (Every other route reads a superuser as the project's owner; this one has always
        # required the membership, and slice 10 does not widen it.)
        role = state.get('memberships', {}).get(project_id, {}).get(user_id)
        if role not in REQUIREMENT_EDITOR_ROLES:
            raise deny(403, 'forbidden', REQUIREMENT_EDITOR_REFUSED)
        return {'account_id': user_id, 'agent_id': None, 'grant': None, 'role': role}
    if via != 'credential':
        raise deny(401, 'unauthenticated', 'Authentication required')
    credential = state.get('credentials', {}).get(request.get('credential_id'))
    if not isinstance(credential, dict):
        raise deny(401, 'unauthenticated', CREDENTIAL_EXPIRED_MESSAGE)
    agent_id = credential.get('agent_id')
    grant = coordinator_grant(state, project_id, agent_id) if agent_id else None
    if agent_id is None or grant is None or not grant_issuer_holds(state, project_id, grant):
        raise deny(403, 'forbidden', REQUIREMENT_EDITOR_REFUSED)
    agent = state.get('agents', {}).get(agent_id)
    if not isinstance(agent, dict) or not agent.get('enabled'):
        raise deny(401, 'unauthenticated', 'Agent is disabled')
    if project_id not in (agent.get('projects') or []):
        raise deny(404, 'not_found', 'Project not found')
    issuer = state.get('users', {}).get(credential.get('user_id'))
    if not isinstance(issuer, dict) or issuer.get('disabled'):
        raise deny(401, 'unauthenticated', 'Authentication is no longer valid')
    # The SAME membership rule as the session branch above (kittrial-5bb.318 item 3):
    # accounts administration is not membership of this project, so a superuser's
    # superuser flag does not stand in for it here either. An agent is its account's hand
    # in this project, and the project refuses that account's own session when it is not a
    # member; admitting the agent would give one principal two opposite answers about the
    # same project. A superuser who owns or coordinates the project IS a member, so their
    # agent keeps editing there.
    held = ROLE_CAPABILITIES.get(
        state.get('memberships', {}).get(project_id, {}).get(issuer['id']), frozenset())
    if CAP_COORDINATE not in held:
        raise deny(403, 'forbidden', REQUIREMENT_EDITOR_REFUSED)
    return {'account_id': credential['user_id'], 'agent_id': agent_id, 'grant': grant,
            'role': 'coordinator'}


def project_grant(user):
    """The account's "may create projects" grant as ``{'limit', 'granted_by', 'granted_at'}``, or None.

    A grant that is not exactly that shape is no grant: the check fails closed.
    """
    grant = user.get('project_grant') if isinstance(user, dict) else None
    if not isinstance(grant, dict) or type(grant.get('limit')) is not int or \
            not 1 <= grant['limit'] <= GRANT_LIMIT_MAX or not isinstance(grant.get('granted_by'), str):
        return None
    return grant


def created_projects(state, user_id):
    """The registered host projects an account created that still count toward its limit.

    Counted: a record this account created whose id is a canonical project name and which
    is not archived. Handing the project to another owner does not free the place;
    archiving it does (and an operator retires the host project separately).
    """
    return sorted(pid for pid, project in (state.get('projects') or {}).items()
                  if isinstance(project, dict) and project.get('created_by') == user_id
                  and not project.get('archived') and isinstance(pid, str)
                  and CANONICAL_PROJECT_NAME.fullmatch(pid))


#: Said to everyone who may not create a project, whatever name they sent.
HOST_CREATE_REFUSED = 'This account may not create projects. A superuser grants that, or creates the project.'


def decide(state, request, *, now=None, allow_self_user=None, credential_ttl=CREDENTIAL_TTL_SECONDS):
    """Authorize one capability from durable state, or raise :class:`AuthorityDenied`.

    ``state`` is the service state document; ``request`` is a descriptor from
    :func:`authority_request` (or the ``authority`` block the HTTP service sends the
    canonical endpoint). Every decision reads current membership and revocation, so
    no caller can act on a stale role or a live credential of a removed issuer.
    """
    if not isinstance(state, dict):
        raise deny(401, 'unauthenticated', 'Service authority state is unavailable')
    moment = request.get('now') if request.get('now') is not None else \
        (now if now is not None else time.time())
    via = request.get('via')
    user_id = request.get('user_id')
    project_id = request.get('project')
    capability = request.get('capability')
    if via not in ('session', 'credential') or not user_id:
        raise deny(401, 'unauthenticated', 'Authentication required')
    if not isinstance(capability, str):
        raise deny(403, 'forbidden', 'The live-authority descriptor must name a capability as text')

    if via == 'credential':
        credential = state.get('credentials', {}).get(request.get('credential_id'))
        if not isinstance(credential, dict):
            raise deny(401, 'unauthenticated', CREDENTIAL_EXPIRED_MESSAGE)
        # Revocation and expiry are two answers, so the caller is told which one it met and
        # who can act (kittrial-5bb.294 item 2). The stored expiry is capped at 366 days
        # from issuance ON READ (item 4): a hand-edited store of years is not honoured.
        if credential.get('revoked'):
            raise deny(401, 'unauthenticated', CREDENTIAL_REVOKED_MESSAGE)
        if credential.get('suspended'):
            # kittrial-5bb.607 condition 2: a fenced credential suspended after another kit wrote the state.
            raise deny(401, 'unauthenticated', CREDENTIAL_SUSPENDED_MESSAGE)
        agent_id = credential.get('agent_id')
        raw_now = None
        if agent_id:
            # Older canonical descriptors carry only the decision time. The endpoint
            # supplies its local raw clock when the service did not send one.
            raw_now = request['raw_now'] if 'raw_now' in request else time.time()
            expired = agent_credential_expired(credential, moment, raw_now, legacy_ttl=credential_ttl)
        else:
            expired = credential_stored_expired(credential, moment) or credential_age_expired(credential, moment)
        if expired:
            raise deny(401, 'unauthenticated', CREDENTIAL_EXPIRED_MESSAGE)
        issuer = state.get('users', {}).get(credential.get('user_id'))
        if not isinstance(issuer, dict) or issuer.get('disabled'):
            raise deny(401, 'unauthenticated', 'Authentication is no longer valid')
        if capability in (CAP_ACCOUNTS_ADMIN, CAP_PROJECT_CREATE, CAP_AGENTS, CAP_PROJECT_HOST_CREATE):
            raise deny(403, 'forbidden',
                       'A worker credential cannot perform administrative operations')
        if capability == CAP_NUDGE_CARRY:
            # Not project-scoped: the routes take no project. Only an enabled agent's credential
            # whose scopes are EXACTLY ``nudges`` (kittrial-5bb.415); the lane and project checks
            # are the service's, on each record.
            agent = state.get('agents', {}).get(credential.get('agent_id')) if credential.get('agent_id') else None
            if is_interviewer_agent(agent):
                # kittrial-5bb.674 r2: the LIVE interviewer flag first, as for every other capability.
                raise deny(403, 'forbidden', 'An interviewer agent carries no nudges')
            if list(credential.get('scopes') or []) != [NUDGES_SCOPE]:
                raise deny(403, 'forbidden', 'A carrier credential holds exactly the nudges scope')
            if not isinstance(agent, dict) or not agent.get('enabled'):
                raise deny(401, 'unauthenticated', 'Agent is disabled')
            return {'role': 'carrier'}
        if capability == CAP_AGENT_SELF:
            # An agent credential's authority over its OWN record only (kittrial-5bb.302).
            # It is not project-scoped: the route it authorizes takes no project and no
            # target agent id, so this can never reach another agent's record. A worker
            # credential (no agent identity) and every session are refused.
            if not credential.get('agent_id'):
                raise deny(403, 'forbidden',
                           'An agent credential is required to change its own claim limit')
            if FENCED_SCOPES.intersection(credential.get('scopes') or []) or is_interviewer_credential(state, credential):
                # kittrial-5bb.607: a fenced credential holds nothing but its scope, not even its own record. Nor does
                # any credential of a flagged interviewer agent (kittrial-5bb.674, I6: no CAP_AGENT_SELF).
                raise deny(403, 'forbidden', 'Credential scope does not permit this operation')
            agent = state.get('agents', {}).get(credential.get('agent_id'))
            if not isinstance(agent, dict) or not agent.get('enabled'):
                raise deny(401, 'unauthenticated', 'Agent is disabled')
            return {'role': 'agent'}
        if credential.get('agent_id'):
            # An agent credential is a personal identity: it is refused the moment the
            # agent record is gone or disabled, and its project reach is the agent's
            # LIVE grant list (not a snapshot taken at issue time), so narrowing the
            # grant takes effect on the next request.
            agent = state.get('agents', {}).get(credential.get('agent_id'))
            if not isinstance(agent, dict) or not agent.get('enabled'):
                raise deny(401, 'unauthenticated', 'Agent is disabled')
            if project_id not in (agent.get('projects') or []):
                raise deny(404, 'not_found', 'Project not found')
        elif credential.get('project_id') != project_id:
            raise deny(404, 'not_found', 'Project not found')
        if project_id not in state.get('projects', {}):
            raise deny(404, 'not_found', 'Project not found')
        if capability not in credential_capabilities(state, credential, issuer, project_id,
                                                     now=moment, raw_now=raw_now, legacy_ttl=credential_ttl):
            raise deny(403, 'forbidden', 'Credential scope does not permit this operation')
        return {'role': 'credential'}

    if via != 'session':
        raise deny(401, 'unauthenticated', 'Authentication required')

    session = state.get('sessions', {}).get(request.get('session_hash'))
    if not isinstance(session, dict) or session.get('revoked') or \
            session.get('absolute_expires', 0) <= moment or \
            session.get('idle_expires', 0) <= moment:
        raise deny(401, 'unauthenticated', 'Session expired or revoked')
    user = state.get('users', {}).get(session.get('user_id'))
    if not isinstance(user, dict) or user.get('disabled'):
        raise deny(401, 'unauthenticated', 'Authentication is no longer valid')

    if capability == CAP_NUDGE_CARRY:
        raise deny(403, 'forbidden', 'A carrier credential is required')
    if capability == CAP_AGENT_SELF:
        # Only an agent credential holds this (kittrial-5bb.302). A person acts on an
        # agent as its owner through PATCH /v1/agents/{id}, not as the agent itself.
        raise deny(403, 'forbidden',
                   'An agent credential is required to change its own claim limit')
    if allow_self_user is not None and user_id == allow_self_user:
        return {'role': 'self'}
    if capability == CAP_ACCOUNTS_ADMIN:
        if not user.get('superuser'):
            raise deny(403, 'forbidden', 'Superuser authority required')
        return {'role': 'superuser'}
    if capability == CAP_PROJECT_CREATE:
        return {'role': 'session'}
    if capability == CAP_PROJECT_HOST_CREATE:
        # Never an agent or worker credential (refused above), always the live record:
        # a grant taken away, or a limit lowered, is seen by the next decision.
        if user.get('superuser'):
            return {'role': 'superuser', 'limit': None, 'used': len(created_projects(state, user_id))}
        grant = project_grant(user)
        if grant is None:
            raise deny(403, 'forbidden', HOST_CREATE_REFUSED)
        used = len(created_projects(state, user_id))
        if used >= grant['limit']:
            raise deny(403, 'forbidden', 'The limit of %d project(s) for this account is reached (%d in use)'
                       % (grant['limit'], used))
        return {'role': 'grant', 'limit': grant['limit'], 'used': used}
    if capability == CAP_AGENTS:
        # Personal identity management, not a project operation: every authenticated
        # session may manage the agents it owns, and the service checks ownership of
        # the specific agent separately.
        return {'role': 'session'}
    if project_id not in state.get('projects', {}):
        raise deny(404, 'not_found', 'Project not found')
    if user.get('superuser'):
        return {'role': 'owner'}
    role = state.get('memberships', {}).get(project_id, {}).get(user_id)
    if role is None:
        raise deny(404, 'not_found', 'Project not found')
    if capability not in ROLE_CAPABILITIES.get(role, frozenset()):
        raise deny(403, 'forbidden', 'Project role does not permit this operation')
    return {'role': role}


# --------------------------------------------------------------- file lock
_LOCAL = threading.local()


@contextmanager
def file_lock(path, timeout=60.0, poll=0.02, shared=False):
    """Cross-process lock on ``path`` (``fcntl`` or ``msvcrt``).

    Exclusive by default. ``shared=True`` takes the lock SHARED so two reads can
    hold it at once and a writer is still excluded (kittrial-5bb.291 item 5: the
    roster read needs the same 60 s bound as the exclusive wait, not an unlimited
    shared wait and not an exclusive lock). On Windows ``msvcrt.locking`` has no
    shared lock, so ``shared=True`` there takes the exclusive lock and this is
    stated rather than pretended.

    Re-entrant *per thread* so nested persistence calls in one mutation cannot
    deadlock against themselves, while a second process (the canonical endpoint)
    is excluded for the whole guarded section.
    """
    held = getattr(_LOCAL, 'held', None)
    if held is None:
        held = _LOCAL.held = set()
    key = os.path.abspath(str(path))
    if key in held:
        yield
        return
    directory = os.path.dirname(key)
    if directory:
        os.makedirs(directory, exist_ok=True)
    handle = open(key, 'a+b')
    deadline = time.monotonic() + timeout
    try:
        while True:
            try:
                handle.seek(0)
                if os.name == 'nt':
                    import msvcrt
                    # msvcrt.locking is exclusive-only; a shared hold is the
                    # exclusive lock on Windows (stated, not pretended).
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(handle.fileno(),
                                (fcntl.LOCK_SH if shared else fcntl.LOCK_EX) | fcntl.LOCK_NB)
                break
            except OSError:
                if time.monotonic() >= deadline:
                    raise TimeoutError('Timed out waiting for lock %s' % key)
                time.sleep(poll)
        held.add(key)
        try:
            yield
        finally:
            held.discard(key)
    finally:
        try:
            handle.seek(0)
            if os.name == 'nt':
                import msvcrt
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        handle.close()


# ------------------------------------------------------- fenced credentials and the writer record
#: kittrial-5bb.607 r2. Beside the state file while it holds fenced credentials: what this kit last wrote, as the
#: file's bytes AND its identity on disk. Every kit writer replaces the state file atomically, so even an older
#: kit's restore of byte-equal content gives a new inode and mtime, which an older kit cannot reproduce. A loaded
#: file is trusted only when one entry matches its sha256, device, size, mtime and inode (st_ino 0, which some
#: filesystems report, compares sha256, device, size and mtime only). Unkeyed: it stops an unaware older kit, not a
#: person who can already write the state file.
WRITER_SUFFIX = '.writer.json'
WRITER_SCHEMA = 2
WRITER_KIT = 'kittrial-5bb.607'
WRITER_MAX_ENTRIES = 2
WRITER_RECORD_LIMIT = 4096
_WRITER_ENTRY_KEYS = frozenset({'sha256', 'dev', 'ino', 'mtime_ns', 'size'})
_SHA256_HEX = re.compile(r'[0-9a-f]{64}')
CREDENTIAL_SUSPENDED_MESSAGE = (
    'This credential is suspended: the web service state was written or restored by another kit since it was '
    'issued. An operator confirms or revokes it with admin.py fenced-credentials.')
SUSPEND_REASON = 'written or restored by another kit'


def is_interviewer_credential(state, credential):
    """Whether ``credential`` belongs to a flagged interviewer agent (kittrial-5bb.674), read from the live state."""
    agent_id = credential.get('agent_id') if isinstance(credential, dict) else None
    return _agent_is_interviewer(state, agent_id)


def is_fenced(credential):
    """Whether a credential record carries a fenced scope (kittrial-5bb.607)."""
    return isinstance(credential, dict) and bool(FENCED_SCOPES.intersection(credential.get('scopes') or []))


def has_ordinary_scopes(credential):
    """Whether every scope of a credential record is known and not fenced (kittrial-5bb.753 r3).

    False for scopes that are missing, empty, not a list, or hold anything but such names: only a key that passes is
    ever extended. Not the opposite of :func:`is_fenced`, which is false for those records too."""
    scopes = credential.get('scopes') if isinstance(credential, dict) else None
    return isinstance(scopes, list) and bool(scopes) and all(
        isinstance(scope, str) and scope in CREDENTIAL_SCOPES and scope not in FENCED_SCOPES for scope in scopes)


def writer_entry(raw, info):
    """The writer-record entry for file bytes ``raw`` whose ``os.stat``/``os.fstat`` result is ``info``."""
    return {'sha256': hashlib.sha256(raw).hexdigest(), 'dev': int(info.st_dev), 'ino': int(info.st_ino),
            'mtime_ns': int(info.st_mtime_ns), 'size': int(info.st_size)}


def _writer_int(value):
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def parse_writer_record(text):
    """The entries of a writer record, or None for anything but exactly the schema-2 shape (None suspends)."""
    try:
        record = json.loads(text)
    except (TypeError, ValueError, RecursionError):
        return None
    if not isinstance(record, dict) or set(record) != {'schema_version', 'kit', 'entries'} or \
            record['schema_version'] != WRITER_SCHEMA or isinstance(record['schema_version'], bool) or \
            not isinstance(record['kit'], str):
        return None
    entries = record['entries']
    if not isinstance(entries, list) or not 1 <= len(entries) <= WRITER_MAX_ENTRIES:
        return None
    for entry in entries:
        if not isinstance(entry, dict) or set(entry) != _WRITER_ENTRY_KEYS or \
                not isinstance(entry['sha256'], str) or not _SHA256_HEX.fullmatch(entry['sha256']) or \
                not all(_writer_int(entry[key]) for key in ('dev', 'ino', 'mtime_ns', 'size')):
            return None
    return entries


def read_writer_record(path):
    """The entries of the writer record beside ``path``, or None when there is none or it is not exactly valid."""
    try:
        from regular_file import read_regular_text as read
        text = read(Path(str(path) + WRITER_SUFFIX), limit=WRITER_RECORD_LIMIT)
    except (OSError, ValueError):
        return None
    return parse_writer_record(text)


def writer_entries_match(entry, recorded):
    """Whether a loaded file's entry is the recorded one: bytes and identity, never the bytes alone."""
    if entry is None or recorded is None:
        return False
    if any(entry[key] != recorded[key] for key in ('sha256', 'dev', 'mtime_ns', 'size')):
        return False
    # Some filesystems report st_ino 0 for every file; there the identity is device, size and mtime. That accepts a
    # copy that preserves the mtime on a filesystem whose mtime is coarse (docs/OPERATIONS.md, "Fenced credentials").
    return entry['ino'] == recorded['ino'] or (entry['ino'] == 0 and recorded['ino'] == 0)


def writer_trusted_entry(path, entry):
    """The record's entry that ``entry`` matches, or None (no record, a damaged one, or no match)."""
    for recorded in read_writer_record(path) or ():
        if writer_entries_match(entry, recorded):
            return recorded
    return None


def merge_fenced(data):
    """Move a state document's fenced collections into its credentials, in place. Returns their ids.

    Refuses (ValueError, never TypeError) anything but a map of id to record and a map of token to id whose
    every token targets a record on its own side, and an id or token on both sides.
    """
    credentials, tokens_ordinary = data.get('credentials'), data.get('credential_tokens')
    if not isinstance(credentials, dict) or not isinstance(tokens_ordinary, dict):
        raise ValueError('Unsupported or corrupt service store schema: the credentials are damaged')
    fenced = data.pop('fenced_credentials', None)
    tokens = data.pop('fenced_credential_tokens', None)
    fenced = {} if fenced is None else fenced
    tokens = {} if tokens is None else tokens
    damaged = ValueError('Unsupported or corrupt service store schema: the fenced credentials are damaged')
    if not isinstance(fenced, dict) or not isinstance(tokens, dict):
        raise damaged
    for key, record in fenced.items():
        if not isinstance(key, str) or not isinstance(record, dict):
            raise damaged
    for digest, key in tokens.items():
        if not isinstance(digest, str) or not isinstance(key, str) or key not in fenced:
            raise damaged
    if set(fenced) & set(credentials) or set(tokens) & set(tokens_ordinary):
        raise ValueError('A credential is recorded both fenced and unfenced in the service store; nothing was loaded')
    for digest, key in tokens_ordinary.items():
        if isinstance(key, str) and key in fenced:
            raise ValueError('An ordinary credential token names a fenced credential in the service store; '
                             'nothing was loaded')
    credentials.update(fenced)
    tokens_ordinary.update(tokens)
    return set(fenced)


def mark_suspended(credentials, ids, at):
    """Suspend each named fenced credential that is not revoked, in memory. Returns the ids it suspended."""
    marked = []
    for key in sorted(ids):
        record = credentials.get(key)
        if isinstance(record, dict) and not record.get('revoked') and not record.get('suspended'):
            record['suspended'] = {'at': at, 'reason': SUSPEND_REASON}
            marked.append(key)
    return marked


def load_state_document(path, at=None):
    """Read the state file read-only, the one way every reader of the authority does (kittrial-5bb.607 r2, item 7).

    Returns ``(state, info)``. ``state`` holds one set of credentials (the fenced partition merged in); when the
    file holds fenced credentials and the writer record does not name its bytes and identity, each live one is
    marked suspended IN MEMORY (``at`` is the time written into the mark). Nothing is written: the service's
    Store saves a suspension; an endpoint or an admin read only refuses. ``info`` has ``entry`` (the file's
    writer entry), ``trusted`` (the matched recorded entry or None), ``fenced`` (ids) and ``suspended`` (ids).
    Raises OSError when the file cannot be read and ValueError when it is not a state document.
    """
    from regular_file import read_regular_text as read
    seen = []
    raw = read(Path(os.path.realpath(str(path))), raw=True, validate=seen.append)
    if not seen or len(raw) != seen[0].st_size:
        raise ValueError('The service state changed while reading')
    return parse_state_document(path, raw, seen[0], at=at)


class StateUnsupported(ValueError):
    """The state file is JSON but not this kit's state document (another schema, or not an object)."""


def parse_state_document(path, raw, info, at=None):
    """:func:`load_state_document` for bytes already read through a descriptor whose fstat is ``info``."""
    state = json.loads(raw.decode('utf-8'))
    if not isinstance(state, dict) or state.get('schema_version') != SCHEMA_VERSION:
        raise StateUnsupported('Unsupported or corrupt service store schema')
    state.setdefault('credentials', {})
    state.setdefault('credential_tokens', {})
    fenced = merge_fenced(state)
    entry = writer_entry(raw, info)
    trusted = writer_trusted_entry(path, entry)
    suspended = []
    if fenced and trusted is None:
        stamp = at if at is not None else time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())
        suspended = mark_suspended(state['credentials'], fenced, stamp)
    return state, {'entry': entry, 'trusted': trusted, 'fenced': fenced, 'suspended': suspended}


def read_state(path):
    """Read the durable authority/state document, or raise :class:`AuthorityDenied`.

    Through :func:`load_state_document` (kittrial-5bb.607 r2, item 7): the same credentials the service sees, the
    fenced partition merged in, and a file another kit wrote leaves its fenced credentials suspended (refused).
    """
    from regular_file import read_regular_text as read
    seen = []
    try:
        raw = read(Path(os.path.realpath(str(path))), raw=True, validate=seen.append)
    except OSError:
        raise deny(401, 'unauthenticated', 'Service authority state is unavailable')
    except ValueError:
        raise deny(401, 'unauthenticated', 'Service authority state is unavailable')
    if not seen or len(raw) != seen[0].st_size:
        raise deny(401, 'unauthenticated', 'Service authority state is unavailable')
    try:
        state, _info = parse_state_document(path, raw, seen[0])
    except UnicodeError:
        raise                                   # as before (kittrial-5bb.426): not a denial
    except StateUnsupported:
        raise deny(401, 'unauthenticated', 'Service authority state is unsupported')
    except (ValueError, RecursionError):
        raise deny(401, 'unauthenticated', 'Service authority state is unreadable')
    return state


# --------------------------------------------------------------- operation journal
class AuthorityConfig:
    """Server-side location of the live-authority document and its lock.

    The trusted HTTP service passes these to the canonical endpoint as *launch*
    arguments, exactly as it passes ``--root``. They are never read from the request
    body, so an SSH-shaped request cannot redirect the live-authority read or make
    ``file_lock`` create a lock at a caller-chosen path. ``service_namespace`` is the
    service's own actor namespace (``--actor-namespace``, default ``http``), carried for
    the same reason: at use the endpoint must refuse a name the service was started under,
    and only its launcher knows it (kittrial-5bb.188 item 3).
    """

    __slots__ = ('store', 'lock', 'service_namespace', 'terminal_endpoint_timeout')

    def __init__(self, store, lock=None, service_namespace=None, terminal_endpoint_timeout=150):
        if not isinstance(store, str) or not store:
            raise ValueError('AuthorityConfig.store must be a non-empty path')
        self.store = store
        self.lock = lock or (store + '.lock')
        if service_namespace is None:
            import actor_names
            service_namespace = actor_names.SERVICE_NAMESPACE
        self.service_namespace = service_namespace
        import math
        if (isinstance(terminal_endpoint_timeout, bool)
                or not isinstance(terminal_endpoint_timeout, (int, float))
                or not math.isfinite(terminal_endpoint_timeout) or terminal_endpoint_timeout <= 0):
            raise ValueError('Terminal endpoint timeout must be positive and finite')
        self.terminal_endpoint_timeout = terminal_endpoint_timeout


def principal_key(request, authority_configured=False, account_identity=False):
    """The authenticated identity an operation identity is bound to.

    A trusted authority descriptor binds the stable principal (user, credential and
    session), not the mutable actor label. That descriptor is only trustworthy when
    the endpoint was launched with a live-authority store: on the unauthenticated SSH
    path (``authority_configured`` false) a request-supplied ``authority`` block is
    caller-controlled data, so it must not be able to assert another principal for
    the journal identity. In that case the actor label is the only available
    attribution and is used unchanged.
    """
    authority = request.get('authority') if authority_configured else None
    if isinstance(authority, dict):
        user_id = authority.get('user_id')
        if isinstance(user_id, str) and user_id:
            if account_identity:
                return 'owner-account:' + user_id
            return 'user:%s|cred:%s|session:%s' % (
                user_id, authority.get('credential_id') or '-',
                authority.get('session_hash') or '-')
    actor = request.get('actor')
    return 'actor:%s' % (actor if isinstance(actor, str) else '')


def operation_hash(request, authority_configured=False, account_identity=False, *, principal=None):
    """Canonical identity of a mutation.

    Binds the project, route, actor *and* authenticated principal in addition to the
    action arguments and attachments, so the same client-supplied ``operation_id``
    from two principals is a conflict rather than a replay of another principal's
    result. The principal half is only taken from the request's authority descriptor
    when the endpoint actually has a configured authority store (see
    :func:`principal_key`). ``principal`` (keyword only, kittrial-5bb.750) replaces that
    half, so the merge-acquire journal probe can ask whether ANOTHER session's row holds
    this same request; none of base's callers passes it.
    """
    payload = {'project': request.get('project'), 'action': request.get('action'),
               'route': request.get('route'), 'actor': request.get('actor') or '',
               'principal': (principal if principal is not None
                             else principal_key(request, authority_configured, account_identity)),
               'args': request.get('args'),
               'attachments': request.get('attachments') or {}}
    text = json.dumps(payload, sort_keys=True, separators=(',', ':'), ensure_ascii=False)
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


class JournalFull(Exception):
    """The operation journal cannot accept an identity without dropping one."""


class PreEffectFailure(Exception):
    """An effect may raise this to assert the failure happened before any write.

    Only this marker (and a refusal classified as pre-effect by :class:`NativeRunner`)
    releases a reservation. Any other exception is reported as an uncertain outcome
    (``124``) and keeps the reservation, because a timeout or a mid-flow error can
    happen *after* a native write committed.
    """


#: bd invocations that cannot change canonical state. The runner injected into a
#: guarded effect is the effect's only route to the canonical store, so a failure
#: raised before the first *mutating* invocation is provably pre-effect. This is an
#: allowlist: an unrecognized verb is treated as a write, so an unknown future
#: mutation can never be mistaken for a read and released.
READ_ONLY_BD_VERBS = frozenset({'export', 'list', 'show', 'ready', 'search',
                                'count', 'state', 'lint',
                                # kittrial-5bb.354: one task's version history (the Dolt log
                                # of its row); it reads and the kit always adds --readonly.
                                'history'})

#: Exceptions the canonical effect layer raises to refuse a request (bad attachment,
#: task mismatch, malformed payload, unknown flag). They release the identity only
#: when the runner has not attempted a write; a timeout, ``OSError`` or programming
#: error never does, because it may follow a committed native write.
REFUSAL_EXCEPTIONS = (ValueError, KeyError, TypeError, IndexError, UnicodeError)


def _is_plain_dry_run(argv):
    """True only for an unambiguous ``--dry-run`` before any ``--`` terminator.

    Any ``--dry-run=VALUE`` spelling counts as a possible write, so a value such as
    ``--dry-run=false`` can never be mistaken for a read.
    """
    options = list(argv[1:])
    if '--' in options:
        options = options[:options.index('--')]
    if any(isinstance(a, str) and a.startswith('--dry-run=') for a in options):
        return False
    return '--dry-run' in options


def _help_flags(argv):
    """The value of every help flag of a bd invocation, in order, or None when a flag cannot be resolved.

    A bare ``--help`` or ``-h`` is True; ``--help=VALUE`` and ``-h=VALUE`` are the text of
    VALUE. A token that is the value of another flag, or stands after ``--``, is not a
    flag. The inventories are the kit's own tables of bd's flags; a flag none of them
    knows makes the answer None, because its value could be what looks like the help flag.
    """
    import reserved_comments as rc
    verb = argv[0]
    value_long = set(rc.BD_GLOBAL_VALUE_FLAGS)
    bool_long = set(rc.BD_GLOBAL_BOOL_FLAGS)
    if verb == 'dep':
        value_long |= rc.BD_DEP_VALUE_LONG_FLAGS
        bool_long |= rc._DEP_BOOL_FLAGS
        table = rc._short_flag_table('dep', rc._dep_subcommand(list(argv)))
    elif verb == 'comments':
        value_long |= rc.BD_COMMENT_ADD_VALUE_FLAGS
        bool_long |= rc.BD_COMMENT_ADD_BOOL_FLAGS
        table = rc._short_flag_table('comments', 'add')
    else:
        value_long |= rc.BD_LONG_VALUE_FLAGS.get(verb, set())
        bool_long |= rc.BD_LONG_BOOL_FLAGS.get(verb, set())
        table = rc._short_flag_table(verb)
    found, index = [], 1
    while index < len(argv):
        token = argv[index]
        index += 1
        if not isinstance(token, str):
            return None
        if token == '--':
            break
        if len(token) > 1 and token.startswith('--'):
            name, joined, value = token.partition('=')
            if name == '--help':
                found.append(value if joined else True)
            elif name in value_long:
                index += 0 if joined else 1
            elif name not in bool_long:
                return None
        elif len(token) > 1 and token.startswith('-'):
            letters, joined, value = token[1:].partition('=')
            for position, letter in enumerate(letters):
                kind = table.get(letter)
                if kind is None:
                    return None
                if kind == 'value':
                    if position == len(letters) - 1 and not joined:
                        index += 1                       # its value is the next token
                    break                                # else the rest of the token is its value
                if letter == 'h':
                    found.append(value if joined and position == len(letters) - 1 else True)
    return found


def _asks_for_help(argv):
    """Whether bd will print help for this invocation and carry nothing out.

    bd prints help only when the flag is on. ``--help=false`` (also ``--help=0``,
    ``-h=false``) is a flag bd accepts and then carries the command out (review of
    kittrial-5bb.97, revision 2: every such spelling of a write was taken for a read, so it
    was not stamped and a failure after it released the operation's identity). So: help only
    when the help flag is on, bare or with a value bd reads as true; given more than once,
    the last one decides, as in bd (``--help=false --help`` prints help, ``--help
    --help=false`` carries the command out). Anything else, and anything that cannot be
    resolved, is judged as if no help had been asked: a help request taken for a write is
    stamped needlessly; a write taken for help is the fault.
    """
    try:
        from reserved_comments import _parse_go_bool
        found = _help_flags(argv)
        # bd takes the last one where the flag is given more than once.
        return bool(found) and _parse_go_bool(found[-1]) is True
    except Exception:  # noqa: BLE001 - what cannot be scanned stays what it was
        return False


def _writes_rows(argv):
    """Whether the kit's table of writing commands says this invocation writes rows; unknown is a write."""
    try:
        from reserved_comments import write_targets
        return write_targets(list(argv), {}) is not None
    except Exception:  # noqa: BLE001
        return True


def _comments_writes(argv):
    """Whether a ``bd comments`` invocation adds a comment: its subcommand is ``add``.

    The subcommand is the first operand, not the second token: bd accepts flags between
    the two (``comments --json add ID text``, ``comments --help=false add ID text``), and
    a test of the token right after ``comments`` took each of those writes for a read
    (review of kittrial-5bb.97, revision 3; the same on main). The kit's own reader of a
    ``comments`` invocation resolves it, as ``dep`` is resolved; what it cannot resolve
    (a flag it does not know, which could hide the subcommand) is a write.
    """
    try:
        from reserved_comments import _comments_parts
        parts = _comments_parts(list(argv))
    except Exception:  # noqa: BLE001 - ambiguous: never mistaken for a read
        return True
    return parts is None or parts[0] == 'add'


def is_mutating_invocation(argv):
    """Whether one injected ``bin/bd`` argv can change canonical/native state."""
    if not isinstance(argv, (list, tuple)) or not argv or not isinstance(argv[0], str):
        return True
    verb = argv[0]
    if _asks_for_help(argv):
        # `bd VERB ... --help` prints the help of the verb and writes nothing (review of
        # kittrial-5bb.97: `create --help` was taken for a write and its answer stamped).
        return False
    if verb == 'dep':
        # `dep add`, `remove`, `relate`, `unrelate` and the form without a subcommand store or
        # remove a dependency; `list`, `tree` and `cycles` read. The kit's own table of the
        # rows a command writes decides (reserved_comments.write_targets): the whole verb was
        # listed as read-only here, older than that table.
        return _writes_rows(argv)
    if verb in READ_ONLY_BD_VERBS:
        return False
    if verb in ('create', 'update') and _is_plain_dry_run(argv):
        # A validation preflight (`create ... --dry-run`) writes nothing, so a refusal
        # from it is a clean pre-effect failure, not an uncertain write.
        return False
    if verb == 'comments':
        return _comments_writes(argv)
    if verb == 'merge-slot':
        return not (len(argv) > 1 and argv[1] == 'check')
    return True


class NativeRunner:
    """The endpoint's ``bin/bd`` runner, recording whether it attempted a write.

    ``endpoint.py`` builds one of these per guarded request and passes the *same*
    object to the effect and to :func:`run_guarded`. The guarded effect reaches
    canonical state only through this callable, so :attr:`attempted_write` is the
    honest boundary between a validation/refusal raised before any write and an
    exception that may follow a committed one. The wrapper is otherwise transparent:
    it returns whatever the dispatch returns and raises whatever it raises.
    """

    __slots__ = ('_dispatch', 'attempted_write', 'calls', 'wrote',
                 'lifecycle_project', 'bounded_task_reads', '_bounded',
                 '_lifecycle_void_journal', '_web_lifecycle_mark_journal')

    def __init__(self, dispatch, project=None, bounded_task_reads=False, bounded=None):
        self._dispatch = dispatch
        #: A read whose stdout is stopped at a byte cap (kittrial-5bb.362), or None.
        self._bounded = bounded
        self.attempted_write = False
        self.calls = 0
        #: Set by an effect that wrote something that is not a bd row (the kit's handoff
        #: journal): the answer is then the answer of a write, with the server's time
        #: (kittrial-5bb.97). It says nothing about refusals, which `attempted_write` decides.
        self.wrote = False
        self.lifecycle_project = project
        #: Whether this runner is the pinned ``bin/bd`` host boundary and can answer
        #: the bounded per-task reads a one-fact lifecycle write uses instead of a
        #: full `export --all` (kittrial-5bb.289 item 2). The lifecycle routes set
        #: it; a runner built anywhere else (or a bare callable) leaves it false and
        #: keeps the full export's answer.
        self.bounded_task_reads = bounded_task_reads
        self._lifecycle_void_journal = None
        self._web_lifecycle_mark_journal = None

    def __call__(self, argv):
        self.calls += 1
        if is_mutating_invocation(argv):
            self.attempted_write = True
        return self._dispatch(argv)

    @property
    def bounded(self):
        """``bounded(argv, max_bytes)``: a READ whose output stops at ``max_bytes``
        (kittrial-5bb.362), or None when this runner has none. A write is refused here: the
        cap would cut its receipt, so writes always go through the call itself."""
        if self._bounded is None:
            return None

        def read(argv, max_bytes):
            if is_mutating_invocation(argv):
                raise ValueError('A bounded native read cannot run a write: %s' % (argv[:1],))
            self.calls += 1
            return self._bounded(argv, max_bytes)
        return read


def _legacy_json(text):
    """Parse a legacy journal document's text: the import and the read-only probe parse alike."""
    return json.loads(text)


def read_legacy_journal(path):
    """Read a pre-revision-7 JSON journal document, or ``None`` if there is none.

    Two shapes are understood: the schema-2 ``{'high_water', 'entries',
    'tombstones'}`` document and the older flat ``operation_id -> record`` document.
    The result feeds :meth:`OperationJournal.import_document`, the one importer used
    by both the automatic migration and an explicit operator restore.
    """
    try:
        from admin import read_regular_text
        data = _legacy_json(read_regular_text(path))
    except (OSError, ValueError):
        return None
    return legacy_document(data)


def legacy_document(data):
    """The importable shape of one parsed legacy journal document, or ``None``.

    A verbatim extraction of :func:`read_legacy_journal`'s lines after the parse
    (kittrial-5bb.750), so the read-only probe shapes a document exactly as the import
    does and the two cannot drift.
    """
    if not isinstance(data, dict):
        return None
    if isinstance(data.get('entries'), dict) or isinstance(data.get('tombstones'), dict):
        return {'high_water': data.get('high_water') or 0,
                'entries': {key: value for key, value in (data.get('entries') or {}).items()
                            if isinstance(value, dict)},
                'tombstones': {key: value
                               for key, value in (data.get('tombstones') or {}).items()
                               if isinstance(value, dict)}}
    entries = {key: value for key, value in data.items() if isinstance(value, dict)}
    if not entries:
        return None
    return {'high_water': 0, 'entries': entries, 'tombstones': {}}


# ------------------------------------------- the merge-acquire journal probe (kittrial-5bb.750)
#: Base's own sentence for a payload conflict under one operation id. ``run_guarded``'s
#: comparison and the probe's helper share it, so the two cannot drift.
REUSED_SENTENCE = 'Operation identity reused with a different request'
#: A journaled operation of ANOTHER session of the same HTTP account (M70): a conflict before
#: the gate, and the stored answer stays with the session that wrote it.
OTHER_SESSION_SENTENCE = ('Operation identity belongs to another session of this account; its answer stays '
                          'with that session. Nothing was done. Send this request with a fresh Idempotency-Key.')
#: The one conflict-unknown refusal (W2): a journal the probe cannot read reliably refuses
#: the request before the gate, never as a miss.
UNKNOWN_SENTENCE = ('Operation conflict unknown (%s): the operation journal could not be read reliably, so '
                    'this request was not checked against it. Nothing was done. Retry; if this persists, an '
                    "operator must recover the project's operation journal first.")
#: The eight reasons the probe can give instead of an answer.
UNKNOWN_REASONS = ('wal-without-shm', 'sidecar-without-store', 'rollback-journal', 'unreadable-store',
                   'changed-during-read', 'unreadable-legacy', 'malformed-legacy', 'malformed-record')
#: SQLite's WAL write, checkpoint and recovery locks (``UNIX_SHM_BASE`` = 120 in the -shm),
#: and a rollback-mode writer's PENDING and RESERVED bytes on the store.
_SHM_LOCKS = (120, 3)
_DB_LOCKS = (0x40000000, 2)
#: Base's ``lookup`` waits up to 30 s for a busy store; the probe waits the same way.
PEEK_BUSY_SECONDS = 30.0
PEEK_BUSY_STEP = 0.05
#: :meth:`OperationJournal.kept` is asked before a claim is judged, so it waits only shortly for a store
#: that is locked, or that is opened, written or closed at that moment (kittrial-xdik).
KEPT_BUSY_SECONDS = 2.0
KEPT_BUSY_STEP = 0.02
#: How long of that it waits for a store in use to be closed again before it reads beside its user. One write of
#: the endpoint opens and closes the store within milliseconds, and a closed store is read without any lock.
KEPT_QUIET_SECONDS = 0.2
#: ``struct flock64`` on Linux x86_64, packed by fields with native alignment: l_type,
#: l_whence, l_start, l_len, l_pid (28 bytes, padded to the kernel's 32). Measured on
#: x86_64 only; every other machine answers UNKNOWN('unreadable-store') for a store.
FLOCK_FIELDS = '@hhqqi'
FLOCK_SIZE = 32


class OperationRequestConflict(ValueError):
    """A merge-acquire that its operation journal already answers differently (kittrial-5bb.750)."""


class OperationJournalUnknown(OperationRequestConflict):
    """The probe could not read the journal reliably: refused before the gate, with its reason."""

    def __init__(self, reason):
        super().__init__(UNKNOWN_SENTENCE % reason)
        self.reason = reason


class _PeekBusy(Exception):
    """Another lock owner holds the journal's write lock: wait and observe again."""


class _KeptBusy(Exception):
    """The store changed, or was being closed, while it was read: read it again."""


#: Test seams (M73/M74): a hook at each step boundary, the busy wait's clock and sleep, and a
#: view that may coarsen the sampled ``lstat`` tuples. Production leaves them as they are.
def _peek_hook(name):
    return None


_peek_clock = time.monotonic
_peek_sleep = time.sleep
_peek_lstat_view = None


def _lock_platform():
    """``(sys.platform, platform.machine())``: the one place the probe asks where it runs."""
    return sys.platform, platform.machine()


def _query_open(path, flags):
    """The one ``os.open`` of the lock query (a test seam)."""
    return os.open(path, flags)


class _LockApi:
    """The checked lock-query capability: the module, its constants, the flags, the packer."""

    def __init__(self, module, getlk, rdlck, unlck, nofollow, nonblock):
        self.module, self.F_OFD_GETLK, self.F_RDLCK, self.F_UNLCK = module, getlk, rdlck, unlck
        self.O_NOFOLLOW, self.O_NONBLOCK = nofollow, nonblock

    def pack(self, start, length):
        packed = struct.pack(FLOCK_FIELDS, self.F_RDLCK, os.SEEK_SET, start, length, 0)
        return packed + b'\0' * (FLOCK_SIZE - len(packed))

    def unpack(self, buffer):
        return struct.unpack(FLOCK_FIELDS, bytes(buffer)[:struct.calcsize(FLOCK_FIELDS)])


def _lock_api():
    """The lock query, or ``None`` where it is unavailable; called before any open or pack.

    ``fcntl`` is imported here, lazily (this module imports nothing POSIX-only at import
    time). ``F_OFD_GETLK``, ``F_RDLCK`` and ``F_UNLCK`` are read with ``getattr``, and so
    are ``O_NOFOLLOW`` and ``O_NONBLOCK``. A missing module or constant, a zero
    ``O_NOFOLLOW``, a platform that is not Linux, a machine that is not ``x86_64`` (the
    one measured layout), or a ``struct flock`` format that is not 28 bytes gives ``None``.
    """
    system, machine = _lock_platform()
    if not str(system).startswith('linux') or machine != 'x86_64':
        return None
    try:
        import fcntl
    except ImportError:
        return None
    getlk = getattr(fcntl, 'F_OFD_GETLK', None)
    rdlck = getattr(fcntl, 'F_RDLCK', None)
    unlck = getattr(fcntl, 'F_UNLCK', None)
    nofollow = getattr(os, 'O_NOFOLLOW', 0)
    nonblock = getattr(os, 'O_NONBLOCK', 0)
    if getlk is None or rdlck is None or unlck is None or not nofollow:
        return None
    if struct.calcsize(FLOCK_FIELDS) != 28:
        return None
    return _LockApi(fcntl, getlk, rdlck, unlck, nofollow, nonblock)


def _write_locked(api, path, start, length):
    """Whether ANOTHER lock owner holds a write lock on ``path``'s bytes ``[start, start+length)``.

    One ``fcntl(F_OFD_GETLK)`` with an ``F_RDLCK`` probe, on a descriptor opened read-only,
    without following a link or blocking. It reports a lock and never takes one. A
    ``FileNotFoundError`` is a name that went away (``changed-during-read``); any other
    ``OSError`` is a query that failed (``unreadable-store``).
    """
    try:
        descriptor = _query_open(path, os.O_RDONLY | api.O_NOFOLLOW | api.O_NONBLOCK)
    except FileNotFoundError:
        raise OperationJournalUnknown('changed-during-read') from None
    except OSError:
        raise OperationJournalUnknown('unreadable-store') from None
    try:
        answer = api.module.fcntl(descriptor, api.F_OFD_GETLK, api.pack(start, length))
    except OSError:
        raise OperationJournalUnknown('unreadable-store') from None
    finally:
        os.close(descriptor)
    return api.unpack(answer)[0] != api.F_UNLCK


def _lstat_tuple(name):
    try:
        info = os.lstat(name)
    except FileNotFoundError:
        return None
    return (stat.S_IFMT(info.st_mode), info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns,
            info.st_ctime_ns)


def _shm_header(path):
    """The WAL-index header and checkpoint information: every commit and checkpoint rewrites it."""
    from regular_file import open_regular
    with open_regular(path) as handle:
        return handle.read(136)


#: kittrial-5bb.750 r2 (C-R750S2-04): the most bytes the read-only probe reads from ONE journal
#: file (the legacy document, the store or its -wal), under the project lock. The journal's own
#: byte budget is MAX_JOURNAL_BYTES (8 MiB of retained payload, reported, not enforced), and an
#: envelope above MAX_ENVELOPE_BYTES is kept by digest only; 64 MiB is eight times that budget,
#: so a journal its writer kept within budget is never refused, while a file that is not one
#: cannot hold the locks for long or exhaust memory. Over it the probe answers UNKNOWN before the
#: gate: ``unreadable-legacy`` for the legacy document, ``unreadable-store`` for the store family.
PROBE_READ_LIMIT = 64 * 1024 * 1024


def _bounded_chunks(path, reason):
    """Yield one journal file's bytes in 1 MiB chunks, never more than :data:`PROBE_READ_LIMIT`.

    The ceiling is checked on the OPENED file (``fstat``) before any read, and again on the
    bytes actually read, so a file that grows after it was opened is cut at limit + 1 bytes.
    Over it: ``OperationJournalUnknown(reason)``.
    """
    from regular_file import open_regular
    limit = PROBE_READ_LIMIT

    def check(opened):
        if opened.st_size > limit:
            raise OperationJournalUnknown(reason)
    total = 0
    with open_regular(path, validate=check) as handle:
        while True:
            chunk = handle.read(min(1 << 20, limit + 1 - total))
            if not chunk:
                return
            total += len(chunk)
            if total > limit:
                raise OperationJournalUnknown(reason)
            yield chunk


def _sha256_file(path):
    digest = hashlib.sha256()
    for chunk in _bounded_chunks(path, 'unreadable-store'):
        digest.update(chunk)
    return digest.hexdigest()


def _copy_hashed(source, target):
    """Copy one source journal file into the private directory, hashing what was copied (capped, r2)."""
    digest = hashlib.sha256()
    with open(target, 'xb') as writer:
        for chunk in _bounded_chunks(source, 'unreadable-store'):
            digest.update(chunk)
            writer.write(chunk)
    return digest.hexdigest()


def _peek_legacy(path):
    """``(sha256 of the text, legacy_document(data))`` of the legacy journal document.

    A present container (``entries`` or ``tombstones``) of a schema-2 document must be a
    map, judged by its type, never its truthiness; ``null`` counts as present. Anything
    else is ``malformed-legacy``; a read or parse failure is ``unreadable-legacy``; a name
    that went away is ``changed-during-read``.
    """
    from regular_file import read_regular_text
    try:
        # r2 (C-R750S2-04): the ceiling on the opened file and on the bytes read; over it the
        # bound's ValueError is ``unreadable-legacy`` below, before anything is parsed.
        text = read_regular_text(path, limit=PROBE_READ_LIMIT)
        data = _legacy_json(text)
    except FileNotFoundError:
        raise OperationJournalUnknown('changed-during-read') from None
    except (OSError, ValueError, RecursionError):
        raise OperationJournalUnknown('unreadable-legacy') from None
    if isinstance(data, dict) and (isinstance(data.get('entries'), dict)
                                   or isinstance(data.get('tombstones'), dict)):
        if any(key in data and not isinstance(data[key], dict) for key in ('entries', 'tombstones')):
            raise OperationJournalUnknown('malformed-legacy')
    return hashlib.sha256(text.encode('utf-8')).hexdigest(), legacy_document(data)


def _same_account(stored, current):
    """Whether two web journal principals are two sessions of ONE account (user and credential)."""
    prefix = current.rpartition('|session:')[0]
    return (current.startswith('user:') and bool(prefix) and stored != current
            and stored.startswith(prefix + '|session:'))


def journal_request_conflict(request, journal_path, authority_config, *, same_account=False):
    """The merge-acquire journal answer BEFORE the gate: a conflict sentence, or ``None``.

    Read-only (kittrial-5bb.750, R5-01): no ``operation_id`` gives ``None`` and opens
    nothing. Otherwise :meth:`OperationJournal.peek` (never ``lookup``) reads this id's
    entry. The same principal with a different request is base's "reused with a different
    request". On the web (``same_account``), another session of the same account is a
    conflict too: "reused" for a changed request, "another session" for an identical one.
    Every other principal is left to base's own place, after the gate. A journal the probe
    cannot read raises :class:`OperationJournalUnknown`.

    The answer is the journal as the probe observed it at one instant, and the probe sees
    only differences in its sampled names, bytes and headers (see :meth:`OperationJournal.peek`).
    A commit it does not see is late (W3): its ``None`` hands off to base's unchanged
    ``run_guarded``, so a late commit can cost precedence (the gate's refusal, or base's
    post-gate refusal) but never turns the request into a merge base would refuse.
    """
    operation_id = request.get('operation_id')
    if not operation_id:
        return None
    entry = OperationJournal(journal_path).peek(operation_id)
    if entry is None:
        return None
    trusted = authority_config is not None
    principal = principal_key(request, trusted)
    stored = entry.get('principal')
    if not isinstance(stored, str):
        raise OperationJournalUnknown('malformed-record')
    if stored == principal:
        return REUSED_SENTENCE if entry.get('request_hash') != operation_hash(request, trusted) else None
    if same_account and _same_account(stored, principal):
        if entry.get('request_hash') != operation_hash(request, trusted, principal=stored):
            return REUSED_SENTENCE
        return OTHER_SESSION_SENTENCE
    return None


class OperationJournal:
    """Durable ``operation_id -> response envelope`` journal for canonical mutations.

    The store is a SQLite database (stdlib ``sqlite3``) with one indexed row per
    identity. One transaction per :meth:`reserve`/:meth:`complete`/:meth:`lookup`
    replaces the old read/modify/rewrite of a whole JSON document, so a keyed
    operation costs an indexed point operation plus one small write instead of several
    full-document re-serialisations under the project coordination lock.

    The public API and every identity invariant of the previous bounded policy are
    unchanged:

    * A **committed** receipt keeps its replayable envelope for
      :data:`JOURNAL_COMMITTED_RETENTION_SECONDS`. Inside it an exact retry replays
      the recorded result; it is never re-run.
    * An **uncertain** reservation (``in_progress``/``unknown``) is the only
      long-lived record. It stays live for :data:`JOURNAL_RETENTION_SECONDS`, keeps
      failing closed, and is never evicted while its window is open.
    * A record whose window has closed is **compacted to a tombstone** (same row,
      ``state='expired'``: operation id, request hash, principal, times) rather than
      dropped, so an exact retry after reclaim is refused as expired instead of
      re-executing.
    * **Retention is by time only.** A committed receipt is never compacted, deleted or
      otherwise evicted while its replay window is open, whatever the byte or tombstone
      count is; only a genuinely closed window is compacted. The byte budget
      (:data:`MAX_JOURNAL_BYTES`) and the advisory tombstone size
      (:data:`JOURNAL_TOMBSTONE_LIMIT`) are *reported* by :meth:`stats` — they never
      drive eviction and never block a write.
    * The only admission bound is the live-identity count (``limit``). A journal whose
      live identities genuinely cannot hold one more raises :class:`JournalFull`
      (``124``), which rolls back so the pre-existing store is untouched and no effect
      has run. Accumulated tombstones can never cause that refusal.
    * **No live identity is ever lost to a budget.** A tombstone is removed only when
      its confirmed-timeline age (``aged_from``, excluding credited jumps) exceeds
      ``tombstone_seconds``, and only while the clock is not suspect. The tombstone count never gates compaction.
    * **Trusted clock** (module docstring): ``meta`` holds ``high_water`` (largest raw
      clock seen by a write), ``suspect``, ``anchor`` and ``suspect_since``. A step of
      more than :data:`JOURNAL_MAX_SKEW_SECONDS` makes the store suspect for
      :data:`JOURNAL_SUSPECT_SETTLE_SECONDS` and is added to ``jump_credit``;
      :meth:`trusted_now` (``now``, or the anchor plus the time elapsed since the step,
      capped at ``max_skew``, while suspect) decides every replay/expiry question, rows
      are stamped with the raw clock, reclaim and tombstone deletion run only while not
      suspect, and tombstones age on the confirmed timeline (``aged_from``) so a jump
      never ages one out. :meth:`reset_high_water` is the operator recovery.
    * Operator overrides are :meth:`reclaim_expired` (compact closed windows) and
      :meth:`prune` (hard-remove still-live identities after reconciling; the one
      action that can let an exact retry repeat).

    A response envelope larger than :data:`MAX_ENVELOPE_BYTES` is recorded by digest
    only, so an exact retry reports uncertainty instead of returning a truncated
    result.

    The store runs in WAL mode and keeps ``live_count``/``tombstone_count``/
    ``total_bytes`` running totals in ``meta``, updated inside the same transaction as
    every mutation, so a keyed operation never scans the table to decide admission and
    latency does not grow with the store's size.

    A ``.json`` path is accepted as the pre-revision-7 compatibility path: the SQLite
    store is opened beside the document the caller named (``<name>.sqlite3``), the
    document is imported **in the same transaction that creates the schema** and guarded
    by the persisted ``legacy_migrated`` marker, and only then is it renamed to
    ``<name>.json.migrated``.
    """

    def __init__(self, path, limit=JOURNAL_LIMIT, max_envelope=MAX_ENVELOPE_BYTES,
                 max_bytes=MAX_JOURNAL_BYTES, retention=JOURNAL_RETENTION_SECONDS,
                 committed_retention=JOURNAL_COMMITTED_RETENTION_SECONDS,
                 tombstone_seconds=JOURNAL_TOMBSTONE_SECONDS,
                 tombstone_limit=JOURNAL_TOMBSTONE_LIMIT,
                 max_skew=JOURNAL_MAX_SKEW_SECONDS,
                 settle=JOURNAL_SUSPECT_SETTLE_SECONDS, legacy_path=None):
        requested = Path(path)
        if legacy_path is None and requested.suffix == '.json':
            self.legacy_path = requested
            requested = requested.with_suffix('.sqlite3')
        elif legacy_path is not None:
            self.legacy_path = Path(legacy_path)
        else:
            self.legacy_path = requested.with_name(LEGACY_JOURNAL_FILENAME)
        self.path = requested
        self.limit = limit
        self.max_envelope = max_envelope
        self.max_bytes = max_bytes
        self.retention = retention
        self.committed_retention = committed_retention
        self.tombstone_seconds = tombstone_seconds
        self.tombstone_limit = tombstone_limit
        self.max_skew = max_skew
        self.settle = settle
        self._ready = False
        #: The connection of the creation transaction while ``_migrate_legacy`` runs.
        #: It keeps that hook a no-argument method (so a crash-injection probe can
        #: replace it) while the import still lands inside the schema transaction.
        self._migration_connection = None

    # -- store -----------------------------------------------------------------
    @contextmanager
    def _connection(self):
        connection = sqlite3.connect(str(self.path), timeout=30, isolation_level=None)
        try:
            connection.row_factory = sqlite3.Row
            connection.execute('PRAGMA busy_timeout = 30000')
            # WAL: readers do not block the single writer and the writer does not block
            # readers, and a point operation no longer pays a rollback-journal sync.
            connection.execute('PRAGMA journal_mode = WAL')
            connection.execute('PRAGMA synchronous = FULL')
            yield connection
        finally:
            connection.close()

    @contextmanager
    def _transaction(self):
        """One write transaction; any exception rolls the whole mutation back."""
        with self._connection() as connection:
            connection.execute('BEGIN IMMEDIATE')
            try:
                yield connection
            except BaseException:
                connection.execute('ROLLBACK')
                raise
            connection.execute('COMMIT')

    # The retained columns. An older store gains the revision-8 columns in place via
    # ``_ensure_columns``; the directed actor, route and the two precomputed expiry
    # timestamps make the journal introspectable without recomputing a window.
    _COLUMNS = (
        ('operation_id', 'TEXT PRIMARY KEY'),
        ('state', 'TEXT NOT NULL'),
        ('request_hash', 'TEXT'),
        ('principal', 'TEXT'),
        ('at', 'REAL NOT NULL'),
        ('envelope', 'TEXT'),
        ('envelope_sha256', 'TEXT'),
        ('envelope_omitted', 'INTEGER NOT NULL DEFAULT 0'),
        ('bytes', 'INTEGER NOT NULL DEFAULT 0'),
        ('reclaimed_at', 'REAL'),
        ('actor', 'TEXT'),
        ('route', 'TEXT'),
        ('replay_until', 'REAL'),
        ('expires_at', 'REAL'),
        # Schema 6: the tombstone's reclaim time on the confirmed timeline
        # (``reclaimed_at - jump_credit`` at reclaim); tombstone ageing compares it.
        ('aged_from', 'REAL'),
    )

    def _stored_schema(self, connection):
        """The schema version this store was last upgraded to (``None`` if new)."""
        if connection.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' "
                              "AND name = 'meta'").fetchone() is None:
            return None
        value = self._meta_number(connection, 'schema')
        return value

    def _create_schema(self, connection):
        """Create or upgrade the schema inside the caller's open transaction.

        Runs only when the stored schema is older than :data:`JOURNAL_SCHEMA` (or the
        store is new), so an up-to-date store pays no DDL and no backfill scan on open.
        """
        connection.execute('CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value)')
        connection.execute('CREATE TABLE IF NOT EXISTS operations (%s)'
                           % ', '.join('%s %s' % column for column in self._COLUMNS))
        connection.execute('CREATE INDEX IF NOT EXISTS operations_state_at '
                           'ON operations (state, at)')
        self._ensure_columns(connection)
        # Schema 6: tombstone ageing filters ``state = 'expired' AND aged_from < ?``, so
        # the index leads with the state and is a range scan over stale tombstones only.
        # It replaces the schema-5 ``(state, reclaimed_at)`` and schema-4
        # ``(reclaimed_at)`` indexes.
        connection.execute('CREATE INDEX IF NOT EXISTS operations_state_aged '
                           'ON operations (state, aged_from)')
        connection.execute('DROP INDEX IF EXISTS operations_state_reclaimed')
        connection.execute('DROP INDEX IF EXISTS operations_tombstone_age')
        self._upgrade_clock(connection)
        connection.execute(
            "INSERT OR REPLACE INTO meta (key, value) VALUES ('schema', ?)",
            (JOURNAL_SCHEMA,))

    def _upgrade_clock(self, connection):
        """Initialise the schema-5 trusted-clock state of an older store.

        A schema-4 (or older) store persisted ``high_water`` only. Its suspicion is
        initialised from the gap since that mark: a store idle for more than
        ``max_skew`` starts suspect with ``anchor = high_water`` and
        ``suspect_since = now``, exactly as if this open were the first write after the
        gap, so the upgrade can neither freeze nor jump the trusted clock.
        """
        state = clock_state(connection)
        if connection.execute("SELECT 1 FROM meta WHERE key = 'jump_credit'").fetchone() \
                is None:
            # Schema 5 -> 6 (and older): no step has been credited yet.
            connection.execute("INSERT OR REPLACE INTO meta (key, value) VALUES "
                               "('jump_credit', 0.0)")
        if connection.execute("SELECT 1 FROM meta WHERE key = 'suspect'").fetchone():
            return
        high = state['high_water']
        if high is None:
            return
        # Exactly the transition of a write observing ``now`` on a store that is not yet
        # suspect: suspect with ``anchor = high_water`` and ``suspect_since = now`` after a
        # gap of more than ``max_skew``, and ``high_water = max(high_water, now)``.
        state = clock_advance({'high_water': high, 'suspect': False}, time.time(),
                              self.max_skew, self.settle)
        # ``suspect`` is persisted (as 0 when clear), so the upgrade happens once. The
        # schema-6 credit starts at zero: an older store has credited no step.
        state['jump_credit'] = 0.0
        clock_persist(connection, state)

    def _ensure_columns(self, connection):
        """Add any revision-8 column an older store is missing, then backfill it.

        Called only from the schema-upgrade transaction, never on an ordinary open: the
        two backfill statements scan the table.
        """
        present = {row[1] for row in connection.execute('PRAGMA table_info(operations)')}
        for name, declaration in self._COLUMNS:
            if name in present:
                continue
            # PRAGMA output cannot be parameterised; the names are module constants.
            connection.execute('ALTER TABLE operations ADD COLUMN %s %s' % (name, declaration))
        connection.execute(
            'UPDATE operations SET replay_until = at + CASE state '
            "WHEN 'committed' THEN ? WHEN 'expired' THEN 0 ELSE ? END "
            'WHERE replay_until IS NULL',
            (self.committed_retention, self.retention))
        connection.execute(
            'UPDATE operations SET expires_at = CASE WHEN state = ? '
            'THEN COALESCE(reclaimed_at, at) + ? '
            "ELSE at + CASE state WHEN 'committed' THEN ? ELSE ? END END "
            'WHERE expires_at IS NULL',
            ('expired', self.tombstone_seconds, self.committed_retention, self.retention))
        # Schema 6: an existing tombstone was reclaimed with no credited step, so its
        # confirmed-timeline reclaim time is its raw reclaim time.
        connection.execute(
            "UPDATE operations SET aged_from = COALESCE(reclaimed_at, at) "
            "WHERE state = 'expired' AND aged_from IS NULL")

    def _ensure_store(self):
        """Create or upgrade the schema and import a legacy document in ONE transaction.

        An up-to-date store (``meta['schema'] == JOURNAL_SCHEMA``) only reads the schema
        version, the ``legacy_migrated`` marker and the running totals, all ``meta``
        point reads. Otherwise the schema is created or upgraded (indexes, revision-8
        columns and their backfill, the schema-5 trusted-clock state) in the same
        transaction as the legacy import. The ``legacy_migrated`` marker is checked on
        every open, so a store left behind by a process that crashed between schema
        creation and the legacy import is completed on the next open: the marker is
        absent and the legacy document is still there. A crash at any point therefore
        leaves either the untouched previous store/document (this transaction rolled
        back) or a fully upgraded store.
        """
        if self._ready:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        rename = False
        with self._transaction() as connection:
            stored = self._stored_schema(connection)
            if stored is None or stored < JOURNAL_SCHEMA:
                self._create_schema(connection)
            marker = connection.execute(
                "SELECT value FROM meta WHERE key = 'legacy_migrated'").fetchone()
            if marker is None:
                previous = self._migration_connection
                self._migration_connection = connection
                try:
                    imported = self._migrate_legacy()
                finally:
                    self._migration_connection = previous
                if imported is not None:
                    connection.execute(
                        "INSERT OR REPLACE INTO meta (key, value) VALUES "
                        "('legacy_migrated', ?)", (JOURNAL_SCHEMA,))
                    rename = True
            self._ensure_totals(connection)
        if rename and self.legacy_path is not None and self.legacy_path.is_file():
            try:
                self.legacy_path.replace(
                    self.legacy_path.with_name(self.legacy_path.name + '.migrated'))
            except OSError:
                pass
        self._ready = True

    def _migrate_legacy(self):
        """Import the legacy JSON document inside the open creation transaction.

        Returns the number of identities imported, or ``None`` when the marker must NOT
        be set (no document, or a document that could not be read), so a later open
        retries instead of abandoning a file that is still present.
        """
        connection = self._migration_connection
        legacy = self.legacy_path
        if connection is None or legacy is None or not legacy.is_file():
            return 0
        document = read_legacy_journal(legacy)
        if document is None:
            return None
        return self._import_records(connection, document)

    @staticmethod
    def _record_bytes(operation_id, record):
        try:
            return len(json.dumps({operation_id: record}, ensure_ascii=False).encode('utf-8'))
        except (TypeError, ValueError):
            return 0

    @staticmethod
    def _high_water(connection):
        row = connection.execute("SELECT value FROM meta WHERE key = 'high_water'").fetchone()
        try:
            return float(row[0]) if row is not None and row[0] is not None else 0.0
        except (TypeError, ValueError):
            return 0.0

    @staticmethod
    def _meta(connection, key, default=None):
        row = connection.execute('SELECT value FROM meta WHERE key = ?', (key,)).fetchone()
        return default if row is None or row[0] is None else row[0]

    @staticmethod
    def _meta_number(connection, key):
        row = connection.execute('SELECT value FROM meta WHERE key = ?', (key,)).fetchone()
        try:
            return int(float(row[0])) if row is not None and row[0] is not None else None
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _adjust(connection, *, live=0, tombstones=0, bytes_=0):
        """Apply a delta to the running totals (same transaction as the row write)."""
        if not (live or tombstones or bytes_):
            return
        for key, delta in (('live_count', live), ('tombstone_count', tombstones),
                           ('total_bytes', bytes_)):
            if not delta:
                continue
            current = OperationJournal._meta_number(connection, key) or 0
            connection.execute(
                'INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)',
                (key, int(current + delta)))

    @staticmethod
    def _recount(connection):
        """Recompute the running totals from the table (repair/migration only)."""
        row = connection.execute(
            'SELECT COUNT(*), COALESCE(SUM(bytes), 0), '
            "COALESCE(SUM(CASE WHEN state = 'expired' THEN 1 ELSE 0 END), 0) "
            'FROM operations').fetchone()
        total, size, tombstones = int(row[0]), int(row[1]), int(row[2])
        live = total - tombstones
        for key, value in (('live_count', live), ('tombstone_count', tombstones),
                           ('total_bytes', size)):
            connection.execute(
                'INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)', (key, value))
        return {'total': live, 'entries': live, 'tombstones': tombstones, 'bytes': size}
    @classmethod
    def _ensure_totals(cls, connection):
        """Establish the running totals when any of them is missing."""
        if all(cls._meta_number(connection, key) is not None
               for key in ('live_count', 'tombstone_count', 'total_bytes')):
            return False
        cls._recount(connection)
        return True

    @classmethod
    def _totals(cls, connection):
        """Running totals — one indexed meta read, never a table scan.

        The write path must stay flat as the store grows, so admission, capacity
        messages and the reported size all read the counters that the same transaction
        as every row write maintains. :meth:`_recount` (a full scan) is the repair path
        and is asserted equal to these counters by the tests.
        """
        if cls._ensure_totals(connection):
            pass
        live = cls._meta_number(connection, 'live_count') or 0
        tombstones = cls._meta_number(connection, 'tombstone_count') or 0
        size = cls._meta_number(connection, 'total_bytes') or 0
        return {'total': live, 'entries': live, 'tombstones': tombstones, 'bytes': size}

    @staticmethod
    def _row_record(row):
        record = {'state': row['state'], 'request_hash': row['request_hash'],
                  'principal': row['principal'], 'at': row['at'],
                  'envelope': json.loads(row['envelope']) if row['envelope'] else None,
                  'envelope_sha256': row['envelope_sha256']}
        if row['envelope_omitted']:
            record['envelope_omitted'] = True
        if row['reclaimed_at'] is not None:
            record['reclaimed_at'] = row['reclaimed_at']
        for column in ('actor', 'route'):
            if row[column] is not None:
                record[column] = row[column]
        for column in ('replay_until', 'expires_at', 'aged_from'):
            if row[column] is not None:
                record[column] = row[column]
        return record

    def _upsert(self, connection, operation_id, record):
        """Write one identity row and keep the running totals in step.

        The old row (if any) is read by primary key first so the counters change by a
        delta instead of a table scan; ``at`` is stamped with the trusted clock so a
        skewed write can never store a future timestamp.
        """
        state = record.get('state')
        if state not in ('in_progress', 'committed', 'unknown', 'expired'):
            state = 'unknown'
        stored = record.get('envelope')
        envelope = None if stored is None else self._serialized(stored)
        # Rows carry the RAW clock (never the trusted mark): a future stamp left by a
        # later-corrected jump only lengthens that row's retention.
        at = float(record['at']) if isinstance(record.get('at'), (int, float)) \
            else time.time()
        normalised = {'state': state, 'request_hash': record.get('request_hash'),
                      'principal': record.get('principal'), 'at': at}
        if stored is not None:
            normalised['envelope'] = stored
        if record.get('envelope_sha256') is not None:
            normalised['envelope_sha256'] = record['envelope_sha256']
        if record.get('envelope_omitted'):
            normalised['envelope_omitted'] = True
        reclaimed = record.get('reclaimed_at')
        if state == 'expired' and reclaimed is None:
            reclaimed = at
            normalised['reclaimed_at'] = reclaimed
        aged_from = None
        if state == 'expired':
            # An imported tombstone keeps its recorded confirmed-timeline time, else its
            # raw reclaim time (the most conservative value: it credits every step since).
            aged_from = record.get('aged_from')
            aged_from = float(aged_from) if isinstance(aged_from, (int, float)) \
                else float(reclaimed)
            normalised['aged_from'] = aged_from
        window = self.window(normalised)
        replay_until = at + window
        if state == 'expired':
            expires_at = float(reclaimed) + self.tombstone_seconds
        else:
            expires_at = replay_until
        size = self._record_bytes(operation_id, normalised)
        previous = connection.execute(
            'SELECT state, bytes FROM operations WHERE operation_id = ?',
            (operation_id,)).fetchone()
        connection.execute(
            'INSERT OR REPLACE INTO operations (operation_id, state, request_hash, '
            'principal, at, envelope, envelope_sha256, envelope_omitted, bytes, '
            'reclaimed_at, actor, route, replay_until, expires_at, aged_from) '
            'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
            (operation_id, state, normalised['request_hash'], normalised['principal'],
             normalised['at'], envelope, normalised.get('envelope_sha256'),
             1 if normalised.get('envelope_omitted') else 0, size,
             float(reclaimed) if reclaimed is not None else None,
             record.get('actor'), record.get('route'), replay_until, expires_at,
             aged_from))
        was_tombstone = previous is not None and previous['state'] == 'expired'
        is_tombstone = state == 'expired'
        old_bytes = int(previous['bytes']) if previous is not None else 0
        live = (0 if is_tombstone else 1) - (0 if previous is None else
                                             (0 if was_tombstone else 1))
        tombstones = (1 if is_tombstone else 0) - (1 if was_tombstone else 0)
        self._adjust(connection, live=live, tombstones=tombstones,
                     bytes_=size - old_bytes)
        return True

    def _import_records(self, connection, document, high_water=None):
        """Write one legacy/exported document's rows inside an OPEN transaction."""
        if not isinstance(document, dict):
            return 0
        if isinstance(document.get('entries'), dict) or \
                isinstance(document.get('tombstones'), dict):
            entries = document.get('entries') or {}
            tombstones = document.get('tombstones') or {}
            mark = document.get('high_water')
        else:
            entries, tombstones, mark = document, {}, None
        records = [(key, value) for key, value in list(entries.items())
                   if isinstance(key, str) and isinstance(value, dict)]
        for key, value in list(tombstones.items()):
            if isinstance(key, str) and isinstance(value, dict):
                tombstone = dict(value)
                tombstone.setdefault('state', 'expired')
                records.append((key, tombstone))
        imported = 0
        for key, record in records:
            if self._upsert(connection, key, record):
                imported += 1
        if high_water is not None:
            mark = high_water
        try:
            requested = float(mark) if mark else 0.0
        except (TypeError, ValueError):
            requested = 0.0
        current = self._high_water(connection)
        if requested > current:
            connection.execute(
                "INSERT OR REPLACE INTO meta (key, value) VALUES ('high_water', ?)",
                (requested,))
        elif current <= 0:
            # A legacy flat document has no mark: establish it at the current clock,
            # exactly as the previous reader did.
            connection.execute(
                "INSERT OR REPLACE INTO meta (key, value) VALUES ('high_water', ?)",
                (time.time(),))
        return imported

    def import_document(self, document, *, high_water=None):
        """Import or merge identities into the store (migration and operator restore).

        ``document`` is either this journal's own ``{'high_water', 'entries',
        'tombstones'}`` shape or a legacy flat ``operation_id -> record`` mapping.
        Existing rows are replaced. Returns the number of identities imported; the
        import is one transaction, so it either lands whole or not at all.
        """
        self._ensure_store()
        with self._transaction() as connection:
            return self._import_records(connection, document, high_water)

    def _blank(self):
        return {'schema': JOURNAL_SCHEMA, 'high_water': self._document_high_water(),
                'entries': self._load(), 'tombstones': self._tombstones()}

    def _document_high_water(self):
        with self._connection() as connection:
            return self._high_water(connection)

    def _document(self):
        """The journal in its documented document shape (operator/inspection view)."""
        return self._blank()

    def _load(self):
        """The live entries, for callers that only need the identity records."""
        self._ensure_store()
        with self._connection() as connection:
            return {row['operation_id']: self._row_record(row) for row in connection.execute(
                "SELECT * FROM operations WHERE state != 'expired'")}

    def _tombstones(self):
        self._ensure_store()
        with self._connection() as connection:
            return {row['operation_id']: self._row_record(row) for row in connection.execute(
                "SELECT * FROM operations WHERE state = 'expired'")}

    def export_document(self):
        """Export the store in the legacy document shape (backup/audit/migration)."""
        return self._document()

    # -- trusted clock ---------------------------------------------------------
    def _observe(self, connection, now):
        """Advance and persist the trusted-clock state for one write transaction.

        Returns the new state. Every write transaction calls this exactly once with the
        raw clock, inside the same transaction as its row writes.
        """
        state = clock_advance(clock_state(connection), now, self.max_skew, self.settle)
        clock_persist(connection, state)
        return state

    def clock(self, now=None):
        """The trusted-clock state the next write would persist (read-only view)."""
        self._ensure_store()
        moment = time.time() if now is None else now
        with self._connection() as connection:
            return clock_advance(clock_state(connection), moment, self.max_skew, self.settle)

    def reset_high_water(self, now=None):
        """Operator recovery after a clock correction. Returns the new mark.

        Sets ``high_water`` to the current clock and clears suspicion (``jump_credit``
        is kept, never reduced), which both
        accepts a corrected clock immediately and re-arms jump detection after a
        corrected forward jump left ``high_water`` in the future. It removes no identity
        by itself: a subsequent ``reclaim_expired`` still compacts a closed window to a
        tombstone rather than dropping it.
        """
        self._ensure_store()
        moment = float(time.time() if now is None else now)
        with self._transaction() as connection:
            # The jump credit is never reduced: tombstones keep ageing on the confirmed
            # timeline across a reset.
            credit = clock_state(connection)['jump_credit']
            clock_persist(connection, {'high_water': moment, 'suspect': False,
                                       'anchor': None, 'suspect_since': None,
                                       'jump_credit': credit})
        return moment

    @staticmethod
    def _serialized(data):
        return json.dumps(data, ensure_ascii=False)

    def _bounded(self, envelope):
        try:
            text = self._serialized(envelope)
        except (TypeError, ValueError):
            return None, hashlib.sha256(b'').hexdigest(), True
        raw = text.encode('utf-8')
        if len(raw) > self.max_envelope:
            return None, hashlib.sha256(raw).hexdigest(), True
        return envelope, hashlib.sha256(raw).hexdigest(), False

    def window(self, entry):
        """The retention window that applies to one record."""
        state = entry.get('state') if isinstance(entry, dict) else None
        if state == 'expired':
            return 0
        if state == 'committed':
            return self.committed_retention
        return self.retention

    def expired(self, entry, now=None):
        """Whether ``entry``'s idempotency receipt window has closed.

        The decision uses the trusted clock (:meth:`trusted_now`): while the store is
        (or the next write would make it) suspect, only the time elapsed since the step
        counts, from the anchor (``clamp(anchor + (now - suspect_since), anchor,
        anchor + max_skew)``). An unaccepted forward jump therefore cannot expire a
        receipt that is still inside its real window: during a +8 day jump a
        60-second-old committed receipt replays and a live uncertain reservation still
        reports ``124``.
        """
        if not isinstance(entry, dict):
            return False
        if entry.get('state') == 'expired':
            return True
        return entry.get('at', 0) + self.window(entry) <= self.trusted_now(now)

    def trusted_now(self, now=None, connection=None):
        """The trusted clock for expiry and replay-window decisions.

        ``now`` when not suspect, ``clamp(anchor + (now - suspect_since), anchor,
        anchor + max_skew)`` while suspect, evaluated against the transition the next
        write would make (one ``meta`` read,
        not a table scan). Rows are never stamped with it; they carry the raw clock.
        """
        moment = time.time() if now is None else now
        if connection is not None:
            state = clock_state(connection)
        else:
            self._ensure_store()
            with self._connection() as opened:
                state = clock_state(opened)
        return clock_trusted(clock_advance(state, moment, self.max_skew, self.settle),
                             moment, self.max_skew)

    # -- compaction / bounds ---------------------------------------------------
    def _over(self, connection):
        """Whether the store exceeds the one bound that can refuse a write.

        Only the live-identity count can refuse: the byte budget and the tombstone
        count are reported, never enforced by eviction and never an admission trigger,
        so a store full of tombstones can never block a keyed write.
        """
        return self._totals(connection)['entries'] > self.limit

    def _capacity_message(self, connection):
        totals = self._totals(connection)
        return ('Operation journal is at capacity (%d live identities out of %d; '
                '%d tombstones, %d bytes) and cannot hold another live identity. '
                'Reclaim closed receipt windows, let tombstones age out, or raise the '
                'reviewed JOURNAL_LIMIT'
                % (totals['entries'], self.limit, totals['tombstones'], totals['bytes']))

    def _tombstone(self, connection, operation_id, now, credit=0.0):
        """Compact one CLOSED-WINDOW record to a tombstone stamped with raw ``now``.

        ``aged_from = now - credit`` places the tombstone on the confirmed timeline
        (``credit`` is the store's ``jump_credit``), so its ageing never consumes a
        suspect forward step.

        The caller only passes records whose own retention window has genuinely closed
        (see :meth:`_reclaim`). There is no count gate: the tombstone count is reported
        by :meth:`stats` but never stops compaction, so closed receipts never linger as
        live identities that count toward :data:`JOURNAL_LIMIT`.
        """
        row = connection.execute('SELECT * FROM operations WHERE operation_id = ?',
                                 (operation_id,)).fetchone()
        if row is None or row['state'] == 'expired':
            return False
        aged_from = float(now) - float(credit)
        record = {'state': 'expired', 'request_hash': row['request_hash'],
                  'principal': row['principal'], 'at': row['at'], 'reclaimed_at': now,
                  'actor': row['actor'], 'route': row['route'], 'aged_from': aged_from}
        size = self._record_bytes(operation_id, record)
        window = self.window({'state': 'expired'})
        expires_at = float(now) + self.tombstone_seconds
        connection.execute(
            "UPDATE operations SET state = 'expired', envelope = NULL, "
            'envelope_omitted = 0, bytes = ?, reclaimed_at = ?, replay_until = ?, '
            'expires_at = ?, aged_from = ? WHERE operation_id = ?',
            (size, now, float(row['at']) + window, expires_at, aged_from, operation_id))
        delta = size - int(row['bytes'])
        self._adjust(connection, live=-1, tombstones=1, bytes_=delta)
        return True

    def _reclaim(self, connection, now, clock):
        """Compact every CLOSED-WINDOW identity to a tombstone. Returns the count.

        Runs only while the store is not suspect, and then against the raw clock ``now``.
        A committed receipt is a candidate only once its own
        :data:`JOURNAL_COMMITTED_RETENTION_SECONDS` window has closed; an in-window
        receipt is never a candidate, whatever the byte or tombstone count is.
        """
        if clock.get('suspect'):
            return 0
        # Compare the bare indexed column against a precomputed threshold (``at <= ?``,
        # not ``at + ? <= ?``) so the (state, at) index is an index range scan rather
        # than a full-table scan on every write.
        committed_before = now - self.committed_retention
        active_before = now - self.retention
        compacted = 0
        while True:
            rows = connection.execute(
                "SELECT operation_id FROM operations WHERE state = 'committed' "
                'AND at <= ? ORDER BY at ASC LIMIT 500', (committed_before,)).fetchall()
            rows += connection.execute(
                "SELECT operation_id FROM operations WHERE state IN ('in_progress', "
                "'unknown') AND at <= ? ORDER BY at ASC LIMIT 500",
                (active_before,)).fetchall()
            if not rows:
                break
            for row in rows:
                if self._tombstone(connection, row['operation_id'], now,
                                   clock.get('jump_credit') or 0.0):
                    compacted += 1
        return compacted

    def _drop_stale_tombstones(self, connection, now, clock):
        """Remove only tombstones older than the horizon on the CONFIRMED timeline.

        A tombstone is deleted only when ``aged_from < now - jump_credit - horizon``:
        its age excluding every suspect forward step credited since it was reclaimed.
        An accepted forward jump therefore extends retention by the jump length rather
        than ageing tombstones out, so no identity inside the client retry horizon
        (:data:`JOURNAL_RETRY_HORIZON_SECONDS`) is deleted by a credited jump; uncredited
        steps of 24 h or less are bounded by the retry contract. It also
        runs only while the store is not suspect, and is never used to satisfy the byte
        or count budget. This is the *only* place an identity row is deleted by policy.
        """
        if clock.get('suspect'):
            return 0
        # ``state = 'expired' AND aged_from < ?`` is a range scan over the stale
        # tombstones only, on the schema-6 (state, aged_from) index.
        stale_before = now - float(clock.get('jump_credit') or 0.0) - self.tombstone_seconds
        row = connection.execute(
            "SELECT COUNT(*), COALESCE(SUM(bytes), 0) FROM operations "
            "WHERE state = 'expired' AND aged_from < ?", (stale_before,)).fetchone()
        removed, size = int(row[0]), int(row[1])
        if not removed:
            return 0
        connection.execute(
            "DELETE FROM operations WHERE state = 'expired' AND aged_from < ?",
            (stale_before,))
        self._adjust(connection, tombstones=-removed, bytes_=-size)
        return removed

    def _admit(self, connection, now, clock, operation_id, record):
        """Maintenance, then write one row unless the live-identity bound refuses it.

        Reclaim and tombstone ageing (both no-ops while suspect) run first and stay
        committed with the clock observation even when the row is refused, so a full
        journal still makes progress toward settling and reclaiming. The row itself is
        written under a savepoint: when the live identities would exceed ``limit`` it is
        rolled back and the capacity message is returned (the caller raises
        :class:`JournalFull` after the commit). There is no eviction path for a live
        identity here.
        """
        self._reclaim(connection, now, clock)
        self._drop_stale_tombstones(connection, now, clock)
        connection.execute('SAVEPOINT admit')
        self._upsert(connection, operation_id, record)
        refused = None
        if self._over(connection):
            connection.execute('ROLLBACK TO admit')
            refused = self._capacity_message(connection)
        connection.execute('RELEASE admit')
        return refused

    def peek(self, operation_id):
        """This id's ``{principal, request_hash}``, ``None`` for no entry, or raise ``UNKNOWN``.

        The read-only probe of the merge-acquire identity check (kittrial-5bb.750). It
        never opens a source journal file with SQLite, never calls ``_ensure_store``,
        ``_connection`` or ``_transaction``, and writes nothing in the project: it makes
        one validated observation between two samples S0 and S1 (``lstat`` of the six
        journal names, a lock query, and the content), reads a private copy of the store,
        and decides only from inside that window. A journal it cannot read reliably raises
        :class:`OperationJournalUnknown` with one of the eight reasons; a held write lock
        is waited for, as base's ``lookup`` would, up to :data:`PEEK_BUSY_SECONDS`.

        What it detects is limited to a difference in what its samples read: the six
        names' ``lstat``, the store and ``-wal`` bytes it hashes, the ``-shm`` WAL-index
        header, the legacy document's bytes, and the two lock queries. A commit that
        changes none of those between S0's first content read and S1's final content check
        is not seen. In particular a store that had no sidecars at S0 can take a commit
        before the final main-file hash that leaves that hash unchanged (reproduced on
        SQLite 3.37.2); such a commit, like a transaction still in flight at S1 and any
        commit after S1, is a late commit under W3, and base's own post-gate comparison
        answers it (docs/HTTP_MUTATION_PERSISTENCE.md, "The merge-acquire journal probe").
        With no store, a migration that creates the store after S1's names is answered from
        the captured legacy document only when that document validated; one that does not
        validate is refused (``unreadable-legacy`` or ``malformed-legacy``). The probe takes
        no lock and reads no third sample.
        """
        deadline = _peek_clock() + PEEK_BUSY_SECONDS
        while True:
            try:
                return self._peek_once(operation_id)
            except _PeekBusy:
                if _peek_clock() >= deadline:
                    raise OperationJournalUnknown('unreadable-store') from None
                _peek_sleep(PEEK_BUSY_STEP)

    def _peek_once(self, operation_id):
        """One observation, steps 1-6 of the probe (see :meth:`peek`)."""
        store = str(self.path)
        legacy = str(self.legacy_path) if self.legacy_path is not None else store + '.legacy-absent'
        wal, shm, rollback = store + '-wal', store + '-shm', store + '-journal'
        names = (store, wal, shm, rollback, legacy, legacy + '.migrated')
        view = _peek_lstat_view or (lambda sampled: sampled)

        def sample():
            out = {}
            for name in names:
                out[name] = view(_lstat_tuple(name))
                if name == rollback:
                    _peek_hook('S-mid')        # between the store family and the legacy names
            return out

        try:
            s0 = sample()
            _peek_hook('S0')
            present = {name for name, value in s0.items() if value is not None}
            for name in present:
                if s0[name][0] != stat.S_IFREG:
                    raise OperationJournalUnknown('unreadable-legacy' if name in names[4:]
                                                  else 'unreadable-store')
            if rollback in present:
                raise OperationJournalUnknown('rollback-journal')
            if store not in present and (wal in present or shm in present):
                raise OperationJournalUnknown('sidecar-without-store')
            if wal in present and shm not in present:
                raise OperationJournalUnknown('wal-without-shm')
            api = _lock_api() if store in present else None
            if store in present and api is None:
                raise OperationJournalUnknown('unreadable-store')

            def locked(when):
                if shm in present and _write_locked(api, shm, *_SHM_LOCKS):
                    return True
                _peek_hook(when + '-between-queries')
                return _write_locked(api, store, *_DB_LOCKS)

            if store in present and locked('S0'):
                raise _PeekBusy()
            _peek_hook('locks0')
            header0 = _shm_header(shm) if shm in present else None
            _peek_hook('shm0')
            document = None
            if legacy in present:
                document = _peek_legacy(legacy)
            _peek_hook('legacy')
            row = None
            marker = False
            parts = [name for name in (store, wal) if name in present]
            with tempfile.TemporaryDirectory(prefix='kit-journal-peek-') as private:
                copied = []
                for name in parts:
                    copied.append(_copy_hashed(name, os.path.join(private, 'copy' + name[len(store):])))
                _peek_hook('copy')
                # S1: the names, then both lock queries, then the content checks LAST.
                if sample() != s0:
                    raise OperationJournalUnknown('changed-during-read')
                _peek_hook('S1-names')
                if store in present and locked('S1'):
                    raise _PeekBusy()
                _peek_hook('S1-locks')
                if document is not None and _peek_legacy(legacy)[0] != document[0]:
                    raise OperationJournalUnknown('changed-during-read')
                if [_sha256_file(name) for name in parts] != copied:
                    raise OperationJournalUnknown('changed-during-read')
                if shm in present and _shm_header(shm) != header0:
                    raise OperationJournalUnknown('changed-during-read')
                _peek_hook('S1')
                if store in present:
                    uri = 'file:%s?mode=rw' % urllib.parse.quote(os.path.join(private, 'copy'), safe='/')
                    connection = sqlite3.connect(uri, uri=True, isolation_level=None)
                    try:
                        tables = {found[0] for found in connection.execute(
                            "SELECT name FROM sqlite_master WHERE type = 'table'")}
                        marker = 'meta' in tables and connection.execute(
                            "SELECT 1 FROM meta WHERE key = 'legacy_migrated'").fetchone() is not None
                        if 'operations' in tables:
                            found = connection.execute(
                                'SELECT principal, request_hash FROM operations WHERE operation_id = ?',
                                (operation_id,)).fetchone()
                            row = None if found is None else {'principal': found[0],
                                                              'request_hash': found[1]}
                    finally:
                        connection.close()
        except OperationJournalUnknown:
            raise
        except _PeekBusy:
            raise
        except FileNotFoundError:
            raise OperationJournalUnknown('changed-during-read') from None
        except (OSError, ValueError, RecursionError, sqlite3.Error):
            raise OperationJournalUnknown('unreadable-store') from None
        if not marker and document is not None and document[1] is not None:
            # r2 (C-R750S2-03): chosen by KEY PRESENCE, never truthiness: the importer applies a
            # tombstone after the entry, so a present tombstone wins even when it is empty, and
            # the record chosen is then validated (an empty one has no principal: malformed-record).
            tombstones, entries = document[1]['tombstones'], document[1]['entries']
            if operation_id in tombstones:
                record = tombstones[operation_id]
            elif operation_id in entries:
                record = entries[operation_id]
            else:
                record = None
            if record is not None:
                row = {'principal': record.get('principal'), 'request_hash': record.get('request_hash')}
        if row is not None and not isinstance(row['principal'], str):
            raise OperationJournalUnknown('malformed-record')
        return row

    def kept(self, operation_id, margin, now=None):
        """The committed record of ``operation_id`` if its answer is kept for longer than ``margin`` seconds.

        ``None`` when there is none. This question writes nothing (kittrial-xdik): it creates, upgrades and
        migrates no store. So a store that this kit has not upgraded yet, or a legacy document alone, holds
        no kept answer; the next write migrates it. A store that is no regular file, cannot be read or stays
        busy for :data:`KEPT_BUSY_SECONDS` raises.

        The answer must outlast the margin by the trusted clock of now, and also by the trusted clock at the
        end of the margin. The margin alone must not look like a jump of the clock, which would hold the
        trusted clock back and make an old answer young.
        """
        started = time.monotonic()
        deadline = started + KEPT_BUSY_SECONDS
        while True:
            try:
                found = self._kept_row(operation_id, max(0.0, deadline - time.monotonic()),
                                       time.monotonic() < started + KEPT_QUIET_SECONDS)
                break
            except _KeptBusy:
                if time.monotonic() >= deadline:
                    raise TimeoutError('The operation journal is busy') from None
                time.sleep(KEPT_BUSY_STEP)
        if found is None:
            return None
        record, clock = found
        if record['state'] != 'committed' or record.get('envelope_omitted'):
            return None
        moment = time.time() if now is None else now

        def trusted(at):
            return clock_trusted(clock_advance(clock, at, self.max_skew, self.settle), at, self.max_skew)
        ends = record['at'] + self.window(record)
        return record if ends > max(trusted(moment) + margin, trusted(moment + margin)) else None

    def _kept_row(self, operation_id, wait, quiet):
        """One read of a row and the clock state, as ``(record, clock)``, or ``None``; see :meth:`kept`.

        Even a read-only connection creates the ``-shm`` and ``-wal`` files of a store in WAL mode when they
        are not there, and leaves them behind; in a folder it may not write to, it fails. They are missing
        whenever nobody has the store open. Then the store file alone holds everything, and it is read as
        immutable: without a lock and without another file. If somebody wrote meanwhile, it is read again.
        With ``quiet`` a store in use is not read yet: its user may be about to close it, and a connection
        opened at that moment would leave the two files behind.
        """
        store = str(self.path)
        wal, shm, rollback = store + '-wal', store + '-shm', store + '-journal'

        def sample():
            return {name: _lstat_tuple(name) for name in (store, wal, rollback)}
        before = sample()
        if before[store] is None:
            return None
        index = _lstat_tuple(shm)
        if any(found is not None and found[0] != stat.S_IFREG for found in (*before.values(), index)):
            raise ValueError('The operation journal is not a regular file')
        logged = before[wal] is not None and before[wal][3] > 0
        alone = before[rollback] is None and not logged
        if logged and (quiet or index is None):
            raise _KeptBusy()                   # without a -shm its last user is closing it: that file goes first
        uri = '%s?mode=ro%s' % (Path(os.path.abspath(store)).as_uri(), '&immutable=1' if alone else '')
        try:
            connection = sqlite3.connect(uri, uri=True, timeout=wait, isolation_level=None)
            try:
                connection.row_factory = sqlite3.Row
                connection.execute('BEGIN')     # one snapshot for the row and the clock
                schema = self._stored_schema(connection)
                row = clock = None
                if schema is not None and schema >= JOURNAL_SCHEMA:
                    row = connection.execute('SELECT * FROM operations WHERE operation_id = ?',
                                             (operation_id,)).fetchone()
                    clock = clock_state(connection)
            finally:
                connection.close()
        except sqlite3.Error:
            if sample() != before:
                raise _KeptBusy() from None
            raise
        if alone and sample() != before:
            raise _KeptBusy()
        return None if row is None else (self._row_record(row), clock)

    def lookup(self, operation_id):
        """One indexed point lookup: the live record or its tombstone, else ``None``."""
        self._ensure_store()
        with self._connection() as connection:
            row = connection.execute('SELECT * FROM operations WHERE operation_id = ?',
                                     (operation_id,)).fetchone()
        return self._row_record(row) if row is not None else None

    def pending_owner_creates_snapshot(self, principal, limit=20):
        """Bounded candidates and their exact total from one read snapshot."""
        if type(limit) is not int or not 1 <= limit <= 21:
            raise ValueError("Owner creation discovery limit must be between 1 and 21")
        self._ensure_store()
        with self._connection() as connection:
            connection.execute('BEGIN')
            total = connection.execute(
                "SELECT COUNT(*) FROM operations WHERE principal = ? AND route = 'requirements.create' "
                "AND state IN ('unknown', 'in_progress')", (principal,)).fetchone()[0]
            rows = connection.execute(
                "SELECT * FROM operations WHERE principal = ? AND route = 'requirements.create' "
                "AND state IN ('unknown', 'in_progress') ORDER BY operation_id LIMIT ?",
                (principal, limit)).fetchall()
        return {'items': [dict(self._row_record(row), operation_id=row['operation_id']) for row in rows],
                'total': total}

    # -- mutations -------------------------------------------------------------
    def reserve(self, operation_id, request_hash, principal):
        """Reserve a new identity, compacting closed receipt windows first.

        Raises :class:`JournalFull` only when the live identities plus this new one
        genuinely exceed the live-identity bound. No live identity is ever evicted to
        make room, so the only thing that can refuse is a journal that is really full.
        The identity row is rolled back (only the clock observation and time-based
        maintenance commit), so no pre-existing identity changes and no effect has run.
        """
        if not isinstance(operation_id, str) or not operation_id:
            raise ValueError('operation_id must be a non-empty string')
        self._ensure_store()
        with self._transaction() as connection:
            now = time.time()
            clock = self._observe(connection, now)
            refused = self._admit(connection, now, clock, operation_id, {
                'state': 'in_progress', 'request_hash': request_hash,
                'principal': principal, 'at': now,
                'actor': self._actor, 'route': self._route})
        if refused:
            raise JournalFull(refused)

    def complete(self, operation_id, envelope, request_hash, principal):
        """Record the committed response envelope for an identity (one transaction)."""
        self._ensure_store()
        with self._transaction() as connection:
            now = time.time()
            clock = self._observe(connection, now)
            stored, digest, omitted = self._bounded(envelope)
            record = {'state': 'committed', 'request_hash': request_hash,
                      'principal': principal, 'at': now, 'envelope': stored,
                      'envelope_sha256': digest,
                      'actor': self._actor, 'route': self._route}
            if omitted:
                record['envelope_omitted'] = True
            refused = self._admit(connection, now, clock, operation_id, record)
        if refused:
            raise JournalFull(refused)

    #: The directed actor label and canonical route of the guarded mutation. The
    #: journal created by :func:`run_guarded` carries them so every row records which
    #: actor and route the identity was directed at, not only the principal digest.
    _actor = None
    _route = None

    def mark_unknown(self, operation_id):
        """Keep a reservation whose outcome is not known to be pre-effect."""
        self._ensure_store()
        with self._transaction() as connection:
            now = time.time()
            self._observe(connection, now)
            row = connection.execute('SELECT * FROM operations WHERE operation_id = ?',
                                     (operation_id,)).fetchone()
            if row is None or row['state'] == 'expired':
                return
            record = self._row_record(row)
            record['state'] = 'unknown'
            record['at'] = now
            self._upsert(connection, operation_id, record)

    def discard(self, operation_id):
        """Release a reservation that is proven pre-effect."""
        self._ensure_store()
        with self._transaction() as connection:
            self._observe(connection, time.time())
            row = connection.execute(
                'SELECT state, bytes FROM operations WHERE operation_id = ?',
                (operation_id,)).fetchone()
            connection.execute('DELETE FROM operations WHERE operation_id = ?',
                               (operation_id,))
            if row is not None:
                tombstone = row['state'] == 'expired'
                self._adjust(connection, live=0 if tombstone else -1,
                             tombstones=-1 if tombstone else 0,
                             bytes_=-int(row['bytes']))

    def reclaim_expired(self, now=None):
        """Compact every closed-window identity to a tombstone. Returns the count.

        This is the automatic maintenance step on every write and the operator action
        for a deployment that wants to compact the journal before the limit is reached.
        It is a write transaction, so it observes the clock like any write, and it does
        nothing while the store is suspect. Only a record whose OWN window has closed is
        a candidate; unlike :meth:`prune` it never lets an exact retry repeat: the
        tombstone keeps refusing the reclaimed identity as expired.
        """
        self._ensure_store()
        moment = time.time() if now is None else now
        with self._transaction() as connection:
            clock = self._observe(connection, moment)
            removed = self._reclaim(connection, moment, clock)
            self._drop_stale_tombstones(connection, moment, clock)
        return removed

    def prune(self, before):
        """Hard-remove identities last touched before ``before`` (epoch seconds).

        This is the explicit operator override for a still-live identity (for example
        after reconciling a stuck unknown). It is deliberately the *only* action that
        removes a record without a tombstone, so after a prune an exact retry of the
        pruned operation can repeat the effect: reconcile canonical state first, then
        have the client use a fresh ``operation_id``. Returns the count removed.
        """
        self._ensure_store()
        with self._transaction() as connection:
            live_row = connection.execute(
                "SELECT COUNT(*), COALESCE(SUM(bytes), 0) FROM operations "
                "WHERE state != 'expired' AND at < ?", (before,)).fetchone()
            tomb_row = connection.execute(
                "SELECT COUNT(*), COALESCE(SUM(bytes), 0) FROM operations "
                "WHERE state = 'expired' AND at < ?", (before,)).fetchone()
            removed = int(live_row[0])
            connection.execute(
                "DELETE FROM operations WHERE state != 'expired' AND at < ?", (before,))
            connection.execute(
                "DELETE FROM operations WHERE state = 'expired' AND at < ?", (before,))
            self._adjust(connection, live=-removed, tombstones=-int(tomb_row[0]),
                         bytes_=-(int(live_row[1]) + int(tomb_row[1])))
        return removed

    def stats(self, now=None):
        """Operator-visible size and state of the store — report, never evict.

        Every number is authoritative: the by-state counts and byte sums come from the
        table (this is an operator/admin call, not the write path), the running totals
        are cross-checked against a recount, and ``live_bytes``/``tombstone_bytes`` plus
        ``over_bytes``/``over_tombstones``/``over_limit`` show where the store stands
        against the configured bounds. The persisted trusted-clock state is reported as
        ``high_water``, ``suspect``, ``anchor`` and ``suspect_since``
        (``clock_skewed`` = ``suspect``); ``trusted_now`` is the clock the next decision
        would use. ``journal_mode`` reports the SQLite mode (``wal``).
        """
        self._ensure_store()
        moment = time.time() if now is None else now
        with self._connection() as connection:
            clock = clock_state(connection)
            view = clock_advance(clock, moment, self.max_skew, self.settle)
            trusted = clock_trusted(view, moment, self.max_skew)
            states = {'in_progress': 0, 'committed': 0, 'unknown': 0}
            live_bytes = 0
            tombstone_bytes = 0
            tombstones = 0
            expired = 0
            for row in connection.execute('SELECT state, at, bytes FROM operations'):
                size = int(row['bytes'] or 0)
                if row['state'] == 'expired':
                    tombstones += 1
                    tombstone_bytes += size
                    continue
                if row['state'] in states:
                    states[row['state']] += 1
                live_bytes += size
                if row['at'] + self.window({'state': row['state']}) <= trusted:
                    expired += 1
            live = states['in_progress'] + states['committed'] + states['unknown']
            self._ensure_totals(connection)
            running = self._totals(connection)
            totals_bytes = live_bytes + tombstone_bytes
            recount = {'total': live, 'entries': live, 'tombstones': tombstones,
                       'bytes': totals_bytes}
            mode = connection.execute('PRAGMA journal_mode').fetchone()[0]
        report = {'total': live, 'limit': self.limit,
                  'retention': self.retention,
                  'committed_retention': self.committed_retention,
                  'tombstone_seconds': self.tombstone_seconds,
                  'expired': expired, 'reclaimable': 0 if view['suspect'] else expired,
                  'states': states, 'tombstones': tombstones,
                  'tombstone_limit': self.tombstone_limit,
                  'max_skew': self.max_skew, 'settle_seconds': self.settle,
                  'trusted_now': trusted,
                  'bytes': totals_bytes,
                  'live_bytes': live_bytes, 'tombstone_bytes': tombstone_bytes,
                  'limit_bytes': self.max_bytes,
                  'live': live,
                  'over_limit': live > self.limit,
                  'over_bytes': totals_bytes > self.max_bytes,
                  'over_tombstones': tombstones > self.tombstone_limit,
                  'running_totals': running,
                  'recount': recount,
                  'running_totals_match': running == recount,
                  'journal_mode': mode,
                  'file_bytes': self.path.stat().st_size if self.path.exists() else 0,
                  'schema': JOURNAL_SCHEMA}
        # The clock fields describe the state as of ``now`` (what the next write would
        # persist and what ``trusted_now`` uses); ``clock_persisted`` is the stored row.
        report.update(clock_report(view))
        report['clock_persisted'] = clock_report(clock)
        return report


def _envelope(code, stderr='', **extra):
    payload = {'returncode': code, 'stdout': '', 'stderr': stderr}
    payload.update(extra)
    return payload


def server_time(now=None):
    """The server's clock for a write answer: UTC with its offset, whole seconds (kittrial-5bb.97)."""
    import datetime
    moment = datetime.datetime.now(datetime.timezone.utc) if now is None else \
        datetime.datetime.fromtimestamp(now, datetime.timezone.utc)
    return moment.replace(microsecond=0).isoformat()


def stamp_write(envelope):
    """Put ``server_time`` on the answer of a write that was carried out; the same answer is returned.

    Only a successful answer (return code 0) that has none yet: a refusal, a busy and an
    uncertain answer say nothing about when something was written, and an answer that is
    stamped keeps its time (a replayed write returns the time it was carried out).
    """
    if isinstance(envelope, dict) and envelope.get('returncode') in (None, 0) and 'server_time' not in envelope:
        envelope['server_time'] = server_time()
    return envelope


#: The ids the HTTP service allocates (http_auth: ``usr_``/``agent_`` + 16 hex). As a
#: declared actor the shape is reserved for that service (``reserved_comments.HTTP_ACTOR``).
HTTP_ACTOR_ID = re.compile(r'(?:usr|agent)_[0-9a-f]{16}')


def http_actor_id(actor):
    """The account or agent id an actor label claims (``usr_...`` or ``usr_.../label``), or None."""
    head = actor.split('/', 1)[0] if isinstance(actor, str) else None
    return head if head and HTTP_ACTOR_ID.fullmatch(head) else None


def http_shaped_names(names):
    """The names in a list (an operator allowlist) that have the exact reserved shape of an
    HTTP account or agent id. Only the exact shape is reserved: `usr_` or `agent_` and 16
    lowercase hex digits. A near miss (15 digits, `USR_`) is an ordinary name."""
    return [name for name in names or [] if isinstance(name, str) and http_actor_id(name) is not None]


class AnyOf(frozenset):
    """One of the named capabilities: what the table holds for an operation the web service may
    send under any one of them (a score write goes under whichever of its three standings the
    caller holds, kittrial-5bb.650.4 Slice 1 r5). Unlike a tuple, which names capabilities ALL
    required (kittrial-5bb.378). Read as the set of alternatives."""

    def __str__(self):
        return 'any of ' + ', '.join(sorted(self))

    __repr__ = __str__


def required_capabilities(capability):
    """The capabilities a binding names, ALL of which must hold, or an empty tuple.

    Most actions need one capability and the table holds its string. A route that needs
    two at once - a release deploy needs ``coordinate`` plus the release authority
    (kittrial-5bb.378 review s1, design section 4) - names a tuple in the table, and every
    one of them is re-checked here. An :class:`AnyOf` comes back as the set of its
    alternatives (one of which must hold; :func:`verified_web_authority` reads it so). A
    malformed value is no capability, never a partial pass: the check fails closed.
    """
    if isinstance(capability, str):
        return (capability,)
    if isinstance(capability, (tuple, list, frozenset, set)):
        needed = tuple(capability)
        if needed and all(isinstance(item, str) for item in needed):
            return needed
    return ()


def verified_web_authority(request, authority_config, capability, project):
    """Whether the configured service grants every named capability in this exact project.

    ``capability`` is one capability, a tuple of them all required, or an :class:`AnyOf` of
    alternatives (see :func:`required_capabilities`). A descriptor is never authority by
    itself. Mutations call this inside the guarded effect, under the live authority lock; a
    PURE read - one with no descriptor, no operation identity and no identity check - no
    longer takes that lock, because it never reads the authority store (kittrial-5bb.281).
    Any request that validates authority, reserves an operation identity or runs an identity
    check still holds it. This helper does not infer a capability from an actor name or an
    SSH payload.

    The descriptor names the one capability the route requested (for a release deploy,
    the release authority); every additional capability is decided from the SAME live
    principal, so a release-granted agent without coordination is refused here too. For
    alternatives, the descriptor names the one the route asked for, and that one alone is
    decided.
    """
    needed = required_capabilities(capability)
    descriptor = request.get('authority')
    if (authority_config is None or not needed or not isinstance(descriptor, dict)
            or request.get('project') != project
            or descriptor.get('project') != project
            or descriptor.get('capability') not in needed):
        return False
    descriptor = {k: v for k, v in descriptor.items() if k not in ('store', 'lock')}
    state = read_state(authority_config.store)
    if isinstance(capability, AnyOf):
        decide(state, descriptor)
        return True
    for name in needed:
        decide(state, dict(descriptor, capability=name))
    return True


def http_actor_denial(request, authority_config):
    """Why a request under an HTTP-shaped actor is refused, as the envelope, or None.

    An actor with the shape of an account or agent id is what makes a record read as
    written under HTTP authority, so EVERY endpoint action under one needs the verified
    live-authority descriptor (kittrial-5bb.70 review 01a10262), whether or not the
    process was launched with ``--require-authority``: the descriptor must be present,
    must pass ``decide`` against the live store, and must name that actor (the account
    itself, or the agent whose credential the descriptor carries). The denials are the
    ones ``run_guarded`` returns, so the HTTP service maps them identically; a guarded
    mutation is then re-validated under the authority lock as before.
    """
    head = http_actor_id(request.get('actor'))
    if head is None:
        return None
    if authority_config is None:
        return _envelope(126, stderr='Live authority is not configured\n', authority_status=401)
    authority = request.get('authority')
    if not isinstance(authority, dict):
        return _envelope(126, stderr='Live authority descriptor required: an HTTP account or agent actor acts '
                                     'only with one\n', authority_status=401)
    descriptor = {key: value for key, value in authority.items() if key not in ('store', 'lock')}
    try:
        state = read_state(authority_config.store)
        decide(state, descriptor)
    except AuthorityDenied as denied:
        return _envelope(126, stderr='%s\n' % denied.message, authority_status=denied.status)
    allowed = {descriptor.get('user_id')}
    credential = (state.get('credentials') or {}).get(descriptor.get('credential_id')) \
        if descriptor.get('credential_id') else None
    if isinstance(credential, dict) and credential.get('agent_id'):
        allowed.add(credential['agent_id'])
    if head not in allowed:
        return _envelope(126, stderr='The actor is not the account or agent the live-authority descriptor '
                                     'names\n', authority_status=403)
    return None


def descriptor_actor_denial(request, authority_config, reserved):
    """Why a request the web service sent under a name that is NOT a web id is refused, or None.

    ``http_actor_denial`` judges an actor with the shape of an account or agent id. Every
    other name went through unjudged, so the web service could be made to write under a
    host actor's name: by a member, with an ``actor`` in the body of a task write
    (kittrial-5bb.181, closed in the routes), and by a project owner, with a worker
    credential ISSUED under that name (kittrial-5bb.184). The tracker's rows carry the name
    and nothing else, and "is the caller the assignee, is it the author" is asked of the
    name, so such a credential was that actor.

    Launched by the service, with the live-authority descriptor, a name without the shape
    of a web id is written only

    * by a worker credential (the one the descriptor names, read from the live store),
    * inside that credential's own namespace (``NAME`` or ``NAME/...``),
    * when the namespace is nobody else's (``actor_names.collision``): not a session actor
      of the project or a name of that shape, not a name on the operator or verifier
      list, not the web service's own namespace -- the one it was launched with, which
      ``AuthorityConfig.service_namespace`` carries (kittrial-5bb.188 item 3), not only
      ``http`` -- and not a name that reads as another (a leading or trailing dot or
      dash, an ``@host``).

    A credential issued before kittrial-5bb.188 carries no ``actor_rows_checked`` mark, so
    it is judged again by the project's own tracker rows (one bd export): a name the
    tracker was already holding before the credential existed is somebody else's, and the
    write is refused. Rows inside the lifetime of an earlier credential of the SAME name,
    issued by the same owner for the same project and not itself refused by the row rule,
    are not held against it (kittrial-5bb.188 item 3); a credential the kit has since
    judged (``actor_rows_checked`` or ``actor_rows_refused``) or a superuser waived
    (``actor_waived``) carries a settled outcome and is not read against the tracker again
    (items 4 and 5). An export that yields no rows at all is a host fault answered
    ``fault: "tracker"`` (item 1), never "the tracker holds nothing".

    ``reserved`` is called only when a namespace has to be judged and returns the host's
    names (``sessions``, ``operators``, ``verifiers``, and ``authors`` from the tracker
    when asked with ``rows=`` and the earlier credentials' lifetimes with ``own=``). A
    request without a descriptor is not judged here: on the SSH path there is none, and the
    service's own reads carry none; a write the service sends without one is refused by
    ``run_guarded``.
    """
    if authority_config is None:
        return None
    authority = request.get('authority')
    actor = request.get('actor')
    if not isinstance(authority, dict) or http_actor_id(actor) is not None:
        return None
    if isinstance(actor, str) and actor and actor == authority.get('user_id'):
        return None                                  # the account itself, whatever its id looks like
    import actor_names
    try:
        state = read_state(authority_config.store)
    except AuthorityDenied as denied:
        return _envelope(126, stderr='%s\n' % denied.message, authority_status=denied.status)
    credential = (state.get('credentials') or {}).get(authority.get('credential_id')) \
        if authority.get('via') == 'credential' and authority.get('credential_id') else None
    if not isinstance(credential, dict) or credential.get('agent_id'):
        return _envelope(126, stderr='The actor is not the account or agent the live-authority descriptor '
                                     'names\n', authority_status=403)
    namespace = credential.get('actor')
    if not actor_names.inside(actor, namespace):
        return _envelope(126, stderr='The actor is outside the namespace of the credential the live-authority '
                                     'descriptor names\n', authority_status=403)
    service = getattr(authority_config, 'service_namespace', actor_names.SERVICE_NAMESPACE)
    service = (service, actor_names.SERVICE_NAMESPACE)
    reason = actor_names.collision(namespace, service=service, **reserved())
    if reason is None and credential.get('actor_rows_refused'):
        # Judged by the rows at an earlier write and refused then: refuse again without a
        # read (kittrial-5bb.188 item 5). The stored reason is the kit's own rule word.
        stored = credential.get('actor_rows_refused')
        reason = stored if isinstance(stored, str) and stored else actor_names.ROWS
    elif reason is None and not (credential.get('actor_rows_checked') or credential.get('actor_waived')):
        # Issued before the row rule, or never judged: the project's own rows decide
        # (kittrial-5bb.188 items 1 and 5). Rows inside an earlier same-name credential's own
        # lifetime that the row rule did not refuse are not held against this one (item 3);
        # a superuser's waiver (item 4) is its own settled mark and skips this.
        issued = credential.get('created_at')
        own = actor_names.own_intervals(state.get('credentials') or {}, namespace,
                                        credential.get('user_id'), credential.get('project_id'),
                                        exclude=authority.get('credential_id'))
        try:
            reason = actor_names.collision(namespace, service=service,
                                           **reserved(rows=issued if isinstance(issued, str) and issued else True,
                                                      own=own))
        except actor_names.TrackerRowsUnreadable as rows_unreadable:
            # The export was read but holds a row that cannot be parsed: its own mark and its
            # own sentence naming the row ids and the operator repair, never "try again
            # shortly" (kittrial-5bb.243 item N7). This arm is BEFORE the bare fault's
            # because the exception subclasses it. The ids ride as a bounded, checked field
            # for the service, never as a stderr tail (r2 review item 1).
            return _envelope(2, stderr='%s\n' % rows_unreadable, fault='unreadable-rows',
                             unreadable_rows=list(rows_unreadable.ids or ()),
                             unreadable_total=rows_unreadable.total)
        except actor_names.TrackerUnreadable as unreadable:
            # Not a refusal of the request: the tracker could not be read (item 1).
            return _envelope(2, stderr='%s\n' % unreadable, fault='tracker')
        except actor_names.TrackerMergeSlotMissing as missing:
            # The tracker was read but carries no merge slot (rows without it, or no rows at
            # all): its own mark, so the service says what to do (merge-create) instead of
            # "try again shortly" (kittrial-5bb.202 item 1; rev-3 item 3(c)).
            return _envelope(2, stderr='%s\n' % missing, fault='merge-slot')
    if reason is not None:
        return _envelope(126, stderr='%s\n' % actor_names.refusal(namespace, reason), authority_status=403)
    return None


#: The ONE table of what a request the web service sends must be authorized for
#: (kittrial-5bb.261): endpoint action -> the capability ``http_service.py`` asks for the
#: route that sends it. A mapping value is keyed by the action's operation (the first
#: argument; for ``review`` the ``operation`` of the attached record), with ``None`` for
#: every other operation of that action. A request carrying a block is refused if its
#: action or operation is absent from this table. The five service-only actions
#: are not judged there at all: they carry their own exact check
#: (``project_creation.SERVICE_ACTIONS``).
BLOCK_CAPABILITIES = {
    'work': {'lanes': CAP_READ, 'summary': CAP_READ},
    # kittrial-5bb.664 (B) r2: owed-to-me read under the live read descriptor.
    'owed': CAP_READ,
    # Agent scores (kittrial-5bb.650.4 Slice 1): a read of the project's rows under the read
    # descriptor. The two write forms (``scores assess|void TASK``) go under whichever of its
    # three standings the route finds the caller to hold (``_project_score_write_capability``),
    # so the table names them as alternatives: with the read alone here (r1-r4) the endpoint
    # refused every score write the service sent.
    'scores': {'assess': AnyOf((CAP_REVIEWS, CAP_COORDINATE, CAP_APPROVE)),
               'void': AnyOf((CAP_REVIEWS, CAP_COORDINATE, CAP_APPROVE)), None: CAP_READ},
    # The HTTP coordinator read uses exactly this canonical wait form. Other
    # wait forms have no web authority entry and cannot inherit its wider view.
    'wait': {'--coordinator': CAP_COORDINATE},
    # kittrial-5bb.598 Slice 2: waiting reads require CAP_READ (snooze refused under CAP_READ);
    # canonical HTTP snooze uses dedicated action 'wait-snooze' under live CAP_COORDINATE.
    'waiting': {'--on-me': CAP_READ, '--all': CAP_READ, '--role': CAP_READ, '--metrics': CAP_READ},
    'wait-snooze': CAP_COORDINATE,
    'bd': {'create': CAP_TASKS,            # tasks.create
           'update': CAP_TASKS,            # tasks.update, tasks.claim
           'comments': CAP_TASKS},         # tasks.comment; raw reserved guards still apply
    'checkpoint': CAP_CHECKPOINTS,         # checkpoints.add
    # A history read under the caller's own actor (the HTTP `since_my_checkpoint`, which
    # the canonical command resolves from that actor): read-only, like the route's CAP_READ.
    'history': CAP_READ,
    'task-assign': CAP_COORDINATE,         # dedicated assignee-only guarded operation
    'task-release': CAP_TASKS,             # releasing your OWN claim (kittrial-5bb.301)
    'assignment-roster': CAP_COORDINATE,   # project-scoped existing assignment targets
    'coordinate': {'create-child': CAP_COORDINATE,
                   'merge-check': CAP_READ, 'merge-acquire': CAP_COORDINATE,
                   'merge-release': CAP_COORDINATE, 'merge-create': CAP_PROJECT_ADMIN},
    'web-merge-slot': {'check': CAP_READ, 'acquire': CAP_COORDINATE,
                       'release': CAP_COORDINATE, 'force-release': CAP_PROJECT_ADMIN,
                       'create': CAP_PROJECT_ADMIN,
                       # kittrial-5bb.750: the merge gate's replay check is the acquire's
                       # own capability; the project setting is a project admin's.
                       'gate-check': CAP_COORDINATE, 'gate-set': CAP_PROJECT_ADMIN},
    'web-lifecycle': {'read': CAP_READ, 'check': CAP_READ,
                      'scope': CAP_COORDINATE, 'fact': CAP_COORDINATE},
    # The release routes (kittrial-5bb.378): the query is a coordinator read; a deploy
    # needs the release authority AND coordination (design section 4: coordinate plus the
    # release authority), so a release-granted agent still needs its coordinator grant.
    'web-release': {'query': CAP_COORDINATE, 'deploy': (CAP_COORDINATE, CAP_RELEASE)},
    'web-guidance': {'read': CAP_READ, 'ack': CAP_READ, 'onboarding': CAP_READ,
                     'set': CAP_COORDINATE, 'clear': CAP_COORDINATE, 'status': CAP_COORDINATE,
                     'coordinate-check': CAP_COORDINATE, 'onboarding-edit': CAP_COORDINATE},
    # The coordinator's recorded hand-back (kittrial-5bb.343): both operations are
    # coordinator writes, and the record's own journal still has to exist for a read
    # to honour it.
    'assignee-followon': {'record': CAP_COORDINATE, 'withdraw': CAP_COORDINATE},
    # Files attached to a task (kittrial-5bb.370). The operation names whose standing the
    # web service relied on: a coordinator's (coordinate), or the assignee's / the author's
    # (tasks), which the action then checks on the live row or journal under the lock.
    'task-file': {'coordinator-record': CAP_COORDINATE, 'assignee-record': CAP_TASKS,
                  'coordinator-withdraw': CAP_COORDINATE, 'author-withdraw': CAP_TASKS},
    # A native decision from a room item (kittrial-5bb.388). Service-only; the action's own
    # live check (requirement_http.room_decision) narrows it to the signed-in owner or
    # coordinator, never a credential. The operation is the payload's own name.
    'room-decision': {'issue': CAP_COORDINATE},
    # Delegated decision rights (kittrial-5bb.407): a read for any member; every write is
    # the owner's (project.admin), and the action itself also requires a person's own web
    # session and the live owner role.
    'delegation': {'list': CAP_READ, 'grant': CAP_PROJECT_ADMIN, 'narrow': CAP_PROJECT_ADMIN,
                   'revoke': CAP_PROJECT_ADMIN},
    # An author's attestation of a decision's exact text (kittrial-5bb.454 r2): a read for any member; the write's
    # capability only opens the route, and the action checks the author's own standing in the project under the lock.
    'decision-attest': {'read': CAP_READ, 'attest': CAP_TASKS},
    'lookup-sources': CAP_READ,
    'review': {'approve': CAP_APPROVE,     # reviews.add, operation approve
               None: CAP_REVIEWS},         # reviews.add, every other operation
    'proposal': {'submit': CAP_PROPOSALS, 'revise': CAP_PROPOSALS,     # proposals.submit
                 'review': CAP_APPROVE,                               # proposals.dispose, triage
                 'decide': CAP_PROJECT_ADMIN},                        # proposals.dispose, the owner decision
    # kittrial-5bb.418: `verify` is a design-document report (unverified), filed by any member who may propose.
    'ref': {'propose': CAP_RECORDS, 'revise': CAP_RECORDS, 'verify': CAP_RECORDS,
            'accept': CAP_COORDINATE, 'retire': CAP_COORDINATE},
    'interface': {'propose': CAP_RECORDS, 'revise': CAP_RECORDS, 'accept': CAP_COORDINATE,
                  'report': CAP_RECORDS, 'report-check': CAP_RECORDS, 'web-verify': CAP_COORDINATE, 'web-verify-check': CAP_COORDINATE},
    'capability': {'propose': CAP_RECORDS, 'revise': CAP_RECORDS,
                   'propose-alias': CAP_RECORDS, 'verify': CAP_RECORDS,
                   'accept': CAP_COORDINATE, 'retire': CAP_COORDINATE,
                   'reject-alias': CAP_COORDINATE, 'web-verify': CAP_COORDINATE},
    'standards': {'draft-propose': CAP_REVIEWS},
    'web-standards': {'read': CAP_READ, 'versions': CAP_READ, 'draft-list': CAP_READ,
                      'commit-read': CAP_READ, 'waivers-read': CAP_READ, 'sign-off': CAP_READ,
                      'draft-propose': CAP_REVIEWS, 'draft-propose-tasks': CAP_TASKS,
                      'put': CAP_READ, 'rule-edit': CAP_READ,
                      'draft-decide': CAP_READ, 'waive': CAP_READ, 'set-gate': CAP_COORDINATE,
                      'record-commit-coordinator': CAP_COORDINATE,
                      'record-commit-verifier': CAP_STANDARDS_VERIFY},
}


def required_capability(request):
    """The capability (or all capabilities) the action of ``request`` needs, or None.

    A tuple return means every named capability is required and an :class:`AnyOf` one of
    them; see :func:`required_capabilities`. None means "not in the table": an action the table
    does not know, a read, or a request so malformed that the action's own validation
    refuses it before it writes. The review record is found and parsed exactly as
    ``work.execute`` does it, so the operation judged here is the operation carried out.
    """
    action = request.get('action', 'bd')
    if not isinstance(action, str):
        return None
    needed = BLOCK_CAPABILITIES.get(action)
    if needed is None or not isinstance(needed, dict):
        return needed
    args = request.get('args')
    if action == 'waiting':
        if not isinstance(args, list) or any(not isinstance(token, str) for token in args):
            return None
        if any(token == 'snooze' for token in args):
            return None
        return CAP_READ
    if not isinstance(args, list) or not args or any(not isinstance(token, str) for token in args):
        return None
    if action in ('coordinate', 'web-merge-slot', 'web-lifecycle', 'web-release', 'web-guidance',
                  'web-standards', 'assignee-followon', 'task-file', 'room-decision'):
        if len(args) != 1:
            return None
        item = {'text': args[0]}
    elif action in ('ref', 'capability', 'interface'):
        if len(args) < 2:
            return None
        return needed.get(args[0])
    elif action != 'review':
        # Every other operation of the action, where the table holds one for it (``None``).
        return needed.get(args[0], needed.get(None))
    else:
        args = [token for token in args if token != '--json']
        attachments = request.get('attachments', {})
        if len(args) != 2 or not args[1].startswith('@attachment:') or not isinstance(attachments, dict):
            return None                              # `review TASK` reads; anything else is refused there
        item = attachments.get(args[1].partition(':')[2], {})
    if not isinstance(item, dict) or not isinstance(item.get('text'), str):
        return None
    import record_json
    try:
        payload = record_json.loads(item['text'])
    except ValueError:
        return None
    if not isinstance(payload, dict):
        return None
    operation = payload.get('operation')
    return needed.get(operation if isinstance(operation, str) else None, needed.get(None))


def block_mismatch_denial(request, authority_config):
    """Why a request whose authority block does not fit what it asks for is refused, or None.

    The block says for which project and which capability the web service authorized the
    caller, and ``decide`` re-reads exactly that from the live state. Nothing compared it
    with the request it travels with (kittrial-5bb.261, an older gap): an approval sent with
    a block naming ``reviews.write`` was carried out where ``coordinator_writes`` is off, and
    a block naming project A on a request for project B was carried out in B. Launched by
    the service, a request with a block is refused here when its project or capability
    does not fit the request, or its action/operation is absent from the table. This
    comparison itself reads nothing. Except for the slot's earlier structural check,
    the endpoint calls it after descriptor_actor_denial, which can read the session
    registry and export a worker credential's native rows before their first check;
    the comparison precedes action locks, operation reservations and effects. Over
    SSH there is no launch configuration and a caller's block is ignored, as before.
    """
    if authority_config is None:
        return None
    authority = request.get('authority')
    if not isinstance(authority, dict):
        return None
    from project_creation import SERVICE_ACTIONS
    action = request.get('action', 'bd')
    if isinstance(action, str) and action in SERVICE_ACTIONS:
        # The service-only actions hold this rule themselves, with their own sentences
        # (``project_creation.service_descriptor``: exactly the capability of the action; and
        # the project, where the action has one). They are answered as before.
        return None
    if authority.get('project') != request.get('project'):
        return _envelope(126, stderr='The live-authority descriptor names another project than the one this request '
                                     'is for; nothing was changed\n', authority_status=403)
    needed = required_capability(request)
    if needed is None:
        return _envelope(126, stderr='The web authority table does not allow this action or operation; '
                                     'nothing was changed\n', authority_status=403)
    wanted = required_capabilities(needed)
    if not wanted:
        return _envelope(126, stderr='The web authority table names no usable capability for this action or '
                                     'operation; nothing was changed\n', authority_status=403)
    if authority.get('capability') not in wanted:
        # Alternatives are named as alternatives; a tuple (all required) is joined as before.
        named = str(needed) if isinstance(needed, AnyOf) else ' + '.join(wanted)
        return _envelope(126, stderr='The live-authority descriptor does not name the capability this request needs '
                                     '(%s); nothing was changed\n' % named, authority_status=403)
    return None


def run_guarded(request, journal_path, effect, authority_config=None,
                require_authority=False, runner=None, journal_options=None, account_identity=False,
                identity_check=None):
    """Run one canonical mutation through the live-authority and identity boundary.

    Returns the canonical response envelope (the same shape ``endpoint.py`` emits).

    * The live-authority store and lock come only from ``authority_config`` (the
      server-side launch configuration). Any ``store``/``lock`` fields in the request
      are ignored, so a hostile request cannot choose the file that is read or the
      lock that is created. Without a configuration the request's authority block is
      ignored entirely, which is the SSH compatibility path: it can neither
      authenticate nor assert a principal for the operation identity.
    * ``require_authority`` marks the trusted HTTP service's mutation path: a request
      that omits the descriptor is refused rather than silently skipping the check.
    * ``runner`` is the endpoint's :class:`NativeRunner`, the effect's only route to
      native state. It distinguishes a validation/refusal raised before any write
      (rc=2, real message, identity released) from an exception that may follow a
      committed write (rc=124, identity held). Without one, only an explicit
      :class:`PreEffectFailure` releases the reservation.
    * ``journal_options`` are optional :class:`OperationJournal` constructor overrides
      (limits, retention, skew allowance) for tests and operator tooling; the
      canonical endpoint passes none, so production uses the module defaults.
    * Kit lock order is semantic deployment mutex (when relevant), project coordination,
      authority/store, then operation journals. Effects may not acquire another project
      lock. Cross-project snapshots are prepared before this boundary; cached reads
      recheck current authority without project I/O. Store-only service mutations take
      authority alone and release it before invoking a canonical backend.
    * The authority lock is held across re-validation and the effect, so an HTTP-side
      revocation that committed first is observed here and the effect never runs.
    * ``account_identity`` is a server adapter option, never a request field. The
      owner requirements adapter uses it after checking a human owner session so
      a new login can recover the same account's request. Live session authority
      is still checked here, under the lock, before even a committed replay.
    """
    authority = request.get('authority')
    if not isinstance(authority, dict):
        authority = None
    if require_authority and authority_config is None:
        return _envelope(126, stderr='Live authority is not configured\n',
                         authority_status=401)
    if require_authority and authority is None:
        return _envelope(126, stderr='Live authority descriptor required\n',
                         authority_status=401)

    trusted = authority_config is not None
    lock_path = authority_config.lock if authority_config is not None else None
    operation_id = request.get('operation_id')
    # The authority lock guards the live-authority store: a descriptor's verdict, an
    # operation identity's reservation and an identity check all read or write it. A
    # request with none of those is a pure canonical read - the web service sends an
    # HTTP read with no descriptor and no operation identity - and never touches the
    # store. Taking the lock for it anyway put every read of the installation behind
    # one lock, on top of the project's own (kittrial-5bb.281). It authorizes nothing,
    # so skipping it weakens no authority check; every request that validates
    # authority, reserves an identity or runs an identity check still takes it.
    needs_authority_lock = lock_path is not None and bool(
        authority is not None or operation_id or account_identity or identity_check is not None)
    context = file_lock(lock_path) if needs_authority_lock else _no_lock()
    with context:
        if trusted and authority is not None:
            descriptor = {key: value for key, value in authority.items()
                          if key not in ('store', 'lock')}
            try:
                state = read_state(authority_config.store)
                decide(state, descriptor)
            except AuthorityDenied as denied:
                return _envelope(126, stderr='%s\n' % denied.message,
                                 authority_status=denied.status)
        if identity_check is not None:
            try:
                identity_check()
            except ValueError as denied:
                status = getattr(denied, 'status', None)
                return _envelope(2, stderr=str(denied) + '\n',
                                 **({'records_status': status} if isinstance(status, int) else {}))
        journal = (OperationJournal(journal_path, **(journal_options or {}))
                   if operation_id else None)
        # The principal half of the identity comes from the request descriptor only
        # when this launch actually has a trusted authority store.
        principal = principal_key(request, trusted, account_identity)
        if journal is not None:
            # The directed actor label and canonical route are recorded with the row, so
            # the journal reports what an identity was aimed at, not only its principal.
            actor = request.get('actor')
            route = request.get('route')
            journal._actor = actor if isinstance(actor, str) and actor else None
            journal._route = route if isinstance(route, str) and route else None
            request_hash = operation_hash(request, trusted, account_identity)
            entry = journal.lookup(operation_id)
            if entry is not None:
                if entry.get('principal') != principal:
                    return _envelope(2, stderr='Operation identity belongs to a different '
                                               'principal\n')
                if entry.get('request_hash') != request_hash:
                    return _envelope(2, stderr=REUSED_SENTENCE + '\n')
                if journal.expired(entry):
                    # Same principal and request, but the receipt window has closed (or
                    # the record is a tombstone from an earlier reclaim): the identity is
                    # refused as expired rather than replayed or re-run.
                    return _envelope(2, stderr='Operation identity expired: its idempotency '
                                               'receipt window has closed. Reconcile '
                                               'canonical state and use a fresh '
                                               'operation_id.\n')
                if entry.get('state') == 'committed':
                    if entry.get('envelope_omitted') or entry.get('envelope') is None:
                        return _envelope(124, stderr='Operation is committed but its response '
                                                     'exceeded the retention bound; reconcile '
                                                     'canonical state before retrying.\n')
                    # The stored answer, marked as one: a caller that would otherwise put its
                    # own clock on a write answer must not do so for an answer that was
                    # stored without a time (by a kit from before the time was kept).
                    stored = entry.get('envelope')
                    return dict(stored, replayed=True) if isinstance(stored, dict) else stored
                # The prior attempt reserved the identity and its outcome is unknown:
                # preserve uncertainty rather than repeating a possibly committed effect.
                return _envelope(124, stderr='Operation identity reserved; outcome unknown. '
                                             'Reconcile canonical state before retrying.\n')
            try:
                journal.reserve(operation_id, request_hash, principal)
            except JournalFull as full:
                return _envelope(124, stderr='%s; no effect was attempted. Reconcile state '
                                             'or reclaim the journal first.\n' % full)
        try:
            envelope = effect()
        except PreEffectFailure:
            # The effect proved it failed before writing anything, so the identity can
            # be released for a clean retry.
            if journal is not None:
                journal.discard(operation_id)
            raise
        except Exception as error:
            if runner is not None and not runner.attempted_write and \
                    isinstance(error, REFUSAL_EXCEPTIONS):
                # A refusal raised before the effect's first native write cannot have
                # changed canonical state: release the identity and let the real
                # validation error reach the caller with its original message.
                if journal is not None:
                    journal.discard(operation_id)
                raise
            # A timeout or mid-flow error can follow a committed native write. Keep
            # the reservation and report uncertainty; never discard on an exception
            # that is not proven pre-effect.
            if journal is not None:
                journal.mark_unknown(operation_id)
            return _envelope(124, stderr='Effect raised after the reservation (%s: %s); '
                                         'outcome unknown. Reconcile canonical state before '
                                         'retrying.\n' % (type(error).__name__, error))
        # The time of the write, on the answer itself and so in what the journal keeps: the
        # same request sent again is answered with the time the write was carried out. A
        # guarded action that only read (its runner attempted no write) carries none.
        if runner is None or runner.attempted_write or runner.wrote:
            stamp_write(envelope)
        if journal is not None and isinstance(envelope, dict):
            code = envelope.get('returncode')
            if code in (None, 0):
                try:
                    journal.complete(operation_id, envelope, operation_hash(request, trusted, account_identity),
                                     principal)
                except JournalFull:
                    journal.mark_unknown(operation_id)
                    return _envelope(124, stderr='Operation committed but the journal could '
                                                 'not retain the response; reconcile canonical '
                                                 'state before retrying.\n')
            elif code == 2:
                journal.discard(operation_id)
            else:
                # Non-validation failure: the effect may have committed; keep the
                # reservation so a retry reports uncertainty instead of duplicating.
                journal.mark_unknown(operation_id)
        return envelope


@contextmanager
def _no_lock():
    yield
