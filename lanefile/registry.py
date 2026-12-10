"""Lane-file registration (jjbp-j02.678 PLAN-678-r7 section 2).

Pure rules: the closed shape and its refusals (2.2, 2.3), the overlap test and multiple
matches (2.4), and write-once generations with retire and retarget (2.5). The registry lock,
the admin command and the project lock are kit integration and are not here.
"""
import copy
import json
import os
import re
from datetime import datetime

from lane_file_policy import identity_tuple

#: The kit's actor pattern (lane_state.py:65 at 5f8c1714).
ACTOR_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.@/-]{0,95}")
ROLES = ("coordinator", "reviewer", "user")          # lane_state.py:60 at 5f8c1714
KINDS = ("done", "blocked", "questions", "report", "bundle", "sums")
REQUIRED_KEYS = ("schema_version", "registration", "generation", "status", "project", "task", "lane",
                 "account", "root", "root_identity", "expect", "coordinator", "expect_by",
                 "registered_by", "registered_at")
OPTIONAL_KEYS = ("coordinator_identity",)           # host-written; a supplied value must match the membership
ALLOWED_KEYS = frozenset(REQUIRED_KEYS + OPTIONAL_KEYS)
REGISTRATION = re.compile(r"reg-[0-9a-f]{12}")
EXPECT_KEYS = frozenset(("name", "kind", "required", "group"))


class RegistrationRefused(Exception):
    def __init__(self, field, reason):
        super().__init__("%s: %s" % (field, reason))
        self.field = field
        self.reason = reason


def _refuse(field, reason):
    raise RegistrationRefused(field, reason)


def _is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


def _components(path):
    if not isinstance(path, str) or not path.startswith("/"):
        return None
    parts = path.split("/")[1:]
    if any(part in ("", ".", "..") for part in parts):
        return None
    return parts


def _strictly_under(components, entries):
    for entry in entries:
        if len(components) > len(entry) and components[: len(entry)] == entry:
            return True
    return False


def _check_expect(expect):
    if not isinstance(expect, list) or not expect:
        _refuse("expect", "expect must be a non-empty list")
    for item in expect:
        if not isinstance(item, dict) or set(item) != EXPECT_KEYS:
            _refuse("expect", "each expect entry is exactly name, kind, required, group")
        name = item["name"]
        if not isinstance(name, str) or not name or "/" in name or "\0" in name or name.startswith("-"):
            _refuse("expect", "expect name has a slash, a NUL or a leading dash")
        if len(name) > 120 or any(ord(ch) < 32 or ord(ch) == 127 for ch in name):
            _refuse("expect", "expect name is longer than 120 or has a control character")
        if name.count("*") > 1:
            _refuse("expect", "an expect name has at most one star")
        if item["kind"] not in KINDS:
            _refuse("expect", "expect kind is outside done|blocked|questions|report|bundle|sums")
        if not isinstance(item["required"], bool) or not isinstance(item["group"], str):
            _refuse("expect", "required is a bool and group a string")


def validate_registration(doc, *, lane_map, roots_entries, membership):
    """Return the normalised registration, or raise RegistrationRefused naming the field (2.2, 2.3)."""
    if not isinstance(doc, dict):
        _refuse("registration", "not an object")
    for key in doc:
        if key not in ALLOWED_KEYS:
            _refuse(key, "unknown field")
    for key in REQUIRED_KEYS:
        if key not in doc:
            _refuse(key, "required field is missing")
    if doc["schema_version"] != 1 or not _is_int(doc["schema_version"]):
        _refuse("schema_version", "must be 1")
    if not isinstance(doc["registration"], str) or not REGISTRATION.fullmatch(doc["registration"]):
        _refuse("registration", "must be reg- and twelve lowercase hex digits")
    if not _is_int(doc["generation"]) or doc["generation"] < 1:
        _refuse("generation", "must be an integer of 1 or more")
    if doc["status"] not in ("active", "retired"):
        _refuse("status", "active or retired")
    lane = doc["lane"]
    if lane not in lane_map:
        _refuse("lane", "not a key of the lane map")
    entry = lane_map[lane]
    account = entry.get("account")
    uid = entry.get("uid")
    if doc["account"] != account:
        _refuse("account", "the account is the map's value for the lane, never the registration's")
    if account == "root" or uid == 0 or account not in roots_entries:
        _refuse("account", "root, uid 0, or an account with no roots entry")
    components = _components(doc["root"])
    if components is None:
        _refuse("root", "must be absolute, canonical and free of . and .. components")
    if not _strictly_under(components, roots_entries[account]):
        _refuse("root", "must lie strictly under one of the account's allowlisted roots")
    identity = doc["root_identity"]
    if not isinstance(identity, dict) or set(identity) != {"dev", "ino"} or not (_is_int(identity["dev"]) and _is_int(identity["ino"])):
        _refuse("root_identity", "closed object with integer dev and ino")
    _check_expect(doc["expect"])
    coordinator = doc["coordinator"]
    if not isinstance(coordinator, str) or not ACTOR_PATTERN.fullmatch(coordinator) or coordinator in ROLES:
        _refuse("coordinator", "a concrete actor id; a role name is refused")
    holders = [m for m in membership if m.get("label") == coordinator]
    if len(holders) != 1:
        _refuse("coordinator_identity", "exactly one membership identity must carry the coordinator label")
    try:
        identity_value = identity_tuple(holders[0])
    except ValueError as error:
        _refuse("coordinator_identity", str(error))
    if "coordinator_identity" in doc and tuple(doc["coordinator_identity"]) != identity_value:
        _refuse("coordinator_identity", "a supplied identity must equal the membership identity")
    expect_by = doc["expect_by"]
    try:
        if not isinstance(expect_by, str) or datetime.fromisoformat(expect_by).tzinfo is None:
            raise ValueError("needs a timezone")
    except ValueError:
        _refuse("expect_by", "required, ISO 8601 with a timezone")
    if not isinstance(doc["registered_by"], str) or not isinstance(doc["registered_at"], str):
        _refuse("registered_by", "host-written strings")
    out = copy.deepcopy(doc)
    out["account"] = account
    out["coordinator_identity"] = identity_value
    out["root_components"] = components
    return out


def _glob_parts(name):
    if "*" in name:
        head, _, tail = name.partition("*")
        return head, tail
    return None


def names_may_overlap(a, b):
    """Conservative overlap of two expect names (2.4): may overlap unless one of the four refusals holds."""
    ga, gb = _glob_parts(a), _glob_parts(b)
    if ga is None and gb is None:
        return a == b
    if ga is None or gb is None:
        literal, (head, tail) = (a, gb) if ga is None else (b, ga)
        return literal.startswith(head) and literal.endswith(tail) and len(literal) >= len(head) + len(tail)
    (ha, ta), (hb, tb) = ga, gb
    prefixes_ok = ha.startswith(hb) or hb.startswith(ha)
    suffixes_ok = ta.endswith(tb) or tb.endswith(ta)
    return prefixes_ok and suffixes_ok


def registrations_overlap(a, b):
    """Same account and the same root identity, and some expected name of one may match one of the other (2.4)."""
    if a["account"] != b["account"] or a["root_identity"] != b["root_identity"]:
        return False
    return any(names_may_overlap(x["name"], y["name"]) for x in a["expect"] for y in b["expect"])


def overlap_decision(a, b):
    """'none', 'allowed' (same task and coordinator) or 'refused' (2.4)."""
    if not registrations_overlap(a, b):
        return "none"
    if a["task"] == b["task"] and a["coordinator"] == b["coordinator"]:
        return "allowed"
    return "refused"


def resolve_event_matches(matches):
    """One event for a file matched by several registrations of one task and coordinator (lowest id wins).

    Different tasks or coordinators: ambiguous, and nothing moves.
    """
    if len({(m["task"], m["coordinator"]) for m in matches}) > 1:
        return ("ambiguous", [])
    ordered = sorted(m["registration"] for m in matches)
    return (ordered[0], ordered[1:])


def write_generation(directory, doc):
    """Write one generation write-once: the file is created exclusively and never edited in place (2.1)."""
    path = os.path.join(str(directory), "%s.g%d.json" % (doc["registration"], doc["generation"]))
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    fd = os.open(path, flags, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(json.dumps(doc, sort_keys=True, indent=1))
    return path


def next_generation(previous, *, status=None, coordinator=None, coordinator_identity=None):
    """A new generation: retire sets the status, retarget sets the coordinator and its identity (2.5)."""
    nxt = copy.deepcopy(previous)
    nxt["generation"] = previous["generation"] + 1
    if status is not None:
        nxt["status"] = status
    if coordinator is not None:
        if coordinator_identity is None:
            raise ValueError("a retarget needs the new coordinator's identity")
        nxt["coordinator"] = coordinator
        nxt["coordinator_identity"] = coordinator_identity
    return nxt
