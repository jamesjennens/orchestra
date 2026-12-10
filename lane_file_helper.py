"""Lane-file read helper (jjbp-j02.678 PLAN-678-r7, sections 4.2 and 4.3).

LANE_READ_SOURCE is the kit constant that koopa's watcher runs on goomba as
``sudo -n -u <account> /usr/bin/python3 -I -S -c LANE_READ_SOURCE``. Its sha256
is pinned in policy.HELPER_SHA256 and checked before every launch. The source is
read-only (4.3). Tests execute it with injected uid, account, trusted uids, roots
path and stat hook; the production entry point reads stdin and uses the kernel's uid.
"""
import sys
if sys.version_info < (3, 10):
    # Before every other import, and in syntax Python 3.6 reads: an older interpreter failed in
    # an import further down, with a traceback that hid the cause (kittrial-5bb.191).
    sys.stderr.write('lane_file_helper.py needs Python 3.10 or newer and was started with Python %d.%d.%d (%s). '
                     'Nothing was carried out. Run it with Python 3.10 or newer.\n'
                     % (sys.version_info[0], sys.version_info[1], sys.version_info[2], sys.executable))
    sys.exit(2)

LANE_READ_SOURCE = r'''
import sys
if sys.version_info < (3, 10):
    # Before every other import, and in syntax Python 3.6 reads: an older interpreter failed in
    # an import further down, with a traceback that hid the cause (kittrial-5bb.191).
    sys.stderr.write('lane_file_helper.py needs Python 3.10 or newer and was started with Python %d.%d.%d (%s). '
                     'Nothing was carried out. Run it with Python 3.10 or newer.\n'
                     % (sys.version_info[0], sys.version_info[1], sys.version_info[2], sys.executable))
    sys.exit(2)
import errno
import hashlib
import json
import os
import pwd
import signal
import stat
import sys
import time

ROOTS_PATH = "/etc/jjbp-lane-file/roots.json"
ROOTS_CAP_BYTES = 65536
STDIN_CAP_BYTES = 1048576
ROOTS_SCHEMA = 1
NAME_CAP_BYTES = 255
# Directories are opened O_PATH: search permission only, as the account is "other" on
# /data/scratch (0751) and an O_RDONLY directory open needs read. O_PATH keeps O_NOFOLLOW
# and O_DIRECTORY, and fstat works on the descriptor. (Deviation from PLAN-678-r7 4.2 step 1, see REPORT.)
O_DIR = os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
O_FILE = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC
SHAPES = ("home", "srv", "data")


class Boundary(Exception):
    pass


class Malformed(Exception):
    pass


class Link(Exception):
    pass



def strict_loads(data, cap):
    """Parse bytes that cross a trust boundary: capped first, duplicate keys and non-finite numbers refused inline."""
    if len(data) > cap:
        raise Malformed("size")
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise Malformed("utf8")

    def no_duplicates(pairs):
        keys = [key for key, _ in pairs]
        if len(set(keys)) != len(keys):
            raise ValueError("duplicate key")
        return dict(pairs)

    def no_non_finite(literal):
        raise ValueError("non-finite number")

    def finite_float(literal):
        value = float(literal)
        if value != value or value in (float("inf"), float("-inf")):
            raise ValueError("non-finite number")
        return value

    try:
        return json.loads(text, object_pairs_hook=no_duplicates, parse_constant=no_non_finite,
                          parse_float=finite_float)
    except ValueError:
        raise Malformed("json")


def component_ok(name):
    if not isinstance(name, str) or name in ("", ".", "..") or "/" in name or "\0" in name:
        return False
    try:
        encoded = name.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return len(encoded) <= NAME_CAP_BYTES


def validate_components(components):
    if not isinstance(components, list) or not components:
        raise Malformed("components")
    for name in components:
        if not component_ok(name):
            raise Malformed("component")
    return components


def no_group_or_world_write(st):
    return (st.st_mode & 0o022) == 0


def trusted_dir(st, trusted_uids):
    return st.st_uid in trusted_uids and no_group_or_world_write(st)


def owned_dir(st, uid):
    return st.st_uid == uid and no_group_or_world_write(st)


def hook(stat_hook, name, st):
    return st if stat_hook is None else stat_hook(name, st)


def walk(components, check, stat_hook):
    """Open each component with dir_fd set to the previous descriptor (4.2 steps 1-4).

    check(index, name, st) decides whether that directory is acceptable. The
    previous descriptor is closed only after the next one is open.
    """
    fd = os.open("/", O_DIR)
    try:
        for index, name in enumerate(components):
            try:
                nxt = os.open(name, O_DIR, dir_fd=fd)
            except FileNotFoundError:
                raise
            except OSError as error:
                if error.errno in (errno.ELOOP, errno.ENOTDIR):
                    raise Link()
                raise
            try:
                st = hook(stat_hook, name, os.fstat(nxt))
                if not check(index, name, st):
                    raise Boundary("boundary")
            except BaseException:
                os.close(nxt)
                raise
            os.close(fd)
            fd = nxt
        return fd
    except BaseException:
        os.close(fd)
        raise


def read_roots(roots_path, trusted_uids, stat_hook):
    parts = [p for p in roots_path.split("/") if p]
    parent_components = parts[:-1]
    leaf = parts[-1]
    fd = None
    try:
        if parent_components:
            pfd = walk(parent_components, lambda i, n, st: trusted_dir(st, trusted_uids), stat_hook)
        else:
            pfd = os.open("/", O_DIR)
        try:
            fd = os.open(leaf, O_FILE, dir_fd=pfd)
        finally:
            os.close(pfd)
        st = hook(stat_hook, leaf, os.fstat(fd))
        if not stat.S_ISREG(st.st_mode) or st.st_uid not in trusted_uids or not no_group_or_world_write(st):
            raise Boundary("boundary")
        chunks = []
        total = 0
        while True:
            chunk = os.read(fd, ROOTS_CAP_BYTES + 1 - total)
            if not chunk:
                break
            total += len(chunk)
            if total > ROOTS_CAP_BYTES:
                raise Boundary("boundary")
            chunks.append(chunk)
        return b"".join(chunks)
    finally:
        if fd is not None:
            os.close(fd)


def parse_entries(data, account):
    try:
        doc = strict_loads(data, ROOTS_CAP_BYTES)
    except Malformed:
        raise Boundary("boundary")
    if not isinstance(doc, dict) or doc.get("schema") != ROOTS_SCHEMA or not isinstance(doc.get("accounts"), dict):
        raise Boundary("boundary")
    entries = {}
    for key, roots in doc["accounts"].items():
        if not isinstance(roots, list):
            raise Boundary("boundary")
        checked = []
        for root in roots:
            if not isinstance(root, str) or not root.startswith("/"):
                raise Boundary("boundary")
            parts = [p for p in root.split("/") if p]
            if len(parts) != 3 or not all(component_ok(p) for p in parts):
                raise Boundary("boundary")
            if parts[0] == "home" and parts[1] != key:
                raise Boundary("boundary")
            if parts[0] == "home" and key == "root":
                raise Boundary("boundary")
            checked.append(parts)
        entries[key] = checked
    return entries.get(account, [])


def lookup_ok(requested, entries):
    for entry in entries:
        if len(requested) > len(entry) and requested[: len(entry)] == entry:
            return entry
    return None


def check_root(requested, entry, uid, trusted_uids):
    """The owner rules of 4.2 steps 1-4 for one requested root under its entry."""
    def check(index, name, st):
        if index < len(entry) - 1:
            if entry[0] == "home" and index == 1:
                return owned_dir(st, uid)
            return trusted_dir(st, trusted_uids)
        if index == len(entry) - 1:
            return owned_dir(st, uid)
        return owned_dir(st, uid)
    return check


def scan_root(requested, entry, uid, trusted_uids, stat_hook):
    """Walk the requested root; return (reply, descriptor for listing) or (folder-missing reply, None)."""
    try:
        fd = walk(requested, check_root(requested, entry, uid, trusted_uids), stat_hook)
    except FileNotFoundError:
        return {"root": "/" + "/".join(requested), "status": "folder-missing"}, None
    try:
        listing = os.open(".", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=fd)
    finally:
        os.close(fd)
    st = os.fstat(listing)
    return {"root": "/" + "/".join(requested), "status": "ok",
            "identity": {"dev": st.st_dev, "ino": st.st_ino}}, listing


KIT_DISCOVER_CAP = 2000
DISCOVER_PREFIXES = ("DONE-", "BLOCKED-", "QUESTIONS-", "REPORT-")
DISCOVER_SUFFIXES = (".bundle", ".sums")


def discoverable(path):
    # PLAN-678-r7 7.2 (kittrial-5bb.678 round 4): the same list as lanefile/events.py discoverable.
    parts = path.split("/")
    if len(parts) > 2 or any(not p for p in parts):
        return False
    base = parts[-1]
    if len(parts) == 2 and parts[0] == "out" and base.startswith("REPORT"):
        return True
    if base.startswith(DISCOVER_PREFIXES) or base.endswith(DISCOVER_SUFFIXES) or base == "SHA256SUMS":
        return True
    return (base.startswith("review-") or base.startswith("PLAN-")) and base.endswith(".md")


def discover_root(listing, identity, cap, counter):
    """7.2: names and metadata only, depth at most 2, no hashing, at most ``cap`` entries examined per account.
    A subdirectory is opened by its descriptor with O_NOFOLLOW, so a symlinked one is never followed."""
    entries = []
    truncated = False
    for name in sorted(os.listdir(listing)):
        if counter[0] >= cap:
            return entries, True
        counter[0] += 1
        st = os.stat(name, dir_fd=listing, follow_symlinks=False)
        if stat.S_ISREG(st.st_mode):
            if discoverable(name):
                entries.append({"dir": identity, "path": name, "identity": identity_of(st)})
            continue
        if not stat.S_ISDIR(st.st_mode):
            continue
        try:
            sub = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=listing)
        except OSError:
            continue
        try:
            sub_st = os.fstat(sub)
            sub_identity = {"dev": sub_st.st_dev, "ino": sub_st.st_ino}
            for child in sorted(os.listdir(sub)):
                if counter[0] >= cap:
                    return entries, True
                counter[0] += 1
                cst = os.stat(child, dir_fd=sub, follow_symlinks=False)
                path = name + "/" + child
                if stat.S_ISREG(cst.st_mode) and discoverable(path):
                    entries.append({"dir": sub_identity, "path": path, "identity": identity_of(cst)})
        finally:
            os.close(sub)
    return entries, truncated


KIT_FILE_CAP_BYTES = 1 << 30
KIT_FILE_DEADLINE_S = 300.0
KIT_ACCOUNT_DEADLINE_S = 330.0
KIT_ACCOUNT_BYTES = 2 << 30
CHUNK_BYTES = 1 << 20


class Expired(Exception):
    def __init__(self, kind):
        super().__init__(kind)
        self.kind = kind


class Budget:
    """One account's share and clocks for one tick (4.3 step 4, 4.6)."""

    def __init__(self, share, file_cap, file_seconds, account_deadline):
        self.share = share
        self.cap = file_cap
        self.file_seconds = file_seconds
        self.account_deadline = account_deadline
        self.file_deadline = None
        self.kind = None

    def account_expired(self):
        return time.monotonic() >= self.account_deadline


def _alarm(signum, frame):
    raise Expired(_ALARM_KIND[0])


_ALARM_KIND = ["timeout-file"]


def arm(budget):
    """Arm the EARLIER of the file and the account deadline before a blocking read (4.6)."""
    now = time.monotonic()
    if budget.file_deadline is None:
        budget.file_deadline = now + budget.file_seconds
    if budget.account_deadline <= now:
        raise Expired("timeout-account")
    if budget.file_deadline <= now:
        raise Expired("timeout-file")
    if budget.file_deadline <= budget.account_deadline:
        kind, limit = "timeout-file", budget.file_deadline
    else:
        kind, limit = "timeout-account", budget.account_deadline
    _ALARM_KIND[0] = kind
    signal.signal(signal.SIGALRM, _alarm)
    signal.setitimer(signal.ITIMER_REAL, max(limit - now, 0.001))


def disarm():
    signal.setitimer(signal.ITIMER_REAL, 0)


def identity_of(st):
    return {"dev": st.st_dev, "ino": st.st_ino, "size": st.st_size,
            "mtime_ns": st.st_mtime_ns, "ctime_ns": st.st_ctime_ns}


def hash_candidate(root_fd, name, walk_identity, budget):
    """4.3 steps 1-7 for one regular file. Returns a dict with a status and, when hashed, a digest."""
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=root_fd)
    except OSError as error:
        if error.errno == errno.ELOOP:
            return {"status": "unreadable-link"}
        raise
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return {"status": "not-regular"}
        ident = identity_of(st)
        if ident != walk_identity:
            return {"status": "identity-changed"}
        size = st.st_size
        if size > budget.cap:
            return {"status": "oversize"}
        digest = hashlib.sha256()
        consumed = 0
        while True:
            if budget.share == 0:
                return {"status": "budget"}
            want = min(CHUNK_BYTES, budget.cap + 1 - consumed, budget.share)
            budget.share -= want
            try:
                arm(budget)
                try:
                    data = os.read(fd, want)
                finally:
                    disarm()
            except Expired as expired:
                return {"status": expired.kind}
            budget.share += want - len(data)
            if not data:
                if consumed != size:
                    return {"status": "changed-during-read"}
                break
            if consumed + len(data) > budget.cap:
                return {"status": "oversize"}
            digest.update(data)
            consumed += len(data)
        if identity_of(os.fstat(fd)) != ident:
            return {"status": "changed-during-read"}
        return {"status": "digest", "sha256": digest.hexdigest(), "identity": ident}
    finally:
        os.close(fd)


def scan_files(listing, prior, budget):
    """List the root, select candidates (first-seen or changed), and hash them within the share (4.3 select)."""
    prior_by_name = {item["name"]: item for item in prior}
    files = []
    candidates = []
    for name in sorted(os.listdir(listing)):
        st = os.stat(name, dir_fd=listing, follow_symlinks=False)
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
            kind = "directory" if stat.S_ISDIR(st.st_mode) else "not-regular"
            files.append({"name": name, "status": kind})
            continue
        ident = identity_of(st)
        before = prior_by_name.get(name)
        if before is not None and before.get("identity") == ident:
            files.append({"name": name, "status": "unchanged"})
            continue
        deferred = before.get("deferred_since") if before is not None else None
        candidates.append((0 if deferred else 1, deferred or "", name, ident))
    candidates.sort()
    for _, _, name, ident in candidates:
        if budget.account_expired():
            files.append({"name": name, "status": "abandoned"})
            continue
        result = hash_candidate(listing, name, ident, budget)
        entry = {"name": name, **result}
        if "identity" in entry:
            entry["identity"] = entry["identity"]
        files.append(entry)
        if result["status"] == "timeout-account":
            budget.account_deadline = 0
    return files


def main(stdin_bytes, *, uid=None, account=None, trusted_uids=(0,),
         roots_path=ROOTS_PATH, stat_hook=None):
    started = time.monotonic()
    if uid is None:
        uid = os.getuid()
    if account is None:
        try:
            account = pwd.getpwuid(uid).pw_name
        except KeyError:
            return {"error": "unreadable", "detail": "boundary"}
    try:
        request = strict_loads(stdin_bytes, STDIN_CAP_BYTES)
    except Malformed:
        return {"error": "unreadable", "detail": "malformed"}
    if not isinstance(request, dict) or request.get("verb") not in ("run", "pin"):
        return {"error": "unreadable", "detail": "malformed"}
    scans = request.get("scan", [])
    if not isinstance(scans, list):
        return {"error": "unreadable", "detail": "malformed"}
    discovers = request.get("discover", [])
    if not isinstance(discovers, list):
        return {"error": "unreadable", "detail": "malformed"}
    try:
        requested = [validate_components(s.get("root")) for s in scans]
        discover_roots = [validate_components(d.get("root")) for d in discovers]
    except (Malformed, AttributeError):
        return {"error": "unreadable", "detail": "malformed"}
    try:
        data = read_roots(roots_path, trusted_uids, stat_hook)
    except (Boundary, OSError):
        return {"error": "unreadable", "detail": "boundary"}
    if request.get("roots_sha256") != hashlib.sha256(data).hexdigest():
        return {"error": "roots-pin-mismatch"}
    try:
        entries = parse_entries(data, account)
    except Boundary:
        return {"error": "unreadable", "detail": "boundary"}
    if request["verb"] == "pin":
        return {"status": "ok-pin"}
    file_cap = min(_tighter(request.get("file_cap_bytes"), KIT_FILE_CAP_BYTES), KIT_FILE_CAP_BYTES)
    file_seconds = min(_tighter(request.get("file_cap_s"), KIT_FILE_DEADLINE_S), KIT_FILE_DEADLINE_S)
    account_seconds = min(_tighter(request.get("account_deadline_s"), KIT_ACCOUNT_DEADLINE_S), KIT_ACCOUNT_DEADLINE_S)
    share = min(_tighter(request.get("account_bytes"), KIT_ACCOUNT_BYTES), KIT_ACCOUNT_BYTES)
    budget = Budget(share, file_cap, file_seconds, started + account_seconds)
    out = []
    for scan, root in zip(scans, requested):
        entry = lookup_ok(root, entries)
        if entry is None:
            return {"error": "unreadable", "detail": "boundary"}
        try:
            reply, listing = scan_root(root, entry, uid, trusted_uids, stat_hook)
        except Link:
            return {"error": "unreadable", "detail": "link"}
        except (Boundary, OSError):
            return {"error": "unreadable", "detail": "boundary"}
        if listing is not None:
            try:
                reply["files"] = scan_files(listing, scan.get("prior", []), budget)
            except OSError:
                return {"error": "unreadable", "detail": "boundary"}
            finally:
                os.close(listing)
        out.append(reply)
    discover_cap = min(_tighter(request.get("discover_cap"), KIT_DISCOVER_CAP), KIT_DISCOVER_CAP)
    counter = [0]
    found = []
    for root in discover_roots:
        entry = lookup_ok(root, entries)
        if entry is None:
            return {"error": "unreadable", "detail": "boundary"}
        try:
            reply, listing = scan_root(root, entry, uid, trusted_uids, stat_hook)
        except Link:
            return {"error": "unreadable", "detail": "link"}
        except (Boundary, OSError):
            return {"error": "unreadable", "detail": "boundary"}
        if listing is not None:
            try:
                reply["entries"], reply["truncated"] = discover_root(listing, reply["identity"], discover_cap, counter)
            except OSError:
                return {"error": "unreadable", "detail": "boundary"}
            finally:
                os.close(listing)
        found.append(reply)
    return {"status": "ok", "roots": out, "discover": found,
            "effective": {"file_cap_bytes": file_cap, "file_deadline_s": file_seconds,
                          "account_deadline_s": account_seconds, "account_bytes": share,
                          "discover_cap": discover_cap}}


def _tighter(requested, kit):
    """A request may only tighten a kit constant: a missing or larger value is the kit's."""
    if isinstance(requested, bool) or not isinstance(requested, (int, float)):
        return kit
    return min(requested, kit)

'''


if __name__ == "__main__":
    # The watcher never runs this file: it runs LANE_READ_SOURCE with `python3 -I -S -c`. This entry point
    # only reports the pin, so a deploy can check it without reading stdin or any roots file.
    import argparse
    import hashlib
    parser = argparse.ArgumentParser(
        description="Lane-file read helper (jjbp-j02.678). The watcher runs LANE_READ_SOURCE "
                    "as `python3 -I -S -c`; this program only prints the source's sha256.")
    parser.add_argument("--print-source-sha256", action="store_true",
                        help="print the sha256 of LANE_READ_SOURCE (UTF-8) and exit")
    arguments = parser.parse_args()
    if arguments.print_source_sha256:
        print(hashlib.sha256(LANE_READ_SOURCE.encode("utf-8")).hexdigest())
