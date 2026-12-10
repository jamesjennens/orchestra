"""The durable ops spool (kittrial-5bb.678 PLAN-678-r7 7.1 and 7.5; round 4).

``<koopa>/lane-file-ops/<project>/notices.jsonl``, append-only, written only by the watcher's ops function. Each line is
the closed object ``{seq, kind, lane, registration, folder_identity, detail, observed_at}``. ``seq`` is per project and
durable: the next one is the last line's seq plus one, read under the spool lock. ``kind`` is one of the ten closed v1
kinds and ``detail`` one code from that kind's fixed list (Q-R4-9; the non-pin lists are QUESTIONS-678-build-r4 Q-R4-3).
A refused kind is counted (``unknown_kind_refused``, durable, for the heartbeat) and never written. Lane names and
opaque ids are pattern-checked, so a file name or body text cannot ride on a notice.

``once_key`` keeps a hit to one line per episode (7.2: one per directory identity, name and identity tuple; 7.1: one
per pin-mismatch episode). ``end_episode`` lets the same key report again.
"""
import fcntl
import json
import math
import os
import re
from pathlib import Path
from lane_file_policy import V1_KINDS
LINE_KEYS = None
DETAIL_CODES_V1 = None
LANE = None
OPAQUE = None
LINE_CAP_BYTES = None

class SpoolRefused(ValueError):
    """A notice the ops function refuses: unknown kind, a detail outside the fixed list, or a free-text field."""

class SpoolUnreadable(Exception):
    """The spool file cannot be read as closed lines. The reader posts nothing from it (fail closed)."""

def _number(value):
    raise NotImplementedError('kittrial-5bb.678 r4 skeleton: tests first')

def check_line(line):
    """Raise SpoolRefused unless ``line`` is a closed v1 line."""
    raise NotImplementedError('kittrial-5bb.678 r4 skeleton: tests first')

def _strict_json(text):
    raise NotImplementedError('kittrial-5bb.678 r4 skeleton: tests first')

def _write_json_atomic(path, doc):
    raise NotImplementedError('kittrial-5bb.678 r4 skeleton: tests first')

class FileSpool:

    def __init__(self, directory):
        raise NotImplementedError('kittrial-5bb.678 r4 skeleton: tests first')

    def _read_json(self, path, default):
        raise NotImplementedError('kittrial-5bb.678 r4 skeleton: tests first')

    @property
    def unknown_kind_refused(self):
        raise NotImplementedError('kittrial-5bb.678 r4 skeleton: tests first')

    def _count_refused(self):
        raise NotImplementedError('kittrial-5bb.678 r4 skeleton: tests first')

    def _once_keys(self):
        raise NotImplementedError('kittrial-5bb.678 r4 skeleton: tests first')

    @staticmethod
    def _key(once_key):
        raise NotImplementedError('kittrial-5bb.678 r4 skeleton: tests first')

    def lines(self):
        """Every line, validated. Any damaged line makes the whole spool unreadable (fail closed). A line whose
kind is outside the v1 list is NOT damage here: it is returned, and the reader refuses and counts it."""
        raise NotImplementedError('kittrial-5bb.678 r4 skeleton: tests first')

    def spool(self, kind, detail, *, lane, observed_at, registration=None, folder_identity=None, once_key=None):
        """Append one notice and return its seq, or None when ``once_key`` already reported this episode."""
        raise NotImplementedError('kittrial-5bb.678 r4 skeleton: tests first')

    def end_episode(self, once_key):
        raise NotImplementedError('kittrial-5bb.678 r4 skeleton: tests first')
