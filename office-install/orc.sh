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
#   sh orc.sh role primary|spare   set this machine's role, once; sh orc.sh role  shows it
#   sh orc.sh take-over  (spare, primary down) restore every project from the newest good copy and start
#   sh orc.sh start --spare-is-stopped "REASON"   start a primary whose spare does not answer (logged)
#   sh orc.sh timer on|off   user timer: ship hourly 07:00-19:00 and 19:30 (primary), the drill weekly (spare)
#   sh orc.sh drill      (spare) restore the newest copy into a scratch folder, check it, delete the scratch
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
# Two machines: the ssh name of the OTHER machine (on the primary: the spare; on the spare: the primary),
# and the path of orc.sh on it. Both empty on a single machine.
PEER=
PEER_ORC=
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
SELF=$HERE/$(basename "$0")
# Two machines. SPARE and SPARE_ORC are the older names of PEER and PEER_ORC.
PEER=${PEER:-${SPARE:-}}; PEER_ORC=${PEER_ORC:-${SPARE_ORC:-}}
ROLEF=$BASE/role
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
# The role marker: one line, ROLE EPOCH UTC. ROLE is primary, spare or fenced (a primary the other machine
# took over from). The epoch grows by one at every take-over.
role_read() {
  ROLE=none; EPOCH=0
  if [ -f "$ROLEF" ]; then read -r ROLE EPOCH _ < "$ROLEF"; fi
  case "$ROLE" in primary|spare|fenced|none) ;; *) die "the role marker $ROLEF is damaged" ;; esac
  case "$EPOCH" in ''|*[!0-9]*) die "the role marker $ROLEF is damaged" ;; esac
}
role_write() {
  mkdir -p "$BASE" "$LOGS" || die "cannot create $BASE"
  printf '%s %s %s\n' "$1" "$2" "$(date -u +%Y-%m-%dT%H:%M:%SZ)" > "$ROLEF.new" && mv "$ROLEF.new" "$ROLEF" || die "could not write $ROLEF"
  echo "$(date -u +%Y-%m-%dT%H:%M:%SZ) $(id -un) role $1 epoch $2: $3" >> "$LOGS/role.log"
}
role_log() { mkdir -p "$LOGS"; echo "$(date -u +%Y-%m-%dT%H:%M:%SZ) $(id -un) $*" >> "$LOGS/role.log"; }
# Ask the other machine for its role. Sets PROLE PEPOCH PSVC; fails when it does not answer.
peer_ask() {
  PROLE=; PEPOCH=; PSVC=
  case "$PEER_ORC" in *\'*) die "PEER_ORC in orc.conf must not hold a quote" ;; esac
  out=$(ssh -o BatchMode=yes -o ConnectTimeout=10 "$PEER" "sh '$PEER_ORC' role" 2>>"$LOGS/peer.err" < /dev/null) || return 1
  for w in $out; do
    case "$w" in role=*) PROLE=${w#role=} ;; epoch=*) PEPOCH=${w#epoch=} ;; service=*) PSVC=${w#service=} ;; esac
  done
  case "$PEPOCH" in ''|*[!0-9]*) return 1 ;; esac
  [ -n "$PROLE" ] && [ -n "$PSVC" ]
}
stamp_time() {
  # 20261222T120000Z -> hh:mm on this machine's clock
  date -d "$(echo "$1" | sed 's/^\(....\)\(..\)\(..\)T\(..\)\(..\)\(..\)Z$/\1-\2-\3 \4:\5:\6 UTC/')" +%H:%M 2>/dev/null || echo "$1"
}
# A copy that still checks out: its folder, SHA256SUMS matches, the file list matches, the run says complete.
copy_good() {
  [ -d "$1" ] && [ ! -L "$1" ] && [ -f "$1/SHA256SUMS" ] && [ -f "$1/backup-status.json" ] || return 1
  (cd "$1" && sha256sum -c --quiet --strict SHA256SUMS) > /dev/null 2>&1 || return 1
  [ "$(cut -c67- "$1/SHA256SUMS" | sort)" = "$(cd "$1" && find . -type f ! -name SHA256SUMS | sort)" ] || return 1
  "$PY" -c 'import json,sys; sys.exit(json.load(open(sys.argv[1])).get("status")!="complete")' "$1/backup-copy-run.json" 2>/dev/null
}
# A freshly prepared runtime: start its service once, wait until it answers, stop it. restore-new refuses a
# runtime whose database was never started ("Start the office service once, stop it"). $1 root, $2 port,
# $3 config file (written here, local only), $4 log folder.
warm_up() {
  printf '{"schema_version":1,"http_host":"127.0.0.1","http_state":"%s/http-state.json","trusted_proxies":["127.0.0.1"],"public_url":"http://localhost:%s"}\n' "$1" "$2" > "$3" || return 1
  mkdir -p "$4" || return 1
  nohup "$PY" "$KIT/office_service.py" run --root "$1" --logs "$4" --config "$3" --port "$2" --stop-seconds 5 > "$4/warm-up.out" 2>&1 &
  wpid=$!; wok=no; wi=0
  while [ $wi -lt 30 ]; do
    sleep 2; wi=$((wi+1))
    kill -0 "$wpid" 2>/dev/null || break
    case "$("$PY" "$KIT/office_service.py" health --root "$1" --port "$2" 2>&1)" in *db=up*web=up*) wok=yes; break ;; esac
  done
  kill -TERM "$wpid" 2>/dev/null; wait "$wpid" 2>/dev/null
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
  if [ "$2" = --spare-is-stopped ]; then
    [ -n "$3" ] || die "say why:  sh orc.sh start --spare-is-stopped \"REASON\""
    printf '%s\n' "$3" > "$BASE/gate.override" || die "could not write $BASE/gate.override"
    role_log "start --spare-is-stopped: $3"
  elif [ -n "$2" ]; then die "start takes no word but  --spare-is-stopped \"REASON\""
  fi
  write_config
  if managed; then
    grep -q '^ExecStartPre=.* gate$' "$UNIT" || die "the unit $UNIT predates the role gate: sh orc.sh service off, then service on"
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
  running || { say "not running"; exit 0; }
  if managed; then systemctl --user stop "$UNITNAME.service" || die "systemd could not stop it; see  systemctl --user status $UNITNAME.service"
  else kill -TERM "$(cat "$PIDF")"; fi
  i=0; while running && [ $i -lt 30 ]; do sleep 1; i=$((i+1)); done
  running && die "still running after 30 seconds"
  say "STOPPED" ;;
status)
  need_install
  role_read
  case "$ROLE" in
    spare)
      if [ -f "$BASE/copies/last" ]; then last="last copy $(stamp_time "$(cat "$BASE/copies/last")")"; else last="no copy yet"; fi
      running && echo "spare: $last, RUNNING (a spare must be stopped)" || echo "spare: $last, stopped"
      [ -f "$BASE/drill.last" ] && cat "$BASE/drill.last" ;;
    primary)
      if [ -f "$BASE/ship.last" ]; then last="last ship $(stamp_time "$(cat "$BASE/ship.last")")"; else last="no ship yet"; fi
      echo "primary: epoch $EPOCH, $last"
      [ -f "$BASE/status.line" ] && cat "$BASE/status.line" ;;
    fenced) echo "fenced: the other machine took over (epoch $EPOCH); this one must stay stopped until a fail-back" ;;
    none) echo "no role set (sh orc.sh role primary, or spare)" ;;
  esac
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
      echo "ExecStartPre=/bin/sh $SELF gate"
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
  [ -n "$PEER" ] || die "no spare named: set PEER (SPARE in an older orc.conf) to the ssh name of the spare: NOT SHIPPED"
  [ -n "$PEER_ORC" ] || die "set PEER_ORC (SPARE_ORC in an older orc.conf) to the path of orc.sh on the spare: NOT SHIPPED"
  case "$PEER_ORC" in *\'*) die "PEER_ORC in orc.conf must not hold a quote: NOT SHIPPED" ;; esac
  role_read
  [ "$ROLE" = primary ] || die "this machine is not the primary (role: $ROLE): NOT SHIPPED"
  peer_ask || die "the spare does not answer over ssh: NOT SHIPPED"
  if [ "$PROLE" = primary ]; then
    running && sh "$SELF" stop
    role_write fenced "$PEPOCH" "ship found the other machine primary (epoch $PEPOCH); stopped and fenced"
    die "the other machine is the primary now (epoch $PEPOCH): this one is stopped and fenced: NOT SHIPPED"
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
  if ! tar -C "$BASE/ship" -cf - "$STAMP" | ssh -o BatchMode=yes -o ConnectTimeout=20 "$PEER" "sh '$PEER_ORC' receive $STAMP" > "$LOGS/ship-send.out" 2>&1; then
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
  role_read
  case "$ROLE" in spare|fenced) ;; *) die "this machine is the $ROLE, not a spare: it takes no copy" ;; esac
  running && die "the service runs here: a machine that takes copies must be stopped"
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
role)
  if [ -z "$2" ]; then
    role_read
    if running; then svc=running; else svc=stopped; fi
    echo "role=$ROLE epoch=$EPOCH service=$svc"; exit 0
  fi
  case "$2" in primary|spare) ;; *) die "say  sh orc.sh role primary  or  sh orc.sh role spare" ;; esac
  [ -f "$ROLEF" ] && die "the role is already set ($(cat "$ROLEF")); it changes only through take-over"
  role_write "$2" 1 "set by hand"
  say "ROLE $2" ;;
gate)
  # Runs before every start: by orc.sh start, and by systemd (ExecStartPre), so a reboot cannot skip it.
  role_read
  case "$ROLE" in
    primary) ;;
    spare) die "this machine is the spare: its service starts only through  sh orc.sh take-over" ;;
    fenced) die "this machine was fenced: the other machine took over (epoch $EPOCH). It stays stopped until a fail-back" ;;
    *) die "no role set: sh orc.sh role primary (or spare)" ;;
  esac
  [ -n "$PEER" ] || { say "gate: primary, no other machine named"; exit 0; }
  if peer_ask; then
    if [ "$PROLE" = primary ]; then
      if [ "$PEPOCH" -gt "$EPOCH" ]; then
        role_write fenced "$PEPOCH" "the gate found the other machine primary at a newer epoch"
        die "the other machine took over (epoch $PEPOCH, ours $EPOCH): this one is now fenced and stays stopped"
      fi
      die "the other machine also says primary (epoch $PEPOCH, ours $EPOCH): both must never run; nothing started"
    fi
    [ "$PSVC" = stopped ] || die "the other machine ($PROLE) has its service running: nothing started"
    rm -f "$BASE/status.line"
    say "gate: primary (epoch $EPOCH); the other machine is $PROLE and stopped"; exit 0
  fi
  if [ -f "$BASE/gate.override" ] && [ -n "$(find "$BASE/gate.override" -mmin -10)" ]; then
    reason=$(cat "$BASE/gate.override")
    rm -f "$BASE/gate.override"
    role_log "gate: the other machine does not answer; started on the typed reason: $reason"
    rm -f "$BASE/status.line"
    say "gate: the other machine does not answer; started on the typed reason"; exit 0
  fi
  echo 'primary: NOT STARTED, spare unreachable; type: sh orc.sh start --spare-is-stopped "reason"' > "$BASE/status.line"
  role_log "gate: refused, the other machine does not answer"
  die 'primary: NOT STARTED, spare unreachable; type: sh orc.sh start --spare-is-stopped "reason"' ;;
fence)
  # Run over ssh by the other machine's take-over: this one becomes fenced and stops.
  E=$2
  case "$E" in ''|*[!0-9]*) die "fence needs an epoch" ;; esac
  role_read
  [ "$E" -gt "$EPOCH" ] || die "fence epoch $E is not newer than ours ($EPOCH)"
  running && sh "$SELF" stop
  role_write fenced "$E" "fenced by the other machine's take-over"
  say "FENCED at epoch $E" ;;
take-over)
  need_install
  OFF=; CRED=keep; shift
  while [ $# -gt 0 ]; do
    case "$1" in
      --primary-is-off) [ -n "$2" ] || die "say why:  sh orc.sh take-over --primary-is-off \"REASON\""; OFF=$2; shift 2 ;;
      --revoke-credentials) CRED=revoke; shift ;;
      *) die "take-over takes  --primary-is-off \"REASON\"  and  --revoke-credentials  only" ;;
    esac
  done
  role_read; ROLE0=$ROLE; EPOCH0=$EPOCH
  case "$ROLE" in
    spare|fenced) ;;
    primary) die "this machine is already the primary (epoch $EPOCH): a second take-over is refused; fail back first" ;;
    *) die "no role set on this machine" ;;
  esac
  running && die "the service runs here: stop it first"
  [ -n "$PEER" ] && [ -n "$PEER_ORC" ] || die "set PEER and PEER_ORC in orc.conf to the other machine"
  "$PY" "$KIT/admin.py" --root "$RT" restore-new --help 2>/dev/null | grep -q -- '--same-name' \
    || die "this release cannot restore a project under its own name (restore-new --same-name, kittrial-9oyn): take-over needs a release that can. Nothing was changed."
  if peer_ask; then
    [ "$PSVC" = stopped ] || die "the other machine answers and its service is running ($PROLE): take-over refused. Stop it there first."
    how="the other machine answered: $PROLE, epoch $PEPOCH, stopped"
  else
    [ -n "$OFF" ] || die "the other machine does not answer. That alone is not enough. If you know it is off, type:  sh orc.sh take-over --primary-is-off \"REASON\""
    how="the other machine does not answer; typed --primary-is-off: $OFF"; PEPOCH=0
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
  if ssh -o BatchMode=yes -o ConnectTimeout=10 "$PEER" "sh '$PEER_ORC' fence $NEW" >> "$LOGS/take-over.out" 2>&1 < /dev/null; then
    role_log "take-over: the other machine is fenced at epoch $NEW"
  else
    role_log "take-over: could not fence the other machine (its own gate refuses it at start)"
  fi
  NOW=$(date -u +%Y%m%dT%H%M%SZ); NEXT=$BASE/runtime.next
  [ -e "$NEXT" ] && die "$NEXT is left from an earlier take-over: look at it and move it aside. Nothing was changed."
  failed() {
    [ -e "$NEXT" ] && mv "$NEXT" "$BASE/runtime.next.failed-$NOW"
    role_write "$ROLE0" "$EPOCH0" "take-over failed: $1"
    die "TAKE-OVER FAILED: $1. This machine is $ROLE0 again and its service is stopped."
  }
  "$PY" "$KIT/office_service.py" prepare --root "$NEXT" --db-port "$DBPORT" >> "$LOGS/take-over.out" 2>&1 || failed "could not prepare $NEXT"
  warm_up "$NEXT" "$PORT" "$BASE/runtime.next.json" "$LOGS/take-over-warm-up" || failed "the new runtime did not start once (see $LOGS/take-over-warm-up)"
  mkdir -p "$NEXT/backups" && cp -pR "$COPIES/$C/." "$NEXT/backups/" || failed "could not copy $C into $NEXT"
  rm -f "$NEXT/backups/SHA256SUMS"
  names=$("$PY" -c 'import json,sys
r=json.load(open(sys.argv[1]))
print(" ".join(p["name"] for p in r.get("projects",[]) if p.get("status")=="complete"))' "$NEXT/backups/backup-status.json" 2>/dev/null)
  [ -n "$names" ] || failed "copy $C lists no complete project"
  last=; for n in $names; do last=$n; done
  : > "$LOGS/take-over-restore.out"
  for n in $names; do
    if [ "$n" = "$last" ] && [ -f "$NEXT/backups/http-state.json" ]; then
      "$PY" "$KIT/admin.py" --root "$NEXT" restore-new "$n" "$n" --same-name --restore-http-state --credentials "$CRED" > "$LOGS/take-over-http.out" 2>&1 \
        || { cat "$LOGS/take-over-http.out" >> "$LOGS/take-over-restore.out"; failed "the restore of $n (with the web state) failed; see $LOGS/take-over-restore.out"; }
      cat "$LOGS/take-over-http.out" >> "$LOGS/take-over-restore.out"
    else
      "$PY" "$KIT/admin.py" --root "$NEXT" restore-new "$n" "$n" --same-name >> "$LOGS/take-over-restore.out" 2>&1 \
        || failed "the restore of $n failed; see $LOGS/take-over-restore.out"
    fi
  done
  if [ -e "$RT" ]; then mv "$RT" "$BASE/runtime.spare-$NOW" || failed "could not set $RT aside"; fi
  mv "$NEXT" "$RT" || { mv "$BASE/runtime.spare-$NOW" "$RT"; failed "could not move $NEXT into place"; }
  role_write primary "$NEW" "take-over from copy $C ($how)"
  [ -n "$OFF" ] && printf '%s\n' "take-over: $OFF" > "$BASE/gate.override"
  if ! sh "$SELF" start; then
    sh "$SELF" stop
    rm -f "$BASE/gate.override"
    mv "$RT" "$BASE/runtime.next.failed-$NOW"
    [ -e "$BASE/runtime.spare-$NOW" ] && mv "$BASE/runtime.spare-$NOW" "$RT"
    role_write "$ROLE0" "$EPOCH0" "take-over failed at start"
    die "TAKE-OVER FAILED: the service did not start. This machine is $ROLE0 again and its service is stopped; the restored runtime is kept as runtime.next.failed-$NOW."
  fi
  rm -f "$BASE/gate.override"
  echo "What the web-state restore says came back (revoke these again by hand if they should stay off):"
  cat "$LOGS/take-over-http.out" 2>/dev/null
  say "TAKE-OVER DONE: this machine is the primary (epoch $NEW), from copy $C. The old runtime is kept as runtime.spare-$NOW. Point each agent's Bridge here." ;;
timer)
  [ "$(id -u)" = 0 ] && die "never as root: the timer is a systemd user timer of the account that runs Orchestra"
  need_install; role_read
  case "$ROLE" in
    primary) TNAME=$UNITNAME-ship; TWHAT=ship; TCAL='OnCalendar=*-*-* 07..19:00:00 America/Toronto
OnCalendar=*-*-* 19:30:00 America/Toronto' ;;
    spare) TNAME=$UNITNAME-drill; TWHAT=drill; TCAL='OnCalendar=Sun *-*-* 03:00:00 America/Toronto' ;;
    *) die "the timer is for a primary (ship) or a spare (drill); this machine is $ROLE" ;;
  esac
  case "$2" in
  on)
    systemctl --user show-environment >/dev/null 2>&1 || die "systemd user services are not available in this session"
    mkdir -p "$UNITDIR" || die "cannot create $UNITDIR"
    {
      echo "# Written by orc.sh timer on. Orchestra office $TWHAT for $BASE"
      echo "[Unit]"
      echo "Description=Orchestra office $TWHAT ($BASE)"
      echo
      echo "[Service]"
      echo "Type=oneshot"
      echo "Environment=PATH=$PATH"
      echo "ExecStart=/bin/sh $SELF $TWHAT"
    } > "$UNITDIR/$TNAME.service"
    {
      echo "# Written by orc.sh timer on. Times are Toronto time, whatever this machine's clock zone."
      echo "[Unit]"
      echo "Description=Orchestra office $TWHAT timer ($BASE)"
      echo
      echo "[Timer]"
      echo "$TCAL"
      echo "Persistent=false"
      echo
      echo "[Install]"
      echo "WantedBy=timers.target"
    } > "$UNITDIR/$TNAME.timer"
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
    say "TIMER ON: $TNAME.timer" ;;
  off)
    [ -f "$UNITDIR/$TNAME.timer" ] || die "no $TNAME.timer here"
    systemctl --user disable --now "$TNAME.timer" >/dev/null 2>&1
    mv "$UNITDIR/$TNAME.timer" "$UNITDIR/$TNAME.timer.off" || die "could not rename $TNAME.timer"
    systemctl --user daemon-reload
    say "TIMER OFF. The unit is kept as $TNAME.timer.off" ;;
  *) die "say  sh orc.sh timer on  or  sh orc.sh timer off" ;;
  esac ;;
drill)
  need_install; role_read
  case "$ROLE" in spare|fenced) ;; *) die "the drill runs on a spare; this machine is $ROLE" ;; esac
  running && die "the service runs here: a spare is stopped"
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
  }
  RUN=$SCR/runtime; DPID=
  drill_end() {
    [ -n "$DPID" ] && kill -TERM "$DPID" 2>/dev/null && wait "$DPID" 2>/dev/null
    scratch_delete || true
    echo "drill $WHEN: copy $C, $1" > "$BASE/drill.last"
    cat "$BASE/drill.last"
  }
  "$PY" "$KIT/office_service.py" prepare --root "$RUN" --db-port "$DRILL_DBPORT" > "$LOGS/drill.out" 2>&1 \
    || { drill_end "FAILED: could not prepare the scratch runtime"; exit 1; }
  warm_up "$RUN" "$DRILL_PORT" "$SCR/drill.json" "$SCR/logs" || { drill_end "FAILED: the scratch runtime did not start once"; exit 1; }
  mkdir -p "$RUN/backups" && cp -pR "$COPIES/$C/." "$RUN/backups/" || { drill_end "FAILED: could not copy it"; exit 1; }
  rm -f "$RUN/backups/SHA256SUMS"
  names=$("$PY" -c 'import json,sys
r=json.load(open(sys.argv[1]))
print(" ".join(p["name"] for p in r.get("projects",[]) if p.get("status")=="complete"))' "$RUN/backups/backup-status.json" 2>/dev/null)
  [ -n "$names" ] || { drill_end "FAILED: the copy lists no complete project"; exit 1; }
  if "$PY" "$KIT/admin.py" --root "$RUN" restore-new --help 2>/dev/null | grep -q -- '--same-name'; then same=yes; else same=no; fi
  last=; for n in $names; do last=$n; done
  count=0; bad=
  for n in $names; do
    if [ "$same" = yes ]; then dst=$n; flag=--same-name; else dst=$n-drill; flag=; fi
    extra=
    # The web state comes back too, with every credential revoked: a scratch copy must not be usable.
    [ "$n" = "$last" ] && [ -f "$RUN/backups/http-state.json" ] && extra="--restore-http-state --credentials revoke"
    if "$PY" "$KIT/admin.py" --root "$RUN" restore-new "$n" "$dst" $flag $extra >> "$LOGS/drill.out" 2>&1; then count=$((count+1)); else bad="$bad $n"; fi
  done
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
    drill_end "$count projects restored, check PASSED"
  else
    drill_end "$count projects restored, check FAILED (see $LOGS/drill.out)"; exit 1
  fi ;;
*)
  sed -n '2,26p' "$0" ;;
esac
