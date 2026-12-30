#!/bin/sh
# Orchestra office set-up helper. Lives beside the release file. It deletes only its own ship staging
# folders and, on the spare, the copies beyond the newest 48, each by its exact path, never by a pattern.
#   sh orc.sh setup      install the release, verify it, prepare the data folder, write the settings
#   sh orc.sh role primary|spare   set this machine's role, once, BEFORE the first start; sh orc.sh role  shows it
#   sh orc.sh user NAME  create the FIRST web superuser, once (asks for a password; service must be stopped)
#   sh orc.sh start      start the service in the background (survives log-out)
#   sh orc.sh project NAME   create a project (service must be running)
#   sh orc.sh stuck          list project creations that were cut off and did not finish
#   sh orc.sh finish NAME    finish a project creation that was cut off
#   sh orc.sh unstick NAME   set aside a creation that cannot be finished (moved to retired; the name is not reused)
#   sh orc.sh backup     back up every project
#   sh orc.sh status     one line: version, database, web, last backup
#   sh orc.sh check      the full verification record
#   sh orc.sh stop       stop the service
#   sh orc.sh upgrade    install a newer release file placed in this folder (stop first, start after)
#   sh orc.sh back       go back to the release before the last upgrade (stop first, start after)
#   sh orc.sh service on    run it as a systemd user service from now on: starts after a reboot, restarts if it dies
#   sh orc.sh service off   go back to the plain background start (the unit file is kept, renamed)
#   sh orc.sh ship       back up every project, check the set is complete, copy it to the spare over ssh
#   sh orc.sh receive STAMP   (run by ship on the spare) check a copy's checksums, keep the newest 48
#   sh orc.sh take-over  (spare, primary down) restore every project from the newest good copy and start
#   sh orc.sh recover    put things back after a take-over that was cut off (its record: take-over.journal)
#   sh orc.sh start --spare-is-stopped "REASON"   start a primary whose spare does not answer (logged)
#   sh orc.sh timer on|off   user timer: ship hourly 07:00-19:00 and 19:30 (primary), the drill weekly (spare)
#   sh orc.sh drill      (spare) restore the newest copy into a scratch folder, check it, delete the scratch
# Settings: edit orc.conf beside this file (created by the first run with the defaults below).

# kittrial-kmzx r2 KMZX-07: private from the first write on, orc.conf included.
umask 077
HERE=$(cd "$(dirname "$0")" && pwd)
CONF=$HERE/orc.conf
# A value as one shell word in single quotes (orc.conf is read back with the shell: KMZX-05).
shq() { printf "'%s'" "$(printf '%s' "$1" | sed "s/'/'\\\\''/g")"; }
if [ ! -f "$CONF" ]; then
  cat > "$CONF" <<EOF
# Orchestra office settings. One per line, no spaces around =. A value with a space goes in single quotes.
# Where everything goes (install, data, logs). Must be on a local disk, not a network share.
BASE=$(shq "$HOME/orchestra-office")
# Web port, and the database port (database is reachable from this machine only).
PORT=7443
DBPORT=13307
# A folder holding a git program, put in front of PATH. Empty if git is already on PATH.
GITDIR=
# How the web interface is reached: tunnel (this machine only, through ssh -L), https, or http.
MODE=tunnel
# For https and http: the name or address other machines use for this server.
ADDRESS=$(shq "$(hostname -f 2>/dev/null || hostname)")
# Optional rule, off unless this says on: nobody approves work of their own account, their own agents or a
# worker credential they issued (a second owner account is then needed to approve). Needs release caab668 or later.
OWN_PARTY_RULE=off
# Optional rule, off unless this says on: nobody approves what they delivered under their own name.
# With one person and their agents, this is the rule to use: the person approves their agents' work, not their own.
INDEPENDENT_APPROVAL=off
# Web sign-in: minutes without activity before a person is signed out, and the most hours one sign-in lasts.
SESSION_IDLE_MINUTES=480
SESSION_HOURS=12
# Two machines: the ssh name of the OTHER machine (on the primary: the spare; on the spare: the primary),
# and the path of orc.sh on it. Both empty on a single machine, which must then say SINGLE_MACHINE=yes.
PEER=
PEER_ORC=
SINGLE_MACHINE=no
# The weekly drill's scratch service, on this machine only: its web port and database port.
DRILL_PORT=7453
DRILL_DBPORT=13317
# Handover between two machines (take-over): off until it is released. take-over runs only when this says on.
HANDOVER=off
EOF
  echo "Wrote $CONF with the defaults. Read it, change what is wrong, then run the command again."
  exit 0
fi
# kittrial-f3bu3: only orc.conf opens the handover: without its line it is off, whatever the environment says.
HANDOVER=off
. "$CONF"

IR=$BASE/install; RT=$BASE/runtime; LOGS=$BASE/logs; CFG=$BASE/office.json; PIDF=$BASE/service.pid
INSTPY=/usr/libexec/platform-python
[ -x "$INSTPY" ] || INSTPY=$(command -v python3)
PY=$IR/current/python-runtime/python/bin/python3.12
KIT=$IR/current/kit
[ -n "$GITDIR" ] && PATH=$GITDIR:$PATH && export PATH
UNITNAME=${SERVICE_NAME:-orchestra-office}
UNITDIR=$HOME/.config/systemd/user
UNIT=$UNITDIR/$UNITNAME.service
ME=$(basename "$0")
SELF=$HERE/$ME
# Two machines. SPARE and SPARE_ORC are the older names of PEER and PEER_ORC.
PEER=${PEER:-${SPARE:-}}; PEER_ORC=${PEER_ORC:-${SPARE_ORC:-}}
SINGLE_MACHINE=${SINGLE_MACHINE:-no}
# kittrial-kmzx r2 O4: an orc.conf written before the drill lines gets the same two ports.
DRILL_PORT=${DRILL_PORT:-7453}; DRILL_DBPORT=${DRILL_DBPORT:-13317}
ROLEF=$BASE/role
JOURNAL=$BASE/take-over.journal
TIMERS=$BASE/timers
LOCKF=$BASE/orc.lock
# The Python of the release, or the system one before the release is installed (the role commands).
HPY=$PY; [ -x "$HPY" ] || HPY=$INSTPY

say() { printf 'orc: %s\n' "$*"; }
die() { printf 'orc: STOPPED: %s\n' "$*" >&2; exit 1; }
# One line of text for a log: every control character (a newline too) becomes a space (KMZX-05).
one_line() { printf '%s' "$1" | tr '[:cntrl:]' ' '; }
# kittrial-kmzx r3 SHOULD 9: a log line through a fixed printf format (no echo reads a backslash in it). $1 text, $2 log.
logline() { printf '%s %s %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$(id -un)" "$(one_line "$1")" >> "$2"; }
# kittrial-kmzx r3: the steps a shell cannot do in one system call or without following a link, in one helper.
#   role-read PATH                      the marker's one line, read in the same open that refuses a link (exit 3: no
#                                       marker; 4: a link or not a regular file; 5: it cannot be read)
#   write PATH MODE [EXPECT]            stdin into PATH durably (temporary file, fsync, rename, fsync of the folder).
#                                       MODE create: PATH must not exist (never replaced); replace: it may. EXPECT
#                                       ROLE:EPOCH: the marker must still say that (none:0 for no marker), else exit 6.
#                                       Exit 1: not written; 8: PATH is written, only the sync of its folder failed (it
#                                       may be lost at a power cut). A temporary file that is left is named
#   move SRC DST                        rename SRC to DST, which must not exist (never replaced, never nested)
#   id PATH                             device:inode of PATH, not following a link
#   journal PATH BASE                   the take-over journal parsed and checked as data; prints KEY=VALUE lines
#   tar-check TAR STAMP                 every member a regular file or a folder under STAMP/, no link of any kind, no
#                                       absolute path, no .., no name twice
#   unit-check SELF PY KIT RT LOGS CFG PORT   reads systemctl show output on stdin: exactly one ExecStartPre that is
#                                       /bin/sh SELF gate and exactly one ExecStart that is the office service, both
#                                       with failures not ignored
#   argv PID WORD...                    the process PID runs exactly WORD... (its argv after the program); the word
#                                       any  after  --port  stands for any whole number
#   serves PID RT RTID                  PID holds RT/office-service.lock open and RT is the folder RTID
#   web-snapshot BACKUPS [NAME...]      the sha256 and size of backup-status.json and the web-state pair (or of the
#                                       files NAME), as JSON; each file read to its end, up to WEB_MAX bytes; a larger
#                                       one is refused by name
#   admit RECORD LOCKF SELF             the admission record (gate.admit, renamed to RECORD) checked: BASE and RECORD
#                                       of this user, BASE writable by no one else, and its pid an  orc.sh start
#                                       (SELF) that itself holds the flock on LOCKF; prints PID EPOCH
#   admit-base RECORD                   the rule of admit for BASE alone, before RECORD is written: when it does not hold,
#                                       prints why; exit 9 when  chmod go-w  puts it right, 1 when it does not
#   holds PID PATH                      PID itself holds an exclusive flock on PATH (read from /proc, never tried)
#   ship-record SNAPSHOT                orc-ship.json from a snapshot
HELPER_PY='
import ctypes, errno, hashlib, json, os, re, stat, sys
def out(text):
    sys.stdout.write(text)
def fail(code, why=None):
    if why:
        sys.stderr.write("orc: " + why + "\n")
    sys.exit(code)
def fsync_dir(path):
    fd = os.open(path or ".", os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        # kittrial-f3bu4 a1: the folder is only read, so closing it can lose nothing; the sync alone gives the answer.
        try:
            os.close(fd)
        except OSError:
            pass
# kittrial-kmzx r4 A-R3-01: a file is read to its end, never cut at a chunk. A small record (the role marker, the
# journal, the admission record) is read whole up to SMALL_MAX bytes; a web-state file or the completeness record is
# hashed as it is read, up to WEB_MAX bytes (1 GiB: CHECK_PY on the spare still reads each whole, A-R3-06). A larger
# file is refused (code 7), never measured in part.
SMALL_MAX = 65536
WEB_MAX = 1024 * 1024 * 1024
CHUNK = 65536
def open_nofollow(path):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_NOCTTY)
    except FileNotFoundError:
        return 3, None
    except OSError as error:
        return (4 if error.errno in (errno.ELOOP, errno.EMLINK) else 5), None
    return 0, fd
def read_nofollow(path, bound=SMALL_MAX, digest=False):
    code, fd = open_nofollow(path)
    if code:
        return code, None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return 4, None
        if st.st_size > bound:
            return 7, None
        sha, chunks, total = hashlib.sha256(), [], 0
        while True:
            chunk = os.read(fd, CHUNK)
            if not chunk:
                break
            total += len(chunk)
            if total > bound:
                return 7, None
            if digest:
                sha.update(chunk)
            else:
                chunks.append(chunk)
    except OSError:
        return 5, None
    finally:
        os.close(fd)
    return 0, ((sha.hexdigest(), total) if digest else b"".join(chunks))
def holds_flock(pid, path):
    """kittrial-kmzx r4 A-R3-02/04: whether process PID itself has an open file description of PATH that holds an
    exclusive flock: /proc/PID/fdinfo/N lists the locks held through that descriptor (a request still waiting is
    not one), so it is read, and the lock is never tried (a service that takes it without waiting would refuse)."""
    want = os.lstat(path)
    if not stat.S_ISREG(want.st_mode):
        return False
    for fd in os.listdir("/proc/%s/fd" % pid):
        try:
            st = os.stat("/proc/%s/fd/%s" % (pid, fd))
            if (st.st_dev, st.st_ino) != (want.st_dev, want.st_ino):
                continue
            with open("/proc/%s/fdinfo/%s" % (pid, fd)) as handle:
                info = handle.read()
        except OSError:
            continue
        for line in info.splitlines():
            words = line.split()
            if words[:1] == ["lock:"] and "FLOCK" in words and "WRITE" in words:
                return True
    return False
def drop(temp):
    """kittrial-f3bu4: remove the temporary file; returns what to say when it is left."""
    try:
        os.unlink(temp)
    except OSError as error:
        return "; %s is left (%s)" % (temp, error.strerror)
    return ""
def base_unfit(record):
    """The rule for the BASE of an admission record, for start and for the gate: (0, None) when it is a folder of this
    user that no one else can write; else (code, why), code 9 when only its mode is wrong."""
    base, euid = os.path.dirname(record), os.geteuid()
    try:
        bst = os.lstat(base)
    except OSError:
        return 1, "%s cannot be read" % base
    ours = stat.S_ISDIR(bst.st_mode) and bst.st_uid == euid
    if ours and not bst.st_mode & 0o022:
        return 0, None
    return (9 if ours else 1), "%s is not a folder of this user that only this user can write (owner %d, mode %03o)" % (
        base, bst.st_uid, stat.S_IMODE(bst.st_mode))
def move(src, dst):
    libc = ctypes.CDLL(None, use_errno=True)
    fn = getattr(libc, "renameat2", None)
    if fn is not None:
        if fn(-100, os.fsencode(src), -100, os.fsencode(dst), 1) == 0:
            return
        code = ctypes.get_errno()
        if code not in (errno.ENOSYS, errno.EINVAL):
            raise OSError(code, os.strerror(code), dst)
    # No renameat2 here: a placeholder made exclusively takes the name, and rename may replace only that empty
    # placeholder (a folder), or a hard link takes it (a file).
    if os.path.isdir(src) and not os.path.islink(src):
        os.mkdir(dst, 0o700)
        os.rename(src, dst)
    else:
        os.link(src, dst, follow_symlinks=False)
        os.unlink(src)
def ident(path):
    st = os.lstat(path)
    return "%d:%d" % (st.st_dev, st.st_ino)
def sha_file(path):
    code, got = read_nofollow(path, WEB_MAX, digest=True)
    if code == 7:
        fail(1, "%s is larger than %d bytes: refused (it is never measured in part)" % (path, WEB_MAX))
    if code:
        fail(1, "%s is missing or not a regular file" % path)
    return got
STAMP = r"[0-9]{8}T[0-9]{6}Z"
STEPS = ("begin", "restoring", "fencing", "switching", "started")
KEYS = ("J_PID", "J_STEP", "J_ROLE0", "J_EPOCH0", "J_NEW", "J_HIGH", "J_NOW", "J_COPY", "J_ASIDE", "J_ASIDE_ID",
        "J_RTID")
cmd, args = sys.argv[1], sys.argv[2:]
if cmd == "role-read":
    code, data = read_nofollow(args[0])
    if code:
        fail(code)
    out(data.decode("utf-8", "replace").split("\n")[0] + "\n")
elif cmd == "write":
    path, mode = args[0], args[1]
    folder = os.path.dirname(path) or "."
    data = sys.stdin.buffer.read()
    if len(args) > 2:
        want_role, want_epoch = args[2].split(":")
        code, now = read_nofollow(path)
        if code == 3:
            have = ("none", "0")
        elif code:
            fail(6, "the role marker %s cannot be read again before it is written" % path)
        else:
            words = now.decode("utf-8", "replace").split()
            have = (words[0], words[1]) if len(words) >= 2 else ("?", "?")
        if have != (want_role, want_epoch):
            fail(6, "the role marker changed while this command ran (it says %s %s, this command read %s %s)"
                 % (have[0], have[1], want_role, want_epoch))
    # kittrial-f3bu3: published only when every byte is written; else the record that was there stays.
    temp = "%s.tmp-%d" % (path, os.getpid())
    try:
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    except OSError as error:
        fail(1, "could not write %s (%s)" % (path, error.strerror))
    first = None                                        # kittrial-f3bu4 a1: the first error is the one that is told
    try:
        left = memoryview(data)
        while left:
            taken = os.write(fd, left)
            if taken < 1:
                raise OSError(errno.EIO, "a write took nothing")
            left = left[taken:]
        os.fsync(fd)
    except OSError as error:
        first = error
    try:
        os.close(fd)
    except OSError as error:
        first = first or error
    try:
        if first:
            raise first
        if mode == "create":
            os.link(temp, path, follow_symlinks=False)
        else:
            os.rename(temp, path)
    except OSError as error:
        fail(1, "could not write %s (%s)%s" % (path, error.strerror, drop(temp)))
    # kittrial-f3bu4: from here on the record is published, whatever fails.
    left = drop(temp) if mode == "create" else ""
    try:
        fsync_dir(folder)
    except OSError as error:
        fail(8, "%s is written, but its folder could not be synced (%s)%s" % (path, error.strerror, left))
    if left:
        fail(0, "%s is written%s" % (path, left))
elif cmd == "move":
    try:
        move(args[0], args[1])
        fsync_dir(os.path.dirname(args[1]))
        fsync_dir(os.path.dirname(args[0]))
    except OSError as error:
        fail(1, "could not move %s to %s (%s)" % (args[0], args[1], error.strerror))
elif cmd == "id":
    try:
        out(ident(args[0]) + "\n")
    except OSError:
        fail(1)
elif cmd == "journal":
    path, base = args
    code, data = read_nofollow(path)
    if code:
        fail(1, "%s is not a regular file that can be read" % path)
    try:
        lines = data.decode("utf-8").split("\n")
    except UnicodeDecodeError:
        fail(1, "%s is not text" % path)
    if lines[-1] != "":
        fail(1, "%s is not complete (no line end)" % path)
    found = {}
    for line in lines[:-1]:
        key, sep, value = line.partition("=")
        if not sep or key not in KEYS or key in found:
            fail(1, "%s has a line that is not one of its fields: %r" % (path, line[:60]))
        found[key] = value
    if set(found) != set(KEYS):
        fail(1, "%s is not complete (missing: %s)" % (path, " ".join(sorted(set(KEYS) - set(found)))))
    j = found
    number = lambda key: re.fullmatch(r"0|[1-9][0-9]{0,17}", j[key]) is not None
    ident_ok = lambda value: re.fullmatch(r"[0-9]+:[0-9]+", value) is not None
    checks = [
        ("J_PID", number("J_PID")), ("J_STEP", j["J_STEP"] in STEPS),
        ("J_ROLE0", j["J_ROLE0"] in ("spare", "fenced")),
        ("J_EPOCH0", number("J_EPOCH0")), ("J_NEW", number("J_NEW")), ("J_HIGH", number("J_HIGH")),
        ("J_NOW", re.fullmatch(STAMP, j["J_NOW"]) is not None), ("J_COPY", re.fullmatch(STAMP, j["J_COPY"]) is not None),
        ("J_RTID", j["J_RTID"] == "" or ident_ok(j["J_RTID"])),
    ]
    for key, ok in checks:
        if not ok:
            fail(1, "%s is damaged (%s=%r)" % (path, key, j[key][:60]))
    if not int(j["J_EPOCH0"]) < int(j["J_NEW"]) or not int(j["J_EPOCH0"]) <= int(j["J_HIGH"]) <= int(j["J_NEW"]):
        fail(1, "%s is damaged (its epochs do not fit together)" % path)
    aside = j["J_ASIDE"]
    if aside:
        # Confinement: only the name this take-over gives the runtime it sets aside, inside this installation.
        if not re.fullmatch(re.escape(os.path.join(base, "runtime.spare-" + j["J_NOW"])) + r"(-([2-9]|[1-9][0-9]))?",
                            aside):
            fail(1, "%s names an archive that is not the runtime this take-over set aside: %r" % (path, aside[:80]))
        if not ident_ok(j["J_ASIDE_ID"]):
            fail(1, "%s is damaged (J_ASIDE_ID)" % path)
    elif j["J_ASIDE_ID"]:
        fail(1, "%s is damaged (J_ASIDE_ID without J_ASIDE)" % path)
    for key in KEYS:
        out("%s=%s\n" % (key, j[key]))
elif cmd == "tar-check":
    import tarfile
    path, stamp = args
    seen = set()
    try:
        with tarfile.open(path, "r:") as archive:
            for member in archive:
                name = member.name
                if name.startswith("/"):
                    fail(1, "it holds an absolute path: %r" % name[:80])
                parts = name.rstrip("/").split("/")
                if any(part in ("", ".", "..") for part in parts):
                    fail(1, "it holds a path that is not plain: %r" % name[:80])
                if parts[0] != stamp:
                    fail(1, "it holds something outside the folder %s: %r" % (stamp, name[:80]))
                if not (member.isreg() or member.isdir()) or member.islnk() or member.issym():
                    fail(1, "it holds %r, which is not a regular file or a folder (a link, a device or a fifo)"
                         % name[:80])
                key = "/".join(parts)
                if key in seen:
                    fail(1, "it holds %r twice" % name[:80])
                seen.add(key)
    except (tarfile.TarError, OSError, EOFError) as error:
        fail(1, "it is not a whole tar archive (%s)" % str(error)[:80])
    if stamp not in seen:
        fail(1, "it does not hold the folder %s" % stamp)
elif cmd == "unit-check":
    import shlex
    self_, py, kit, rt, logs, cfg, port = args
    want = {"ExecStartPre": ["/bin/sh", self_, "gate"],
            "ExecStart": [py, os.path.join(kit, "office_service.py"), "run", "--root", rt, "--logs", logs,
                          "--config", cfg, "--port", port, "--stop-seconds", "5"]}
    got = {"ExecStartPre": [], "ExecStart": []}
    for line in sys.stdin.read().split("\n"):
        prop, sep, value = line.partition("=")
        if sep and prop in got and value.startswith("{") and value.endswith("}"):
            fields = {}
            for field in value[1:-1].strip().split(" ; "):
                key, _, item = field.partition("=")
                fields.setdefault(key.strip(), item)
            got[prop].append(fields)
    for prop, words in want.items():
        entries = got[prop]
        if len(entries) != 1:
            fail(1, "systemd runs %d %s commands for this unit, not exactly one" % (len(entries), prop))
        entry = entries[0]
        argv = entry.get("argv[]", "")
        plain = not any(set(word) & set(" \t\"\x27\\\\") for word in words)
        # systemd shows argv[] joined by spaces; a word with a space or a quote may come back quoted or not.
        same = argv == " ".join(words)
        if not same and not plain:
            try:
                same = shlex.split(argv) == words
            except ValueError:
                same = False
        if entry.get("path") != words[0] or not same:
            fail(1, "the %s systemd runs is %r, not %r" % (prop, argv[:160], " ".join(words)[:160]))
        if entry.get("ignore_errors") != "no":
            fail(1, "systemd ignores a failure of the %s (ignore_errors=%s)" % (prop, entry.get("ignore_errors")))
elif cmd == "argv":
    pid, words = args[0], args[1:]
    try:
        with open("/proc/%s/cmdline" % pid, "rb") as handle:
            argv = handle.read().split(b"\0")[:-1]
    except OSError:
        fail(2)
    argv = [os.fsdecode(word) for word in argv[1:]]
    for at in range(1, min(len(words), len(argv))):
        if words[at - 1:at + 1] == ["--port", "any"]:
            words[at] = argv[at] if re.fullmatch(r"[0-9]+", argv[at]) else None
    sys.exit(0 if argv == words else 1)
elif cmd == "serves":
    pid, rt, rtid = args
    try:
        if ident(rt) != rtid:
            fail(1, "the runtime folder %s is not the folder this take-over restored" % rt)
        want = os.stat(os.path.join(rt, "office-service.lock"))
        for fd in os.listdir("/proc/%s/fd" % pid):
            try:
                st = os.stat("/proc/%s/fd/%s" % (pid, fd))
            except OSError:
                continue
            if (st.st_dev, st.st_ino) == (want.st_dev, want.st_ino):
                sys.exit(0)
    except OSError as error:
        fail(1, "the running service could not be bound to %s (%s)" % (rt, error.strerror))
    fail(1, "the running service (pid %s) does not hold %s/office-service.lock" % (pid, rt))
elif cmd == "web-snapshot":
    folder = args[0]
    snap = {}
    for name in args[1:] or ("backup-status.json", "http-state.json", "http-state.json.records.sqlite3"):
        code, got = read_nofollow(os.path.join(folder, name), WEB_MAX, digest=True)
        if code == 7:
            fail(1, "%s is larger than %d bytes, the bound for a web-state file or a record of the backup: "
                    "refused (it is never measured in part)" % (name, WEB_MAX))
        # a missing file is recorded as missing (null); the check of the copy then names it
        snap[name] = None if code else {"sha256": got[0], "bytes": got[1]}
    out(json.dumps(snap, sort_keys=True) + "\n")
elif cmd == "admit":
    # kittrial-kmzx r4 A-R3-02: the admission counts only in a BASE of this user that no one else can write, from a
    # record of this user, for a pid of this user that runs  orc.sh start  (SELF) and itself holds the flock on LOCKF.
    record, lockf, self_path = args
    euid = os.geteuid()
    why = base_unfit(record)[1]
    if why:
        fail(1, why + ": an admission record there does not count")
    code, fd = open_nofollow(record)
    if code:
        fail(1, "the admission record cannot be opened")
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != euid:
            fail(1, "the admission record is not a regular file of this user (owner %d): it does not count" % st.st_uid)
        data = os.read(fd, 128)
    finally:
        os.close(fd)
    words = data.decode("ascii", "replace").split()
    if len(words) < 2 or not re.fullmatch(r"[1-9][0-9]{0,9}", words[0]) or not re.fullmatch(r"[0-9]{1,18}", words[1]):
        fail(1, "the admission record is damaged")
    pid = words[0]
    try:
        if os.stat("/proc/" + pid).st_uid != euid:
            fail(1, "pid %s is not a process of this user" % pid)
        with open("/proc/%s/cmdline" % pid, "rb") as handle:
            argv = handle.read().split(b"\0")
        script = os.fsdecode(argv[1]) if len(argv) > 2 else ""
        if not script.startswith("/"):
            script = os.path.join(os.readlink("/proc/%s/cwd" % pid), script)
        if argv[2:3] != [b"start"] or not os.path.samefile(script, self_path):
            fail(1, "pid %s is not an  orc.sh start  of this orc.sh" % pid)
        if not holds_flock(pid, lockf):
            fail(1, "pid %s does not hold %s itself" % (pid, lockf))
    except OSError as error:
        fail(1, "pid %s cannot be checked (%s)" % (pid, error.strerror))
    out("%s %s\n" % (pid, words[1]))
elif cmd == "admit-base":
    code, why = base_unfit(args[0])
    out(why or "")
    fail(code)
elif cmd == "holds":
    try:
        sys.exit(0 if holds_flock(args[0], args[1]) else 1)
    except OSError:
        sys.exit(1)
elif cmd == "ship-record":
    snap = json.loads(open(args[0]).read())
    if any(snap.get(name) is None for name in ("backup-status.json", "http-state.json", "http-state.json.records.sqlite3")):
        fail(1, "the completeness record or the web state of the backup is missing")
    record = {"schema_version": 1, "backup_status_sha256": snap["backup-status.json"]["sha256"],
              "web_state": {name: snap[name] for name in ("http-state.json", "http-state.json.records.sqlite3")}}
    out(json.dumps(record, sort_keys=True) + "\n")
else:
    fail(2, "helper: unknown step %r" % cmd)
'
helper() { "$HPY" -I -c "$HELPER_PY" "$@"; }
# A rename that never replaces and never nests: the destination must not exist (kittrial-kmzx r3 item 2).
mvnr() { helper move "$1" "$2"; }
# Remove one tree by its exact path: refused unless it is an absolute path at least two folders deep (never empty).
rm_tree() {
  case "$1" in /*/*) ;; *) say "refused to remove the path $1: not an exact path inside a folder"; return 1 ;; esac
  rm -rf -- "$1"
}
# kittrial-kmzx r3 item 1: ONE lock. Every command that reads and then changes local state holds an exclusive flock
# on $BASE/orc.lock from its first state read to its last state write. A command run by the one holding it (take-over
# runs  orc.sh start) inherits the open lock (descriptor 9) and the variable that names it; nothing else does: the
# service and the warm-up are started with descriptor 9 closed, and systemd never passes it on. $1: seconds to wait.
# The first command of all makes $BASE itself without the lock, since the lock lies in it; everything else happens under
# the lock.
lock_take() {
  if [ "${ORC_LOCK_HELD:-}" = "$LOCKF" ] && [ -e "/proc/$$/fd/9" ] && [ "/proc/$$/fd/9" -ef "$LOCKF" ]; then return 0; fi
  command -v flock > /dev/null 2>&1 || die "flock (util-linux) is needed for $LOCKF; install util-linux"
  [ -L "$BASE" ] && die "$BASE is a symbolic link: refused"
  mkdir -p "$BASE" || die "cannot create $BASE"
  [ -L "$LOCKF" ] && die "$LOCKF is a symbolic link: refused (it is never followed)"
  exec 9>>"$LOCKF" || die "cannot open $LOCKF"
  flock -w "${1:-600}" 9 || die "another orc.sh command holds $LOCKF (waited ${1:-600} seconds): run this again when it has finished"
  ORC_LOCK_HELD=$LOCKF; export ORC_LOCK_HELD
}
lock_release() { exec 9>&-; ORC_LOCK_HELD=; }
# Another process holds the lock now.
lock_busy() { [ -f "$LOCKF" ] && ! flock -n "$LOCKF" true 2>/dev/null 9>&-; }
managed() { [ -f "$UNIT" ]; }
# kittrial-kmzx r3 item 4: the background service's pid, printed only when it is a valid positive pid of a live
# process (not one awaiting collection) whose argv is exactly this office service's.
# kittrial-f3bu3: on any port: PORT in orc.conf may have changed since that service was started.
svc_pid() { pid_named "$PIDF" "$LOGS" "$CFG" any; }
# The pid in the file $1, by the same rule, for a run on $RT with the log folder $2, the settings file $3 and the
# port $4 (any: whatever number).
pid_named() {
  [ -f "$1" ] && [ ! -L "$1" ] || return 1
  sp=$(head -c 32 "$1" 2>/dev/null | tr -d '\n')
  case "$sp" in ''|0*|*[!0-9]*) return 1 ;; esac
  [ "$sp" -gt 1 ] 2>/dev/null || return 1
  [ -r "/proc/$sp/stat" ] || return 1
  [ "$(sed 's/.*) //' "/proc/$sp/stat" 2>/dev/null | cut -d' ' -f1)" != Z ] || return 1
  helper argv "$sp" "$KIT/office_service.py" run --root "$RT" --logs "$2" --config "$3" --port "$4" --stop-seconds 5 || return 1
  printf '%s\n' "$sp"
}
# kittrial-f3bu3: 0 when it can be seen that nothing is at $1: the folder above it can be looked into (or is itself
# seen to be missing) and $1 is not in it. A path that cannot be looked at is not "not there".
not_there() {
  [ ! -e "$1" ] && [ ! -L "$1" ] || return 1
  [ -d "${1%/*}/." ] && return 0
  case "${1%/*}" in */*) not_there "${1%/*}" ;; *) return 1 ;; esac
}
# The kit's runtime lock, $RT/office-service.lock, which the office service holds for its whole life: free (no service
# serves $RT: positive evidence it is stopped), held, or unknown (it cannot be tried). No runtime folder at all: free.
rt_lock() {
  if not_there "$RT"; then echo free; return 0; fi
  [ -d "$RT" ] && [ ! -L "$RT" ] || { echo unknown; return 0; }
  rl=$RT/office-service.lock
  if not_there "$rl"; then echo free; return 0; fi
  [ -f "$rl" ] && [ ! -L "$rl" ] || { echo unknown; return 0; }
  flock -n -E 75 "$rl" true 2>/dev/null 9>&-
  case $? in 0) echo free ;; 75) echo held ;; *) echo unknown ;; esac
}
# kittrial-kmzx r4c A-R4-01: the lock of the background child, $BASE/child.lock: an unmanaged start takes it (descriptor
# 8) before the child exists, the child inherits it and holds it until it ends, and start closes its own copy. So a
# child is seen from its first moment, however its start ended (a KILL runs no trap), and before it is the service.
# free, held, or unknown (a link, not a regular file, or it cannot be tried). Looked at with a shared lock, so two
# commands that look at once never take each other for a child.
CHILDF=$BASE/child.lock
child_lock() {
  clf=${1:-$CHILDF}
  if not_there "$clf"; then echo free; return 0; fi
  [ -f "$clf" ] && [ ! -L "$clf" ] || { echo unknown; return 0; }
  flock -n -s -E 75 "$clf" true 2>/dev/null 8>&- 9>&-
  case $? in 0) echo free ;; 75) echo held ;; *) echo unknown ;; esac
}
# kittrial-f3bu: the warm-up child of a take-over (warm_up on $RT) is another process than the service: its log folder
# and settings file differ, so svc_pid never names it. It has a lock of its own, $BASE/warm-up.lock, held from before it
# exists until it ends, looked at by child_lock, and a pid file of its own, which it writes before anything else
# (warm_pid). So a take-over that was KILLed leaves no child that counts as stopped, and none that no command can name.
# A drill's children run on the scratch runtime: they hold neither lock and are not this machine's service.
WARMF=$BASE/warm-up.lock; WARMLOGS=$LOGS/take-over-warm-up; WARMCFG=$BASE/runtime.next.json
warm_pid() { pid_named "$WARMLOGS/warm-up.pid" "$WARMLOGS" "$WARMCFG" "$PORT"; }
# kittrial-kmzx r2 O8, r3 item 4: running, stopped, or unknown. "stopped" needs positive evidence: systemd says inactive
# (or no unit and no process of this service), AND no background child (r4c) and no warm-up child (f3bu) holds its lock,
# AND the runtime lock is free. Missing or unreadable information is unknown, never stopped.
svc_state() {
  rlk=$(rt_lock)
  if managed; then
    sst=$(systemctl --user is-active "$UNITNAME.service" 2>/dev/null)
    case "$sst" in
      active|activating|deactivating|reloading|refreshing) echo running; return 0 ;;
      inactive|failed) ;;
      *) echo unknown; return 0 ;;
    esac
  elif svc_pid > /dev/null; then
    echo running; return 0
  fi
  case "$(child_lock)" in free) ;; held) echo running; return 0 ;; *) echo unknown; return 0 ;; esac
  case "$(child_lock "$WARMF")" in free) ;; held) echo running; return 0 ;; *) echo unknown; return 0 ;; esac
  case "$rlk" in free) echo stopped ;; held) echo running ;; *) echo unknown ;; esac
}
running() { [ "$(svc_state)" = running ]; }
# kittrial-kmzx r4 A-R3-04: $1 is a live process (not gone, not a zombie).
pid_live() { [ -r "/proc/$1/stat" ] && [ "$(sed 's/.*) //' "/proc/$1/stat" 2>/dev/null | cut -d' ' -f1)" != Z ]; }
# The background child $1 of an unmanaged start runs the office service (svc_pid) and itself holds
# $RT/office-service.lock, read from /proc (helper holds), never tried: the service takes it without waiting and would
# refuse while orc.sh held it for a moment. 0 when it does, 1 when the child stopped first, 2 after CHILD_UP_SECONDS.
CHILD_UP_SECONDS=30
child_up() {
  cw=0
  while [ $cw -lt $((CHILD_UP_SECONDS * 5)) ]; do
    pid_live "$1" || return 1
    if svc_pid > /dev/null && helper holds "$1" "$RT/office-service.lock"; then return 0; fi
    sleep 0.2; cw=$((cw+1))
  done
  return 2
}
# kittrial-kmzx r4c A-R4-01: end the child $1 of this command: TERM, $2 seconds (5), KILL, and collect it, so it is gone
# when this returns. q2yk2: CSKILL says yes when the KILL was sent here (a status of 137 can be somebody else's KILL).
child_stop() {
  CSKILL=
  kill -TERM "$1" 2>/dev/null; ki=0
  while [ $ki -lt $((${2:-5} * 10)) ] && pid_live "$1"; do sleep 0.1; ki=$((ki+1)); done
  if pid_live "$1"; then kill -KILL "$1" 2>/dev/null && CSKILL=yes; fi
  wait "$1" 2>/dev/null
}
must_be_stopped() {
  ms=$(svc_state)
  [ "$ms" = stopped ] && return 0
  [ "$ms" = running ] && die "$1"
  die "cannot tell whether the service runs here (systemd did not answer, or a lock of the service cannot be looked at): $1"
}
# Stop the service; 0 only when it is then CONFIRMED stopped (O8). Without systemd, only a pid that svc_pid confirms is
# this service is ever signalled (r3 item 4); a service this script cannot name is not stopped here. r4c: a child whose
# start was killed is not the service yet: wait until it is (svc_pid names it) or is gone, about CHILD_UP_SECONDS.
# f3bu: first the warm-up child of a take-over that was killed, with systemd too (systemd does not know it).
stop_service() {
  warm_stop      # when it could not end the child, the child's lock is held and svc_state below does not say stopped
  if managed; then systemctl --user stop "$UNITNAME.service" || return 1
  else
    ci=0
    while ! sp=$(svc_pid) && [ "$(child_lock)" = held ] && [ $ci -lt $CHILD_UP_SECONDS ]; do sleep 1; ci=$((ci+1)); done
    # (never a bare return: in a trap, as the rollback of take-over is, bash gives it the status from before the trap)
    if [ -z "$sp" ]; then [ "$(svc_state)" = stopped ] && return 0; return 1; fi
    kill -TERM "$sp" 2>/dev/null
  fi
  si=0; while [ "$(svc_state)" = running ] && [ $si -lt 30 ]; do sleep 1; si=$((si+1)); done
  [ "$(svc_state)" = stopped ]
}
# kittrial-f3bu: end the warm-up child that a KILLed take-over left: wait until it can be named or is gone, TERM, wait
# until its lock is free, and KILL what still has its name. Each wait is about CHILD_UP_SECONDS. Only a pid that
# warm_pid confirms is ever signalled.
warm_stop() {
  wi=0
  while [ "$(child_lock "$WARMF")" = held ] && ! warm_pid > /dev/null && [ $wi -lt $CHILD_UP_SECONDS ]; do sleep 1; wi=$((wi+1)); done
  for wsig in TERM KILL; do
    [ "$(child_lock "$WARMF")" = held ] && wp=$(warm_pid) || return 0
    kill -$wsig "$wp" 2>/dev/null; wi=0
    while [ "$(child_lock "$WARMF")" = held ] && [ $wi -lt $CHILD_UP_SECONDS ]; do sleep 1; wi=$((wi+1)); done
  done
}
# The role marker: one line, ROLE EPOCH UTC. ROLE is primary, spare or fenced (a primary the other machine
# took over from). The epoch grows by one at every take-over. KMZX-01: never read through a link, and a marker
# that is there but cannot be read is an error, never "no role".
# kittrial-kmzx r3 item 1: read in the same open that refuses a link (O_NOFOLLOW), a regular file only.
# role_get: 0 with ROLE and EPOCH set, 1 with RGWHY saying why not.
role_get() {
  ROLE=none; EPOCH=0; RGWHY=
  rline=$(helper role-read "$ROLEF"); rrc=$?
  case $rrc in
    0) ;;
    3) return 0 ;;
    4) RGWHY="the role marker $ROLEF is a symbolic link or not a regular file: refused (it is never followed)"; return 1 ;;
    7) RGWHY="the role marker $ROLEF is larger than 64 KiB: refused (it is never read in part)"; return 1 ;;
    *) RGWHY="the role marker $ROLEF is not a readable file"; return 1 ;;
  esac
  set -f; set -- $rline; set +f
  ROLE=${1:-}; EPOCH=${2:-}
  case "$ROLE" in primary|spare|fenced|none) ;; *) RGWHY="the role marker $ROLEF is damaged"; return 1 ;; esac
  case "$EPOCH" in ''|*[!0-9]*) RGWHY="the role marker $ROLEF is damaged"; return 1 ;; esac
  return 0
}
role_read() { role_get || die "$RGWHY"; }
# $1 role, $2 epoch, $3 why. Only under the lock, and only while the marker still says what this command read under
# it (ROLE and EPOCH); written durably. 1 when it was not written (the caller decides: die, or roll back).
# kittrial-f3bu4: 2 when it is written, but its folder could not be synced: the role holds from now on, and may be lost
# at a power cut (said here). A caller that asks only for 0 takes that for a failure.
# kittrial-f3bu3: the marker decides: once it is written this is 0 (or 2), and a log line that failed is a warning.
role_write() {
  [ "${ORC_LOCK_HELD:-}" = "$LOCKF" ] || { say "the role marker is written only under $LOCKF"; return 1; }
  mkdir -p "$BASE" || return 1
  printf '%s %s %s\n' "$1" "$2" "$(date -u +%Y-%m-%dT%H:%M:%SZ)" | helper write "$ROLEF" replace "$ROLE:$EPOCH"
  case $? in 0) rwr=0 ;; 8) rwr=2 ;; *) return 1 ;; esac
  ROLE=$1; EPOCH=$2
  [ $rwr -eq 0 ] || say "WARNING: the role is $1 (epoch $2), but that is not confirmed on disk (see the line above): it may be lost at a power cut" >&2
  mkdir -p "$LOGS" && logline "role $1 epoch $2: $3" "$LOGS/role.log" \
    || say "WARNING: the role is $1 (epoch $2), but its line in $LOGS/role.log could not be written" >&2
  return $rwr
}
role_log() { mkdir -p "$LOGS"; logline "$*" "$LOGS/role.log"; }
# KMZX-03: the other machine's ssh name can never be read as an ssh option, and the remote path holds no quote.
peer_check() {
  case "$PEER" in
    -*|*[!A-Za-z0-9._@:-]*) say "PEER in orc.conf must be an ssh host name (letters, digits, dots, dashes, @ and colons, not beginning with a dash)"; return 1 ;;
  esac
  case "$PEER_ORC" in *\'*) say "PEER_ORC in orc.conf must not hold a quote"; return 1 ;; esac
  # kittrial-kmzx r3 SHOULD 9: an absolute path, so the remote shell never reads it as an option.
  case "$PEER_ORC" in /*) ;; *) say "PEER_ORC in orc.conf must be the absolute path of orc.sh on the other machine (beginning with /)"; return 1 ;; esac
  [ "$(printf '%s' "$PEER_ORC" | tr -d '[:cntrl:]')" = "$PEER_ORC" ] || { say "PEER_ORC in orc.conf must not hold a control character"; return 1; }
}
# Ask the other machine for its role. Sets PROLE PEPOCH PSVC. 0: a valid answer; 1: no answer (ssh could not
# reach it); 2: it answered, but not with a valid role line (O8: never trusted).
peer_ask() {
  PROLE=; PEPOCH=; PSVC=
  peer_check || die "the other machine is not named safely in orc.conf"
  pout=$(ssh -o BatchMode=yes -o ConnectTimeout=10 -- "$PEER" "sh '$PEER_ORC' role" 2>>"$LOGS/peer.err" < /dev/null 9>&-)
  prc=$?
  [ $prc -eq 255 ] && return 1
  [ $prc -eq 0 ] || return 2
  pout=$(printf '%s\n' "$pout" | tail -n 1)
  set -f; set -- $pout; set +f
  [ $# -eq 3 ] || return 2
  case "$1" in role=primary|role=spare|role=fenced|role=none) PROLE=${1#role=} ;; *) return 2 ;; esac
  case "$2" in epoch=*) PEPOCH=${2#epoch=} ;; *) return 2 ;; esac
  case "$PEPOCH" in ''|*[!0-9]*) return 2 ;; esac
  case "$3" in service=running|service=stopped|service=unknown) PSVC=${3#service=} ;; *) return 2 ;; esac
  return 0
}
# Fence the other machine at epoch $1. 0 only when its whole answer is exactly the one line
# "FENCED at epoch $1; service stopped (confirmed)" (O8; r3 item 4: no substring, no other line).
peer_fence() {
  fout=$(ssh -o BatchMode=yes -o ConnectTimeout=10 -- "$PEER" "sh '$PEER_ORC' fence $1" 2>>"$LOGS/peer.err" < /dev/null 9>&-) || { printf '%s\n' "$fout" >> "$LOGS/peer.err"; return 1; }
  printf '%s\n' "$fout" >> "$LOGS/peer.err"
  [ "$fout" = "FENCED at epoch $1; service stopped (confirmed)" ]
}
stamp_time() {
  # 20261222T120000Z -> hh:mm on this machine's clock
  date -d "$(echo "$1" | sed 's/^\(....\)\(..\)\(..\)T\(..\)\(..\)\(..\)Z$/\1-\2-\3 \4:\5:\6 UTC/')" +%H:%M 2>/dev/null || echo "$1"
}
# The path $1 if nothing is there, else $1-2, $1-3 ...: a name never replaces another (O2).
free_name() {
  fnn=1; fnc=$1
  while [ -e "$fnc" ] || [ -L "$fnc" ]; do fnn=$((fnn+1)); [ $fnn -gt 99 ] && return 1; fnc=$1-$fnn; done
  printf '%s\n' "$fnc"
}
# A folder of ours (O12): created 0700 when missing; refused when it is a link, not a folder, or not ours. r3 SHOULD 10:
# the chain from $BASE down is checked too ($BASE a real folder of this account; callers check each level in turn).
private_dir() {
  [ -d "$BASE" ] && [ ! -L "$BASE" ] && [ -O "$BASE" ] || return 1
  [ -L "$1" ] && return 1
  if [ ! -e "$1" ]; then mkdir "$1" || return 1; fi
  [ -d "$1" ] && [ ! -L "$1" ] && [ -O "$1" ] && chmod 700 "$1"
}

# kittrial-kmzx r2 items 8 and 10 (KMZX-02, O10, O11, O14): what a copy must be before anything reads it.
#   manifest  every line of the ROOT SHA256SUMS is "<sha256>  ./<plain relative path>"; the folder holds only files
#             and folders; the files listed are exactly the regular files present, less the root SHA256SUMS; and the
#             folders present are exactly the folders of the listed files plus those SHA256SUMS.dirs lists (r3 item 6:
#             an empty extra folder too)
#   records   backup-status.json and backup-copy-run.json pass the kit's own validators, both say complete for the
#             same projects, the run names this status record by its sha256, each sidecar is the one the run wrote,
#             the current web-state pair is there, as the backup recorded it, and (r3 item 7) each web-state file and
#             the status record have the sha256 ship recorded in orc-ship.json. Prints the project names.
# Only after "manifest" does sha256sum -c read the listed paths. r3 item 6: there is no partial ("subset") check: a
# copy is used only after it was copied into a private folder and checked there in full.
CHECK_PY='
import hashlib, json, os, re, stat, sys
kit, top = sys.argv[1], sys.argv[2]
modes = set(sys.argv[3:])
PAIR = ("http-state.json", "http-state.json.records.sqlite3")
def no(why):
    sys.stderr.write("orc: " + why + "\n")
    sys.exit(1)
def regular(rel):
    path = os.path.join(top, rel)
    try:
        st = os.lstat(path)
    except OSError:
        no("%s is missing" % rel)
    if not stat.S_ISREG(st.st_mode):
        no("%s is not a regular file" % rel)
    with open(path, "rb") as handle:
        return handle.read()
def sha(data):
    return hashlib.sha256(data).hexdigest()
try:
    if not stat.S_ISDIR(os.lstat(top).st_mode):
        no("%s is not a folder" % top)
except OSError:
    no("%s is missing" % top)
def plain_lines(rel_name, pattern):
    try:
        text = regular(rel_name).decode("utf-8")
    except UnicodeDecodeError:
        no("%s is not text" % rel_name)
    if not text.endswith("\n"):
        no("%s does not end with a line end" % rel_name)
    found = []
    for line in text[:-1].split("\n"):
        match = re.fullmatch(pattern, line)
        if not match:
            no("%s has a line that is not the checksum of a plain path: %r" % (rel_name, line[:80]))
        rel = match.group(match.lastindex)
        if any(part in ("", ".", "..") for part in rel[2:].split("/")):
            no("%s lists a path that is not a plain path inside the copy: %r" % (rel_name, rel[:80]))
        found.append(match.groups())
    return found
if "manifest" in modes:
    present, folders, odd = set(), set(), []
    for folder, dirs, files in os.walk(top):
        for name in dirs + files:
            path = os.path.join(folder, name)
            mode = os.lstat(path).st_mode
            rel = "./" + os.path.relpath(path, top)
            if stat.S_ISREG(mode):
                present.add(rel)
            elif stat.S_ISDIR(mode):
                folders.add(rel)
            else:
                odd.append(rel)
    if odd:
        no("it holds something that is not a file or a folder: %r" % odd[0][:80])
    listed = {}
    for digest, rel in plain_lines("SHA256SUMS", r"([0-9a-f]{64})  (\./[^\x00-\x1f\x7f\\]+)"):
        if rel in listed:
            no("SHA256SUMS lists %r twice" % rel[:80])
        listed[rel] = digest
    want = present - {"./SHA256SUMS"}
    if set(listed) != want:
        no("the files present are not the files SHA256SUMS lists (present, not listed: %s; listed, not present: %s)"
           % (sorted(want - set(listed))[:3], sorted(set(listed) - want)[:3]))
    expected = set()
    for rel in listed:
        parts = rel[2:].split("/")
        for end in range(1, len(parts)):
            expected.add("./" + "/".join(parts[:end]))
    if "./SHA256SUMS.dirs" in listed:
        expected |= {found[0] for found in plain_lines("SHA256SUMS.dirs", r"(\./[^\x00-\x1f\x7f\\]+)")}
    if folders != expected:
        no("the folders present are not the folders the copy lists (present, not listed: %s; listed, not present: %s)"
           % (sorted(folders - expected)[:3], sorted(expected - folders)[:3]))
if "records" in modes:
    sys.path.insert(0, kit)
    import admin
    status_raw = regular("backup-status.json")
    try:
        status = json.loads(status_raw.decode("utf-8"))
        admin.validate_backup_status(status)
    except Exception as error:
        no("backup-status.json is not a valid completeness record (%s)" % str(error)[:160])
    entries = status["projects"]
    if status.get("status") != "complete" or status.get("scope") != "all" \
            or any(entry.get("status") != "complete" for entry in entries):
        no("backup-status.json does not record a complete backup of every project")
    names = [entry["name"] for entry in entries]
    for name in names:
        if not re.fullmatch(r"[a-z][a-z0-9]{1,23}", name):
            no("backup-status.json names a project %r that is not a project name" % name[:40])
    http = status.get("http_state")
    if not isinstance(http, dict) or http.get("status") != "complete":
        no("backup-status.json records no current web state (the http-state pair): a copy without it is not complete")
    recorded = {item.get("name"): item.get("bytes") for item in http.get("files") or () if isinstance(item, dict)}
    if set(recorded) != set(PAIR):
        no("the web state the backup recorded is not the pair %s" % " and ".join(PAIR))
    try:
        run = json.loads(regular("backup-copy-run.json").decode("utf-8"))
        admin.validate_backup_copy_run(run)
    except Exception as error:
        no("backup-copy-run.json is not a valid copy-run record (%s)" % str(error)[:160])
    if run.get("status") != "complete" or run.get("skipped"):
        no("backup-copy-run.json does not say complete")
    if (run.get("full_record") or {}).get("sha256") != sha(status_raw):
        no("backup-copy-run.json names another completeness record than this backup-status.json")
    copied = [item["name"] for item in run["copied"]]
    if sorted(copied) != sorted(names):
        no("the projects the copy run copied (%s) are not the projects the backup completed (%s)"
           % (" ".join(sorted(copied)), " ".join(sorted(names))))
    for item in run["copied"]:
        name = item["name"]
        try:
            folder = stat.S_ISDIR(os.lstat(os.path.join(top, name)).st_mode)
        except OSError:
            folder = False
        if not folder:
            no("the native backup folder of %s is missing" % name)
        if item["generation"]["coordination_sha256"] != sha(regular(name + ".coordination.json")):
            no("the coordination sidecar of %s is not the one the copy run wrote" % name)
    copied_http = run.get("http_state")
    if not isinstance(copied_http, list):
        no("backup-copy-run.json does not say which web-state files it copied")
    copied_http = {item.get("name"): item.get("bytes") for item in copied_http if isinstance(item, dict)}
    if copied_http != recorded:
        no("the web-state files the copy run copied are not the ones this backup wrote (a leftover file?)")
    for name in PAIR:
        if len(regular(name)) != recorded[name]:
            no("%s is not the file this backup wrote (its size differs)" % name)
    # kittrial-kmzx r3 item 7: ship measured the pair and the status record right after its own backup and found them
    # unchanged after the copy; the copy must hold exactly those bytes.
    try:
        shipped = json.loads(regular("orc-ship.json").decode("utf-8"))
    except ValueError:
        no("orc-ship.json is not the record ship writes")
    web = shipped.get("web_state") if isinstance(shipped, dict) else None
    if not isinstance(web, dict) or set(web) != set(PAIR) or shipped.get("schema_version") != 1:
        no("orc-ship.json is not the record ship writes")
    for name in PAIR:
        data = regular(name)
        entry = web[name]
        if not isinstance(entry, dict) or entry.get("sha256") != sha(data) or entry.get("bytes") != len(data):
            no("%s is not the file ship recorded for this backup (its sha256 differs)" % name)
    if shipped.get("backup_status_sha256") != sha(status_raw):
        no("orc-ship.json names another completeness record than this backup-status.json")
    print("\n".join(names))
'
check_copy() { "$PY" -I -c "$CHECK_PY" "$KIT" "$@"; }
# A copy that still checks out: a real folder, its manifest and records (check_copy), then its checksums.
copy_good() {
  [ -d "$1" ] && [ ! -L "$1" ] || return 1
  check_copy "$1" manifest records > /dev/null 2>&1 || return 1
  (cd "$1" && sha256sum -c --quiet --strict SHA256SUMS) > /dev/null 2>&1 || return 1
}
# The office settings JSON (KMZX-05: written by json.dumps, never by printf). $1 mode, $2 runtime, $3 port.
CONFIG_PY='
import json, sys
mode, address, port, rt, base, own, idle, hours = sys.argv[1:9]
config = {"schema_version": 1}
if own == "on":
    config["approval_by_another_party"] = True
if idle:
    config["session_idle_minutes"] = int(idle)
    config["session_absolute_hours"] = int(hours)
state = rt + "/http-state.json"
if mode == "tunnel":
    config.update(http_host="127.0.0.1", http_state=state, trusted_proxies=["127.0.0.1"],
                  public_url="http://localhost:%s" % port)
elif mode == "https":
    config.update(http_host="0.0.0.0", cert=base + "/cert.pem", key=base + "/key.pem", http_state=state,
                  public_url="https://%s:%s" % (address, port))
else:
    config.update(http_host="0.0.0.0", allow_plaintext_on_network=True, http_state=state,
                  public_url="http://%s:%s" % (address, port))
print(json.dumps(config, separators=(",", ":")))
'
number() { case "$2" in ''|*[!0-9]*) die "$1 in orc.conf must be a whole number" ;; esac; }
# A freshly prepared runtime: start its service once, wait until it answers, stop it. restore-new refuses a
# runtime whose database was never started ("Start the office service once, stop it"). $1 root, $2 port,
# $3 config file (written here, local only, removed after), $4 log folder.
# kittrial-kmzx r3 item 3: the warm-up child (WPID) and its settings file (WCFG) belong to every cleanup handler, so an
# interrupt at any point stops the child and removes the file (warm_end).
# kittrial-f3bu: WPID says "starting" from before the child exists until its pid is known, so warm_end finds it through
# $! in between. On $RT (a take-over, never a drill) the child holds $WARMF from before it exists (descriptor 8, closed
# here at once), and every child writes its own pid to $4/warm-up.pid before it does anything else, or ends.
warm_up() {
  number PORT "$2"
  WCFG=$3
  "$PY" -I -c "$CONFIG_PY" tunnel "" "$2" "$1" "$BASE" off "" "" > "$3" || return 1
  mkdir -p "$4" && rm -f "$4/warm-up.pid" || return 1
  if [ "$1" = "$RT" ]; then
    # (tried in a subshell first: a failed exec would end the shell, and with it the rollback)
    ( : >> "$WARMF" ) 2>/dev/null || { say "cannot open $WARMF"; return 1; }
    exec 8>>"$WARMF"
    flock -w 5 8 || { say "a warm-up child of an earlier take-over holds $WARMF"; return 1; }
  fi
  WPID=starting
  sh -c 'echo "$$" > "$1" || exit 1; shift; exec "$@"' sh "$4/warm-up.pid" \
    nohup "$PY" "$KIT/office_service.py" run --root "$1" --logs "$4" --config "$3" --port "$2" --stop-seconds 5 > "$4/warm-up.out" 2>&1 9>&- &
  WPID=$!; wok=no; wi=0
  exec 8>&-
  while [ $wi -lt 30 ]; do
    sleep 2; wi=$((wi+1))
    kill -0 "$WPID" 2>/dev/null || break
    case "$("$PY" "$KIT/office_service.py" health --root "$1" --port "$2" 2>&1)" in *db=up*web=up*) wok=yes; break ;; esac
  done
  warm_end || return 1
  [ "$wok" = yes ]
}
# Stop the warm-up child and remove its settings file; 1 (said) when the child is still there or the file stays.
# f3bu: this command's own copy of the lock first (else the rollback takes itself for the child); and a bounded wait, as
# a TERM that reaches the child in the moment after the fork can be lost.
warm_end() {
  wer=0
  exec 8>&-
  [ "${WPID:-}" != starting ] || WPID=$!
  if [ -n "${WPID:-}" ]; then
    child_stop "$WPID" 30
    if kill -0 "$WPID" 2>/dev/null; then say "WARNING: the warm-up service (pid $WPID) did not stop"; wer=1; fi
    WPID=
  fi
  if [ -n "${WCFG:-}" ]; then
    rm -f "$WCFG"
    if [ -e "$WCFG" ]; then say "WARNING: could not remove $WCFG"; wer=1; fi
    WCFG=
  fi
  return $wer
}
# kittrial-rzpl: the admin.py command as it is printed for a person to type: every path as one shell word.
admin_cmd() { printf '%s %s --root %s' "$(shq "$PY")" "$(shq "$KIT/admin.py")" "$(shq "$RT")"; }
need_install() { [ -x "$PY" ] || die "not installed yet: run  sh orc.sh setup"; }
# kittrial-rzpl: INDEPENDENT_APPROVAL in orc.conf. on switches the host rule independent_approval on in the data folder
# (deployment.private.json, through admin.py installation-rule: the lock and the audit entry); off or no line changes
# nothing, and never switches off what an operator switched on. Any other word is refused.
approval_word() {
  case "${INDEPENDENT_APPROVAL:-off}" in
    off) ;;
    on) grep -q installation-rule "$KIT/admin.py" 2>/dev/null || die "INDEPENDENT_APPROVAL=on in orc.conf needs a later release than the one installed; set it to off, or upgrade" ;;
    *) die "INDEPENDENT_APPROVAL in orc.conf must be on or off" ;;
  esac
}
# $1: the command that asks, recorded in the audit with the unix user. Dies when the rule cannot be switched on.
approval_apply() {
  approval_word
  [ "${INDEPENDENT_APPROVAL:-off}" = on ] || return 0
  "$PY" "$KIT/admin.py" --root "$RT" installation-rule on --rule independent_approval --by "$1" > /dev/null \
    || die "INDEPENDENT_APPROVAL=on in orc.conf, but the rule could not be switched on in $RT (see the line above)"
}
# The process id of the running service, checked to be this one; nothing when it cannot be told.
running_pid() {
  if ! managed; then svc_pid; return; fi
  mpid=$(systemctl --user show -p MainPID --value "$UNITNAME.service" 2>/dev/null)
  case "$mpid" in ''|0|*[!0-9]*) return 1 ;; esac
  helper argv "$mpid" "$KIT/office_service.py" run --root "$RT" --logs "$LOGS" --config "$CFG" --port any --stop-seconds 5 && echo "$mpid"
}
# Which approval rule is on, from the settings file of the service and the data folder, not from orc.conf. The service
# reads the settings file once, at its start, and the data folder when a request uses the rule: so a settings file that
# was changed after the start says nothing about the running service, and status says so. It says "changed" only when it
# knows both times and the file's is the later one; within one second it cannot tell. $1: the state of the service.
approval_status() {
  spid=; [ "$1" = stopped ] || spid=$(running_pid 2>/dev/null)
  own=$("$PY" -I -c 'import json, os, stat, sys, time
path, state, pid = sys.argv[1:]
rule, what, changed, started = "unknown", "unread", None, None
try:
    # Looked at before it is opened: a pipe in its place would be waited for.
    info = os.stat(path)
    changed = info.st_ctime
    if not stat.S_ISREG(info.st_mode):
        changed, what = None, "special"
    else:
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NONBLOCK), "rb") as handle:
            changed = os.fstat(handle.fileno()).st_ctime
            text = handle.read()
        # As UTF-8 only, as the service reads it: no rule out of a file that the service refuses.
        rule = "on" if json.loads(text.decode("utf-8")).get("approval_by_another_party") is True else "off"
        what = "ok"
except FileNotFoundError:
    changed, what = None, "missing"
except (ValueError, AttributeError, RecursionError):
    what = "damaged"
except OSError:
    pass
try:
    with open("/proc/%d/stat" % int(pid)) as handle:
        ticks = int(handle.read().rpartition(")")[2].split()[19])
    started = time.time() - time.clock_gettime(time.CLOCK_BOOTTIME) + ticks / os.sysconf("SC_CLK_TCK")
except (OSError, ValueError, IndexError):
    pass
if state == "stopped":
    since = "stopped"
elif changed is None or started is None or int(changed) == int(started):
    since = "unknown"
else:
    since = "changed" if changed > started else "same"
print(rule, since, what)' "$CFG" "$1" "$spid" 2>/dev/null)
  what=${own##* }; since=${own#* }; since=${since%% *}; own=${own%% *}
  if grep -q installation-rule "$KIT/admin.py" 2>/dev/null; then
    ind=$("$PY" "$KIT/admin.py" --root "$RT" installation-rule status --rule independent_approval 2>/dev/null | "$PY" -I -c 'import json,sys
try: print("on" if json.load(sys.stdin).get("on") is True else "off")
except ValueError: print("unknown")' 2>/dev/null)
  else
    ind="unknown (this release cannot say)"
  fi
  keeps="a running service keeps the OWN_PARTY_RULE it was started with until it is started again (sh orc.sh stop, then  sh orc.sh start)"
  # What is wrong with the settings file, when something is.
  case "$what" in
    ok|'') what= ;;
    missing) what="the settings file $CFG is missing" ;;
    special) what="the settings file $CFG is no regular file" ;;
    damaged) what="the settings file $CFG is damaged (it is no JSON object)" ;;
    *) what="the settings file $CFG cannot be read" ;;
  esac
  case "$since${what:+ but}" in
    same) say "approval rules: OWN_PARTY_RULE $own, INDEPENDENT_APPROVAL ${ind:-unknown} (what the service runs with)" ;;
    stopped) say "approval rules: OWN_PARTY_RULE $own, INDEPENDENT_APPROVAL ${ind:-unknown} (in the settings file and the data folder; the service is not running)" ;;
    'stopped but') say "approval rules: OWN_PARTY_RULE unknown, INDEPENDENT_APPROVAL ${ind:-unknown} (the service is not running): $what" ;;
    *)
      say "approval rules: OWN_PARTY_RULE ${own:-unknown} in the settings file, INDEPENDENT_APPROVAL ${ind:-unknown}"
      if [ "$since" = changed ]; then say "${what:+$what, and }the settings file was changed after the service was started: $keeps"
      elif [ -n "$what" ]; then say "$what: $keeps"
      else say "it cannot be told when the service was started, before or after the last change of the settings file, so not whether it runs with that file: $keeps"; fi ;;
  esac
  if [ "${ind%% *}" = on ] && [ "${INDEPENDENT_APPROVAL:-off}" != on ]; then
    say "INDEPENDENT_APPROVAL is on in the data folder although orc.conf does not say on: orc.sh never switches it off; an operator does, with  $(admin_cmd) coordinator-rules off --rule independent_approval --actor NAME"
  fi
}
# kittrial-rzpl: bd as setup leaves it, started as a person would, within BD_SECONDS and without orc.lock. Dies when it
# cannot start, or gives no answer: KILLed at the limit (124, with --foreground), a timeout that could not run it (125), or
# ended by a signal that says nothing about bd (128 and its number, up to 192). A bd that ends by itself with a number
# from 129 to 192 cannot be told from one that a signal ended here; prepare has tried it just before, and can tell. Not
# said here: that nothing was replaced, since prepare may have done it just before.
BD_SECONDS=60
bd_starts() {
  timeout --foreground -s KILL "$BD_SECONDS" "$RT/bin/bd" --version >/dev/null 2>&1 9>&-
  case $? in
    0) ;;
    126|127|132|134|135|136|139|159) die "the bd program in $RT/bin does not start on this machine" ;;
    124|125|129|1[3-8]?|19[0-2]) die "bd did not answer ($RT/bin/bd, tried for at most $BD_SECONDS seconds): run  sh orc.sh setup  again when the machine is less busy" ;;
    *) die "the bd program in $RT/bin does not start on this machine" ;;
  esac
}
# A program that setup called has failed, and has said why itself: setup ends without a sentence of its own. Only one that a
# signal ended could not say it. $1: its exit code, $2: what it did.
setup_ends() {
  [ "$1" -le 128 ] || die "$2 was ended by a signal: run  sh orc.sh setup  again"
  exit 1
}
hc() { [ -f "$CFG" ] || die "no settings file yet: run  sh orc.sh setup"; if [ "$MODE" = tunnel ]; then "$@"; else "$@" --config "$CFG"; fi; }
release_file() {
  n=$(ls "$HERE"/orchestra-office-*.tar.gz 2>/dev/null | wc -l)
  [ "$n" -ge 1 ] || die "no orchestra-office-*.tar.gz beside this script"
  # Several files: take the one whose name ends in the latest release stamp (the part after the last dash).
  REL=$(ls "$HERE"/orchestra-office-*.tar.gz | awk -F- '{print $NF " " $0}' | sort | tail -1 | cut -d' ' -f2-)
  [ "$n" -gt 1 ] && say "several release files here; using the latest: $(basename "$REL")"
  [ -f "$REL.sha256" ] || die "missing $REL.sha256"
  SHA=$(cut -c1-64 "$REL.sha256")
}
write_config() {
  case "$MODE" in tunnel|https|http) ;; *) die "MODE in orc.conf must be tunnel, https or http" ;; esac
  if [ "$MODE" != tunnel ] && ! grep -q allow_plaintext_on_network "$KIT/office_service.py" 2>/dev/null; then
    die "this release only supports MODE=tunnel; set MODE=tunnel in orc.conf (https and http need a later release)"
  fi
  number PORT "$PORT"
  [ -d "$CFG" ] && die "$CFG is a folder, or a link to one, and the settings file belongs there: refused. Remove it by hand and run this again"
  # A link is replaced below and never opened; anything else but a file would be waited for, or read as something else.
  [ -L "$CFG" ] || [ ! -e "$CFG" ] || [ -f "$CFG" ] || die "$CFG is no regular file (a pipe, a socket or a device), and the settings file belongs there: refused. Remove it by hand and run this again"
  if [ "$MODE" != tunnel ]; then
    case "$ADDRESS" in ''|*[!A-Za-z0-9.:-]*) die "ADDRESS in orc.conf must be a host name or an address (letters, digits, dots, dashes and colons only)" ;; esac
  fi
  if [ "$MODE" = https ] && [ ! -f "$BASE/cert.pem" ]; then
    command -v openssl >/dev/null || die "MODE=https needs openssl on this machine; use MODE=tunnel or MODE=http in orc.conf"
    case "$ADDRESS" in *[!0-9.]*) SAN="DNS:$ADDRESS" ;; *) SAN="IP:$ADDRESS" ;; esac
    printf '[req]\ndistinguished_name=dn\nx509_extensions=v3\nprompt=no\n[dn]\nCN=orchestra-office\n[v3]\nsubjectAltName=%s\n' "$SAN" > "$BASE/cert.cnf"
    openssl req -x509 -newkey rsa:2048 -nodes -days 730 -keyout "$BASE/key.pem" -out "$BASE/cert.pem" -config "$BASE/cert.cnf" 2>/dev/null \
      || die "openssl could not make the certificate"
    chmod 600 "$BASE/key.pem"
  fi
  case "${OWN_PARTY_RULE:-off}" in
    off) ;;
    on) grep -q approval_by_another_party "$KIT/office_service.py" 2>/dev/null || die "OWN_PARTY_RULE=on in orc.conf needs a later release than the one installed; set it to off, or upgrade" ;;
    *) die "OWN_PARTY_RULE in orc.conf must be on or off" ;;
  esac
  # Web sign-in limits (2026-10-20). An orc.conf written before these lines gets the same defaults: 8 hours
  # without activity, 12 hours at most. A release without the settings (before 1017g) is left as it was.
  SI=; SH=
  if grep -q session_idle_minutes "$KIT/office_service.py" 2>/dev/null; then
    SI=${SESSION_IDLE_MINUTES:-480}; SH=${SESSION_HOURS:-12}
    case "$SI" in ''|*[!0-9]*) die "SESSION_IDLE_MINUTES in orc.conf must be a whole number of minutes" ;; esac
    case "$SH" in ''|*[!0-9]*) die "SESSION_HOURS in orc.conf must be a whole number of hours" ;; esac
  fi
  # What stands at the temporary name goes first: nothing is written through a link.
  rm -f "$CFG.new" 2>/dev/null || die "$CFG.new cannot be removed, and the new settings are written there first: remove it by hand and run this again"
  "$PY" -I -c "$CONFIG_PY" "$MODE" "$ADDRESS" "$PORT" "$RT" "$BASE" "${OWN_PARTY_RULE:-off}" "$SI" "$SH" > "$CFG.new" \
    && chmod 600 "$CFG.new" || { rm -f "$CFG.new" 2>/dev/null; die "could not write $CFG"; }
  # kittrial-rzpl: the same settings are not written again: status compares the time of their last change with the start.
  # mv -f: without it mv asks at a terminal before it replaces a file of mode 400, and ends with 0 when the answer is no.
  # -T: without it mv looks where a link leads, and fails on one that names itself.
  if [ ! -L "$CFG" ] && cmp -s "$CFG.new" "$CFG" && [ "$(stat -c %a "$CFG" 2>/dev/null)" = 600 ]; then
    rm -f "$CFG.new" 2>/dev/null || say "WARNING: $CFG.new cannot be removed: remove it by hand ($CFG is as it should be)"
  else mv -fT "$CFG.new" "$CFG" || { rm -f "$CFG.new" 2>/dev/null; die "could not write $CFG"; }; fi
}
address_line() {
  case "$MODE" in
    tunnel) say "open http://localhost:$PORT  after:  ssh -L $PORT:127.0.0.1:$PORT $(hostname)" ;;
    https) say "open https://$ADDRESS:$PORT  (the browser warns once about the certificate)" ;;
    http) say "open http://$ADDRESS:$PORT  (plain HTTP: passwords cross the network unencrypted)" ;;
  esac
}
# One word of a systemd command line, as the kit's admin.py systemd_quote spells it (KMZX-03/O14): quoted when it
# holds a space or a %, % doubled; refused when it holds a $, a quote, a backslash or a control character.
sdq() {
  case "$1" in *'$'*|*'"'*|*"'"*|*'\'*) return 1 ;; esac
  [ "$(printf '%s' "$1" | tr -d '[:cntrl:]')" = "$1" ] || return 1
  case "$1" in
    '') printf '""' ;;
    *' '*|*%*) printf '"%s"' "$(printf '%s' "$1" | sed 's/%/%%/g')" ;;
    *) printf '%s' "$1" ;;
  esac
}
sdtext() { printf '%s' "$1" | tr '[:cntrl:]' ' ' | sed 's/%/%%/g'; }
unit_pre() { qs=$(sdq "$SELF") || return 1; printf 'ExecStartPre=/bin/sh %s gate' "$qs"; }
unit_write() {
  upre=$(unit_pre) && upy=$(sdq "$PY") && ukit=$(sdq "$KIT/office_service.py") && urt=$(sdq "$RT") \
    && ulogs=$(sdq "$LOGS") && ucfg=$(sdq "$CFG") && upath=$(sdq "PATH=$PATH") \
    || die "a path here cannot be written into a systemd unit (it holds a quote, a dollar, a backslash or a control character)"
  number PORT "$PORT"
  mkdir -p "$UNITDIR" || die "cannot create $UNITDIR"
  {
    echo "# Written by orc.sh service on. Orchestra office service for $(sdtext "$BASE")"
    echo "[Unit]"
    echo "Description=Orchestra office service ($(sdtext "$BASE"), port $PORT)"
    echo "After=network.target"
    echo
    echo "[Service]"
    echo "Type=simple"
    echo "Environment=$upath"
    echo "$upre"
    echo "ExecStart=$upy $ukit run --root $urt --logs $ulogs --config $ucfg --port $PORT --stop-seconds 5"
    echo "KillMode=mixed"
    echo "TimeoutStopSec=30"
    echo "Restart=on-failure"
    echo "RestartSec=5"
    echo "UMask=0077"
    echo
    echo "[Install]"
    echo "WantedBy=default.target"
  } > "$UNIT.new" && mv "$UNIT.new" "$UNIT"
}
# What systemd LOADED runs (O6; r3 item 5): exactly one ExecStartPre, exactly  /bin/sh SELF gate, and exactly one
# ExecStart, exactly the office service of this installation, neither with its failure ignored; and nothing changed
# on disk since (the unit and its drop-ins).
unit_loaded_ok() {
  ulp=$(systemctl --user show -p ExecStartPre --value "$UNITNAME.service" 2>/dev/null) || return 1
  uls=$(systemctl --user show -p ExecStart --value "$UNITNAME.service" 2>/dev/null) || return 1
  { printf '%s\n' "$ulp" | sed 's/^/ExecStartPre=/'; printf '%s\n' "$uls" | sed 's/^/ExecStart=/'; } \
    | helper unit-check "$SELF" "$PY" "$KIT" "$RT" "$LOGS" "$CFG" "$PORT" || return 1
  [ "$(systemctl --user show -p NeedDaemonReload --value "$UNITNAME.service" 2>/dev/null)" = no ]
}
# kittrial-kmzx r2 item 3 (O6): an installed unit that predates the role gate (or differs from it) is rewritten,
# reloaded and verified as loaded before this machine takes part in the pair. Safe while the service runs: the
# gate counts from the next start.
unit_ensure() {
  managed || return 0
  uexp=$(unit_pre) || die "the path of this script cannot be written into a systemd unit"
  if grep -qxF "$uexp" "$UNIT" && unit_loaded_ok; then return 0; fi
  unit_write || die "could not rewrite $UNIT"
  systemctl --user daemon-reload || die "systemd did not reload $UNIT: the unit systemd runs may still start this machine without the role gate. Fix that before this machine takes part in the pair"
  unit_loaded_ok || die "systemd does not run the role gate from $UNIT after a reload: refused until it does"
  say "the unit $UNIT did not run the role gate (or differed from it): rewritten, reloaded, and verified as loaded"
}
# The unit, written, loaded, enabled and verified; 1 when systemd user services cannot be used here.
service_install() {
  systemctl --user show-environment >/dev/null 2>&1 || return 1
  [ "$(loginctl show-user "$(id -un)" -p Linger 2>/dev/null | cut -d= -f2)" = yes ] || return 1
  unit_write || return 1
  systemctl --user daemon-reload || return 1
  systemctl --user enable "$UNITNAME.service" >/dev/null 2>&1 || return 1
  unit_loaded_ok
}
# kittrial-kmzx r2 item 6 (O3): the timers follow the role. "timer on" records that this machine uses them;
# from then on a primary runs ship and a spare or fenced machine runs the drill, whatever changed the role.
timer_names() {
  case "$1" in
    ship) TNAME=$UNITNAME-ship; TCAL='OnCalendar=*-*-* 07..19:00:00 America/Toronto
OnCalendar=*-*-* 19:30:00 America/Toronto' ;;
    drill) TNAME=$UNITNAME-drill; TCAL='OnCalendar=Sun *-*-* 03:00:00 America/Toronto' ;;
  esac
}
# kittrial-kmzx r3 item 3: 1 (said) on any failure, never an exit: a timer failure after a role change is reported
# and does not undo the role change.
timer_enable() {
  timer_names "$1"; TWHAT=$1
  tself=$(sdq "$SELF") && tpath=$(sdq "PATH=$PATH") || { say "a path here cannot be written into a systemd unit"; return 1; }
  mkdir -p "$UNITDIR" || { say "cannot create $UNITDIR"; return 1; }
  {
    echo "# Written by orc.sh timer on. Orchestra office $TWHAT for $(sdtext "$BASE")"
    echo "[Unit]"
    echo "Description=Orchestra office $TWHAT ($(sdtext "$BASE"))"
    echo
    echo "[Service]"
    echo "Type=oneshot"
    echo "Environment=$tpath"
    echo "ExecStart=/bin/sh $tself $TWHAT"
  } | helper write "$UNITDIR/$TNAME.service" replace || { say "could not write $UNITDIR/$TNAME.service"; return 1; }
  {
    echo "# Written by orc.sh timer on. Times are Toronto time, whatever this machine's clock zone."
    echo "[Unit]"
    echo "Description=Orchestra office $TWHAT timer ($(sdtext "$BASE"))"
    echo
    echo "[Timer]"
    echo "$TCAL"
    echo "Persistent=false"
    echo
    echo "[Install]"
    echo "WantedBy=timers.target"
  } | helper write "$UNITDIR/$TNAME.timer" replace || { say "could not write $UNITDIR/$TNAME.timer"; return 1; }
  rm -f "$UNITDIR/$TNAME.timer.off"
  systemctl --user daemon-reload || { say "systemd did not accept $UNITDIR/$TNAME.timer"; return 1; }
  systemctl --user enable --now "$TNAME.timer" || { say "could not enable $TNAME.timer"; return 1; }
  if [ "$TWHAT" = ship ]; then
    # The kit does not read  sh orc.sh ship  as a backup schedule; record it, so project setup reads done.
    OP=$("$PY" "$KIT/admin.py" --root "$RT" operators list 2>/dev/null | "$PY" -c 'import sys,json; o=json.load(sys.stdin).get("operators") or []; print(o[0] if o else "")' 2>/dev/null)
    if [ -n "$OP" ]; then
      "$PY" "$KIT/admin.py" --root "$RT" backup-schedule --note "orc.sh ship: backup --all hourly 07:00-19:00 and 19:30 Toronto, copied to the spare" --actor "$OP" > /dev/null 2>&1 \
        || say "WARNING: could not record the schedule note (admin.py backup-schedule); the timer still runs"
    else
      say "no operator yet: once there is one, run  sh orc.sh timer on  again to record the schedule note"
    fi
  fi
  say "TIMER ON: $TNAME.timer"
}
timer_disable() {
  timer_names "$1"
  if [ ! -f "$UNITDIR/$TNAME.timer" ]; then
    # r3 item 3: no unit file of ours, but systemd may still have the timer enabled (a crash between the steps).
    if [ "$(systemctl --user is-enabled "$TNAME.timer" 2>/dev/null)" = enabled ]; then
      systemctl --user disable --now "$TNAME.timer" >/dev/null 2>&1 || { say "systemd could not disable $TNAME.timer"; return 1; }
    fi
    return 0
  fi
  systemctl --user disable --now "$TNAME.timer" >/dev/null 2>&1 || { say "systemd could not disable $TNAME.timer: it is still on"; return 1; }
  mv "$UNITDIR/$TNAME.timer" "$UNITDIR/$TNAME.timer.off" || { say "could not rename $TNAME.timer"; return 1; }
  systemctl --user daemon-reload || { say "$TNAME.timer is disabled and kept as $TNAME.timer.off, but systemd did not reload: run  systemctl --user daemon-reload"; return 1; }
  say "TIMER OFF: $TNAME.timer (kept as $TNAME.timer.off)"
}
# Whether this machine uses the timers: $TIMERS says on or off; without it (r3 item 3: an installation from before
# timer on  recorded itself), an enabled timer file of ours says on.
timers_on() {
  case "$(cat "$TIMERS" 2>/dev/null)" in on) return 0 ;; off) return 1 ;; esac
  [ -f "$UNITDIR/$UNITNAME-ship.timer" ] || [ -f "$UNITDIR/$UNITNAME-drill.timer" ]
}
timers_set() {
  timers_on || return 0
  case "$1" in
    primary) timer_disable drill && timer_enable ship ;;
    spare|fenced) timer_disable ship && timer_enable drill ;;
  esac
}
TIMERS_WARN="WARNING: the timers could not be set for the new role (see the line above); the role change stands. Once systemd takes them:  sh orc.sh timer on"
# kittrial-kmzx r3 item 3: this machine fences itself at epoch $1 ($2: why). The marker first (no start passes the
# gate from here on), then the writer stopped and CONFIRMED stopped, and only then the timers. 0 when the stop is
# confirmed; 1 when the service may still run.
self_fence() {
  role_write fenced "$1" "$2"
  case $? in 0|2) ;; *) die "could not write the role marker $ROLEF (it still says $ROLE $EPOCH): stop the service by hand" ;; esac
  # Run by systemd as the unit's ExecStartPre: the service command has not run, and this gate's refusal keeps it so.
  if [ -n "${INVOCATION_ID:-}" ] && managed && [ "$(systemctl --user is-active "$UNITNAME.service" 2>/dev/null)" = activating ]; then :
  elif [ "$(svc_state)" != stopped ]; then stop_service || return 1
  fi
  timers_set fenced >&2 || say "$TIMERS_WARN" >&2
  return 0
}
# kittrial-kmzx r2 item 2 (O2): a take-over keeps a record (the journal) from its first change to its end. While
# it is there and that take-over is not running, nothing starts here until  sh orc.sh recover  put things back.
journal_blocks() {
  [ -e "$JOURNAL" ] || [ -L "$JOURNAL" ] || return 1
  jp=$(sed -n 's/^J_PID=//p' "$JOURNAL" 2>/dev/null)
  case "$jp" in ''|*[!0-9]*) return 0 ;; esac
  [ -r "/proc/$jp/cmdline" ] && tr '\0' ' ' < "/proc/$jp/cmdline" | grep -q -- "$ME take-over" && return 1
  return 0
}
# kittrial-kmzx r3 item 2: the journal is one complete record, written durably (temporary file, fsync, rename, fsync of
# the folder) before the first path change, and read back by recover as data, never as shell. Its fields: this pid, the
# step (begin, restoring, fencing, switching, started), the role and epoch before, the new epoch, the highest epoch this
# take-over may have reached (the new one from the moment it tries the fence), its time stamp, the copy, the name and
# identity (device:inode) of the runtime set aside, and the identity of the runtime it prepared.
journal_text() {
  printf 'J_PID=%s\nJ_STEP=%s\nJ_ROLE0=%s\nJ_EPOCH0=%s\nJ_NEW=%s\nJ_HIGH=%s\nJ_NOW=%s\nJ_COPY=%s\nJ_ASIDE=%s\nJ_ASIDE_ID=%s\nJ_RTID=%s\n' \
    "$$" "$1" "$ROLE0" "$EPOCH0" "$NEW" "$HIGH" "$NOW" "$C" "$ASIDE" "$ASIDE_ID" "$RTID"
}
journal_create() { journal_text "$1" | helper write "$JOURNAL" create; }
journal_write() { journal_text "$1" | helper write "$JOURNAL" replace; }
# Put the spare back as it was: the service stopped and CONFIRMED stopped, the restored runtime set aside under a
# free name, the spare's own runtime back (r3: only the folder with the identity the journal recorded, by renames that
# replace and nest nothing). Used by take-over and by recover.
put_back() {
  KEPT=
  if [ "$(svc_state)" != stopped ]; then stop_service || return 1; fi
  [ "$(svc_state)" = stopped ] || return 1
  if [ -n "$ASIDE" ]; then
    if [ -e "$ASIDE" ] || [ -L "$ASIDE" ]; then
      if [ "$(helper id "$ASIDE")" != "$ASIDE_ID" ]; then
        say "$ASIDE is not the runtime this take-over set aside (another folder has its name): nothing was moved"; return 1
      fi
      if [ -e "$RT" ] || [ -L "$RT" ]; then
        KEPT=$(free_name "$BASE/runtime.next.failed-$NOW") && mvnr "$RT" "$KEPT" || return 1
      fi
      mvnr "$ASIDE" "$RT" || return 1
    elif [ "$(helper id "$RT" 2>/dev/null)" != "$ASIDE_ID" ]; then
      say "neither $ASIDE nor $RT is the runtime this take-over set aside: nothing was moved"; return 1
    fi
  elif [ -e "$RT" ] || [ -L "$RT" ]; then
    KEPT=$(free_name "$BASE/runtime.next.failed-$NOW") && mvnr "$RT" "$KEPT" || return 1
  fi
  return 0
}
# The epoch a rollback writes: never lower than any epoch this take-over may have reached, or the marker says now.
rollback_epoch() {
  RBE=$EPOCH0
  [ "$HIGH" -gt "$RBE" ] && RBE=$HIGH
  [ "$EPOCH" -gt "$RBE" ] && RBE=$EPOCH
  return 0
}
failed() {
  trap "" INT TERM HUP   # f3bu2: a second signal does not cut this off (trap - would let it)
  warm_end
  if [ -n "${UC:-}" ] && [ -e "$UC" ]; then
    rm_tree "$UC"
    if [ -e "$UC" ]; then say "WARNING: could not remove the private copy $UC (it is kept)"; fi
  fi
  put_back; fok=$?
  # r3 item 2: the role marker goes back through this rollback, at the highest epoch reached, never by an exit.
  rok=1
  if role_get; then rollback_epoch; role_write "$ROLE0" "$RBE" "take-over failed: $1" && rok=0; fi
  if [ $fok -eq 0 ] && [ $rok -eq 0 ]; then
    timers_set "$ROLE0" >&2 || say "$TIMERS_WARN" >&2
    rm -f "$JOURNAL" "$BASE/take-over.names"
    if [ -n "$KEPT" ]; then kept="the restored runtime is kept as $(basename "$KEPT")"; else kept="no restored runtime was left"; fi
    die "TAKE-OVER FAILED: $1. This machine is $ROLE0 again (epoch $RBE), its service is stopped (confirmed) and its own runtime is back in place; $kept."
  fi
  if [ $fok -eq 0 ]; then
    die "TAKE-OVER FAILED: $1. The service is stopped (confirmed) and this machine's own runtime is back in place, but the role marker $ROLEF could not be set back to $ROLE0 (${RGWHY:-see the line above}). The record is $JOURNAL: once the marker is fixed, run  sh orc.sh recover"
  fi
  die "TAKE-OVER FAILED: $1. Putting things back did NOT finish (the service could not be confirmed stopped, or a folder could not be moved). The record is $JOURNAL: once the cause is fixed, run  sh orc.sh recover"
}
# The runtime that now runs is the one this take-over restored (O1, O2; r3 item 5): the running process (systemd's
# MainPID, or the confirmed background pid) runs exactly the office service of $RT, holds $RT/office-service.lock open,
# $RT is the folder this take-over prepared (RTID), its database paths name it, and it holds every restored project.
runtime_ok() {
  if managed; then rpid=$(systemctl --user show -p MainPID --value "$UNITNAME.service" 2>/dev/null); else rpid=$(svc_pid); fi
  case "$rpid" in ''|0|*[!0-9]*) say "the running service has no process id to check"; return 1 ;; esac
  helper argv "$rpid" "$KIT/office_service.py" run --root "$RT" --logs "$LOGS" --config "$CFG" --port "$PORT" --stop-seconds 5 \
    || { say "the running process (pid $rpid) is not the office service of $RT"; return 1; }
  helper serves "$rpid" "$RT" "$RTID" || return 1
  "$PY" -I -c 'import json, os, sys
rt, names = sys.argv[1], sys.argv[2]
server = json.load(open(os.path.join(rt, "server.json")))
ok = server.get("data_dir") == os.path.join(rt, "data") \
    and (server.get("listener") or {}).get("socket") == os.path.join(rt, "mysql.sock")
ok = ok and all(os.path.isdir(os.path.join(rt, "projects", n)) for n in open(names).read().split())
sys.exit(0 if ok else 1)' "$RT" "$BASE/take-over.names" 2>/dev/null
}
# kittrial-kmzx r3 item 6: copy the copy $1 into the new private folder $2, check it there in full (manifest and
# records, then every checksum), and only then move its files into the backups folder $3 by renames that replace
# nothing. The project names go to $4, the check's messages to $5.
use_copy() {
  mkdir -m 700 "$2" || return 1
  cp -pR "$1/." "$2/" || return 1
  check_copy "$2" manifest records > "$4" 2> "$5" || return 1
  (cd "$2" && sha256sum -c --quiet --strict SHA256SUMS) >> "$5" 2>&1 || return 1
  for e in "$2"/* "$2"/.[!.]* "$2"/..?*; do
    [ -e "$e" ] || [ -L "$e" ] || continue
    case "${e##*/}" in SHA256SUMS|SHA256SUMS.dirs|orc-ship.json) continue ;; esac
    mvnr "$e" "$3/${e##*/}" || return 1
  done
  rm_tree "$2"
}
# kittrial-kmzx r3 item 1: the gate run by systemd (ExecStartPre) while an  orc.sh start  holds the lock. That start
# made the admission itself, under the lock, and left this one-use record of it (its pid and epoch): it is taken by
# one rename (a second gate finds nothing), and counts only while the lock is held, the pid is that start, running,
# and the marker still says primary at that epoch.
#
# kittrial-kmzx r4 A-R3-02: "the pid is that start" means the pid ITSELF holds the flock on orc.lock: helper admit
# reads /proc/PID/fdinfo of the descriptors PID has open on orc.lock, where the kernel lists the flock held through
# each (a start still waiting for the lock holds none, and a process that only looks like a start has no such
# descriptor). The record and BASE must be this user's, and BASE writable by no one else. Anything else: ignored, and
# the gate makes the admission itself, under the lock.
admit_take() {
  ga=$BASE/gate.admit
  [ -f "$ga" ] && [ ! -L "$ga" ] || return 1
  gu=$BASE/gate.admit.used-$$
  mvnr "$ga" "$gu" 2>/dev/null || return 1
  arec=$(helper admit "$gu" "$LOCKF" "$SELF" 2>&1); arc=$?
  rm -f "$gu"
  [ $arc -eq 0 ] || { role_log "gate: an admission record was there, but it does not count: ignored ($(one_line "$arec"))"; return 1; }
  apid=${arec%% *}; aepoch=${arec#* }
  role_get || return 1
  [ "$ROLE" = primary ] && [ "$aepoch" = "$EPOCH" ] || return 1
  say "gate: admitted by  orc.sh start  (pid $apid), which holds $LOCKF, at epoch $EPOCH"
}
# The admission (the gate's rules), made under the lock: by start before it starts the service, and by the gate
# itself when systemd starts the unit without  orc.sh start  (a boot, a restart). $1: the typed reason of
# start --spare-is-stopped (only start has one). Returns 0 to admit; refuses with die.
gate_check() {
  journal_blocks && die "a take-over did not finish here (its record is $JOURNAL): run  sh orc.sh recover  first"
  role_read
  case "$ROLE" in
    primary) ;;
    spare) die "this machine is the spare: its service starts only through  sh orc.sh take-over" ;;
    fenced) die "this machine was fenced: the other machine took over (epoch $EPOCH). It stays stopped until a fail-back" ;;
    *) die "no role set: sh orc.sh role primary (or spare)" ;;
  esac
  # O7: an empty PEER passes only on a machine that says it is alone.
  if [ -z "$PEER" ]; then
    [ "$SINGLE_MACHINE" = yes ] || die "no other machine is named (PEER is empty in orc.conf), and SINGLE_MACHINE is not yes: set PEER and PEER_ORC, or SINGLE_MACHINE=yes on a one-machine installation"
    say "gate: primary, a one-machine installation (SINGLE_MACHINE=yes)"; return 0
  fi
  [ "$SINGLE_MACHINE" = yes ] && die "SINGLE_MACHINE=yes, but PEER names another machine in orc.conf: say which"
  peer_ask; prc=$?
  if [ $prc -eq 0 ]; then
    if [ "$PROLE" = primary ]; then
      if [ "$PEPOCH" -gt "$EPOCH" ]; then
        gep=$EPOCH
        self_fence "$PEPOCH" "the gate found the other machine primary at a newer epoch" \
          || die "the other machine took over (epoch $PEPOCH, ours $gep): this one is now fenced, but its service could not be confirmed stopped: stop it by hand"
        die "the other machine took over (epoch $PEPOCH, ours $gep): this one is now fenced and stays stopped"
      fi
      die "the other machine also says primary (epoch $PEPOCH, ours $EPOCH): both must never run; nothing started"
    fi
    [ "$PSVC" = stopped ] || die "the other machine ($PROLE) has its service running, or cannot say it is stopped ($PSVC): nothing started"
    rm -f "$BASE/status.line"
    say "gate: primary (epoch $EPOCH); the other machine is $PROLE and stopped"; return 0
  fi
  [ $prc -eq 1 ] || die "the other machine answered something that is not a role line: nothing started"
  # O7: the typed reason counts for this start only: it is an argument of this start, never a file a later boot finds.
  if [ -n "${1:-}" ]; then
    role_log "gate: the other machine does not answer; started on the typed reason: $1"
    rm -f "$BASE/status.line"
    say "gate: the other machine does not answer; started on the typed reason"; return 0
  fi
  echo 'primary: NOT STARTED, spare unreachable; type: sh orc.sh start --spare-is-stopped "reason"' > "$BASE/status.line"
  role_log "gate: refused, the other machine does not answer"
  die 'primary: NOT STARTED, spare unreachable; type: sh orc.sh start --spare-is-stopped "reason"'
}
# kittrial-kmzx r3 SHOULD 9: a project name, checked before it names a log file.
project_name() {
  case "$1" in [a-z][a-z0-9]*) ;; *) die "$1 is not a project name (a lowercase letter, then 1 to 23 lowercase letters or digits)" ;; esac
  case "$1" in *[!a-z0-9]*) die "$1 is not a project name (a lowercase letter, then 1 to 23 lowercase letters or digits)" ;; esac
  [ ${#1} -ge 2 ] && [ ${#1} -le 24 ] || die "$1 is not a project name (a lowercase letter, then 1 to 23 lowercase letters or digits)"
}

case "$1" in
setup)
  command -v git >/dev/null || die "no git found; set GITDIR in orc.conf to the folder that holds it"
  case "$(df -PT "$HOME" 2>/dev/null | awk 'NR==2{print $2}')" in nfs*|cifs|smb*|lustre|gpfs|afs) say "WARNING: $HOME looks like a network share; BASE should be on a local disk" ;; esac
  release_file
  # kittrial-rzpl: setup writes under the one lock too, taken before anything is made (it refuses a BASE that is a
  # link). It may run while the service runs: a finished data folder stays as it is, and the approval rule of orc.conf
  # is written whole, under the lock of the data folder's settings.
  lock_take
  mkdir -p "$BASE" "$LOGS" || die "cannot create $BASE"
  if [ -e "$IR/current" ]; then say "already installed; skipping install (use upgrade for a newer release)"
  else "$INSTPY" "$HERE/office_release.py" install --archive "$REL" --sha256 "$SHA" --install-root "$IR" || setup_ends $? "the installation (office_release.py install)"; fi
  "$INSTPY" "$HERE/office_release.py" verify --install-root "$IR" || setup_ends $? "the check of the release (office_release.py verify)"
  number DBPORT "$DBPORT"
  approval_word
  # kittrial-rzpl: prepare runs at every setup. It finishes a prepare that stopped halfway, and leaves a finished
  # data folder as it is (it checks the two programs again). It ends with 0 only when bd has started, within its limit.
  "$PY" "$KIT/office_service.py" prepare --root "$RT" --db-port "$DBPORT" || setup_ends $? "the preparation of the data folder (office_service.py prepare)"
  bd_starts
  approval_apply "orc.sh setup"
  write_config
  say "SETUP DONE. Next:  sh orc.sh role primary  (or spare; a one-machine installation sets SINGLE_MACHINE=yes in orc.conf and says primary), then  sh orc.sh user NAME, then  sh orc.sh start" ;;
user)
  need_install; [ -n "$2" ] || die "give a user name:  sh orc.sh user NAME"
  lock_take
  must_be_stopped "stop the service first (sh orc.sh stop): a user made while it runs is lost"
  # Newer kits want the runtime folder named as well, so that they can refuse while a service holds it.
  if grep -q -- '--bootstrap-user needs --root' "$KIT/http_service.py" 2>/dev/null; then
    "$PY" "$KIT/http_service.py" --state "$RT/http-state.json" --root "$RT" --bootstrap-user "$2" || die "could not create the user (this makes the FIRST superuser only; once one exists, add people in the web interface)"
  else
    "$PY" "$KIT/http_service.py" --state "$RT/http-state.json" --bootstrap-user "$2" || die "could not create the user (this makes the FIRST superuser only; once one exists, add people in the web interface)"
  fi ;;
start)
  need_install
  approval_word   # kittrial-rzpl: before anything is written, the lock file included
  # kittrial-kmzx r3 item 1: under the lock from the first read to the registration of the service. start makes the
  # admission itself (gate_check); systemd's ExecStartPre gate then takes the one-use record start leaves (admit_take).
  lock_take
  rm -f "$BASE/gate.admit"   # r4c A-R4-02: a stale record (its start was killed) must not count for this start's pid
  if [ -e "$BASE/gate.admit" ] || [ -L "$BASE/gate.admit" ]; then die "a stale admission record $BASE/gate.admit cannot be removed: nothing started"; fi
  [ -L "$CHILDF" ] && die "$CHILDF is a symbolic link: refused (it is never followed)"
  journal_blocks && die "a take-over did not finish here (its record is $JOURNAL): run  sh orc.sh recover  first"
  sst0=$(svc_state)
  [ "$sst0" = running ] && die "already running"
  [ "$sst0" = stopped ] || die "cannot tell whether the service already runs (systemd did not answer, or the runtime lock cannot be tried)"
  # kittrial-f3bu4: the gate would not count the admission record in such a BASE, and would wait for the lock held here.
  if managed; then
    bwhy=$(helper admit-base "$BASE/gate.admit" 2>&1)
    case $? in
      0) ;;
      9) die "$bwhy, so the gate would not count this start: nothing started. Run  chmod go-w $(shq "$BASE")  and start again" ;;
      *) die "$bwhy, so the gate would not count this start: nothing started" ;;
    esac
  fi
  OVR=
  if [ "$2" = --spare-is-stopped ]; then
    [ -n "$3" ] || die "say why:  sh orc.sh start --spare-is-stopped \"REASON\""
    OVR=$(one_line "$3")
    role_log "start --spare-is-stopped: $OVR"
  elif [ -n "$2" ]; then die "start takes no word but  --spare-is-stopped \"REASON\""
  fi
  write_config
  managed && unit_ensure
  gate_check "$OVR"
  # kittrial-rzpl: the approval rule of orc.conf, before the service answers its first request.
  approval_apply "orc.sh start"
  if managed; then
    trap 'rm -f "$BASE/gate.admit"' EXIT
    trap 'exit 1' INT TERM HUP
    printf '%s %s\n' "$$" "$EPOCH" | helper write "$BASE/gate.admit" replace
    # kittrial-f3bu4: 8 (written, not synced) is enough: the record is for this moment only.
    case $? in 0|8) ;; *) die "could not write $BASE/gate.admit" ;; esac
    # Descriptor 9 closed: a start that is KILLed here gives orc.lock back, although systemctl still waits.
    systemctl --user start "$UNITNAME.service" 9>&- || die "systemd could not start it; see  systemctl --user status $UNITNAME.service"
    rm -f "$BASE/gate.admit"
    # kittrial-f3bu3: before the lock is given back: from then on a record there is another start's.
    trap - EXIT INT TERM HUP
  else
    # kittrial-kmzx r4c A-R4-01: the child's lock, before the child exists. svc_state has just seen it free, under
    # orc.lock, so only a command that looks at it (role, status) can hold it now, for a moment: hence 5 seconds.
    # start never waits for a real child to end: while one lives, svc_state has already refused this start above.
    exec 8>>"$CHILDF" || die "cannot open $CHILDF"
    flock -w 5 8 || die "a service child of an earlier start holds $CHILDF: nothing started"
    # An interrupted start ends its child, and only then gives orc.lock back. $! names it before cpid does.
    cpid=
    trap 'trap "" INT TERM HUP; cpid=${cpid:-$!}; [ -z "$cpid" ] || child_stop "$cpid"; die "interrupted: the service was not started"' INT TERM HUP
    # The child writes its own pid to $PIDF first, so a start killed at any point leaves a child that can be named.
    sh -c 'echo "$$" > "$1" || exit 1; shift; exec "$@"' sh "$PIDF" \
      nohup "$PY" "$KIT/office_service.py" run --root "$RT" --logs "$LOGS" --config "$CFG" --port "$PORT" --stop-seconds 5 > "$LOGS/run.out" 2>&1 9>&- &
    cpid=$!
    exec 8>&-
    # kittrial-kmzx r4 A-R3-04: orc.lock is kept until the child runs the service and holds the runtime lock (or has
    # stopped), so a fence or a second start never finds it half started and takes it for stopped.
    child_up "$cpid"; cu=$?
    if [ $cu -eq 2 ]; then
      child_stop "$cpid"
      die "the service did not take $RT/office-service.lock within $CHILD_UP_SECONDS seconds, so it was stopped (see $LOGS/run.out)"
    fi
    trap - INT TERM HUP
  fi
  lock_release
  i=0; while [ $i -lt 30 ]; do
    sleep 2; i=$((i+1))
    if ! running; then
      if managed; then systemctl --user status "$UNITNAME.service" 2>&1 | tail -6; die "the service stopped at once; see the lines above and $LOGS"; fi
      tail -5 "$LOGS/run.out"; die "the service stopped at once; see $LOGS/run.out"
    fi
    out=$(hc "$PY" "$KIT/office_service.py" health --root "$RT" --port "$PORT" 2>&1)
    case "$out" in *db=up*web=up*) say "STARTED. $out"; address_line; exit 0 ;; esac
  done
  die "not up after 60 seconds: $out  (see $LOGS)" ;;
stop)
  lock_take
  sst=$(svc_state)
  [ "$sst" = stopped ] && { say "not running"; exit 0; }
  [ "$sst" = unknown ] && die "cannot tell whether the service runs (systemd did not answer, or a lock of the service cannot be looked at): nothing was stopped"
  stop_service || {
    [ "$(svc_state)" = running ] && die "still running after 30 seconds (or systemd could not stop it; see  systemctl --user status $UNITNAME.service)"
    die "the stop could not be confirmed: systemd does not say the service is stopped"
  }
  say "STOPPED" ;;
status)
  need_install
  role_read
  sst=$(svc_state)
  case "$ROLE" in
    spare)
      if [ -f "$BASE/copies/last" ]; then last="last copy $(stamp_time "$(cat "$BASE/copies/last")")"; else last="no copy yet"; fi
      case "$sst" in
        running) echo "spare: $last, RUNNING (a spare must be stopped)" ;;
        stopped) echo "spare: $last, stopped" ;;
        *) echo "spare: $last, service state UNKNOWN (systemd did not answer)" ;;
      esac
      [ -f "$BASE/drill.last" ] && cat "$BASE/drill.last" ;;
    primary)
      if [ -f "$BASE/ship.last" ]; then last="last ship $(stamp_time "$(cat "$BASE/ship.last")")"; else last="no ship yet"; fi
      echo "primary: epoch $EPOCH, $last"
      [ -f "$BASE/status.line" ] && cat "$BASE/status.line" ;;
    fenced) echo "fenced: the other machine took over (epoch $EPOCH); this one must stay stopped until a fail-back" ;;
    none) echo "no role set (sh orc.sh role primary, or spare)" ;;
  esac
  journal_blocks && echo "a take-over did not finish here: run  sh orc.sh recover"
  if managed; then how="systemd user service $UNITNAME"; else how="background process, pid $(cat "$PIDF" 2>/dev/null)"; fi
  case "$sst" in
    running) say "service is running ($how)" ;;
    stopped) say "service is NOT running" ;;
    *) say "service state is UNKNOWN ($how did not answer)" ;;
  esac
  approval_status "$sst"
  hc "$PY" "$KIT/office_service.py" health --root "$RT" --port "$PORT" ;;
check)
  need_install; hc "$PY" "$KIT/tools/office_verify.py" --install-root "$IR" --root "$RT" --port "$PORT" ;;
project)
  need_install; [ -n "$2" ] || die "give a project name:  sh orc.sh project NAME"
  project_name "$2"
  lock_take
  running || die "start the service first:  sh orc.sh start"
  command -v git >/dev/null || die "no git found; set GITDIR in orc.conf"
  "$PY" "$KIT/admin.py" --root "$RT" add-project "$2" > "$LOGS/add-project-$2.out" 2>&1 || { tail -5 "$LOGS/add-project-$2.out"; die "project not created; see $LOGS/add-project-$2.out"; }
  say "PROJECT $2 CREATED (details in $LOGS/add-project-$2.out)" ;;
stuck)
  need_install; running || die "start the service first:  sh orc.sh start"
  "$PY" "$KIT/admin.py" --root "$RT" project-creations --attention || die "this release cannot list unfinished creations" ;;
finish)
  need_install; [ -n "$2" ] || die "give the project name:  sh orc.sh finish NAME"
  project_name "$2"
  lock_take
  running || die "start the service first:  sh orc.sh start"
  command -v git >/dev/null || die "no git found; set GITDIR in orc.conf"
  "$PY" "$KIT/admin.py" --root "$RT" finish-project "$2" > "$LOGS/finish-project-$2.out" 2>&1 || { tail -5 "$LOGS/finish-project-$2.out"; die "not finished; see $LOGS/finish-project-$2.out  (if it says the project was not initialized:  sh orc.sh unstick $2 )"; }
  tail -2 "$LOGS/finish-project-$2.out"; say "PROJECT $2 FINISHED (details in $LOGS/finish-project-$2.out)" ;;
unstick)
  need_install; [ -n "$2" ] || die "give the project name:  sh orc.sh unstick NAME"
  project_name "$2"
  lock_take
  running || die "start the service first:  sh orc.sh start"
  # The kit wants a listed operator's name on this command; the coordinator made by coord.sh is one.
  OP=$("$PY" "$KIT/admin.py" --root "$RT" operators list 2>/dev/null | "$PY" -c 'import sys,json; o=json.load(sys.stdin).get("operators") or []; print(o[0] if o else "")' 2>/dev/null)
  [ -n "$OP" ] || die "no operator exists on this server yet; make the coordinator first:  sh coord.sh PROJECT"
  "$PY" "$KIT/admin.py" --root "$RT" remove-creation "$2" --actor "$OP" --reason "set aside with orc.sh unstick by $(id -un)" > "$LOGS/remove-creation-$2.out" 2>&1 || { tail -5 "$LOGS/remove-creation-$2.out"; die "not set aside; see $LOGS/remove-creation-$2.out"; }
  tail -2 "$LOGS/remove-creation-$2.out"; say "CREATION OF $2 SET ASIDE (nothing deleted; the name $2 cannot be used again; details in $LOGS/remove-creation-$2.out)" ;;
backup)
  need_install
  # kittrial-kmzx r3 item 7: every backup orc.sh runs is under the lock, so none runs inside a ship.
  lock_take
  running || die "start the service first"
  "$PY" "$KIT/admin.py" --root "$RT" backup --all > "$LOGS/backup.out" 2>&1 || { tail -5 "$LOGS/backup.out"; die "backup failed; see $LOGS/backup.out"; }
  say "BACKUP DONE"; hc "$PY" "$KIT/office_service.py" health --root "$RT" --port "$PORT" ;;
upgrade)
  need_install; lock_take; must_be_stopped "stop the service first:  sh orc.sh stop"
  release_file
  "$INSTPY" "$HERE/office_release.py" install --archive "$REL" --sha256 "$SHA" --install-root "$IR" || die "install failed; the old release is still in place"
  "$INSTPY" "$HERE/office_release.py" verify --install-root "$IR" || die "verify failed. If a program only did not answer, run  sh orc.sh upgrade  again when the machine is less busy; otherwise run  sh orc.sh back"
  unit_ensure
  say "UPGRADED. Now:  sh orc.sh start" ;;
back)
  need_install; lock_take; must_be_stopped "stop the service first:  sh orc.sh stop"
  "$INSTPY" "$HERE/office_release.py" rollback --install-root "$IR" || die "could not go back"
  # The links have changed: a second  back  would go forward again. start looks at the unit as unit_ensure does here.
  "$INSTPY" "$HERE/office_release.py" verify --install-root "$IR" || die "verify failed after going back: the release before is the current one already, so do not run  sh orc.sh back  again. If a program only did not answer, check it again with  $(shq "$INSTPY") $(shq "$HERE/office_release.py") verify --install-root $(shq "$IR")  when the machine is less busy, and when that is good, run  sh orc.sh start"
  unit_ensure
  say "BACK ON THE PREVIOUS RELEASE. Now:  sh orc.sh start" ;;
service)
  need_install
  lock_take
  case "$2" in
  on)
    must_be_stopped "stop the service first:  sh orc.sh stop"
    systemctl --user show-environment >/dev/null 2>&1 || die "systemd user services are not available in this session"
    L=$(loginctl show-user "$(id -un)" -p Linger 2>/dev/null | cut -d= -f2)
    [ "$L" = yes ] || die "lingering is off for $(id -un), so the service would stop when you log out. Turn it on first:  loginctl enable-linger"
    write_config
    # An existing unit is rewritten too (r2 O6): what is installed and loaded is then exactly this one.
    service_install || die "systemd did not accept, enable or load $UNIT with its role gate"
    say "SERVICE ON. It will start after a reboot and restart if it dies. Now:  sh orc.sh start"
    say "if PORT, MODE or BASE in orc.conf change later:  sh orc.sh stop, service on, start" ;;
  off)
    managed || die "not a systemd user service"
    must_be_stopped "stop the service first:  sh orc.sh stop"
    systemctl --user disable "$UNITNAME.service" >/dev/null 2>&1
    mv "$UNIT" "$UNIT.off" || die "could not rename $UNIT"
    systemctl --user daemon-reload
    say "SERVICE OFF. The unit is kept as $UNIT.off. Now:  sh orc.sh start  (plain background start)" ;;
  *) die "say  sh orc.sh service on  or  sh orc.sh service off" ;;
  esac ;;
ship)
  need_install
  [ -n "$PEER" ] || die "no spare named: set PEER (SPARE in an older orc.conf) to the ssh name of the spare: NOT SHIPPED"
  [ -n "$PEER_ORC" ] || die "set PEER_ORC (SPARE_ORC in an older orc.conf) to the path of orc.sh on the spare: NOT SHIPPED"
  peer_check || die "the spare is not named safely in orc.conf: NOT SHIPPED"
  lock_take
  role_read
  [ "$ROLE" = primary ] || die "this machine is not the primary (role: $ROLE): NOT SHIPPED"
  unit_ensure
  peer_ask; prc=$?
  [ $prc -eq 1 ] && die "the spare does not answer over ssh: NOT SHIPPED"
  [ $prc -eq 0 ] || die "the spare answered something that is not a role line: NOT SHIPPED"
  if [ "$PROLE" = primary ]; then
    # kittrial-kmzx r2 O9: compare epochs; only a NEWER primary fences this one.
    if [ "$EPOCH" -lt "$PEPOCH" ]; then
      # r3 item 3: the marker, the stop CONFIRMED, and only then the timers (self_fence).
      if self_fence "$PEPOCH" "ship found the other machine primary (epoch $PEPOCH)"; then
        die "the other machine is the primary now (epoch $PEPOCH): this one is stopped and fenced: NOT SHIPPED"
      fi
      die "the other machine is the primary now (epoch $PEPOCH): this one is marked fenced, but its service is still running (the stop failed or cannot be confirmed): stop it by hand: NOT SHIPPED"
    fi
    [ "$EPOCH" -eq "$PEPOCH" ] && die "both machines say primary at epoch $EPOCH: nothing was fenced or shipped; find out which one James uses, and stop the other: NOT SHIPPED"
    peer_fence "$EPOCH" || die "the other machine is a primary from an older epoch ($PEPOCH, ours $EPOCH) and could not be fenced: NOT SHIPPED"
    role_log "ship: the other machine said primary at the older epoch $PEPOCH; fenced at $EPOCH"
    say "the other machine was a stale primary (epoch $PEPOCH): it is now fenced at epoch $EPOCH"
  fi
  running || die "the service is not running here, so there is nothing to back up: NOT SHIPPED"
  # kittrial-f3bu3: the bound before anything reads these files: the kit's backup reads the last record, and its
  # backup-status the new one. A file that is missing is fine here.
  helper web-snapshot "$RT/backups" > /dev/null || die "a record of the last backup cannot be used (see the line above): NOT SHIPPED"
  "$PY" "$KIT/admin.py" --root "$RT" backup --all > "$LOGS/ship-backup.out" 2>&1; brc=$?
  helper web-snapshot "$RT/backups" > /dev/null || die "a record of this backup cannot be used (see the line above): NOT SHIPPED"
  "$PY" "$KIT/admin.py" --root "$RT" backup-status --require-complete > "$LOGS/ship-status.out" 2> "$LOGS/ship-status.err"; src=$?
  if [ $brc -ne 0 ] || [ $src -ne 0 ]; then
    names=$("$PY" -c 'import json,sys
r=json.load(open(sys.argv[1]))
print(" ".join(p["name"] for p in r.get("projects",[]) if p.get("status")!="complete"))' "$LOGS/ship-status.out" 2>/dev/null)
    tail -3 "$LOGS/ship-status.err" >&2
    die "the backup set is not complete (not complete: ${names:-see $LOGS/ship-backup.out}): NOT SHIPPED"
  fi
  # O12: a private staging folder, reserved exclusively for this run.
  private_dir "$BASE/ship" || die "$BASE/ship is not a private folder of this account (a link?): NOT SHIPPED"
  STAMP=$(date -u +%Y%m%dT%H%M%SZ); P=$BASE/ship/$STAMP.$$; OUT=$P/$STAMP
  mkdir "$P" || die "$P already exists (two ships at once?): NOT SHIPPED"
  trap 'rm_tree "$P"; exit 1' INT TERM HUP
  unship() { trap - INT TERM HUP; rm_tree "$P" || say "WARNING: could not remove the staging folder $P"; die "$1: NOT SHIPPED"; }
  # kittrial-kmzx r3 item 7: the web-state pair and the completeness record, measured right after this ship's backup
  # (before), again after the copy (after) and in the copy: all three the same, or a backup ran in between.
  helper web-snapshot "$RT/backups" > "$P/web.before" || unship "the backup's web state could not be read"
  if ! "$PY" "$KIT/admin.py" --root "$RT" backup-copy "$OUT" > "$LOGS/ship-copy.out" 2>&1; then
    grep '^backup-copy skipped' "$LOGS/ship-copy.out" >&2
    unship "backup-copy did not copy every project (see the lines above and $LOGS/ship-copy.out)"
  fi
  helper web-snapshot "$OUT" backup-copy-run.json > /dev/null || unship "the record of the copy run cannot be used (see the line above)"
  if ! "$PY" -c 'import json,sys; sys.exit(json.load(open(sys.argv[1])).get("status")!="complete")' "$OUT/backup-copy-run.json" 2>/dev/null; then
    unship "the copy run did not record itself complete (see $LOGS/ship-copy.out)"
  fi
  helper web-snapshot "$RT/backups" > "$P/web.after" && helper web-snapshot "$OUT" > "$P/web.copy" \
    || unship "the copy's web state could not be read"
  cmp -s "$P/web.before" "$P/web.after" && cmp -s "$P/web.before" "$P/web.copy" \
    || unship "the web state or the completeness record changed while this ship copied it (another backup ran): the copy is not one generation"
  helper ship-record "$P/web.before" > "$OUT/orc-ship.json" 2>/dev/null || {
    rm -f "$OUT/orc-ship.json"; check_copy "$OUT" records > /dev/null
    unship "the copy is not a complete copy with the current web state (see the line above)"; }
  # O10: both records, the same projects, and the current web-state pair, before anything is published.
  check_copy "$OUT" records > /dev/null || unship "the copy is not a complete copy with the current web state (see the line above)"
  # r3 item 6: every folder of the copy is listed too (SHA256SUMS.dirs), so the spare can tell an extra one.
  (cd "$OUT" && find . -mindepth 1 -type d | LC_ALL=C sort > SHA256SUMS.dirs) || unship "could not list the folders"
  # O11/O14: every file but the root SHA256SUMS; a file that cannot be hashed stops the ship.
  (cd "$OUT" && find . -type f ! -path ./SHA256SUMS -exec sha256sum {} + > "$P/sums.unsorted") || unship "could not write the checksums (a file could not be read)"
  sort -k2 "$P/sums.unsorted" > "$OUT/SHA256SUMS" || unship "could not write the checksums"
  check_copy "$OUT" manifest records > /dev/null || unship "the copy does not check out against its own checksum list"
  (cd "$OUT" && sha256sum -c --quiet --strict SHA256SUMS) > /dev/null 2>&1 || unship "the copy does not check out against its own checksums"
  # O13: the POSIX tar format keeps the nanosecond modification times the kit's generation evidence reads.
  # O14: the status of tar is kept as well as that of ssh.
  ( tar --format=posix -C "$P" -cf - "$STAMP"; echo $? > "$P/tar.rc" ) \
    | ssh -o BatchMode=yes -o ConnectTimeout=20 -- "$PEER" "sh '$PEER_ORC' receive $STAMP" > "$LOGS/ship-send.out" 2>&1 9>&-; xrc=$?
  if [ "$(cat "$P/tar.rc" 2>/dev/null)" != 0 ] || [ $xrc -ne 0 ]; then
    tail -5 "$LOGS/ship-send.out" >&2
    unship "the spare did not take copy $STAMP (see the lines above and $LOGS/ship-send.out)"
  fi
  trap - INT TERM HUP
  rm_tree "$P" || say "WARNING: could not remove the staging folder $P"
  echo "$STAMP" > "$BASE/ship.last"
  tail -1 "$LOGS/ship-send.out"
  say "SHIPPED $STAMP to the spare" ;;
receive)
  need_install
  STAMP=$2
  case "$STAMP" in
    [0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9]T[0-9][0-9][0-9][0-9][0-9][0-9]Z) ;;
    *) die "receive needs a copy name like 20261222T120000Z" ;;
  esac
  # kittrial-kmzx r3 item 1: the lock from the first check through the publication.
  lock_take 300
  role_read
  case "$ROLE" in spare|fenced) ;; *) die "this machine is the $ROLE, not a spare: it takes no copy" ;; esac
  unit_ensure
  must_be_stopped "the service runs here: a machine that takes copies must be stopped"
  COPIES=$BASE/copies; PART=$BASE/copies/incoming/$STAMP.partial
  private_dir "$COPIES" && private_dir "$COPIES/incoming" || die "$COPIES is not a private folder of this account (a link?)"
  { [ -e "$COPIES/$STAMP" ] || [ -L "$COPIES/$STAMP" ]; } && die "copy $STAMP is already here; it is not replaced"
  mkdir "$PART" || die "cannot create $PART"
  # KMZX-06: an interrupted receive leaves nothing behind; r3 SHOULD 10: and says so when it cannot.
  part_gone() {
    rm_tree "$PART" 2>/dev/null
    if [ -e "$PART" ]; then printf '%s' " The partial copy could not be removed: it is kept at $PART (remove it by hand)."; fi
  }
  trap 'kept=$(part_gone); [ -n "$kept" ] && printf "orc: %s\n" "$kept" >&2; exit 1' INT TERM HUP
  refuse() {
    trap - INT TERM HUP
    die "copy $STAMP REFUSED: $1.$(part_gone)"
  }
  # r3 item 6: every member is checked BEFORE anything is extracted: a regular file or a folder under $STAMP/, no
  # link of any kind, no absolute path, no "..".
  cat > "$PART/stream.tar" || refuse "it did not arrive whole"
  tchk=$(helper tar-check "$PART/stream.tar" "$STAMP" 2>&1) || refuse "$(printf '%s' "$tchk" | sed -n '1s/^orc: //p')"
  mkdir "$PART/x" && tar -xf "$PART/stream.tar" -C "$PART/x" --no-same-owner || refuse "it did not arrive whole"
  rm -f "$PART/stream.tar"
  [ "$(ls -A "$PART/x")" = "$STAMP" ] || refuse "it holds something other than the folder $STAMP"
  [ -z "$(find "$PART/x" ! -type f ! -type d)" ] || refuse "it holds something that is not a file or a folder"
  [ -z "$(find "$PART/x" -type f -links +1)" ] || refuse "it holds a hard link"
  D=$PART/x/$STAMP
  [ -f "$D/SHA256SUMS" ] || refuse "it has no SHA256SUMS"
  # O15: exactly 0700 folders and 0600 files, owned by this account, across the whole copy.
  find "$D" -type d -exec chmod 700 {} + && find "$D" -type f -exec chmod 600 {} + || refuse "its modes could not be set"
  [ -z "$(find "$D" \( -type d ! -perm 700 \) -o \( -type f ! -perm 600 \) -o ! -user "$(id -u)")" ] || refuse "its modes or owner are not 0700/0600 and this account"
  # KMZX-02/O11/O10: the manifest and the records BEFORE sha256sum reads any listed path.
  check_copy "$D" manifest records > /dev/null 2> "$PART/check" || { cat "$PART/check" >&2; refuse "its file list or its records do not check out"; }
  (cd "$D" && sha256sum -c --quiet --strict SHA256SUMS) > "$PART/check" 2>&1 || { cat "$PART/check" >&2; refuse "the checksums do not match"; }
  rm -f "$PART/check"
  "$PY" -c 'import json,sys; sys.exit(json.load(open(sys.argv[1])).get("status")!="complete")' "$D/backup-copy-run.json" 2>/dev/null \
    || refuse "its backup-copy-run.json is missing or does not say complete"
  count=$(grep -c '' "$D/SHA256SUMS")
  # r3 item 1: the role again, just before the copy is published, and a rename into a name that must not exist.
  role_get || refuse "$RGWHY"
  case "$ROLE" in spare|fenced) ;; *) refuse "this machine became the $ROLE while the copy arrived: it is not published" ;; esac
  mvnr "$D" "$COPIES/$STAMP" || refuse "it could not be published as $COPIES/$STAMP (something is there now)"
  trap - INT TERM HUP
  kept=$(part_gone); [ -n "$kept" ] && say "WARNING:$kept"
  echo "$STAMP" > "$COPIES/last.new" && mv "$COPIES/last.new" "$COPIES/last" || die "copy $STAMP is kept, but $COPIES/last could not be written"
  KEEP=48; notgone=
  n=$(ls "$COPIES" | grep -c -E '^[0-9]{8}T[0-9]{6}Z$')
  if [ "$n" -gt "$KEEP" ]; then
    for old in $(ls "$COPIES" | grep -E '^[0-9]{8}T[0-9]{6}Z$' | sort | head -n $((n-KEEP))); do
      rm_tree "$COPIES/$old" 2>/dev/null
      [ -e "$COPIES/$old" ] && notgone="$notgone $old"
    done
  fi
  # O12: a copy that could not be removed is said, on the line ship shows.
  if [ -n "$notgone" ]; then
    say "RECEIVED $STAMP: $count files, checksums verified; WARNING: could not remove the old copies$notgone (keep the newest $KEEP by hand)"
  else
    say "RECEIVED $STAMP: $count files, checksums verified; keeping the newest $KEEP copies"
  fi ;;
role)
  if [ -z "$2" ]; then
    role_read
    echo "role=$ROLE epoch=$EPOCH service=$(svc_state)"; exit 0
  fi
  case "$2" in primary|spare) ;; *) die "say  sh orc.sh role primary  or  sh orc.sh role spare" ;; esac
  lock_take
  role_read
  [ "$ROLE" = none ] || die "the role is already set ($ROLE, epoch $EPOCH); it changes only through take-over"
  # O6: a unit that predates the gate is migrated and verified before this machine joins the pair.
  unit_ensure
  role_write "$2" 1 "set by hand"
  case $? in 0|2) ;; *) die "could not write the role marker $ROLEF" ;; esac
  say "ROLE $2" ;;
gate)
  # Runs before every start of the unit, by systemd (ExecStartPre), so a reboot cannot skip it. kittrial-kmzx r3 item 1:
  # while  orc.sh start  holds the lock it has made the admission itself and left a one-use record (admit_take);
  # without one (a boot, a restart by systemd) the gate takes the lock and makes the admission here.
  admit_take && exit 0
  lock_take 60
  gate_check ""
  exit 0 ;;
fence)
  # Run over ssh by the other machine's take-over (or by a newer primary's ship): this one becomes fenced and stops.
  # Its standard output is exactly one line, the acknowledgement; everything else goes to standard error (r3 item 4).
  E=$2
  case "$E" in ''|*[!0-9]*) die "fence needs an epoch" ;; esac
  lock_take 120
  role_read
  [ "$E" -gt "$EPOCH" ] || die "fence epoch $E is not newer than ours ($EPOCH)"
  {
    # The marker first, so no start passes the gate from here on; then the stop, CONFIRMED (O8); only then the unit
    # and the timers (r3 item 3), whose failure is reported and does not undo the fence.
    role_write fenced "$E" "fenced by the other machine at epoch $E"; frc=$?
    case $frc in 0|2) ;; *) die "could not write the role marker $ROLEF: NOT fenced" ;; esac
    if [ "$(svc_state)" != stopped ]; then
      stop_service || die "FENCE INCOMPLETE: marked fenced at epoch $E, but the service is still running (the stop failed or cannot be confirmed)"
    fi
    ( unit_ensure ) || say "WARNING: the unit could not be checked or rewritten (see the line above); the service is stopped and the marker says fenced"
    timers_set fenced || say "$TIMERS_WARN"
    # kittrial-f3bu4: no acknowledgement of a marker that a power cut may take back.
    [ $frc -eq 0 ] || die "marked fenced at epoch $E, service stopped, not confirmed on disk: the fence is not acknowledged"
  } >&2
  printf 'FENCED at epoch %s; service stopped (confirmed)\n' "$E" ;;
take-over)
  # kittrial-f3bu3: closed until orc.conf opens it: before the lock, and before the other machine is asked anything.
  case "$HANDOVER" in
    on) ;;
    off) die "handover between two machines is not released yet (HANDOVER in orc.conf); to bring the office back on this machine, use the restore page" ;;
    *) die "HANDOVER in orc.conf must be on or off" ;;
  esac
  need_install
  OFF=; CRED=keep; shift
  while [ $# -gt 0 ]; do
    case "$1" in
      --primary-is-off) [ -n "$2" ] || die "say why:  sh orc.sh take-over --primary-is-off \"REASON\""; OFF=$(one_line "$2"); shift 2 ;;
      --revoke-credentials) CRED=revoke; shift ;;
      *) die "take-over takes  --primary-is-off \"REASON\"  and  --revoke-credentials  only" ;;
    esac
  done
  # kittrial-kmzx r3 item 1: one lock from the first read to the end; the nested  orc.sh start  inherits it.
  lock_take
  journal_blocks && die "a take-over did not finish here (its record is $JOURNAL): run  sh orc.sh recover  first"
  { [ -e "$JOURNAL" ] || [ -L "$JOURNAL" ]; } && die "a take-over is running here now"
  role_read; ROLE0=$ROLE; EPOCH0=$EPOCH
  case "$ROLE" in
    spare|fenced) ;;
    primary) die "this machine is already the primary (epoch $EPOCH): a second take-over is refused; fail back first" ;;
    *) die "no role set on this machine" ;;
  esac
  [ -L "$WARMF" ] && die "$WARMF is a symbolic link: refused (it is never followed). Nothing was changed."
  approval_word
  must_be_stopped "the service runs here: stop it first"
  [ -n "$PEER" ] && [ -n "$PEER_ORC" ] || die "set PEER and PEER_ORC in orc.conf to the other machine"
  peer_check || die "the other machine is not named safely in orc.conf. Nothing was changed."
  unit_ensure
  "$PY" "$KIT/admin.py" --root "$RT" restore-new --help 2>/dev/null | grep -q -- '--same-name' \
    || die "this release cannot restore a project under its own name (restore-new --same-name, kittrial-9oyn): take-over needs a release that can. Nothing was changed."
  peer_ask; prc=$?
  if [ $prc -eq 0 ]; then
    [ "$PSVC" = stopped ] || die "the other machine answers and its service is running or cannot say it is stopped ($PROLE, service=$PSVC): take-over refused. Stop it there first."
    how="the other machine answered: $PROLE, epoch $PEPOCH, stopped"; PEERUP=yes
  elif [ $prc -eq 1 ]; then
    [ -n "$OFF" ] || die "the other machine does not answer. That alone is not enough. If you know it is off, type:  sh orc.sh take-over --primary-is-off \"REASON\""
    how="the other machine does not answer; typed --primary-is-off: $OFF"; PEPOCH=0; PEERUP=no
  else
    die "the other machine answered something that is not a role line: take-over refused. Nothing was changed."
  fi
  [ -n "$OFF" ] && role_log "take-over --primary-is-off: $OFF"
  role_log "take-over started: $how"
  COPIES=$BASE/copies; C=
  for c in $(ls "$COPIES" 2>/dev/null | grep -E '^[0-9]{8}T[0-9]{6}Z$' | sort -r); do
    if copy_good "$COPIES/$c"; then C=$c; break; fi
    say "copy $c does not check out; passing over it"
  done
  [ -n "$C" ] || die "no copy here checks out: nothing to take over from. Nothing was changed."
  say "using copy $C ($(stamp_time "$C"))"
  NEW=$EPOCH; [ "$PEPOCH" -gt "$NEW" ] && NEW=$PEPOCH; NEW=$((NEW+1))
  # r3 item 2: HIGH is the highest epoch this take-over may have reached; it becomes NEW when the fence is tried.
  HIGH=$EPOCH0
  NOW=$(date -u +%Y%m%dT%H%M%SZ); ASIDE=; ASIDE_ID=; RTID=; UC=
  # O1: the projects are restored at the runtime's final location, $RT, so every absolute path the kit persists
  # (server.json, each project's backup target) is already right; the spare's own runtime is set aside first,
  # under a name that replaces nothing (O2), and recorded with its identity (r3 item 2).
  if [ -e "$RT" ] || [ -L "$RT" ]; then
    ASIDE=$(free_name "$BASE/runtime.spare-$NOW") || die "no free name for runtime.spare-$NOW. Nothing was changed."
    ASIDE_ID=$(helper id "$RT") || die "the identity of $RT cannot be read. Nothing was changed."
  fi
  journal_create begin || die "could not write $JOURNAL. Nothing was changed."
  trap 'failed "interrupted"' INT TERM HUP
  if [ -n "$ASIDE" ]; then
    mvnr "$RT" "$ASIDE" || failed "could not set $RT aside as $(basename "$ASIDE")"
  fi
  journal_write restoring || failed "could not write $JOURNAL"
  : > "$LOGS/take-over-http.out"
  "$PY" "$KIT/office_service.py" prepare --root "$RT" --db-port "$DBPORT" >> "$LOGS/take-over.out" 2>&1 || failed "could not prepare $RT"
  RTID=$(helper id "$RT") || failed "the identity of the new $RT cannot be read"
  journal_write restoring || failed "could not write $JOURNAL"
  # kittrial-rzpl: a runtime whose prepare did not finish is not used.
  { [ -e "$RT/prepare.unfinished" ] || [ -L "$RT/prepare.unfinished" ]; } && failed "the prepare of $RT did not finish ($RT/prepare.unfinished is there); see $LOGS/take-over.out"
  # The approval rule of orc.conf, before the new runtime answers anything (its warm-up included).
  if [ "${INDEPENDENT_APPROVAL:-off}" = on ]; then
    "$PY" "$KIT/admin.py" --root "$RT" installation-rule on --rule independent_approval --by "orc.sh take-over" >> "$LOGS/take-over.out" 2>&1 \
      || failed "INDEPENDENT_APPROVAL=on in orc.conf, but the rule could not be switched on in $RT (see $LOGS/take-over.out)"
  fi
  warm_up "$RT" "$PORT" "$BASE/runtime.next.json" "$LOGS/take-over-warm-up" || failed "the new runtime did not start once (see $LOGS/take-over-warm-up)"
  # r3 item 6: the chosen copy is copied into a private folder and checked THERE in full, just before use; only then
  # are its files moved into the runtime.
  UC=$(free_name "$BASE/take-over-copy-$NOW") || failed "no free name for the private copy take-over-copy-$NOW"
  mkdir -p "$RT/backups" || failed "could not create $RT/backups"
  use_copy "$COPIES/$C" "$UC" "$RT/backups" "$BASE/take-over.names" "$LOGS/take-over-check.err" \
    || failed "copy $C does not check out where it was copied, a private copy made just before use (see $LOGS/take-over-check.err)"
  UC=
  last=$(tail -n 1 "$BASE/take-over.names")
  [ -n "$last" ] || failed "copy $C lists no complete project"
  : > "$LOGS/take-over-restore.out"
  # kittrial-rzpl: the operators the copy records come back with it (their re-grant and its reason are in the
  # authority-changes audit), so somebody can switch a rule here; --revoke-credentials leaves them out. Exit 3 of
  # restore-new: the project is restored, but the operators were not re-granted (named in the last lines).
  if [ "$CRED" = revoke ]; then set --; else set -- --restore-operators --reason "take-over from copy $C"; fi
  OPNOT=
  while IFS= read -r n; do
    if [ "$n" = "$last" ]; then
      "$PY" "$KIT/admin.py" --root "$RT" restore-new "$n" "$n" --same-name --restore-http-state --credentials "$CRED" "$@" > "$LOGS/take-over-http.out" 2>&1 < /dev/null; rrc=$?
      cat "$LOGS/take-over-http.out" >> "$LOGS/take-over-restore.out"
      [ $rrc -eq 0 ] || { [ $rrc -eq 3 ] && [ $# -gt 0 ]; } || failed "the restore of $n (with the web state) failed; see $LOGS/take-over-restore.out"
    else
      "$PY" "$KIT/admin.py" --root "$RT" restore-new "$n" "$n" --same-name "$@" >> "$LOGS/take-over-restore.out" 2>&1 < /dev/null; rrc=$?
      [ $rrc -eq 0 ] || { [ $rrc -eq 3 ] && [ $# -gt 0 ]; } || failed "the restore of $n failed; see $LOGS/take-over-restore.out"
    fi
    [ $rrc -eq 3 ] && OPNOT="$OPNOT $n"
  done < "$BASE/take-over.names"
  # r3 item 2: from the moment the fence is tried, the other machine may be at epoch NEW: so may this one's rollback.
  HIGH=$NEW
  journal_write fencing || failed "could not write $JOURNAL"
  # The other machine is fenced now, just before the switch; when it answered, a failed fence stops everything (O8).
  if peer_fence "$NEW"; then
    role_log "take-over: the other machine is fenced at epoch $NEW, its service confirmed stopped"
  elif [ "$PEERUP" = yes ]; then
    failed "the other machine answered, but could not be fenced at epoch $NEW (see $LOGS/peer.err)"
  else
    role_log "take-over: could not fence the other machine (it does not answer; its own gate refuses it at start)"
  fi
  journal_write switching || failed "could not write $JOURNAL"
  role_write primary "$NEW" "take-over from copy $C ($how)" || failed "the role marker $ROLEF could not be written"
  # O3: the promoted machine runs under systemd with the gate, like the primary it replaces.
  if ! managed; then
    if service_install; then say "this machine had no service unit: installed, enabled and verified ($UNIT)"
    else say "WARNING: systemd user services cannot be used here: the service runs as a background process and will NOT start after a reboot"; fi
  fi
  if [ -n "$OFF" ]; then sh "$SELF" start --spare-is-stopped "take-over: $OFF"; else sh "$SELF" start; fi || failed "the service did not start"
  [ "$(svc_state)" = running ] || failed "the service is not running after its start"
  [ "$(helper id "$RT" 2>/dev/null)" = "$RTID" ] && runtime_ok || failed "the runtime that runs is not the one this take-over restored"
  journal_write started || say "WARNING: could not write $JOURNAL (step started)"
  trap - INT TERM HUP
  # r3 item 3: the timers come after the promotion; their failure is reported and does not undo it.
  timers_set primary || say "$TIMERS_WARN"
  rm -f "$JOURNAL" "$BASE/take-over.names"
  # O5: this run's evidence only, and what it cannot show.
  echo "What the web-state restore says came back enabled or live since copy $C (revoke these again by hand if they should stay off):"
  cat "$LOGS/take-over-http.out"
  echo "Not in it: any credential revoked or changed on the former primary after copy $C was taken ($(stamp_time "$C") here, $C UTC). This copy cannot show those. Take them from the former primary's own record (its web state and audit, once it can be read) and revoke them again here."
  # kittrial-rzpl: the operators of the copy, by name, and the approval rule this runtime has.
  OPS=$("$PY" "$KIT/admin.py" --root "$RT" operators list 2>/dev/null | "$PY" -I -c 'import json,sys
try: print(", ".join(json.load(sys.stdin).get("operators") or []))
except (ValueError, AttributeError, TypeError): print("")' 2>/dev/null)
  if [ "$CRED" = revoke ]; then
    printf '%s\n' "Operators: NOT restored (--revoke-credentials leaves them out). This runtime lists ${OPS:-none}; add one with  $(admin_cmd) operators add NAME --actor OPERATOR --reason 'TEXT'  (the names the copy records are in $LOGS/take-over-restore.out)."
  else
    echo "Operators restored from copy $C (the re-grant and its reason are in the audit): ${OPS:-none}."
    printf '%s\n' "Not in it: an operator removed on the former primary after copy $C was taken is an operator again here. Remove one with  $(admin_cmd) operators remove NAME --confirm-revoke --actor OPERATOR --reason 'TEXT'"
    [ -n "$OPNOT" ] && echo "WARNING: for${OPNOT} the operators were NOT re-granted; $LOGS/take-over-restore.out says why and gives the command."
  fi
  if [ "${INDEPENDENT_APPROVAL:-off}" = on ]; then
    echo "INDEPENDENT_APPROVAL: on in this runtime (orc.conf here says on)."
  else
    printf '%s\n' "INDEPENDENT_APPROVAL: orc.conf here does not switch it on, and the copy does not record whether the former primary had it on. To have it: INDEPENDENT_APPROVAL=on in orc.conf and  sh orc.sh stop; sh orc.sh start, or an operator:  $(admin_cmd) coordinator-rules on --rule independent_approval --actor NAME"
  fi
  say "TAKE-OVER DONE: this machine is the primary (epoch $NEW), from copy $C. The old runtime is kept as $(basename "${ASIDE:-none}"). Point each agent's Bridge here." ;;
recover)
  # Put things back after a take-over that was cut off (power loss, kill): its record is take-over.journal.
  lock_take
  [ -e "$JOURNAL" ] || [ -L "$JOURNAL" ] || { say "nothing to recover: no unfinished take-over here"; exit 0; }
  journal_blocks || die "a take-over is running here now: wait for it"
  # r3 item 2: the record is parsed as data (the helper checks every field, the confinement of the runtime set aside,
  # and that the epochs fit), never run as shell.
  jtext=$(helper journal "$JOURNAL" "$BASE") || die "$JOURNAL cannot be used (see the line above): nothing was changed; look at it by hand"
  JSTEP=; ROLE0=; EPOCH0=; NEW=; HIGH=; NOW=; C=; ASIDE=; ASIDE_ID=; RTID=
  while IFS= read -r jl; do
    jv=${jl#*=}
    case "${jl%%=*}" in
      J_STEP) JSTEP=$jv ;; J_ROLE0) ROLE0=$jv ;; J_EPOCH0) EPOCH0=$jv ;; J_NEW) NEW=$jv ;; J_HIGH) HIGH=$jv ;;
      J_NOW) NOW=$jv ;; J_COPY) C=$jv ;; J_ASIDE) ASIDE=$jv ;; J_ASIDE_ID) ASIDE_ID=$jv ;; J_RTID) RTID=$jv ;;
    esac
  done <<JEOF
$jtext
JEOF
  role_read
  if [ "$JSTEP" = started ]; then
    # Everything but the timers and the removal of the record was done.
    [ "$ROLE" = primary ] && [ "$EPOCH" = "$NEW" ] \
      || die "$JOURNAL says the take-over had finished, but the role marker says $ROLE at epoch $EPOCH (not primary at $NEW): nothing was changed; look at it by hand"
    timers_set primary || say "$TIMERS_WARN"
    rm -f "$JOURNAL" "$BASE/take-over.names"
    say "RECOVERED: the take-over had finished (this machine is the primary, epoch $NEW); its record is removed and the timers follow the role."
    exit 0
  fi
  if [ "$JSTEP" = switching ] && [ "$(svc_state)" != stopped ]; then
    die "the take-over had reached its switch and the service runs here (or cannot be confirmed stopped): recover does not stop what may be the only primary. Nothing was changed; $JOURNAL is kept: look at it by hand"
  fi
  put_back || die "could not put things back (the service could not be confirmed stopped, or a folder could not be moved); $JOURNAL is kept"
  role_get || die "$RGWHY; $JOURNAL is kept"
  rollback_epoch
  role_write "$ROLE0" "$RBE" "recovered after an unfinished take-over" || die "the role marker $ROLEF could not be written; $JOURNAL is kept"
  timers_set "$ROLE0" || say "$TIMERS_WARN"
  # SHOULD 10: what the cut-off take-over left is removed, and named.
  removed=
  for f in "$BASE/runtime.next.json" "$BASE/take-over-copy-$NOW" "$BASE/take-over-copy-$NOW"-*; do
    [ -e "$f" ] || [ -L "$f" ] || continue
    rm_tree "$f"
    if [ -e "$f" ] || [ -L "$f" ]; then say "WARNING: could not remove $f, which the take-over left (it is kept)"
    else removed="$removed $(basename "$f")"; fi
  done
  rm -f "$JOURNAL" "$BASE/take-over.names"
  say "RECOVERED: this machine is $ROLE0 again (epoch $RBE), its service is stopped (confirmed) and its own runtime is back${KEPT:+; the restored runtime is kept as $(basename "$KEPT")}${removed:+; removed what the take-over left:$removed}. The other machine may have been fenced by the take-over: fail back with  sh orc.sh take-over  there." ;;
timer)
  [ "$(id -u)" = 0 ] && die "never as root: the timer is a systemd user timer of the account that runs Orchestra"
  need_install; lock_take; role_read
  case "$ROLE" in
    primary) TWHAT=ship ;;
    spare|fenced) TWHAT=drill ;;
    *) die "the timer is for a primary (ship) or a spare (drill); this machine is $ROLE" ;;
  esac
  case "$2" in
  on)
    systemctl --user show-environment >/dev/null 2>&1 || die "systemd user services are not available in this session"
    echo on > "$TIMERS" || die "could not write $TIMERS"
    timers_set "$ROLE" || die "the timers could not be set (see the line above)" ;;
  off)
    timer_names "$TWHAT"
    [ -f "$UNITDIR/$TNAME.timer" ] || die "no $TNAME.timer here"
    echo off > "$TIMERS" || die "could not write $TIMERS"
    toff=0; timer_disable ship || toff=1; timer_disable drill || toff=1
    [ $toff -eq 0 ] || die "the timers could not be turned off (see the lines above)"
    say "TIMER OFF. The unit is kept as $TNAME.timer.off" ;;
  *) die "say  sh orc.sh timer on  or  sh orc.sh timer off" ;;
  esac ;;
drill)
  need_install; lock_take; role_read
  case "$ROLE" in spare|fenced) ;; *) die "the drill runs on a spare; this machine is $ROLE" ;; esac
  unit_ensure
  must_be_stopped "the service runs here: a spare is stopped"
  number DRILL_PORT "$DRILL_PORT"; number DRILL_DBPORT "$DRILL_DBPORT"
  DS=$BASE/drill-scratch
  [ -L "$DS" ] && die "$DS is a symbolic link: refused, nothing done"
  [ -e "$DS" ] && [ ! -d "$DS" ] && die "$DS is not a folder: refused, nothing done"
  COPIES=$BASE/copies; C=
  for c in $(ls "$COPIES" 2>/dev/null | grep -E '^[0-9]{8}T[0-9]{6}Z$' | sort -r); do
    if copy_good "$COPIES/$c"; then C=$c; break; fi
    say "copy $c does not check out; passing over it"
  done
  WHEN=$(date -u +'%Y-%m-%d %H:%MZ')
  if [ -z "$C" ]; then printf 'drill %s: FAILED, no copy checks out\n' "$WHEN" > "$BASE/drill.last"; die "no copy checks out"; fi
  STAMP=$(date -u +%Y%m%dT%H%M%SZ); SCR=$DS/$STAMP
  mkdir -p "$DS" && mkdir "$SCR" || die "cannot create $SCR"
  scratch_delete() {
    # Only the exact scratch path this run made: $BASE/drill-scratch/<stamp>, a real folder.
    case "$STAMP" in [0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9]T[0-9][0-9][0-9][0-9][0-9][0-9]Z) ;; *) say "scratch name damaged: NOT deleted"; return 1 ;; esac
    if [ -z "$SCR" ] || [ "$SCR" != "$BASE/drill-scratch/$STAMP" ] || [ -L "$SCR" ] || [ ! -d "$SCR" ] || [ -L "$BASE/drill-scratch" ]; then
      say "the scratch path is not exactly $BASE/drill-scratch/$STAMP as a real folder: NOT deleted"; return 1
    fi
    rm_tree "$SCR"
    [ ! -e "$SCR" ] && [ ! -L "$SCR" ]
  }
  RUN=$SCR/runtime; DPID=
  # O4: a drill whose scratch is not deleted is a FAILED drill, and the line says where the scratch is.
  drill_end() {
    trap "" INT TERM HUP   # f3bu2: a second signal does not cut this off (trap - would let it)
    # r3 item 3: the warm-up and the scratch service are stopped, and seen stopped, before the scratch goes.
    warm_end || { printf 'drill %s: copy %s, %s; FAILED: the warm-up service did not stop, the scratch is kept at %s\n' "$WHEN" "$C" "$1" "$SCR" > "$BASE/drill.last"; cat "$BASE/drill.last"; return 1; }
    if [ -n "$DPID" ]; then
      # q2yk: TERM, 30 seconds, KILL (child_stop, as warm_end), so a scratch service that ignores TERM or is stopped
      # does not hold orc.lock. Its database and web children have PDEATHSIG (office_dolt.after_fork): a KILL ends them.
      child_stop "$DPID" 30
      [ -z "$CSKILL" ] || say "WARNING: the scratch service (pid $DPID) did not stop within 30 seconds of TERM: it was killed"
      if kill -0 "$DPID" 2>/dev/null; then
        printf 'drill %s: copy %s, %s; FAILED: the scratch service (pid %s) did not stop, the scratch is kept at %s\n' "$WHEN" "$C" "$1" "$DPID" "$SCR" > "$BASE/drill.last"
        cat "$BASE/drill.last"; return 1
      fi
    fi
    if scratch_delete; then
      printf 'drill %s: copy %s, %s\n' "$WHEN" "$C" "$1" > "$BASE/drill.last"
      cat "$BASE/drill.last"
      case "$1" in *"check PASSED") return 0 ;; esac
      return 1
    fi
    printf 'drill %s: copy %s, %s; FAILED: the scratch folder was NOT deleted, it is kept at %s\n' "$WHEN" "$C" "$1" "$SCR" > "$BASE/drill.last"
    cat "$BASE/drill.last"
    return 1
  }
  trap 'drill_end "FAILED: interrupted"; exit 1' INT TERM HUP
  "$PY" "$KIT/office_service.py" prepare --root "$RUN" --db-port "$DRILL_DBPORT" > "$LOGS/drill.out" 2>&1 \
    || { drill_end "FAILED: could not prepare the scratch runtime"; exit 1; }
  warm_up "$RUN" "$DRILL_PORT" "$SCR/drill.json" "$SCR/logs" || { drill_end "FAILED: the scratch runtime did not start once"; exit 1; }
  # r3 item 6: a private copy, checked there in full, then moved into the scratch runtime.
  mkdir -p "$RUN/backups" || { drill_end "FAILED: could not create the scratch backups folder"; exit 1; }
  use_copy "$COPIES/$C" "$SCR/copy" "$RUN/backups" "$SCR/names" "$SCR/check.err"; uc=$?
  cat "$SCR/check.err" >> "$LOGS/drill.out" 2>/dev/null
  [ $uc -eq 0 ] || { drill_end "FAILED: the copy does not check out in the private copy made of it (see $LOGS/drill.out)"; exit 1; }
  last=$(tail -n 1 "$SCR/names")
  [ -n "$last" ] || { drill_end "FAILED: the copy lists no complete project"; exit 1; }
  if "$PY" "$KIT/admin.py" --root "$RUN" restore-new --help 2>/dev/null | grep -q -- '--same-name'; then same=yes; else same=no; fi
  # The drill restores the scratch copy into a scratch runtime; the web state comes back too, with every
  # credential revoked: a scratch copy must not be usable.
  "$PY" -I -c "$CONFIG_PY" tunnel "" "$DRILL_PORT" "$RUN" "$BASE" off "" "" > "$SCR/drill.json" || { drill_end "FAILED: could not write the scratch settings"; exit 1; }
  count=0; bad=
  while IFS= read -r n; do
    # Each word quoted (O14): the arguments are built as "$@", never from an unquoted variable.
    if [ "$same" = yes ]; then set -- restore-new "$n" "$n" --same-name; else set -- restore-new "$n" "$n-drill"; fi
    [ "$n" = "$last" ] && set -- "$@" --restore-http-state --credentials revoke
    if "$PY" "$KIT/admin.py" --root "$RUN" "$@" >> "$LOGS/drill.out" 2>&1 < /dev/null; then count=$((count+1)); else bad="$bad $n"; fi
  done < "$SCR/names"
  [ -z "$bad" ] || { drill_end "FAILED: restore failed for$bad (see $LOGS/drill.out)"; exit 1; }
  # q2yk3: from before the fork until DPID names the scratch service a signal is only noted; then it ends the drill. So
  # drill_end never has to ask $!, which until the fork is the warm-up child: that ended long ago, and its number can be
  # another process now, or be given to the scratch service itself. (A command as the trap, never "": a child starts with
  # the default action of a trapped signal, but would ignore an ignored one, and TERM is what ends it.)
  DSIG=; trap 'DSIG=yes' INT TERM HUP
  nohup "$PY" "$KIT/office_service.py" run --root "$RUN" --logs "$SCR/logs" --config "$SCR/drill.json" --port "$DRILL_PORT" --stop-seconds 5 > "$SCR/logs/run.out" 2>&1 9>&- &
  DPID=$!
  trap 'drill_end "FAILED: interrupted"; exit 1' INT TERM HUP
  [ -z "$DSIG" ] || { drill_end "FAILED: interrupted"; exit 1; }
  up=no; i=0; while [ $i -lt 30 ]; do
    sleep 2; i=$((i+1))
    kill -0 "$DPID" 2>/dev/null || break
    out=$("$PY" "$KIT/office_service.py" health --root "$RUN" --port "$DRILL_PORT" 2>&1)
    case "$out" in *db=up*web=up*) up=yes; break ;; esac
  done
  [ "$up" = yes ] || { drill_end "$count projects restored, check FAILED: the scratch service did not come up"; exit 1; }
  if "$PY" "$KIT/tools/office_verify.py" --install-root "$IR" --root "$RUN" --port "$DRILL_PORT" >> "$LOGS/drill.out" 2>&1; then
    drill_end "$count projects restored, check PASSED" || exit 1
  else
    drill_end "$count projects restored, check FAILED (see $LOGS/drill.out)"; exit 1
  fi ;;
*)
  sed -n '2,27p' "$0" ;;
esac
