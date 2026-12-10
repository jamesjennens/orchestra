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
HEARTBEAT_STALE_S = None
NEVER_STARTED_S = None
SCAN_OVERDUE_S = None
STUCK_TIMEOUTS = None
DEFAULT_MODE = None
MODES = None
NOTICE_PREFIX = None
STATE_KEYS = None

class PostRefused(Exception):
    """The route refused the post (for example 403: the writer holds no grant on ops_task)."""

class UncertainOutcome(Exception):
    """The route wrote the comment but not its record (6.2 step 3)."""

def notice_text(seq, kind, lane, detail):
    raise NotImplementedError('kittrial-5bb.678 r4 skeleton: tests first')

def notice_digest(text):
    raise NotImplementedError('kittrial-5bb.678 r4 skeleton: tests first')

def _finite(value):
    raise NotImplementedError('kittrial-5bb.678 r4 skeleton: tests first')

def write_heartbeat(path, doc):
    """Atomic: tmp, fsync, os.replace (7.6)."""
    raise NotImplementedError('kittrial-5bb.678 r4 skeleton: tests first')

def read_heartbeat(path):
    """The heartbeat object, or None when it is missing or damaged (the reader then sees the watcher as absent)."""
    raise NotImplementedError('kittrial-5bb.678 r4 skeleton: tests first')

def _valid_heartbeat(doc):
    raise NotImplementedError('kittrial-5bb.678 r4 skeleton: tests first')

def health(heartbeat, registrations, now):
    """7.6 for one reader run. A missing or damaged heartbeat is ``watcher-absent`` (never healthy)."""
    raise NotImplementedError('kittrial-5bb.678 r4 skeleton: tests first')

def _load_state(state_dir):
    raise NotImplementedError('kittrial-5bb.678 r4 skeleton: tests first')

def _save_state(state_dir, doc):
    raise NotImplementedError('kittrial-5bb.678 r4 skeleton: tests first')

def _raise_reader_notices(state, h):
    """Open one R-notice per new episode; close episodes whose condition is gone (so a later one reports again)."""
    raise NotImplementedError('kittrial-5bb.678 r4 skeleton: tests first')

def _authenticated(comments, text, seq, *, ops_task, writer_identity, verify):
    raise NotImplementedError('kittrial-5bb.678 r4 skeleton: tests first')

def run_reader(*, spool, state_dir, heartbeat, registrations, now, ops_task, port, verify, writer_identity, mode=DEFAULT_MODE):
    """One timer run. Returns the board: ``flags`` (set), ``delivered_seq``, ``unknown_kind_refused``, ``health``."""
    raise NotImplementedError('kittrial-5bb.678 r4 skeleton: tests first')

def _parse_seq(body):
    raise NotImplementedError('kittrial-5bb.678 r4 skeleton: tests first')

def ops_waiting(comments, *, writer_actor, writer_identity, ops_task, ops_coordinator, verify, verify_ack):
    """``waiting_coordinators`` for ``ops_task`` (7.1): {ops_coordinator} while an authenticated notice is open.

A notice is open when it is an authenticated exact notice (``verify``) and no authenticated acknowledgement
(``verify_ack``, the 6.2 record) by the ops coordinator comes after it. The writer's own posts never clear. With
no verifier (production until S1) nothing is open and nothing clears."""
    raise NotImplementedError('kittrial-5bb.678 r4 skeleton: tests first')
