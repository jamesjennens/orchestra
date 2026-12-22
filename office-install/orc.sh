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
EOF
  echo "Wrote $CONF with the defaults. Read it, change what is wrong, then run the command again."
  exit 0
fi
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

say() { echo "orc: $*"; }
die() { echo "orc: STOPPED: $*" >&2; exit 1; }
# One line of text for a log: every control character (a newline too) becomes a space (KMZX-05).
one_line() { printf '%s' "$1" | tr '[:cntrl:]' ' '; }
managed() { [ -f "$UNIT" ]; }
# kittrial-kmzx r2 O8: running, stopped, or unknown when that cannot be told. Never "stopped" for "could not ask".
svc_state() {
  if managed; then
    sst=$(systemctl --user is-active "$UNITNAME.service" 2>/dev/null)
    case "$sst" in
      active|activating|deactivating|reloading|refreshing) echo running ;;
      inactive|failed) echo stopped ;;
      *) echo unknown ;;
    esac
    return 0
  fi
  # A background process: the recorded pid is alive, is the office service, and is not a finished process
  # awaiting collection. No pid file: it was never started here.
  [ -f "$PIDF" ] || { echo stopped; return 0; }
  sp=$(cat "$PIDF" 2>/dev/null)
  case "$sp" in ''|*[!0-9]*) echo unknown; return 0 ;; esac
  [ -d /proc/self ] || { echo unknown; return 0; }
  [ -r "/proc/$sp/stat" ] || { echo stopped; return 0; }
  [ "$(awk '{print $3}' "/proc/$sp/stat")" = Z ] && { echo stopped; return 0; }
  if tr '\0' ' ' < "/proc/$sp/cmdline" | grep -q office_service.py; then echo running; else echo stopped; fi
}
running() { [ "$(svc_state)" = running ]; }
must_be_stopped() {
  ms=$(svc_state)
  [ "$ms" = stopped ] && return 0
  [ "$ms" = running ] && die "$1"
  die "cannot tell whether the service runs here (systemd did not answer): $1"
}
# Stop the service; 0 only when it is then CONFIRMED stopped (O8).
stop_service() {
  if managed; then systemctl --user stop "$UNITNAME.service" || return 1
  else kill -TERM "$(cat "$PIDF")" 2>/dev/null; fi
  si=0; while [ "$(svc_state)" = running ] && [ $si -lt 30 ]; do sleep 1; si=$((si+1)); done
  [ "$(svc_state)" = stopped ]
}
# The role marker: one line, ROLE EPOCH UTC. ROLE is primary, spare or fenced (a primary the other machine
# took over from). The epoch grows by one at every take-over. KMZX-01: never read through a link, and a marker
# that is there but cannot be read is an error, never "no role".
role_read() {
  ROLE=none; EPOCH=0
  [ -L "$ROLEF" ] && die "the role marker $ROLEF is a symbolic link: refused (it is never followed)"
  if [ -e "$ROLEF" ]; then
    [ -f "$ROLEF" ] && [ -r "$ROLEF" ] || die "the role marker $ROLEF is not a readable file"
    ROLE=; EPOCH=
    { read -r ROLE EPOCH _ < "$ROLEF"; } 2>/dev/null
    [ -n "$ROLE" ] || die "the role marker $ROLEF is damaged or unreadable"
  fi
  case "$ROLE" in primary|spare|fenced|none) ;; *) die "the role marker $ROLEF is damaged" ;; esac
  case "$EPOCH" in ''|*[!0-9]*) die "the role marker $ROLEF is damaged" ;; esac
}
role_write() {
  mkdir -p "$BASE" "$LOGS" || die "cannot create $BASE"
  rm -f "$ROLEF.new"
  printf '%s %s %s\n' "$1" "$2" "$(date -u +%Y-%m-%dT%H:%M:%SZ)" > "$ROLEF.new" && mv "$ROLEF.new" "$ROLEF" || die "could not write $ROLEF"
  echo "$(date -u +%Y-%m-%dT%H:%M:%SZ) $(id -un) role $1 epoch $2: $(one_line "$3")" >> "$LOGS/role.log"
}
role_log() { mkdir -p "$LOGS"; echo "$(date -u +%Y-%m-%dT%H:%M:%SZ) $(id -un) $(one_line "$*")" >> "$LOGS/role.log"; }
# KMZX-03: the other machine's ssh name can never be read as an ssh option, and the remote path holds no quote.
peer_check() {
  case "$PEER" in
    -*|*[!A-Za-z0-9._@:-]*) say "PEER in orc.conf must be an ssh host name (letters, digits, dots, dashes, @ and colons, not beginning with a dash)"; return 1 ;;
  esac
  case "$PEER_ORC" in *\'*) say "PEER_ORC in orc.conf must not hold a quote"; return 1 ;; esac
  [ "$(printf '%s' "$PEER_ORC" | tr -d '[:cntrl:]')" = "$PEER_ORC" ] || { say "PEER_ORC in orc.conf must not hold a control character"; return 1; }
}
# Ask the other machine for its role. Sets PROLE PEPOCH PSVC. 0: a valid answer; 1: no answer (ssh could not
# reach it); 2: it answered, but not with a valid role line (O8: never trusted).
peer_ask() {
  PROLE=; PEPOCH=; PSVC=
  peer_check || die "the other machine is not named safely in orc.conf"
  pout=$(ssh -o BatchMode=yes -o ConnectTimeout=10 -- "$PEER" "sh '$PEER_ORC' role" 2>>"$LOGS/peer.err" < /dev/null)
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
# Fence the other machine at epoch $1. 0 only when it says it is fenced at that epoch with its service
# confirmed stopped (O8).
peer_fence() {
  fout=$(ssh -o BatchMode=yes -o ConnectTimeout=10 -- "$PEER" "sh '$PEER_ORC' fence $1" 2>>"$LOGS/peer.err" < /dev/null) || { printf '%s\n' "$fout" >> "$LOGS/peer.err"; return 1; }
  printf '%s\n' "$fout" >> "$LOGS/peer.err"
  case "$fout" in *"FENCED at epoch $1; service stopped (confirmed)"*) return 0 ;; esac
  return 1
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
# A folder of ours (O12): created 0700 when missing; refused when it is a link, not a folder, or not ours.
private_dir() {
  [ -L "$1" ] && return 1
  if [ ! -e "$1" ]; then mkdir "$1" || return 1; fi
  [ -d "$1" ] && [ -O "$1" ] && chmod 700 "$1"
}

# kittrial-kmzx r2 items 8 and 10 (KMZX-02, O10, O11, O14): what a copy must be before anything reads it.
#   manifest  every line of the ROOT SHA256SUMS is "<sha256>  ./<plain relative path>"; the folder holds only files
#             and folders; the files listed are exactly the regular files present, less the root SHA256SUMS
#   subset    the same lines, and each listed path a regular file reached without a link (other files may be there)
#   records   backup-status.json and backup-copy-run.json pass the kit's own validators, both say complete for the
#             same projects, the run names this status record by its sha256, each sidecar is the one the run wrote,
#             and the current web-state pair is there, as the backup recorded it. Prints the project names.
# Only after "manifest" or "subset" does sha256sum -c read the listed paths.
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
if "manifest" in modes or "subset" in modes:
    present, odd = set(), []
    for folder, dirs, files in os.walk(top):
        for name in dirs + files:
            path = os.path.join(folder, name)
            mode = os.lstat(path).st_mode
            rel = "./" + os.path.relpath(path, top)
            if stat.S_ISREG(mode):
                present.add(rel)
            elif not stat.S_ISDIR(mode):
                odd.append(rel)
    if odd and "manifest" in modes:
        no("it holds something that is not a file or a folder: %r" % odd[0][:80])
    try:
        text = regular("SHA256SUMS").decode("utf-8")
    except UnicodeDecodeError:
        no("SHA256SUMS is not text")
    if not text.endswith("\n"):
        no("SHA256SUMS does not end with a line end")
    listed = {}
    for line in text[:-1].split("\n"):
        found = re.fullmatch(r"([0-9a-f]{64})  (\./[^\x00-\x1f\x7f\\]+)", line)
        if not found:
            no("SHA256SUMS has a line that is not the checksum of a plain path: %r" % line[:80])
        rel = found.group(2)
        if any(part in ("", ".", "..") for part in rel[2:].split("/")):
            no("SHA256SUMS lists a path that is not a plain path inside the copy: %r" % rel[:80])
        if rel in listed:
            no("SHA256SUMS lists %r twice" % rel[:80])
        listed[rel] = found.group(1)
    if "manifest" in modes:
        want = present - {"./SHA256SUMS"}
        if set(listed) != want:
            no("the files present are not the files SHA256SUMS lists (present, not listed: %s; listed, not present: %s)"
               % (sorted(want - set(listed))[:3], sorted(set(listed) - want)[:3]))
    else:
        for rel in sorted(listed):
            if rel not in present:
                no("%r is listed in SHA256SUMS but is not a regular file reached without a link" % rel[:80])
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
warm_up() {
  number PORT "$2"
  "$PY" -I -c "$CONFIG_PY" tunnel "" "$2" "$1" "$BASE" off "" "" > "$3" || return 1
  mkdir -p "$4" || { rm -f "$3"; return 1; }
  nohup "$PY" "$KIT/office_service.py" run --root "$1" --logs "$4" --config "$3" --port "$2" --stop-seconds 5 > "$4/warm-up.out" 2>&1 &
  wpid=$!; wok=no; wi=0
  while [ $wi -lt 30 ]; do
    sleep 2; wi=$((wi+1))
    kill -0 "$wpid" 2>/dev/null || break
    case "$("$PY" "$KIT/office_service.py" health --root "$1" --port "$2" 2>&1)" in *db=up*web=up*) wok=yes; break ;; esac
  done
  kill -TERM "$wpid" 2>/dev/null; wait "$wpid" 2>/dev/null
  rm -f "$3"
  [ "$wok" = yes ]
}
need_install() { [ -x "$PY" ] || die "not installed yet: run  sh orc.sh setup"; }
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
  "$PY" -I -c "$CONFIG_PY" "$MODE" "$ADDRESS" "$PORT" "$RT" "$BASE" "${OWN_PARTY_RULE:-off}" "$SI" "$SH" > "$CFG.new" \
    && mv "$CFG.new" "$CFG" || die "could not write $CFG"
  chmod 600 "$CFG"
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
# What systemd LOADED runs the gate first, and nothing changed on disk since (O6).
unit_loaded_ok() {
  ulv=$(systemctl --user show -p ExecStartPre --value "$UNITNAME.service" 2>/dev/null) || return 1
  case "$ulv" in *"$SELF gate"*) ;; *) return 1 ;; esac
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
timer_enable() {
  timer_names "$1"; TWHAT=$1
  tself=$(sdq "$SELF") && tpath=$(sdq "PATH=$PATH") || die "a path here cannot be written into a systemd unit"
  mkdir -p "$UNITDIR" || die "cannot create $UNITDIR"
  {
    echo "# Written by orc.sh timer on. Orchestra office $TWHAT for $(sdtext "$BASE")"
    echo "[Unit]"
    echo "Description=Orchestra office $TWHAT ($(sdtext "$BASE"))"
    echo
    echo "[Service]"
    echo "Type=oneshot"
    echo "Environment=$tpath"
    echo "ExecStart=/bin/sh $tself $TWHAT"
  } > "$UNITDIR/$TNAME.service"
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
  } > "$UNITDIR/$TNAME.timer"
  rm -f "$UNITDIR/$TNAME.timer.off"
  systemctl --user daemon-reload || die "systemd did not accept $UNITDIR/$TNAME.timer"
  systemctl --user enable --now "$TNAME.timer" || die "could not enable $TNAME.timer"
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
  [ -f "$UNITDIR/$TNAME.timer" ] || return 0
  systemctl --user disable --now "$TNAME.timer" >/dev/null 2>&1 || say "WARNING: systemd could not disable $TNAME.timer"
  mv "$UNITDIR/$TNAME.timer" "$UNITDIR/$TNAME.timer.off" || die "could not rename $TNAME.timer"
  systemctl --user daemon-reload
  say "TIMER OFF: $TNAME.timer (kept as $TNAME.timer.off)"
}
timers_set() {
  [ "$(cat "$TIMERS" 2>/dev/null)" = on ] || return 0
  case "$1" in
    primary) timer_disable drill; timer_enable ship ;;
    spare|fenced) timer_disable ship; timer_enable drill ;;
  esac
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
journal_write() {
  {
    printf 'J_PID=%s\n' "$$"
    printf 'J_STEP=%s\n' "$1"
    printf 'J_ROLE0=%s\nJ_EPOCH0=%s\nJ_NEW=%s\nJ_NOW=%s\nJ_COPY=%s\n' "$ROLE0" "$EPOCH0" "$NEW" "$NOW" "$C"
    printf 'J_ASIDE=%s\n' "$(shq "$ASIDE")"
  } > "$JOURNAL.new" && mv "$JOURNAL.new" "$JOURNAL"
}
# Put the spare back as it was: the service stopped and CONFIRMED stopped, the restored runtime set aside under a
# free name, the spare's own runtime back, the marker as it was. Used by take-over and by recover.
put_back() {
  pb_ok=yes; KEPT=
  pbs=$(svc_state)
  if [ "$pbs" != stopped ]; then stop_service || pb_ok=no; fi
  [ "$(svc_state)" = stopped ] || pb_ok=no
  if [ "$pb_ok" = yes ] && { [ -e "$RT" ] || [ -L "$RT" ]; } && { [ -z "$ASIDE" ] || [ -d "$ASIDE" ]; }; then
    KEPT=$(free_name "$BASE/runtime.next.failed-$NOW") && mv "$RT" "$KEPT" && [ ! -e "$RT" ] || pb_ok=no
  fi
  if [ "$pb_ok" = yes ] && [ -n "$ASIDE" ] && [ -d "$ASIDE" ]; then
    mv "$ASIDE" "$RT" && [ -d "$RT" ] && [ ! -e "$ASIDE" ] || pb_ok=no
  fi
  [ "$pb_ok" = yes ]
}
failed() {
  trap - INT TERM HUP
  put_back; fok=$?
  role_write "$ROLE0" "$EPOCH0" "take-over failed: $1"
  if [ $fok -eq 0 ]; then
    rm -f "$JOURNAL" "$BASE/take-over.names"
    if [ -n "$KEPT" ]; then kept="the restored runtime is kept as $(basename "$KEPT")"; else kept="no restored runtime was left"; fi
    die "TAKE-OVER FAILED: $1. This machine is $ROLE0 again, its service is stopped (confirmed) and its own runtime is back in place; $kept."
  fi
  die "TAKE-OVER FAILED: $1. Putting things back did NOT finish (the service could not be confirmed stopped, or a folder could not be moved). The record is $JOURNAL: once the cause is fixed, run  sh orc.sh recover"
}
# The runtime that now runs is the one this take-over restored: its database paths name it, and it holds every
# restored project (O1, O2).
runtime_ok() {
  "$PY" -I -c 'import json, os, sys
rt, names = sys.argv[1], sys.argv[2]
server = json.load(open(os.path.join(rt, "server.json")))
ok = server.get("data_dir") == os.path.join(rt, "data") \
    and (server.get("listener") or {}).get("socket") == os.path.join(rt, "mysql.sock")
ok = ok and all(os.path.isdir(os.path.join(rt, "projects", n)) for n in open(names).read().split())
sys.exit(0 if ok else 1)' "$RT" "$BASE/take-over.names" 2>/dev/null
}

case "$1" in
setup)
  command -v git >/dev/null || die "no git found; set GITDIR in orc.conf to the folder that holds it"
  case "$(df -PT "$HOME" 2>/dev/null | awk 'NR==2{print $2}')" in nfs*|cifs|smb*|lustre|gpfs|afs) say "WARNING: $HOME looks like a network share; BASE should be on a local disk" ;; esac
  release_file
  mkdir -p "$BASE" "$LOGS" || die "cannot create $BASE"
  if [ -e "$IR/current" ]; then say "already installed; skipping install (use upgrade for a newer release)"
  else "$INSTPY" "$HERE/office_release.py" install --archive "$REL" --sha256 "$SHA" --install-root "$IR" || die "install failed"; fi
  "$INSTPY" "$HERE/office_release.py" verify --install-root "$IR" || die "verify failed"
  number DBPORT "$DBPORT"
  if [ -e "$RT" ]; then say "data folder exists; not preparing it again"
  else "$PY" "$KIT/office_service.py" prepare --root "$RT" --db-port "$DBPORT" || die "prepare failed"; fi
  "$RT/bin/bd" --version >/dev/null 2>&1 || die "the bd program in $RT/bin does not start on this machine"
  write_config
  say "SETUP DONE. Next:  sh orc.sh role primary  (or spare; a one-machine installation sets SINGLE_MACHINE=yes in orc.conf and says primary), then  sh orc.sh user NAME, then  sh orc.sh start" ;;
user)
  need_install; [ -n "$2" ] || die "give a user name:  sh orc.sh user NAME"
  must_be_stopped "stop the service first (sh orc.sh stop): a user made while it runs is lost"
  # Newer kits want the runtime folder named as well, so that they can refuse while a service holds it.
  if grep -q -- '--bootstrap-user needs --root' "$KIT/http_service.py" 2>/dev/null; then
    "$PY" "$KIT/http_service.py" --state "$RT/http-state.json" --root "$RT" --bootstrap-user "$2" || die "could not create the user (this makes the FIRST superuser only; once one exists, add people in the web interface)"
  else
    "$PY" "$KIT/http_service.py" --state "$RT/http-state.json" --bootstrap-user "$2" || die "could not create the user (this makes the FIRST superuser only; once one exists, add people in the web interface)"
  fi ;;
start)
  need_install
  journal_blocks && die "a take-over did not finish here (its record is $JOURNAL): run  sh orc.sh recover  first"
  sst0=$(svc_state)
  [ "$sst0" = running ] && die "already running"
  [ "$sst0" = stopped ] || die "cannot tell whether the service already runs (systemd did not answer)"
  if [ "$2" = --spare-is-stopped ]; then
    reason=$(one_line "$3")
    [ -n "$3" ] || die "say why:  sh orc.sh start --spare-is-stopped \"REASON\""
    role_read
    # kittrial-kmzx r2 O7: bound to THIS start attempt (its pid, which the gate checks is this start, running)
    # and to the current epoch; removed when this start ends, whatever happens.
    trap 'rm -f "$BASE/gate.override"' EXIT
    trap 'exit 1' INT TERM HUP
    printf '%s %s %s\n' "$$" "$EPOCH" "$reason" > "$BASE/gate.override" || die "could not write $BASE/gate.override"
    role_log "start --spare-is-stopped: $reason"
  elif [ -n "$2" ]; then die "start takes no word but  --spare-is-stopped \"REASON\""
  fi
  write_config
  if managed; then
    unit_ensure
  else
    sh "$SELF" gate || die "the role gate refused the start (see the lines above)"
  fi
  if managed; then
    systemctl --user start "$UNITNAME.service" || die "systemd could not start it; see  systemctl --user status $UNITNAME.service"
  else
    nohup "$PY" "$KIT/office_service.py" run --root "$RT" --logs "$LOGS" --config "$CFG" --port "$PORT" --stop-seconds 5 > "$LOGS/run.out" 2>&1 &
    echo $! > "$PIDF"
  fi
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
  sst=$(svc_state)
  [ "$sst" = stopped ] && { say "not running"; exit 0; }
  [ "$sst" = unknown ] && die "cannot tell whether the service runs (systemd did not answer): nothing was stopped"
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
  hc "$PY" "$KIT/office_service.py" health --root "$RT" --port "$PORT" ;;
check)
  need_install; hc "$PY" "$KIT/tools/office_verify.py" --install-root "$IR" --root "$RT" --port "$PORT" ;;
project)
  need_install; [ -n "$2" ] || die "give a project name:  sh orc.sh project NAME"
  running || die "start the service first:  sh orc.sh start"
  command -v git >/dev/null || die "no git found; set GITDIR in orc.conf"
  "$PY" "$KIT/admin.py" --root "$RT" add-project "$2" > "$LOGS/add-project-$2.out" 2>&1 || { tail -5 "$LOGS/add-project-$2.out"; die "project not created; see $LOGS/add-project-$2.out"; }
  say "PROJECT $2 CREATED (details in $LOGS/add-project-$2.out)" ;;
stuck)
  need_install; running || die "start the service first:  sh orc.sh start"
  "$PY" "$KIT/admin.py" --root "$RT" project-creations --attention || die "this release cannot list unfinished creations" ;;
finish)
  need_install; [ -n "$2" ] || die "give the project name:  sh orc.sh finish NAME"
  running || die "start the service first:  sh orc.sh start"
  command -v git >/dev/null || die "no git found; set GITDIR in orc.conf"
  "$PY" "$KIT/admin.py" --root "$RT" finish-project "$2" > "$LOGS/finish-project-$2.out" 2>&1 || { tail -5 "$LOGS/finish-project-$2.out"; die "not finished; see $LOGS/finish-project-$2.out  (if it says the project was not initialized:  sh orc.sh unstick $2 )"; }
  tail -2 "$LOGS/finish-project-$2.out"; say "PROJECT $2 FINISHED (details in $LOGS/finish-project-$2.out)" ;;
unstick)
  need_install; [ -n "$2" ] || die "give the project name:  sh orc.sh unstick NAME"
  running || die "start the service first:  sh orc.sh start"
  # The kit wants a listed operator's name on this command; the coordinator made by coord.sh is one.
  OP=$("$PY" "$KIT/admin.py" --root "$RT" operators list 2>/dev/null | "$PY" -c 'import sys,json; o=json.load(sys.stdin).get("operators") or []; print(o[0] if o else "")' 2>/dev/null)
  [ -n "$OP" ] || die "no operator exists on this server yet; make the coordinator first:  sh coord.sh PROJECT"
  "$PY" "$KIT/admin.py" --root "$RT" remove-creation "$2" --actor "$OP" --reason "set aside with orc.sh unstick by $(id -un)" > "$LOGS/remove-creation-$2.out" 2>&1 || { tail -5 "$LOGS/remove-creation-$2.out"; die "not set aside; see $LOGS/remove-creation-$2.out"; }
  tail -2 "$LOGS/remove-creation-$2.out"; say "CREATION OF $2 SET ASIDE (nothing deleted; the name $2 cannot be used again; details in $LOGS/remove-creation-$2.out)" ;;
backup)
  need_install; running || die "start the service first"
  "$PY" "$KIT/admin.py" --root "$RT" backup --all > "$LOGS/backup.out" 2>&1 || { tail -5 "$LOGS/backup.out"; die "backup failed; see $LOGS/backup.out"; }
  say "BACKUP DONE"; hc "$PY" "$KIT/office_service.py" health --root "$RT" --port "$PORT" ;;
upgrade)
  need_install; must_be_stopped "stop the service first:  sh orc.sh stop"
  release_file
  "$INSTPY" "$HERE/office_release.py" install --archive "$REL" --sha256 "$SHA" --install-root "$IR" || die "install failed; the old release is still in place"
  "$INSTPY" "$HERE/office_release.py" verify --install-root "$IR" || die "verify failed; run  sh orc.sh back"
  unit_ensure
  say "UPGRADED. Now:  sh orc.sh start" ;;
back)
  need_install; must_be_stopped "stop the service first:  sh orc.sh stop"
  "$INSTPY" "$HERE/office_release.py" rollback --install-root "$IR" || die "could not go back"
  "$INSTPY" "$HERE/office_release.py" verify --install-root "$IR" || die "verify failed after going back"
  unit_ensure
  say "BACK ON THE PREVIOUS RELEASE. Now:  sh orc.sh start" ;;
service)
  need_install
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
  role_read
  [ "$ROLE" = primary ] || die "this machine is not the primary (role: $ROLE): NOT SHIPPED"
  unit_ensure
  peer_ask; prc=$?
  [ $prc -eq 1 ] && die "the spare does not answer over ssh: NOT SHIPPED"
  [ $prc -eq 0 ] || die "the spare answered something that is not a role line: NOT SHIPPED"
  if [ "$PROLE" = primary ]; then
    # kittrial-kmzx r2 O9: compare epochs; only a NEWER primary fences this one.
    if [ "$EPOCH" -lt "$PEPOCH" ]; then
      role_write fenced "$PEPOCH" "ship found the other machine primary (epoch $PEPOCH)"
      timers_set fenced
      if [ "$(svc_state)" = stopped ] || stop_service; then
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
  "$PY" "$KIT/admin.py" --root "$RT" backup --all > "$LOGS/ship-backup.out" 2>&1; brc=$?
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
  trap 'rm -rf "$P"; exit 1' INT TERM HUP
  unship() { trap - INT TERM HUP; rm -rf "$P" || say "WARNING: could not remove the staging folder $P"; die "$1: NOT SHIPPED"; }
  if ! "$PY" "$KIT/admin.py" --root "$RT" backup-copy "$OUT" > "$LOGS/ship-copy.out" 2>&1; then
    grep '^backup-copy skipped' "$LOGS/ship-copy.out" >&2
    unship "backup-copy did not copy every project (see the lines above and $LOGS/ship-copy.out)"
  fi
  if ! "$PY" -c 'import json,sys; sys.exit(json.load(open(sys.argv[1])).get("status")!="complete")' "$OUT/backup-copy-run.json" 2>/dev/null; then
    unship "the copy run did not record itself complete (see $LOGS/ship-copy.out)"
  fi
  # O10: both records, the same projects, and the current web-state pair, before anything is published.
  check_copy "$OUT" records > /dev/null || unship "the copy is not a complete copy with the current web state (see the line above)"
  # O11/O14: every file but the root SHA256SUMS; a file that cannot be hashed stops the ship.
  (cd "$OUT" && find . -type f ! -path ./SHA256SUMS -exec sha256sum {} + > "$P/sums.unsorted") || unship "could not write the checksums (a file could not be read)"
  sort -k2 "$P/sums.unsorted" > "$OUT/SHA256SUMS" || unship "could not write the checksums"
  check_copy "$OUT" manifest records > /dev/null || unship "the copy does not check out against its own checksum list"
  (cd "$OUT" && sha256sum -c --quiet --strict SHA256SUMS) > /dev/null 2>&1 || unship "the copy does not check out against its own checksums"
  # O13: the POSIX tar format keeps the nanosecond modification times the kit's generation evidence reads.
  # O14: the status of tar is kept as well as that of ssh.
  ( tar --format=posix -C "$P" -cf - "$STAMP"; echo $? > "$P/tar.rc" ) \
    | ssh -o BatchMode=yes -o ConnectTimeout=20 -- "$PEER" "sh '$PEER_ORC' receive $STAMP" > "$LOGS/ship-send.out" 2>&1; xrc=$?
  if [ "$(cat "$P/tar.rc" 2>/dev/null)" != 0 ] || [ $xrc -ne 0 ]; then
    tail -5 "$LOGS/ship-send.out" >&2
    unship "the spare did not take copy $STAMP (see the lines above and $LOGS/ship-send.out)"
  fi
  trap - INT TERM HUP
  rm -rf "$P" || say "WARNING: could not remove the staging folder $P"
  echo "$STAMP" > "$BASE/ship.last"
  tail -1 "$LOGS/ship-send.out"
  say "SHIPPED $STAMP to the spare" ;;
receive)
  need_install
  role_read
  case "$ROLE" in spare|fenced) ;; *) die "this machine is the $ROLE, not a spare: it takes no copy" ;; esac
  unit_ensure
  must_be_stopped "the service runs here: a machine that takes copies must be stopped"
  STAMP=$2
  case "$STAMP" in
    [0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9]T[0-9][0-9][0-9][0-9][0-9][0-9]Z) ;;
    *) die "receive needs a copy name like 20261222T120000Z" ;;
  esac
  COPIES=$BASE/copies; PART=$BASE/copies/incoming/$STAMP.partial
  private_dir "$COPIES" && private_dir "$COPIES/incoming" || die "$COPIES is not a private folder of this account (a link?)"
  [ -e "$COPIES/$STAMP" ] && die "copy $STAMP is already here; it is not replaced"
  mkdir "$PART" || die "cannot create $PART"
  # KMZX-06: an interrupted receive leaves nothing behind.
  trap 'rm -rf "$PART" "$PART.check"; exit 1' INT TERM HUP
  refuse() {
    trap - INT TERM HUP
    rm -rf "$PART" "$PART.check"
    die "copy $STAMP REFUSED: $1"
  }
  tar -xf - -C "$PART" --no-same-owner || refuse "it did not arrive whole"
  [ "$(ls -A "$PART")" = "$STAMP" ] || refuse "it holds something other than the folder $STAMP"
  [ -z "$(find "$PART" ! -type f ! -type d)" ] || refuse "it holds something that is not a file or a folder"
  D=$PART/$STAMP
  [ -f "$D/SHA256SUMS" ] || refuse "it has no SHA256SUMS"
  # O15: exactly 0700 folders and 0600 files, owned by this account, across the whole copy.
  find "$D" -type d -exec chmod 700 {} + && find "$D" -type f -exec chmod 600 {} + || refuse "its modes could not be set"
  [ -z "$(find "$D" \( -type d ! -perm 700 \) -o \( -type f ! -perm 600 \) -o ! -user "$(id -u)")" ] || refuse "its modes or owner are not 0700/0600 and this account"
  # KMZX-02/O11/O10: the manifest and the records BEFORE sha256sum reads any listed path.
  check_copy "$D" manifest records > /dev/null 2> "$PART.check" || { cat "$PART.check" >&2; refuse "its file list or its records do not check out"; }
  (cd "$D" && sha256sum -c --quiet --strict SHA256SUMS) > "$PART.check" 2>&1 || { cat "$PART.check" >&2; refuse "the checksums do not match"; }
  rm -f "$PART.check"
  "$PY" -c 'import json,sys; sys.exit(json.load(open(sys.argv[1])).get("status")!="complete")' "$D/backup-copy-run.json" 2>/dev/null \
    || refuse "its backup-copy-run.json is missing or does not say complete"
  count=$(grep -c '' "$D/SHA256SUMS")
  mv "$D" "$COPIES/$STAMP" || refuse "could not move it into $COPIES"
  trap - INT TERM HUP
  rmdir "$PART" || say "WARNING: could not remove $PART"
  echo "$STAMP" > "$COPIES/last.new" && mv "$COPIES/last.new" "$COPIES/last" || die "copy $STAMP is kept, but $COPIES/last could not be written"
  KEEP=48; notgone=
  n=$(ls "$COPIES" | grep -c -E '^[0-9]{8}T[0-9]{6}Z$')
  if [ "$n" -gt "$KEEP" ]; then
    for old in $(ls "$COPIES" | grep -E '^[0-9]{8}T[0-9]{6}Z$' | sort | head -n $((n-KEEP))); do
      rm -rf "$COPIES/$old" 2>/dev/null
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
  { [ -e "$ROLEF" ] || [ -L "$ROLEF" ]; } && die "the role is already set ($(cat "$ROLEF" 2>/dev/null)); it changes only through take-over"
  # O6: a unit that predates the gate is migrated and verified before this machine joins the pair.
  unit_ensure
  role_write "$2" 1 "set by hand"
  say "ROLE $2" ;;
gate)
  # Runs before every start: by orc.sh start, and by systemd (ExecStartPre), so a reboot cannot skip it.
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
    say "gate: primary, a one-machine installation (SINGLE_MACHINE=yes)"; exit 0
  fi
  [ "$SINGLE_MACHINE" = yes ] && die "SINGLE_MACHINE=yes, but PEER names another machine in orc.conf: say which"
  peer_ask; prc=$?
  if [ $prc -eq 0 ]; then
    if [ "$PROLE" = primary ]; then
      if [ "$PEPOCH" -gt "$EPOCH" ]; then
        role_write fenced "$PEPOCH" "the gate found the other machine primary at a newer epoch"
        die "the other machine took over (epoch $PEPOCH, ours $EPOCH): this one is now fenced and stays stopped"
      fi
      die "the other machine also says primary (epoch $PEPOCH, ours $EPOCH): both must never run; nothing started"
    fi
    [ "$PSVC" = stopped ] || die "the other machine ($PROLE) has its service running, or cannot say it is stopped ($PSVC): nothing started"
    rm -f "$BASE/status.line"
    say "gate: primary (epoch $EPOCH); the other machine is $PROLE and stopped"; exit 0
  fi
  [ $prc -eq 1 ] || die "the other machine answered something that is not a role line: nothing started"
  # O7: an override counts only for the start that wrote it, while that start runs, at this epoch; it is used up.
  if [ -f "$BASE/gate.override" ] && [ ! -L "$BASE/gate.override" ]; then
    opid=; oepoch=; oreason=
    { read -r opid oepoch oreason < "$BASE/gate.override"; } 2>/dev/null
    rm -f "$BASE/gate.override"
    ocmd=
    case "$opid" in ''|*[!0-9]*) ;; *) [ -r "/proc/$opid/cmdline" ] && ocmd=$(tr '\0' ' ' < "/proc/$opid/cmdline") ;; esac
    case "$ocmd" in
      *"$ME start --spare-is-stopped "*)
        if [ "$oepoch" = "$EPOCH" ]; then
          role_log "gate: the other machine does not answer; started on the typed reason: $oreason"
          rm -f "$BASE/status.line"
          say "gate: the other machine does not answer; started on the typed reason"; exit 0
        fi ;;
    esac
    role_log "gate: an override was there, but not from a start running now at epoch $EPOCH: ignored"
  fi
  echo 'primary: NOT STARTED, spare unreachable; type: sh orc.sh start --spare-is-stopped "reason"' > "$BASE/status.line"
  role_log "gate: refused, the other machine does not answer"
  die 'primary: NOT STARTED, spare unreachable; type: sh orc.sh start --spare-is-stopped "reason"' ;;
fence)
  # Run over ssh by the other machine's take-over (or by a newer primary's ship): this one becomes fenced and stops.
  E=$2
  case "$E" in ''|*[!0-9]*) die "fence needs an epoch" ;; esac
  role_read
  [ "$E" -gt "$EPOCH" ] || die "fence epoch $E is not newer than ours ($EPOCH)"
  # The marker first, so no start passes the gate from here on; then the stop, CONFIRMED (O8).
  role_write fenced "$E" "fenced by the other machine at epoch $E"
  unit_ensure
  timers_set fenced
  if [ "$(svc_state)" != stopped ]; then
    stop_service || die "FENCE INCOMPLETE: marked fenced at epoch $E, but the service is still running (the stop failed or cannot be confirmed)"
  fi
  say "FENCED at epoch $E; service stopped (confirmed)" ;;
take-over)
  need_install
  OFF=; CRED=keep; shift
  while [ $# -gt 0 ]; do
    case "$1" in
      --primary-is-off) [ -n "$2" ] || die "say why:  sh orc.sh take-over --primary-is-off \"REASON\""; OFF=$(one_line "$2"); shift 2 ;;
      --revoke-credentials) CRED=revoke; shift ;;
      *) die "take-over takes  --primary-is-off \"REASON\"  and  --revoke-credentials  only" ;;
    esac
  done
  journal_blocks && die "a take-over did not finish here (its record is $JOURNAL): run  sh orc.sh recover  first"
  [ -e "$JOURNAL" ] && die "a take-over is running here now"
  role_read; ROLE0=$ROLE; EPOCH0=$EPOCH
  case "$ROLE" in
    spare|fenced) ;;
    primary) die "this machine is already the primary (epoch $EPOCH): a second take-over is refused; fail back first" ;;
    *) die "no role set on this machine" ;;
  esac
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
  NOW=$(date -u +%Y%m%dT%H%M%SZ); ASIDE=
  # O1: the projects are restored at the runtime's final location, $RT, so every absolute path the kit persists
  # (server.json, each project's backup target) is already right; the spare's own runtime is set aside first,
  # under a name that replaces nothing (O2).
  if [ -e "$RT" ] || [ -L "$RT" ]; then ASIDE=$(free_name "$BASE/runtime.spare-$NOW") || die "no free name for runtime.spare-$NOW. Nothing was changed."; fi
  ( set -C; : > "$JOURNAL" ) 2>/dev/null || die "a take-over is running here now"
  journal_write begin || { rm -f "$JOURNAL"; die "could not write $JOURNAL. Nothing was changed."; }
  trap 'failed "interrupted"' INT TERM HUP
  if [ -n "$ASIDE" ]; then
    mv "$RT" "$ASIDE" && [ -d "$ASIDE" ] && [ ! -e "$RT" ] || failed "could not set $RT aside as $(basename "$ASIDE")"
  fi
  journal_write restoring || failed "could not write $JOURNAL"
  : > "$LOGS/take-over-http.out"
  "$PY" "$KIT/office_service.py" prepare --root "$RT" --db-port "$DBPORT" >> "$LOGS/take-over.out" 2>&1 || failed "could not prepare $RT"
  RTID=$(ls -di "$RT" | awk '{print $1}')
  warm_up "$RT" "$PORT" "$BASE/runtime.next.json" "$LOGS/take-over-warm-up" || failed "the new runtime did not start once (see $LOGS/take-over-warm-up)"
  mkdir -p "$RT/backups" && cp -pR "$COPIES/$C/." "$RT/backups/" || failed "could not copy $C into $RT"
  # Just before use: the copy as it now lies in the runtime (KMZX-02/O10/O14).
  check_copy "$RT/backups" subset records > "$BASE/take-over.names" 2> "$LOGS/take-over-check.err" \
    || failed "copy $C does not check out where it was copied (see $LOGS/take-over-check.err)"
  (cd "$RT/backups" && sha256sum -c --quiet --strict SHA256SUMS) >> "$LOGS/take-over-check.err" 2>&1 \
    || failed "copy $C does not check out where it was copied (see $LOGS/take-over-check.err)"
  rm -f "$RT/backups/SHA256SUMS"
  last=$(tail -n 1 "$BASE/take-over.names")
  [ -n "$last" ] || failed "copy $C lists no complete project"
  : > "$LOGS/take-over-restore.out"
  while IFS= read -r n; do
    if [ "$n" = "$last" ]; then
      "$PY" "$KIT/admin.py" --root "$RT" restore-new "$n" "$n" --same-name --restore-http-state --credentials "$CRED" > "$LOGS/take-over-http.out" 2>&1 < /dev/null \
        || { cat "$LOGS/take-over-http.out" >> "$LOGS/take-over-restore.out"; failed "the restore of $n (with the web state) failed; see $LOGS/take-over-restore.out"; }
      cat "$LOGS/take-over-http.out" >> "$LOGS/take-over-restore.out"
    else
      "$PY" "$KIT/admin.py" --root "$RT" restore-new "$n" "$n" --same-name >> "$LOGS/take-over-restore.out" 2>&1 < /dev/null \
        || failed "the restore of $n failed; see $LOGS/take-over-restore.out"
    fi
  done < "$BASE/take-over.names"
  # The other machine is fenced now, just before the switch; when it answered, a failed fence stops everything (O8).
  if peer_fence "$NEW"; then
    role_log "take-over: the other machine is fenced at epoch $NEW, its service confirmed stopped"
  elif [ "$PEERUP" = yes ]; then
    failed "the other machine answered, but could not be fenced at epoch $NEW (see $LOGS/peer.err)"
  else
    role_log "take-over: could not fence the other machine (it does not answer; its own gate refuses it at start)"
  fi
  journal_write switching || failed "could not write $JOURNAL"
  role_write primary "$NEW" "take-over from copy $C ($how)"
  # O3: the promoted machine runs under systemd with the gate, like the primary it replaces.
  if ! managed; then
    if service_install; then say "this machine had no service unit: installed, enabled and verified ($UNIT)"
    else say "WARNING: systemd user services cannot be used here: the service runs as a background process and will NOT start after a reboot"; fi
  fi
  if [ -n "$OFF" ]; then sh "$SELF" start --spare-is-stopped "take-over: $OFF"; else sh "$SELF" start; fi || failed "the service did not start"
  [ "$(svc_state)" = running ] || failed "the service is not running after its start"
  [ "$(ls -di "$RT" | awk '{print $1}')" = "$RTID" ] && runtime_ok || failed "the runtime that runs is not the one this take-over restored"
  timers_set primary
  trap - INT TERM HUP
  rm -f "$JOURNAL" "$BASE/take-over.names"
  # O5: this run's evidence only, and what it cannot show.
  echo "What the web-state restore says came back enabled or live since copy $C (revoke these again by hand if they should stay off):"
  cat "$LOGS/take-over-http.out"
  echo "Not in it: any credential revoked or changed on the former primary after copy $C was taken ($(stamp_time "$C") here, $C UTC). This copy cannot show those. Take them from the former primary's own record (its web state and audit, once it can be read) and revoke them again here."
  say "TAKE-OVER DONE: this machine is the primary (epoch $NEW), from copy $C. The old runtime is kept as $(basename "${ASIDE:-none}"). Point each agent's Bridge here." ;;
recover)
  # Put things back after a take-over that was cut off (power loss, kill): its record is take-over.journal.
  [ -e "$JOURNAL" ] || [ -L "$JOURNAL" ] || { say "nothing to recover: no unfinished take-over here"; exit 0; }
  journal_blocks || die "a take-over is running here now: wait for it"
  [ -f "$JOURNAL" ] && [ ! -L "$JOURNAL" ] || die "$JOURNAL is not a regular file: look at it by hand"
  J_ROLE0=; J_EPOCH0=; J_NOW=; J_ASIDE=
  . "$JOURNAL"
  ROLE0=$J_ROLE0; EPOCH0=$J_EPOCH0; NOW=$J_NOW; ASIDE=$J_ASIDE
  case "$ROLE0" in spare|fenced) ;; *) die "$JOURNAL is damaged (role $ROLE0): look at it by hand" ;; esac
  case "$EPOCH0" in ''|*[!0-9]*) die "$JOURNAL is damaged (epoch $EPOCH0): look at it by hand" ;; esac
  case "$NOW" in [0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9]T[0-9][0-9][0-9][0-9][0-9][0-9]Z) ;; *) die "$JOURNAL is damaged: look at it by hand" ;; esac
  put_back || die "could not put things back (the service could not be confirmed stopped, or a folder could not be moved); $JOURNAL is kept"
  role_write "$ROLE0" "$EPOCH0" "recovered after an unfinished take-over"
  rm -f "$JOURNAL" "$BASE/take-over.names"
  say "RECOVERED: this machine is $ROLE0 again, its service is stopped (confirmed) and its own runtime is back${KEPT:+; the restored runtime is kept as $(basename "$KEPT")}. The other machine may have been fenced by the take-over: fail back with  sh orc.sh take-over  there." ;;
timer)
  [ "$(id -u)" = 0 ] && die "never as root: the timer is a systemd user timer of the account that runs Orchestra"
  need_install; role_read
  case "$ROLE" in
    primary) TWHAT=ship ;;
    spare|fenced) TWHAT=drill ;;
    *) die "the timer is for a primary (ship) or a spare (drill); this machine is $ROLE" ;;
  esac
  case "$2" in
  on)
    systemctl --user show-environment >/dev/null 2>&1 || die "systemd user services are not available in this session"
    echo on > "$TIMERS" || die "could not write $TIMERS"
    timers_set "$ROLE" ;;
  off)
    timer_names "$TWHAT"
    [ -f "$UNITDIR/$TNAME.timer" ] || die "no $TNAME.timer here"
    echo off > "$TIMERS" || die "could not write $TIMERS"
    timer_disable ship; timer_disable drill
    say "TIMER OFF. The unit is kept as $TNAME.timer.off" ;;
  *) die "say  sh orc.sh timer on  or  sh orc.sh timer off" ;;
  esac ;;
drill)
  need_install; role_read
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
  if [ -z "$C" ]; then echo "drill $WHEN: FAILED, no copy checks out" > "$BASE/drill.last"; die "no copy checks out"; fi
  STAMP=$(date -u +%Y%m%dT%H%M%SZ); SCR=$DS/$STAMP
  mkdir -p "$DS" && mkdir "$SCR" || die "cannot create $SCR"
  scratch_delete() {
    # Only the exact scratch path this run made: $BASE/drill-scratch/<stamp>, a real folder.
    case "$STAMP" in [0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9]T[0-9][0-9][0-9][0-9][0-9][0-9]Z) ;; *) say "scratch name damaged: NOT deleted"; return 1 ;; esac
    if [ -z "$SCR" ] || [ "$SCR" != "$BASE/drill-scratch/$STAMP" ] || [ -L "$SCR" ] || [ ! -d "$SCR" ] || [ -L "$BASE/drill-scratch" ]; then
      say "the scratch path is not exactly $BASE/drill-scratch/$STAMP as a real folder: NOT deleted"; return 1
    fi
    rm -rf "$SCR"
    [ ! -e "$SCR" ] && [ ! -L "$SCR" ]
  }
  RUN=$SCR/runtime; DPID=
  # O4: a drill whose scratch is not deleted is a FAILED drill, and the line says where the scratch is.
  drill_end() {
    trap - INT TERM HUP
    [ -n "$DPID" ] && kill -TERM "$DPID" 2>/dev/null && wait "$DPID" 2>/dev/null
    if scratch_delete; then
      echo "drill $WHEN: copy $C, $1" > "$BASE/drill.last"
      cat "$BASE/drill.last"
      case "$1" in *"check PASSED") return 0 ;; esac
      return 1
    fi
    echo "drill $WHEN: copy $C, $1; FAILED: the scratch folder was NOT deleted, it is kept at $SCR" > "$BASE/drill.last"
    cat "$BASE/drill.last"
    return 1
  }
  trap 'drill_end "FAILED: interrupted"; exit 1' INT TERM HUP
  "$PY" "$KIT/office_service.py" prepare --root "$RUN" --db-port "$DRILL_DBPORT" > "$LOGS/drill.out" 2>&1 \
    || { drill_end "FAILED: could not prepare the scratch runtime"; exit 1; }
  warm_up "$RUN" "$DRILL_PORT" "$SCR/drill.json" "$SCR/logs" || { drill_end "FAILED: the scratch runtime did not start once"; exit 1; }
  mkdir -p "$RUN/backups" && cp -pR "$COPIES/$C/." "$RUN/backups/" || { drill_end "FAILED: could not copy it"; exit 1; }
  check_copy "$RUN/backups" subset records > "$SCR/names" 2>> "$LOGS/drill.out" \
    && (cd "$RUN/backups" && sha256sum -c --quiet --strict SHA256SUMS) >> "$LOGS/drill.out" 2>&1 \
    || { drill_end "FAILED: the copy does not check out where it was copied (see $LOGS/drill.out)"; exit 1; }
  rm -f "$RUN/backups/SHA256SUMS"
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
  nohup "$PY" "$KIT/office_service.py" run --root "$RUN" --logs "$SCR/logs" --config "$SCR/drill.json" --port "$DRILL_PORT" --stop-seconds 5 > "$SCR/logs/run.out" 2>&1 &
  DPID=$!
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
