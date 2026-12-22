#!/bin/sh
# Orchestra office set-up helper. Lives beside the release file. It deletes only its own ship staging
# folders and, on the spare, the copies beyond the newest 48, each by its exact path, never by a pattern.
#   sh orc.sh setup      install the release, verify it, prepare the data folder, write the settings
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
# Settings: edit orc.conf beside this file (created by the first run with the defaults below).

HERE=$(cd "$(dirname "$0")" && pwd)
CONF=$HERE/orc.conf
if [ ! -f "$CONF" ]; then
  cat > "$CONF" <<EOF
# Orchestra office settings. One per line, no spaces around =.
# Where everything goes (install, data, logs). Must be on a local disk, not a network share.
BASE=$HOME/orchestra-office
# Web port, and the database port (database is reachable from this machine only).
PORT=7443
DBPORT=13307
# A folder holding a git program, put in front of PATH. Empty if git is already on PATH.
GITDIR=
# How the web interface is reached: tunnel (this machine only, through ssh -L), https, or http.
MODE=tunnel
# For https and http: the name or address other machines use for this server.
ADDRESS=$(hostname -f 2>/dev/null || hostname)
# Optional rule, off unless this says on: nobody approves work of their own account, their own agents or a
# worker credential they issued (a second owner account is then needed to approve). Needs release caab668 or later.
OWN_PARTY_RULE=off
# Web sign-in: minutes without activity before a person is signed out, and the most hours one sign-in lasts.
SESSION_IDLE_MINUTES=480
SESSION_HOURS=12
# Two machines (sh orc.sh ship): the ssh name of the spare machine, and the path of orc.sh on it.
# Both empty on a machine that does not ship.
SPARE=
SPARE_ORC=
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
umask 077

say() { echo "orc: $*"; }
die() { echo "orc: STOPPED: $*" >&2; exit 1; }
managed() { [ -f "$UNIT" ]; }
running() {
  # As a systemd user service: what systemd says. Otherwise: the recorded pid is alive, is the office service,
  # and is not a finished process awaiting collection.
  if managed; then systemctl --user is-active --quiet "$UNITNAME.service"; return $?; fi
  [ -f "$PIDF" ] || return 1
  p=$(cat "$PIDF"); [ -r "/proc/$p/stat" ] || return 1
  [ "$(awk '{print $3}' "/proc/$p/stat")" = Z ] && return 1
  tr '\0' ' ' < "/proc/$p/cmdline" | grep -q office_service.py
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
  if [ "$MODE" != tunnel ] && ! grep -q allow_plaintext_on_network "$KIT/office_service.py" 2>/dev/null; then
    die "this release only supports MODE=tunnel; set MODE=tunnel in orc.conf (https and http need a later release)"
  fi
  case "$MODE" in
    tunnel) printf '{"schema_version":1,"http_host":"127.0.0.1","http_state":"%s/http-state.json","trusted_proxies":["127.0.0.1"],"public_url":"http://localhost:%s"}\n' "$RT" "$PORT" > "$CFG" ;;
    https)
      command -v openssl >/dev/null || die "MODE=https needs openssl on this machine; use MODE=tunnel or MODE=http in orc.conf"
      if [ ! -f "$BASE/cert.pem" ]; then
        case "$ADDRESS" in *[!0-9.]*) SAN="DNS:$ADDRESS" ;; *) SAN="IP:$ADDRESS" ;; esac
        printf '[req]\ndistinguished_name=dn\nx509_extensions=v3\nprompt=no\n[dn]\nCN=orchestra-office\n[v3]\nsubjectAltName=%s\n' "$SAN" > "$BASE/cert.cnf"
        openssl req -x509 -newkey rsa:2048 -nodes -days 730 -keyout "$BASE/key.pem" -out "$BASE/cert.pem" -config "$BASE/cert.cnf" 2>/dev/null \
          || die "openssl could not make the certificate"
        chmod 600 "$BASE/key.pem"
      fi
      printf '{"schema_version":1,"http_host":"0.0.0.0","cert":"%s/cert.pem","key":"%s/key.pem","http_state":"%s/http-state.json","public_url":"https://%s:%s"}\n' "$BASE" "$BASE" "$RT" "$ADDRESS" "$PORT" > "$CFG" ;;
    http) printf '{"schema_version":1,"http_host":"0.0.0.0","allow_plaintext_on_network":true,"http_state":"%s/http-state.json","public_url":"http://%s:%s"}\n' "$RT" "$ADDRESS" "$PORT" > "$CFG" ;;
    *) die "MODE in orc.conf must be tunnel, https or http" ;;
  esac
  case "${OWN_PARTY_RULE:-off}" in
    off) ;;
    on) grep -q approval_by_another_party "$KIT/office_service.py" 2>/dev/null || die "OWN_PARTY_RULE=on in orc.conf needs a later release than the one installed; set it to off, or upgrade"
        sed 's/^{"schema_version":1,/{"schema_version":1,"approval_by_another_party":true,/' "$CFG" > "$CFG.new" && mv "$CFG.new" "$CFG" || die "could not write $CFG"
        grep -q '"approval_by_another_party":true' "$CFG" || die "could not put the rule into $CFG" ;;
    *) die "OWN_PARTY_RULE in orc.conf must be on or off" ;;
  esac
  # Web sign-in limits (2026-10-20). An orc.conf written before these lines gets the same defaults: 8 hours
  # without activity, 12 hours at most. A release without the settings (before 1017g) is left as it was.
  if grep -q session_idle_minutes "$KIT/office_service.py" 2>/dev/null; then
    SI=${SESSION_IDLE_MINUTES:-480}; SH=${SESSION_HOURS:-12}
    case "$SI" in ''|*[!0-9]*) die "SESSION_IDLE_MINUTES in orc.conf must be a whole number of minutes" ;; esac
    case "$SH" in ''|*[!0-9]*) die "SESSION_HOURS in orc.conf must be a whole number of hours" ;; esac
    sed "s/^{\"schema_version\":1,/{\"schema_version\":1,\"session_idle_minutes\":$SI,\"session_absolute_hours\":$SH,/" "$CFG" > "$CFG.new" && mv "$CFG.new" "$CFG" || die "could not write $CFG"
    grep -q "\"session_idle_minutes\":$SI," "$CFG" || die "could not put the sign-in limits into $CFG"
  fi
  chmod 600 "$CFG"
}
address_line() {
  case "$MODE" in
    tunnel) say "open http://localhost:$PORT  after:  ssh -L $PORT:127.0.0.1:$PORT $(hostname)" ;;
    https) say "open https://$ADDRESS:$PORT  (the browser warns once about the certificate)" ;;
    http) say "open http://$ADDRESS:$PORT  (plain HTTP: passwords cross the network unencrypted)" ;;
  esac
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
  if [ -e "$RT" ]; then say "data folder exists; not preparing it again"
  else "$PY" "$KIT/office_service.py" prepare --root "$RT" --db-port "$DBPORT" || die "prepare failed"; fi
  "$RT/bin/bd" --version >/dev/null 2>&1 || die "the bd program in $RT/bin does not start on this machine"
  write_config
  say "SETUP DONE. Next:  sh orc.sh user NAME   then   sh orc.sh start" ;;
user)
  need_install; [ -n "$2" ] || die "give a user name:  sh orc.sh user NAME"
  running && die "stop the service first (sh orc.sh stop): a user made while it runs is lost"
  # Newer kits want the runtime folder named as well, so that they can refuse while a service holds it.
  if grep -q -- '--bootstrap-user needs --root' "$KIT/http_service.py" 2>/dev/null; then
    "$PY" "$KIT/http_service.py" --state "$RT/http-state.json" --root "$RT" --bootstrap-user "$2" || die "could not create the user (this makes the FIRST superuser only; once one exists, add people in the web interface)"
  else
    "$PY" "$KIT/http_service.py" --state "$RT/http-state.json" --bootstrap-user "$2" || die "could not create the user (this makes the FIRST superuser only; once one exists, add people in the web interface)"
  fi ;;
start)
  need_install; running && die "already running"
  write_config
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
  running || { say "not running"; exit 0; }
  if managed; then systemctl --user stop "$UNITNAME.service" || die "systemd could not stop it; see  systemctl --user status $UNITNAME.service"
  else kill -TERM "$(cat "$PIDF")"; fi
  i=0; while running && [ $i -lt 30 ]; do sleep 1; i=$((i+1)); done
  running && die "still running after 30 seconds"
  say "STOPPED" ;;
status)
  need_install
  if managed; then how="systemd user service $UNITNAME"; else how="background process, pid $(cat "$PIDF" 2>/dev/null)"; fi
  running && say "service is running ($how)" || say "service is NOT running"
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
  need_install; running && die "stop the service first:  sh orc.sh stop"
  release_file
  "$INSTPY" "$HERE/office_release.py" install --archive "$REL" --sha256 "$SHA" --install-root "$IR" || die "install failed; the old release is still in place"
  "$INSTPY" "$HERE/office_release.py" verify --install-root "$IR" || die "verify failed; run  sh orc.sh back"
  say "UPGRADED. Now:  sh orc.sh start" ;;
back)
  need_install; running && die "stop the service first:  sh orc.sh stop"
  "$INSTPY" "$HERE/office_release.py" rollback --install-root "$IR" || die "could not go back"
  "$INSTPY" "$HERE/office_release.py" verify --install-root "$IR" || die "verify failed after going back"
  say "BACK ON THE PREVIOUS RELEASE. Now:  sh orc.sh start" ;;
service)
  need_install
  case "$2" in
  on)
    managed && die "already a systemd user service ($UNIT)"
    running && die "stop the service first:  sh orc.sh stop"
    systemctl --user show-environment >/dev/null 2>&1 || die "systemd user services are not available in this session"
    L=$(loginctl show-user "$(id -un)" -p Linger 2>/dev/null | cut -d= -f2)
    [ "$L" = yes ] || die "lingering is off for $(id -un), so the service would stop when you log out. Turn it on first:  loginctl enable-linger"
    mkdir -p "$UNITDIR" || die "cannot create $UNITDIR"
    write_config
    {
      echo "# Written by orc.sh service on. Orchestra office service for $BASE"
      echo "[Unit]"
      echo "Description=Orchestra office service ($BASE, port $PORT)"
      echo "After=network.target"
      echo
      echo "[Service]"
      echo "Type=simple"
      echo "Environment=PATH=$PATH"
      echo "ExecStart=$PY $KIT/office_service.py run --root $RT --logs $LOGS --config $CFG --port $PORT --stop-seconds 5"
      echo "KillMode=mixed"
      echo "TimeoutStopSec=30"
      echo "Restart=on-failure"
      echo "RestartSec=5"
      echo "UMask=0077"
      echo
      echo "[Install]"
      echo "WantedBy=default.target"
    } > "$UNIT"
    systemctl --user daemon-reload || die "systemd did not accept $UNIT"
    systemctl --user enable "$UNITNAME.service" >/dev/null 2>&1 || die "could not enable $UNITNAME.service"
    say "SERVICE ON. It will start after a reboot and restart if it dies. Now:  sh orc.sh start"
    say "if PORT, MODE or BASE in orc.conf change later:  sh orc.sh stop, service off, service on, start" ;;
  off)
    managed || die "not a systemd user service"
    running && die "stop the service first:  sh orc.sh stop"
    systemctl --user disable "$UNITNAME.service" >/dev/null 2>&1
    mv "$UNIT" "$UNIT.off" || die "could not rename $UNIT"
    systemctl --user daemon-reload
    say "SERVICE OFF. The unit is kept as $UNIT.off. Now:  sh orc.sh start  (plain background start)" ;;
  *) die "say  sh orc.sh service on  or  sh orc.sh service off" ;;
  esac ;;
ship)
  need_install
  [ -n "${SPARE:-}" ] || die "no spare named: set SPARE in orc.conf to the ssh name of the spare machine: NOT SHIPPED"
  [ -n "${SPARE_ORC:-}" ] || die "set SPARE_ORC in orc.conf to the path of orc.sh on the spare: NOT SHIPPED"
  case "$SPARE_ORC" in *\'*) die "SPARE_ORC in orc.conf must not hold a quote: NOT SHIPPED" ;; esac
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
  STAMP=$(date -u +%Y%m%dT%H%M%SZ); OUT=$BASE/ship/$STAMP
  mkdir -p "$BASE/ship" || die "cannot create $BASE/ship: NOT SHIPPED"
  [ -e "$OUT" ] && die "$OUT already exists (two ships in one second?): NOT SHIPPED"
  if ! "$PY" "$KIT/admin.py" --root "$RT" backup-copy "$OUT" > "$LOGS/ship-copy.out" 2>&1; then
    grep '^backup-copy skipped' "$LOGS/ship-copy.out" >&2
    rm -rf "$OUT"
    die "backup-copy did not copy every project (see the lines above and $LOGS/ship-copy.out): NOT SHIPPED"
  fi
  if ! "$PY" -c 'import json,sys; sys.exit(json.load(open(sys.argv[1])).get("status")!="complete")' "$OUT/backup-copy-run.json" 2>/dev/null; then
    rm -rf "$OUT"
    die "the copy run did not record itself complete (see $LOGS/ship-copy.out): NOT SHIPPED"
  fi
  if ! (cd "$OUT" && find . -type f ! -name SHA256SUMS -exec sha256sum {} + | sort -k2 > SHA256SUMS); then
    rm -rf "$OUT"
    die "could not write the checksums: NOT SHIPPED"
  fi
  if ! tar -C "$BASE/ship" -cf - "$STAMP" | ssh -o BatchMode=yes -o ConnectTimeout=20 "$SPARE" "sh '$SPARE_ORC' receive $STAMP" > "$LOGS/ship-send.out" 2>&1; then
    tail -5 "$LOGS/ship-send.out" >&2
    rm -rf "$OUT"
    die "the spare did not take copy $STAMP (see the lines above and $LOGS/ship-send.out): NOT SHIPPED"
  fi
  rm -rf "$OUT"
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
  COPIES=$BASE/copies; PART=$BASE/copies/incoming/$STAMP.partial
  mkdir -p "$COPIES/incoming" || die "cannot create $COPIES/incoming"
  [ -e "$COPIES/$STAMP" ] && die "copy $STAMP is already here; it is not replaced"
  mkdir "$PART" || die "cannot create $PART"
  refuse() {
    rm -rf "$PART"
    die "copy $STAMP REFUSED: $1"
  }
  tar -xf - -C "$PART" --no-same-owner || refuse "it did not arrive whole"
  [ "$(ls -A "$PART")" = "$STAMP" ] || refuse "it holds something other than the folder $STAMP"
  [ -z "$(find "$PART" ! -type f ! -type d)" ] || refuse "it holds something that is not a file or a folder"
  D=$PART/$STAMP
  [ -f "$D/SHA256SUMS" ] || refuse "it has no SHA256SUMS"
  (cd "$D" && sha256sum -c --quiet --strict SHA256SUMS) > "$PART.check" 2>&1 || { cat "$PART.check" >&2; rm -f "$PART.check"; refuse "the checksums do not match"; }
  rm -f "$PART.check"
  listed=$(cut -c67- "$D/SHA256SUMS" | sort)
  present=$(cd "$D" && find . -type f ! -name SHA256SUMS | sort)
  [ "$listed" = "$present" ] || refuse "the files present are not the files SHA256SUMS lists"
  "$PY" -c 'import json,sys; sys.exit(json.load(open(sys.argv[1])).get("status")!="complete")' "$D/backup-copy-run.json" 2>/dev/null \
    || refuse "its backup-copy-run.json is missing or does not say complete"
  count=$(echo "$present" | wc -l)
  mv "$D" "$COPIES/$STAMP" || refuse "could not move it into $COPIES"
  rmdir "$PART"
  echo "$STAMP" > "$COPIES/last.new" && mv "$COPIES/last.new" "$COPIES/last"
  KEEP=48
  n=$(ls "$COPIES" | grep -c -E '^[0-9]{8}T[0-9]{6}Z$')
  if [ "$n" -gt "$KEEP" ]; then
    for old in $(ls "$COPIES" | grep -E '^[0-9]{8}T[0-9]{6}Z$' | sort | head -n $((n-KEEP))); do
      rm -rf "$COPIES/$old"
    done
  fi
  say "RECEIVED $STAMP: $count files, checksums verified; keeping the newest $KEEP copies" ;;
*)
  sed -n '2,21p' "$0" ;;
esac
