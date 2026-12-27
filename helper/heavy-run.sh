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
# Signals: TERM, INT and HUP to this script, while it still waits, end it at once: the command never starts and no
# slot stays taken. Later they are passed on to the command, which runs in a process group of its own (setsid(1));
# the script then waits for the command and logs its end with "(signal)". Either way it exits with 128 + the
# signal's number. KILL cannot be passed on: the command then runs on and keeps its slot, also when the KILL went
# to this script's whole group. With setsid(1) the command has no controlling terminal: it can read its stdin, but
# not /dev/tty.
# What a signal does not reach: without setsid(1), only the command's own pid is signalled, not its children, and an
# INT in the very moment of the launch can be lost. Children that are in, or move to, a process group of their own
# outlive a forwarded signal. So does a background child of a shell on INT, which such a child ignores. All of these
# keep the slot until they are killed. A burst of many signals within a few milliseconds can, rarely, make bash itself
# crash or spin: then KILL this script, and the command if it still runs.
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

# An exported SHELLOPTS can switch job control on. The command would then get a process group from bash, setsid(1)
# would have to fork to make its own, and this script would not wait for the command.
set +m

# The one signal handler, set before anything can wait. Until the command is launched, a signal ends this script.
# $! tells whether it is launched, because bash sets it in the fork itself: no signal can come in between.
# before= is empty while the script waits (then $! is a sleep, or id(1)), and the $! from before the launch after that.
# There is no $(...) anywhere in this script: bash can lose an INT that comes while it collects one, and a second
# signal to the whole group would kill the one it is waiting for.
before= signalled= group=()
on_signal() {   # NAME EXIT-CODE
  signalled=$2
  if [ -z "$before" ] || [ "${!:-none}" = "$before" ]; then
    exec 2>/dev/null                # no "Killed" line from bash
    kill -s KILL %%                 # the sleep, if there is one
    exit "$2"
  elif [ ${#group[@]} -eq 0 ]; then
    kill -s "$1" %% 2>/dev/null
  else
    # No such group yet: the launch has not reached setsid(1), and may still ignore INT. KILL it, so that the
    # command never starts. %% is the last background job; unlike a pid, it never means some later process.
    kill -s "$1" -- "-$!" 2>/dev/null || kill -s KILL %% 2>/dev/null
  fi
}
trap 'on_signal HUP 129' HUP
trap 'on_signal INT 130' INT
trap 'on_signal TERM 143' TERM

# Sleeps until the next look. In the background, because bash handles a signal at once only during "wait". The
# sleep holds neither the slot nor the output of this script.
nap() { sleep "$poll" 9<&- </dev/null >/dev/null 2>&1 & wait "$!"; }

say() { echo "heavy-run: $*" >&2; }
refuse() { say "$*. Nothing was run."; exit 2; }

[ $# -gt 0 ] || refuse "usage: HEAVY_RUN_DIR=<slot directory> bash heavy-run.sh <command> [args...]"
[ -n "${HEAVY_RUN_DIR:-}" ] || refuse "HEAVY_RUN_DIR is not set; set it to this installation's slot directory"
[ -d "$HEAVY_RUN_DIR" ] || refuse "HEAVY_RUN_DIR is not a directory: $HEAVY_RUN_DIR"
command -v flock >/dev/null || refuse "flock(1) is not installed"
# The command is started with <&0 below, which needs an open stdin. ": <&0" would not notice a closed one.
if { exec {spare}<&0; } 2>/dev/null; then exec {spare}<&-; else exec </dev/null; fi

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
  read -r log_user < <(id -un 2>/dev/null)
}
# A full disk must not cost the command its run or its exit code.
note() { { TZ=UTC0 printf '%(%FT%TZ)T %s %s\n' -1 "$log_user" "$*" >>"$log"; } 2>/dev/null || say "could not write to the log: $log"; }

# Sets $why: why a new job must wait now, or nothing.
hold() {
  local load= mem=0 key kb _
  why=
  if [ "$max_load" -gt 0 ]; then
    read -r load _ </proc/loadavg
    load=${load%%.*}
    [ "$load" -lt "$max_load" ] || { why="load $load, limit $max_load"; return; }
  fi
  if [ "$min_mem" -gt 0 ]; then
    while read -r key kb _; do
      [ "$key" != MemAvailable: ] || mem=$((kb / 1048576))
    done </proc/meminfo
    [ "$mem" -ge "$min_mem" ] || why="$mem GB available, at least $min_mem wanted"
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

# Runs the command in slot $1 and exits as it did.
run_in_slot() {
  local n=$1 rc child
  before=${!:-none}     # from here on, a new $! is the command
  shift
  ! command -v setsid >/dev/null || group=(setsid)
  # In the background, so that a signal is handled at once and not when the command ends. Bash would give a
  # background command an empty stdin and make it ignore INT and QUIT; <&0 and "trap -" undo that.
  # The command keeps descriptor 9, so the slot stays taken if this script is killed before it.
  (trap - INT QUIT; export HEAVY_RUN_SLOT=$n; exec "${group[@]}" nice -n 10 -- "$@") <&0 &
  child=$!
  note "slot$n start pid=$$ child=$child: $words"
  # A signal ends "wait" early: then wait again, until the command is gone. Its exit code is asked for last, when
  # no signal can take its place; bash remembers it.
  while wait "$child"; [ $? -gt 128 ] && kill -0 "$child" 2>/dev/null; do :; done
  trap '' TERM INT HUP
  wait "$child"; rc=$?
  note "slot$n end rc=$rc${signalled:+ (signal)}"
  exit "${signalled:-$rc}"
}

words=$*
words=${words//$'\n'/ }

# Not every nice(1) stops reading options at "--": the one of uutils takes a command "-n" and its first argument for
# an option. So a command that starts with a dash is given to nice by its path. Bash's own table of commands does the
# PATH lookup without a $(...). A command that is not found stays as it is, and nice says so.
if [[ $1 == -* ]]; then
  path=$1
  if [[ $1 != */* ]] && hash -- "$1" 2>/dev/null; then path=${BASH_CMDS[$1]:-$1}; fi
  [[ $path != -*/* ]] || path=./$path      # a relative path, from the caller or from PATH
  set -- "$path" "${@:2}"
fi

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
      while hold; [ -n "$why" ]; do
        [ -n "$told" ] || say "slot $n is held; waiting to start: $why"
        told=1
        nap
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
  nap
done
