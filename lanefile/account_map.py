"""The lane account map (kittrial-5bb.678 PLAN-678-r7 4.1 and 10; round 4).

``lane -> {account, uid, scan_roots}``, kept on koopa by the PM. Lanes may share an account (codext, agyargon, opusjj);
an account has exactly one uid. ``root`` and uid 0 are refused. A scan root is an absolute canonical path under one of
the three 4.2 shapes: ``/home/<account>/...`` (the account's own home), ``/srv/orchestra-drop/...`` or
``/data/scratch/...``. Any bad entry refuses the WHOLE map (fail closed), as one bad roots entry does (4.2 step 0).
The map never widens the helper's boundary: the helper does not read it.
"""
import re
from pathlib import Path

from lanefile import spool as spool_mod

LANE = spool_mod.LANE
ACCOUNT = re.compile(r"[a-z_][a-z0-9_-]{0,31}")
ENTRY_KEYS = frozenset({"account", "uid", "scan_roots"})


class LaneMapRefused(ValueError):
    pass


def _components(path):
    if not isinstance(path, str) or not path.startswith("/"):
        return None
    parts = path.split("/")[1:]
    for part in parts:
        if part in ("", ".", "..") or "\0" in part or len(part.encode("utf-8", "surrogatepass")) > 255:
            return None
        if any(ord(ch) < 32 or ord(ch) == 127 or ch.isspace() for ch in part):
            return None
    return parts


def _scan_root_ok(path, account):
    parts = _components(path)
    if parts is None or len(parts) < 3:
        return False
    if parts[0] == "home":
        return parts[1] == account
    return parts[:2] in (["srv", "orchestra-drop"], ["data", "scratch"])


def load_lane_map(doc):
    if not isinstance(doc, dict) or not doc:
        raise LaneMapRefused("the lane map is a non-empty object")
    uids = {}
    out = {}
    for lane, entry in sorted(doc.items()):
        if not isinstance(lane, str) or not LANE.fullmatch(lane):
            raise LaneMapRefused("a lane name is an actor-shaped id")
        if not isinstance(entry, dict) or set(entry) != ENTRY_KEYS:
            raise LaneMapRefused("lane %s: exactly account, uid and scan_roots" % lane)
        account, uid, roots = entry["account"], entry["uid"], entry["scan_roots"]
        if not isinstance(account, str) or not ACCOUNT.fullmatch(account) or account == "root":
            raise LaneMapRefused("lane %s: the account is a plain unix name, never root" % lane)
        if not isinstance(uid, int) or isinstance(uid, bool) or uid <= 0:
            raise LaneMapRefused("lane %s: the uid is a positive integer, never 0" % lane)
        if uids.setdefault(account, uid) != uid:
            raise LaneMapRefused("account %s has two uids" % account)
        if not isinstance(roots, list) or not roots or not all(_scan_root_ok(r, account) for r in roots):
            raise LaneMapRefused("lane %s: scan roots are canonical paths under the account's allowed shapes" % lane)
        out[lane] = {"account": account, "uid": uid, "scan_roots": list(roots)}
    return out


def load_lane_map_file(path):
    try:
        doc = spool_mod._strict_json(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeDecodeError) as error:
        raise LaneMapRefused("the lane map file cannot be read") from error
    return load_lane_map(doc)


def accounts(lane_map):
    """Distinct accounts: the unit of work and of cost (8.1). Lanes sharing an account count once."""
    return sorted({entry["account"] for entry in lane_map.values()})


def account_for(lane_map, lane):
    entry = lane_map.get(lane)
    if entry is None:
        raise LaneMapRefused("lane %s is not in the map" % lane)
    return entry["account"], entry["uid"]


def uid_matches(lane_map, lane, *, observed_uid):
    """4.1: a lane is refused when the host's uid for its account differs from the configured one."""
    entry = lane_map.get(lane)
    return entry is not None and isinstance(observed_uid, int) and observed_uid == entry["uid"]
