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
import stat
import sys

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
    try:
        fd = walk(requested, check_root(requested, entry, uid, trusted_uids), stat_hook)
    except FileNotFoundError:
        return {"root": "/" + "/".join(requested), "status": "folder-missing"}
    os.close(fd)
    return {"root": "/" + "/".join(requested), "status": "ok"}


def main(stdin_bytes, *, uid=None, account=None, trusted_uids=(0,),
         roots_path=ROOTS_PATH, stat_hook=None):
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
    try:
        requested = [validate_components(s.get("root")) for s in scans]
    except (Malformed, AttributeError):
        return {"error": "unreadable", "detail": "malformed"}
    try:
        data = read_roots(roots_path, trusted_uids, stat_hook)
    except Boundary:
        return {"error": "unreadable", "detail": "boundary"}
    except OSError:
        return {"error": "unreadable", "detail": "boundary"}
    if request.get("roots_sha256") != hashlib.sha256(data).hexdigest():
        return {"error": "roots-pin-mismatch"}
    try:
        entries = parse_entries(data, account)
    except Boundary:
        return {"error": "unreadable", "detail": "boundary"}
    if request["verb"] == "pin":
        return {"status": "ok-pin"}
    out = []
    for root in requested:
        entry = lookup_ok(root, entries)
        if entry is None:
            return {"error": "unreadable", "detail": "boundary"}
        try:
            out.append(scan_root(root, entry, uid, trusted_uids, stat_hook))
        except Link:
            return {"error": "unreadable", "detail": "link"}
        except Boundary:
            return {"error": "unreadable", "detail": "boundary"}
        except OSError:
            return {"error": "unreadable", "detail": "boundary"}
    return {"status": "ok", "roots": out}


if __name__ == "__main__":
    sys.stdout.write(json.dumps(main(sys.stdin.buffer.read()), sort_keys=True))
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
