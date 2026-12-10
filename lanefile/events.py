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
ATTENTION_KINDS = None
BASELINE_SILENT_KINDS = None
DISCOVER_PREFIXES = None
DISCOVER_SUFFIXES = None
DISCOVER_ENTRY_CAP = None
UNREADABLE_CAUSES = None
RETAINED = None
STATE_DIR = None
REG_FILE = None

class BaselineIncomplete(Exception):
    """The baseline could not be taken completely: the staging receipt is not released (2.3, 7.3)."""

class StateUnreadable(Exception):
    pass

class AlreadyRunning(Exception):
    pass

def parse_time(text):
    raise NotImplementedError('kittrial-5bb.678 r4 skeleton: tests first')

def _ident_key(identity):
    raise NotImplementedError('kittrial-5bb.678 r4 skeleton: tests first')

def _dir_key(identity):
    raise NotImplementedError('kittrial-5bb.678 r4 skeleton: tests first')

def _name_matches(name, pattern):
    raise NotImplementedError('kittrial-5bb.678 r4 skeleton: tests first')

def match_expect(name, expect):
    """The first expect entry whose literal or one-star name matches ``name`` (a basename), or None."""
    raise NotImplementedError('kittrial-5bb.678 r4 skeleton: tests first')

def discoverable(path):
    """7.2: DONE-*, BLOCKED-*, QUESTIONS-*, REPORT-*, review-*.md, PLAN-*.md, *.bundle, *.sums, SHA256SUMS at
depth 1 or 2, and out/REPORT*."""
    raise NotImplementedError('kittrial-5bb.678 r4 skeleton: tests first')

def route(name, registrations, *, holds_coordinate):
    """6.1 for one observed name in a folder: event, unregistered-delivery, ambiguous or unrouted."""
    raise NotImplementedError('kittrial-5bb.678 r4 skeleton: tests first')

def _event(kind, name=None, *, attention, **extra):
    raise NotImplementedError('kittrial-5bb.678 r4 skeleton: tests first')

def _fresh_state(reg, identity, now):
    raise NotImplementedError('kittrial-5bb.678 r4 skeleton: tests first')

def baseline(reg, reply, *, now):
    """7.3: record every present name; a matched deliverable raises present-at-staging. Incomplete: refused."""
    raise NotImplementedError('kittrial-5bb.678 r4 skeleton: tests first')

def receipt_allowed(*, baseline_committed, status):
    """2.5 / 7.3: the receipt only after the baseline is committed and the generation is active."""
    raise NotImplementedError('kittrial-5bb.678 r4 skeleton: tests first')

def observe(reg, state, reply, *, now):
    """7.4 for one scan of a registration's root. Returns (new state, events). Only expect-matched names give
events; other names belong to 7.2."""
    raise NotImplementedError('kittrial-5bb.678 r4 skeleton: tests first')

def _file_step(state, name, item, matched, now, expect_by):
    raise NotImplementedError('kittrial-5bb.678 r4 skeleton: tests first')

def prior_for(state):
    """The request's ``prior`` list (4.3, 7.7): present and deferred names, never vanished ones."""
    raise NotImplementedError('kittrial-5bb.678 r4 skeleton: tests first')

def deadline_events(reg, state, *, now):
    """At expect_by, once: missing-expected for a required group with no present member and a successful last
scan; unreadable-at-deadline if the last scan failed (an unreadable scan cannot prove a file is missing).
Mutates ``state`` to record that the deadline was reported."""
    raise NotImplementedError('kittrial-5bb.678 r4 skeleton: tests first')

def unregistered_in_folder(registrations, reply):
    """Discoverable names in a registered folder that no registration on that folder expects (exact match)."""
    raise NotImplementedError('kittrial-5bb.678 r4 skeleton: tests first')

def unregistered_in_discovery(registrations, reply):
    """Discovery hits (depth <= 2 under a scan root): outside every registered folder, ``no-registration``; inside
one but matched by none of its expect lists, ``not-in-expect``."""
    raise NotImplementedError('kittrial-5bb.678 r4 skeleton: tests first')

def spool_hits(spool, hits, *, lane, observed_at):
    """One notice per hit episode. The name is only in the once key's hash input, never on the notice."""
    raise NotImplementedError('kittrial-5bb.678 r4 skeleton: tests first')

def missing_scan_root_once(seen, lane, root):
    """7.2 / D-R2-8: a missing scan root is reported once per lane, not every tick."""
    raise NotImplementedError('kittrial-5bb.678 r4 skeleton: tests first')

def event_payload(reg, event, *, seq, writer):
    """The journal payload of one event (5.2 A). The body is the event's facts, never the file's contents."""
    raise NotImplementedError('kittrial-5bb.678 r4 skeleton: tests first')

def next_seq(journal, registration):
    """7.5: max(journal seq) + 1 for this registration. A damaged journal raises JournalUnreadable."""
    raise NotImplementedError('kittrial-5bb.678 r4 skeleton: tests first')

def rebuild_state(journal, reg):
    """7.7: the last recorded identity and digest per name, from the journal (intent or committed), by seq."""
    raise NotImplementedError('kittrial-5bb.678 r4 skeleton: tests first')

class StateStore:

    def __init__(self, project_dir):
        raise NotImplementedError('kittrial-5bb.678 r4 skeleton: tests first')

    def path(self, reg):
        raise NotImplementedError('kittrial-5bb.678 r4 skeleton: tests first')

    def save(self, reg, state):
        raise NotImplementedError('kittrial-5bb.678 r4 skeleton: tests first')

    def load(self, reg):
        raise NotImplementedError('kittrial-5bb.678 r4 skeleton: tests first')

class WatcherLock:
    """7.7: flock on <state>/lock (admin.py flock pattern). The kernel releases it when the holder dies."""

    def __init__(self, path):
        raise NotImplementedError('kittrial-5bb.678 r4 skeleton: tests first')

    def acquire(self):
        raise NotImplementedError('kittrial-5bb.678 r4 skeleton: tests first')

    def release(self):
        raise NotImplementedError('kittrial-5bb.678 r4 skeleton: tests first')
REG_SHAPE = None

def _registration_ok(doc, reg_id, generation):
    raise NotImplementedError('kittrial-5bb.678 r4 skeleton: tests first')

def load_registrations(directory, spool, *, observed_at):
    """The latest generation of each registration. A registration with any damaged generation file is refused
with one ``damaged-registration`` notice (once per episode); the others continue (7.7)."""
    raise NotImplementedError('kittrial-5bb.678 r4 skeleton: tests first')
