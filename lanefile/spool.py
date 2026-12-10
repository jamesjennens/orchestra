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

LINE_KEYS = ("seq", "kind", "lane", "registration", "folder_identity", "detail", "observed_at")
DETAIL_CODES_V1 = {
    "unregistered-delivery": frozenset({"not-in-expect", "no-registration"}),
    "ambiguous": frozenset({"different-task-or-coordinator"}),
    "unrouted": frozenset({"coordinator-without-coordinate"}),
    "journal-unreadable": frozenset({"journal-damaged"}),
    "watcher-absent": frozenset({"heartbeat-missing", "heartbeat-stale"}),
    "watcher-never-started": frozenset({"no-heartbeat-listing"}),
    "damaged-registration": frozenset({"registration-damaged"}),
    "account-stuck": frozenset({"repeated-timeout"}),
    "roots-pin-mismatch": frozenset({"roots-sha-mismatch"}),
    "helper-pin-mismatch": frozenset({"helper-sha-mismatch"}),
}
#: lane_state.ACTOR (lane_state.py:65): what a lane name may be.
LANE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.@/-]{0,95}")
#: Opaque ids only: no slash, no space, at most 128 characters.
OPAQUE = re.compile(r"[A-Za-z0-9_.:-]{1,128}")
LINE_CAP_BYTES = 4096


class SpoolRefused(ValueError):
    """A notice the ops function refuses: unknown kind, a detail outside the fixed list, or a free-text field."""


class SpoolUnreadable(Exception):
    """The spool file cannot be read as closed lines. The reader posts nothing from it (fail closed)."""


def _number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def check_line(line):
    """Raise SpoolRefused unless ``line`` is a closed v1 line."""
    if not isinstance(line, dict) or set(line) != set(LINE_KEYS):
        raise SpoolRefused("a spool line is exactly %s" % (LINE_KEYS,))
    if line["kind"] not in V1_KINDS:
        raise SpoolRefused("unknown kind")
    if line["detail"] not in DETAIL_CODES_V1[line["kind"]]:
        raise SpoolRefused("detail is not a fixed code of its kind")
    if line["lane"] is not None and not (isinstance(line["lane"], str) and LANE.fullmatch(line["lane"])):
        raise SpoolRefused("lane is not a lane name")
    for key in ("registration", "folder_identity"):
        value = line[key]
        if value is not None and not (isinstance(value, str) and OPAQUE.fullmatch(value)):
            raise SpoolRefused("%s is not an opaque id" % key)
    if not (isinstance(line["seq"], int) and not isinstance(line["seq"], bool) and line["seq"] >= 1):
        raise SpoolRefused("seq is a positive integer")
    if not _number(line["observed_at"]):
        raise SpoolRefused("observed_at is a finite number")


def _strict_json(text):
    def pairs(items):
        out = {}
        for key, value in items:
            if key in out:
                raise ValueError("duplicate key")
            out[key] = value
        return out

    def constant(name):
        raise ValueError("non-finite number")
    return json.loads(text, object_pairs_hook=pairs, parse_constant=constant)


def _write_json_atomic(path, doc):
    path = Path(path)
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    try:
        os.write(fd, json.dumps(doc, sort_keys=True).encode("utf-8"))
        os.fsync(fd)
    finally:
        os.close(fd)
    os.replace(str(tmp), str(path))


class FileSpool:
    def __init__(self, directory):
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True)
        self.path = self.directory / "notices.jsonl"
        self._once = self.directory / "once.json"
        self._counters = self.directory / "counters.json"
        self._lock = self.directory / "spool.lock"

    # -- durable side files ---------------------------------------------------------------------------------
    def _read_json(self, path, default):
        try:
            data = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return default
        try:
            return _strict_json(data)
        except ValueError as error:
            raise SpoolUnreadable("%s is damaged" % path.name) from error

    @property
    def unknown_kind_refused(self):
        counters = self._read_json(self._counters, {})
        value = counters.get("unknown_kind_refused", 0) if isinstance(counters, dict) else 0
        return value if isinstance(value, int) and not isinstance(value, bool) else 0

    def _count_refused(self):
        counters = self._read_json(self._counters, {})
        counters = counters if isinstance(counters, dict) else {}
        counters["unknown_kind_refused"] = self.unknown_kind_refused + 1
        _write_json_atomic(self._counters, counters)

    def _once_keys(self):
        keys = self._read_json(self._once, [])
        if not isinstance(keys, list) or not all(isinstance(k, str) for k in keys):
            raise SpoolUnreadable("once.json is damaged")
        return keys

    @staticmethod
    def _key(once_key):
        return json.dumps(list(once_key), separators=(",", ":"))

    # -- the spool ------------------------------------------------------------------------------------------
    def lines(self):
        """Every line, validated. Any damaged line makes the whole spool unreadable (fail closed). A line whose
        kind is outside the v1 list is NOT damage here: it is returned, and the reader refuses and counts it."""
        try:
            raw = self.path.read_bytes()
        except FileNotFoundError:
            return []
        out = []
        for number, chunk in enumerate(raw.split(b"\n")):
            if not chunk:
                continue
            if len(chunk) > LINE_CAP_BYTES:
                raise SpoolUnreadable("line %d is over the cap" % number)
            try:
                line = _strict_json(chunk.decode("utf-8"))
            except (UnicodeDecodeError, ValueError) as error:
                raise SpoolUnreadable("line %d is not JSON" % number) from error
            if not isinstance(line, dict) or set(line) != set(LINE_KEYS):
                raise SpoolUnreadable("line %d is not a closed spool line" % number)
            if not (isinstance(line["seq"], int) and not isinstance(line["seq"], bool)):
                raise SpoolUnreadable("line %d has no integer seq" % number)
            if out and line["seq"] <= out[-1]["seq"]:
                raise SpoolUnreadable("line %d breaks the seq order" % number)
            out.append(line)
        return out

    def spool(self, kind, detail, *, lane, observed_at, registration=None, folder_identity=None, once_key=None):
        """Append one notice and return its seq, or None when ``once_key`` already reported this episode."""
        if kind not in V1_KINDS:
            with open(self._lock, "a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                self._count_refused()
            raise SpoolRefused("unknown notice kind refused")
        with open(self._lock, "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            existing = self.lines()
            seq = existing[-1]["seq"] + 1 if existing else 1
            line = {"seq": seq, "kind": kind, "lane": lane, "registration": registration,
                    "folder_identity": folder_identity, "detail": detail, "observed_at": observed_at}
            check_line(line)
            keys = None
            if once_key is not None:
                keys = self._once_keys()
                if self._key(once_key) in keys:
                    return None
            data = (json.dumps(line, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")
            fd = os.open(str(self.path), os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW, 0o600)
            try:
                written = os.write(fd, data)
                if written != len(data):
                    raise OSError("short write to the spool")
                os.fsync(fd)
            finally:
                os.close(fd)
            if keys is not None:
                _write_json_atomic(self._once, keys + [self._key(once_key)])
            return seq

    def end_episode(self, once_key):
        with open(self._lock, "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            keys = self._once_keys()
            key = self._key(once_key)
            if key in keys:
                _write_json_atomic(self._once, [k for k in keys if k != key])
