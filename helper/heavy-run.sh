#!/bin/bash
# heavy-run.sh: at most N heavy jobs (whole test suites, long replays) at once on one shared Linux host.
#
# Usage: HEAVY_RUN_DIR=<slot directory> bash helper/heavy-run.sh <command> [args...]
#
# It waits for a free slot, then for the load and memory limits, runs the command at nice -n 10 with
# HEAVY_RUN_SLOT=<n> in its environment, and exits with the command's own exit code. A slot is a flock(1)
# lock on <slot directory>/slot<n>. Do not start one heavy-run inside another: each takes a slot.
#
# The slot files are opened READ-ONLY, which is enough for flock, so an account that cannot write the slot
# directory shares the same slots and the same limit. Keep the directory on a local filesystem: over NFS an
# exclusive lock needs a writable open. The one thing this script ever creates there is a missing slot file,
# and only when the directory is writable. A slot path that is a symbolic link is skipped, never locked.
#
# How long a slot is held: as long as any process that holds descriptor 9 lives. The command inherits it, and so
# does everything the command starts, so a background child that outlives the command keeps the slot: it is still
# using the host. A child that closes descriptor 9 (9<&-) or runs "flock -u 9" leaves the limit. Find what holds
# a stuck slot with "fuser <slot file>" or "lsof <slot file>"; the start line in the log gives the pid of this
# script (pid=) and of the command (child=).
#
# Signals: the command runs in a process group of its own (setsid(1); without it, in this script's group). TERM,
# INT and HUP to this script are passed on to that group; the script then waits for the command, logs its end with
# "(signal)" and exits with 128 + the signal's number. KILL cannot be passed on: the command then runs on and
# keeps its slot, also when the KILL went to this script's whole group. With setsid(1) the command has no
# controlling terminal: it can read its stdin, but not /dev/tty.
#
# Settings (all from the environment; they belong to the installation):
#   HEAVY_RUN_DIR           the slot directory. Required.
#   HEAVY_RUN_SLOTS         how many slots there are (default 3). Every account must use the same number.
#   HEAVY_RUN_MAX_LOAD      start only while the 1-minute load is below this (default 60; 0 = no check)
#   HEAVY_RUN_MIN_MEM_GB    start only while at least this much memory is available (default 0 = no check)
#   HEAVY_RUN_POLL_SECONDS  seconds between two looks while waiting (default 20)
#   HEAVY_RUN_LOG           where the start and end lines go. Unset: the shared log, which is the file "log"
#                           in the slot directory, when it exists and this account can append to it; otherwise
#                           $HOME/.heavy-run.log. The script never creates the shared log.
#
# Its own messages go to stderr. Exit 2 means a usage or settings error: the command was not run.

say() { echo "heavy-run: $*" >&2; }
refuse() { say "$*. Nothing was run."; exit 2; }
utc() { date -u +%FT%TZ; }

[ $# -gt 0 ] || refuse "usage: HEAVY_RUN_DIR=<slot directory> bash heavy-run.sh <command> [args...]"
[ -n "${HEAVY_RUN_DIR:-}" ] || refuse "HEAVY_RUN_DIR is not set; set it to this installation's slot directory"
[ -d "$HEAVY_RUN_DIR" ] || refuse "HEAVY_RUN_DIR is not a directory: $HEAVY_RUN_DIR"
command -v flock >/dev/null || refuse "flock(1) is not installed"
# The command is started with <&0 below, which needs an open stdin.
{ : <&0; } 2>/dev/null || exec </dev/null

# number NAME DEFAULT LEAST: the setting as a plain decimal number, in $value
number() {
  value=${!1:-$2}
  [[ $value =~ ^[0-9]{1,9}$ ]] || refuse "$1 must be a whole number, not '$value'"
  value=$((10#$value))
  [ "$value" -ge "$3" ] || refuse "$1 must be at least $3"
}
number HEAVY_RUN_SLOTS 3 1;         slots=$value
number HEAVY_RUN_MAX_LOAD 60 0;     max_load=$value
number HEAVY_RUN_MIN_MEM_GB 0 0;    min_mem=$value
number HEAVY_RUN_POLL_SECONDS 20 1; poll=$value
[ "$max_load" -eq 0 ] || [ -r /proc/loadavg ] || refuse "/proc/loadavg cannot be read; HEAVY_RUN_MAX_LOAD=0 turns the check off"
[ "$min_mem" -eq 0 ] || [ -r /proc/meminfo ] || refuse "/proc/meminfo cannot be read; HEAVY_RUN_MIN_MEM_GB=0 turns the check off"

appendable() { { : >>"$1"; } 2>/dev/null; }
# Called only once a slot file has opened: a run that is refused before that leaves no log file behind.
choose_log() {
  if [ -n "${HEAVY_RUN_LOG:-}" ]; then
    log=$HEAVY_RUN_LOG
    appendable "$log" || refuse "HEAVY_RUN_LOG cannot be appended to: $log"
  elif [ -f "$HEAVY_RUN_DIR/log" ] && appendable "$HEAVY_RUN_DIR/log"; then
    log=$HEAVY_RUN_DIR/log
  else
    log=${HOME:-}/.heavy-run.log
    { [ -n "${HOME:-}" ] && appendable "$log"; } || refuse "no log can be written; set HEAVY_RUN_LOG"
  fi
  say "log: $log"
}
# A full disk must not cost the command its run or its exit code.
note() { { echo "$(utc) $(id -un) $*" >>"$log"; } 2>/dev/null || say "could not write to the log: $log"; }

# Says why a new job must wait now, or nothing.
hold() {
  local load mem
  if [ "$max_load" -gt 0 ]; then
    load=$(cut -d. -f1 /proc/loadavg)
    [ "$load" -lt "$max_load" ] || { echo "load $load, limit $max_load"; return; }
  fi
  if [ "$min_mem" -gt 0 ]; then
    mem=$(awk '/^MemAvailable:/ {print int($2/1048576)}' /proc/meminfo)
    [ "${mem:-0}" -ge "$min_mem" ] || echo "${mem:-0} GB available, at least $min_mem wanted"
  fi
}

# Opens slot $1 on descriptor 9, or fails. Sets $file.
open_slot() {
  file=$HEAVY_RUN_DIR/slot$1
  [ ! -L "$file" ] || return 1
  # noclobber: never empties a file somebody else made first. umask: others must be able to read it.
  [ -e "$file" ] || [ ! -w "$HEAVY_RUN_DIR" ] || (umask 022; set -C; : >"$file") 2>/dev/null
  { exec 9<"$file"; } 2>/dev/null
}

# Passes signal $1 on to the command's group, or to the command alone when it has no group of its own.
child= signalled= again=
pass_on() {
  signalled=$1 again=1
  [ -z "$child" ] || kill -s "$1" -- "-$child" 2>/dev/null || kill -s "$1" "$child" 2>/dev/null
}

# Runs the command in slot $1 and exits as it did.
run_in_slot() {
  local n=$1 rc group=()
  shift
  ! command -v setsid >/dev/null || group=(setsid)
  trap 'pass_on TERM' TERM
  trap 'pass_on INT' INT
  trap 'pass_on HUP' HUP
  # In the background, so that a signal is handled at once and not when the command ends. Bash would give a
  # background command an empty stdin and make it ignore INT and QUIT; <&0 and "trap -" undo that.
  # The command keeps descriptor 9, so the slot stays taken if this script is killed before it.
  (trap - INT QUIT; export HEAVY_RUN_SLOT=$n; exec "${group[@]}" nice -n 10 -- "$@") <&0 &
  child=$!
  # A signal that came before $child was set has not been passed on yet.
  [ -z "$signalled" ] || pass_on "$signalled"
  note "slot$n start pid=$$ child=$child: $words"
  # A signal ends "wait" early: then wait again.
  while again=; wait "$child"; rc=$?; [ -n "$again" ]; do :; done
  trap '' TERM INT HUP
  note "slot$n end rc=$rc${signalled:+ (signal)}"
  [ -z "$signalled" ] || rc=$((128 + $(kill -l "$signalled")))
  exit "$rc"
}

words=$*
words=${words//$'\n'/ }

# One look at every slot file before the first is taken, so that a missing one is noticed also on an idle host.
opened=0
for ((n = 1; n <= slots; n++)); do
  if open_slot "$n"; then
    opened=$((opened + 1))
    exec 9<&-
  elif [ -L "$file" ]; then
    say "skipping $file: it is a symbolic link"
  fi
done
[ "$opened" -gt 0 ] || refuse "no slot file can be opened in $HEAVY_RUN_DIR"
[ "$opened" -eq "$slots" ] || say "WARN: only $opened of $slots slot files can be opened in $HEAVY_RUN_DIR"
choose_log

waiting=
while :; do
  opened=0
  for ((n = 1; n <= slots; n++)); do
    open_slot "$n" || continue
    opened=$((opened + 1))
    flock -n 9; got=$?
    if [ "$got" -eq 0 ]; then
      told=
      while why=$(hold); [ -n "$why" ]; do
        [ -n "$told" ] || say "slot $n is held; waiting to start: $why"
        told=1
        sleep "$poll" 9<&-
      done
      say "running in slot $n"
      run_in_slot "$n" "$@"
    fi
    exec 9<&-
    [ "$got" -eq 1 ] || refuse "flock failed with $got on $file"
  done
  [ "$opened" -gt 0 ] || refuse "no slot file can be opened in $HEAVY_RUN_DIR"
  [ -n "$waiting" ] || say "all slots are busy; looking again every $poll s"
  waiting=1
  sleep "$poll"
done
