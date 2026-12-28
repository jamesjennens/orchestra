"""Mutant runner for office-install/orc.sh (kittrial-kmzx), and for the parent-death hook of office_dolt.py.

Each mutant is one exact text change to a copy of orc.sh that breaks one property the tests in
tests/test_office_orc_sh.py guard. The runner applies it, runs that test module against the copy
(ORC_SH_UNDER_TEST), and expects it to FAIL. A mutant whose text is not found is reported, not
skipped silently. Exit 0 only when the unmutated script passes and every mutant is killed. DOLT_MUTANTS does the same
with office_dolt.py and tests/test_office_dolt_parent_death.py (OFFICE_DOLT_UNDER_TEST).

    python3 tests/office_orc_sh_mutants.py [NAME ...]
"""
import os
import subprocess
import sys
import tempfile
from pathlib import Path

KIT = Path(__file__).resolve().parents[1]
ORC = KIT / 'office-install' / 'orc.sh'
DOLT = KIT / 'office_dolt.py'

# name: (property, [(old, new), ...])
MUTANTS = {
    'gitdir-default': ('slice 1: the old office default comes back',
                       [('GITDIR=\n# How the web', 'GITDIR=/opt/office-git/bin\n# How the web')]),
    'incomplete-status-ignored': ('slice 2: an incomplete set is shipped (status gate dropped)',
                                  [('if [ $brc -ne 0 ] || [ $src -ne 0 ]; then', 'if false; then')]),
    'incomplete-copy-ignored': ('slice 2: an incomplete set is shipped (backup-copy skips ignored)',
                                [('backup-copy "$OUT" > "$LOGS/ship-copy.out" 2>&1; then',
                                  'backup-copy "$OUT" > "$LOGS/ship-copy.out" 2>&1 || true; then'),
                                 ('get("status")!="complete")\' "$OUT/backup-copy-run.json"',
                                  'get("status")=="never")\' "$OUT/backup-copy-run.json"')]),
    'copies-not-private': ('slice 2: the copies at rest are readable by others (umask 077 dropped)',
                           [('umask 077\n', 'umask 022\n')]),
    'delete-by-glob': ('slice 2: pruning deletes by a pattern',
                       [('  rm -rf -- "$1"\n}', '  rm -rf -- "$1"*\n}')]),
    'keep-49': ('slice 2: a 49th copy is kept', [('KEEP=48', 'KEEP=49')]),
    'checksums-not-checked': ('slice 2: the spare does not verify the checksums',
                              [('(cd "$D" && sha256sum -c --quiet --strict SHA256SUMS)', '(cd "$D" && true)')]),
    'file-list-not-checked': ('slice 2: a file not in SHA256SUMS is accepted',
                              [('    if set(listed) != want:\n', '    if False:\n')]),
    'partial-run-accepted': ('slice 2: the spare accepts a partial copy run',
                             [('get("status")!="complete")\' "$D/backup-copy-run.json"',
                               'get("status")=="never")\' "$D/backup-copy-run.json"')]),
    # r2: the records check (CHECK_PY records) also refuses a partial run, as does the kit's own validator
    # (a run record whose status disagrees with its skipped list), so the r1 check above is now one of three
    # layers and its mutant alone is equivalent. This one drops all three.
    'r2-partial-run-accepted-all': ('slice 2 / item 10: the spare accepts a partial copy run (all three checks dropped)',
                                     [('get("status")!="complete")\' "$D/backup-copy-run.json"',
                                       'get("status")=="never")\' "$D/backup-copy-run.json"'),
                                      ('    if run.get("status") != "complete" or run.get("skipped"):',
                                       '    if False:'),
                                      ('        admin.validate_backup_copy_run(run)\n', '        pass\n')]),
    'copy-overwritten': ('slice 2: the spare replaces a copy it already holds',
                         [('{ [ -e "$COPIES/$STAMP" ] || [ -L "$COPIES/$STAMP" ]; } && die', '{ [ -e "$COPIES/$STAMP" ] || [ -L "$COPIES/$STAMP" ]; } && false && die'),
                          ('mvnr() { helper move "$1" "$2"; }', 'mvnr() { rm -rf "$2"; mv "$1" "$2"; }')]),
    # slices 3-4 (S0 point 1, the role marker and fencing; take-over)
    'gate-not-in-unit': ('slice 4: systemd skips the gate (no ExecStartPre)',
                         [('    echo "$upre"\n', '')]),
    'spare-marker-ignored': ('slice 4: the gate ignores a spare marker',
                             [('    spare) die "this machine is the spare: its service starts only through  sh orc.sh take-over" ;;',
                               '    spare) ;;')]),
    'gate-unreachable-as-stopped': ('slice 4: the gate takes an unreachable spare as stopped',
                                    [('  echo \'primary: NOT STARTED, spare unreachable; type: sh orc.sh start --spare-is-stopped "reason"\' > "$BASE/status.line"',
                                      '  exit 0')]),
    'epoch-reversed': ('slice 4: the epoch comparison is reversed',
                       [('if [ "$PEPOCH" -gt "$EPOCH" ]; then', 'if [ "$PEPOCH" -lt "$EPOCH" ]; then')]),
    'ship-continues-peer-primary': ('slice 4: ship carries on when the other machine is primary',
                                    [('  if [ "$PROLE" = primary ]; then\n    # kittrial-kmzx r2 O9',
                                      '  if false; then\n    # kittrial-kmzx r2 O9')]),
    'receive-on-primary': ('slice 4: receive is accepted while the local marker is primary',
                           [('spare|fenced) ;; *) die "this machine is the $ROLE, not a spare: it takes no copy" ;;',
                             '*) ;;')]),
    'takeover-unreachable-alone': ('slice 3: take-over accepts an unreachable primary alone',
                                   [('[ -n "$OFF" ] || die "the other machine does not answer.', 'true || die "the other machine does not answer.')]),
    'takeover-running-peer': ('slice 3: take-over ignores a primary that answers running',
                              [('[ "$PSVC" = stopped ] || die "the other machine answers and its service is running',
                                'true || die "the other machine answers and its service is running')]),
    'takeover-failed-start-keeps-primary': ('slice 3: a failed take-over leaves the marker as primary',
                                            [('|| failed "the service did not start"', '|| die "the service did not start"')]),
    'takeover-failed-restore-keeps-primary': ('slice 3: a failed restore flips the marker anyway',
                                              [('role_write "$ROLE0" "$RBE" "take-over failed: $1"',
                                                'role_write primary "$((EPOCH0+1))" "take-over failed: $1"')]),
    'takeover-second-allowed': ('slice 3: a second take-over is allowed while primary',
                                [('    primary) die "this machine is already the primary (epoch $EPOCH): a second take-over is refused; fail back first" ;;',
                                  '    primary) ;;')]),
    'takeover-no-fence': ('slice 3: take-over does not fence the old primary',
                          [('  if peer_fence "$NEW"; then\n', '  if true; then\n')]),
    'takeover-copy-unchecked': ('slice 3: take-over uses the newest copy without checking it',
                                [('    if copy_good "$COPIES/$c"; then C=$c; break; fi\n    say "copy $c does not check out; passing over it"\n  done\n  [ -n "$C" ] || die "no copy here checks out: nothing to take over from.',
                                  '    if true; then C=$c; break; fi\n    say "copy $c does not check out; passing over it"\n  done\n  [ -n "$C" ] || die "no copy here checks out: nothing to take over from.')]),
    'takeover-no-stub': ('slice 3: take-over runs on a kit without --same-name',
                         [('--root "$RT" restore-new --help 2>/dev/null | grep -q -- \'--same-name\'', '--root "$RT" restore-new --help 2>/dev/null | true')]),
    'takeover-continues-after-failure': ('slice 3: take-over carries on past a failed project restore',
                                         [('|| failed "the restore of $n failed; see $LOGS/take-over-restore.out"',
                                           '|| true')]),
    'takeover-runtime-dropped': ('slice 3: the old runtime is deleted, not kept',
                                 [('    mvnr "$RT" "$ASIDE" || failed', '    rm_tree "$RT" && mkdir "$ASIDE" || failed')]),
    'takeover-http-state-missing': ('slice 3: the web state is not restored with the last project',
                                    [('--same-name --restore-http-state --credentials "$CRED"', '--same-name')]),
    'takeover-no-warm-up': ('slice 3: take-over restores into a runtime that never started',
                            [('  warm_up "$RT" "$PORT" "$BASE/runtime.next.json" "$LOGS/take-over-warm-up" ||', '  true ||')]),
    # slices 5-6 (the timer; the weekly drill)
    'drill-no-warm-up': ('slice 6: the drill restores into a scratch runtime that never started',
                         [('  warm_up "$RUN" "$DRILL_PORT" "$SCR/drill.json" "$SCR/logs" ||', '  true ||')]),
    'timer-as-root': ('slice 5: the timer is set up as root',
                      [('  [ "$(id -u)" = 0 ] && die "never as root', '  false && die "never as root')]),
    'timer-no-1930': ('slice 5: the 19:30 ship is missing',
                      [("\nOnCalendar=*-*-* 19:30:00 America/Toronto'", "'")]),
    'timer-hours-wrong': ('slice 5: the hourly range starts at 08:00',
                          [('OnCalendar=*-*-* 07..19:00:00 America/Toronto', 'OnCalendar=*-*-* 08..19:00:00 America/Toronto')]),
    'timer-system-systemctl': ('slice 5: the timer is enabled with system (not user) systemctl',
                               [('systemctl --user enable --now "$TNAME.timer"', 'systemctl enable --now "$TNAME.timer"')]),
    'drill-symlink-precheck-removed': ('slice 6: a symlinked scratch folder is used',
                                       [('  [ -L "$DS" ] && die "$DS is a symbolic link: refused, nothing done"\n', '')]),
    'drill-delete-path-check-removed': ('slice 6: the scratch delete runs without its path check',
                                        [('    if [ -z "$SCR" ] || [ "$SCR" != "$BASE/drill-scratch/$STAMP" ] || [ -L "$SCR" ] || [ ! -d "$SCR" ] || [ -L "$BASE/drill-scratch" ]; then',
                                          '    if false; then')]),
    'drill-scratch-kept': ('slice 6: the scratch folder is not deleted',
                           [('    rm_tree "$SCR"\n', '')]),
    'drill-check-ignored': ('slice 6: a failed check is reported as passed',
                            [('--root "$RUN" --port "$DRILL_PORT" >> "$LOGS/drill.out" 2>&1; then',
                              '--root "$RUN" --port "$DRILL_PORT" >> "$LOGS/drill.out" 2>&1 || true; then')]),
    'drill-credentials-kept': ('slice 6: the scratch web state keeps live credentials',
                               [('set -- "$@" --restore-http-state --credentials revoke', 'set -- "$@" --restore-http-state --credentials keep')]),
    # ---- kittrial-kmzx r2: the reviewers' own mutants (KMZX-04) and one or more per MUST item ----
    'OWN-SUMS-1': ('KMZX-04: copy_good does not run sha256sum (a corrupted copy is taken over from)',
                   [('  (cd "$1" && sha256sum -c --quiet --strict SHA256SUMS) > /dev/null 2>&1 || return 1',
                     '  (cd "$1" && true) > /dev/null 2>&1 || return 1')]),
    'OWN-SUMS-2': ('KMZX-04: receive drops --strict from sha256sum -c',
                   [('(cd "$D" && sha256sum -c --quiet --strict SHA256SUMS) > "$PART/check"',
                     '(cd "$D" && sha256sum -c --quiet SHA256SUMS) > "$PART/check"')]),
    'OWN-FENCE-1': ('KMZX-04/O9: fence accepts a stale or equal epoch',
                    [('  [ "$E" -gt "$EPOCH" ] || die "fence epoch', '  true || die "fence epoch')]),
    'r2-O1-restore-beside': ('item 1 (O1): take-over restores in a runtime.next beside the runtime, then renames it',
                             [('  warm_up "$RT" "$PORT" "$BASE/runtime.next.json" "$LOGS/take-over-warm-up" ||',
                               '  mv "$RT" "$BASE/runtime.next" && mkdir "$RT" && mv "$BASE/runtime.next" "$RT/inner" && rmdir "$RT/inner" 2>/dev/null; mv "$RT" "$BASE/runtime.next"; ln -s runtime.next "$RT" 2>/dev/null; warm_up "$RT" "$PORT" "$BASE/runtime.next.json" "$LOGS/take-over-warm-up" ||')]),
    'r2-O1-runtime-not-checked': ('item 1 (O1): the take-over does not check that the runtime that runs is the restored one',
                                  [('= "$RTID" ] && runtime_ok || failed', '= "$RTID" ] || true || failed')]),
    'r2-O2-aside-replaces': ('item 2 (O2): the archive name of the old runtime may replace one already there',
                             [('ASIDE=$(free_name "$BASE/runtime.spare-$NOW")', 'ASIDE=$BASE/runtime.spare-$NOW; rm -rf "$ASIDE"')]),
    'r2-O2-stop-unconfirmed': ('item 2 (O2/O8): putting back does not confirm the service is stopped',
                               [('  [ "$(svc_state)" = stopped ] || return 1\n  if [ -n "$ASIDE" ]; then', '  if [ -n "$ASIDE" ]; then')]),
    'r2-O2-no-journal': ('item 2 (O2): an unfinished take-over leaves no record, so a start is not blocked',
                         [('  [ -e "$JOURNAL" ] || [ -L "$JOURNAL" ] || return 1\n  jp=', '  return 1\n  jp=')]),
    'r2-O2-no-interrupt-handler': ('item 2 (O2): an interrupted take-over does not put things back',
                                   [("  trap 'failed \"interrupted\"' INT TERM HUP\n", '')]),
    'r2-O6-legacy-unit-kept': ('item 3 (O6): a unit without the gate is left as it is',
                               [('  managed || return 0\n  uexp=', '  return 0\n  uexp=')]),
    'r2-O6-loaded-not-verified': ('item 3 (O6): the unit is not checked as loaded after the reload',
                                  [('  unit_loaded_ok || die "systemd does not run the role gate', '  true || die "systemd does not run the role gate')]),
    'r2-O7-override-any-process': ('item 3 (O7) / r3 item 1: any admission record passes the gate, whoever wrote it',
                                   # r4: the anchor follows the changed admit_take (same property: the record alone passes).
                                   [('  rm -f "$gu"\n  [ $arc -eq 0 ]', '  rm -f "$gu"; return 0\n  [ $arc -eq 0 ]')]),
    'r2-O7-override-kept': ('item 3 (O7) / r3 item 1: the admission record is not removed after its start',
                            [("    trap 'rm -f \"$BASE/gate.admit\"' EXIT\n", ''),
                             ('    rm -f "$BASE/gate.admit"\n    # kittrial-f3bu3', '    # kittrial-f3bu3')]),
    'r2-O7-empty-peer-passes': ('item 3 (O7): an empty PEER passes without SINGLE_MACHINE=yes',
                                [('    [ "$SINGLE_MACHINE" = yes ] || die "no other machine is named', '    true || die "no other machine is named')]),
    'r2-O8-unknown-is-stopped': ('item 4 (O8): a systemd that does not answer counts as stopped',
                                 [('      *) echo unknown; return 0 ;;\n    esac\n  elif', '      *) ;;\n    esac\n  elif')]),
    'r2-O8-peer-token-unchecked': ('item 4 (O8): any service word from the other machine counts as stopped',
                                   [('service=running|service=stopped|service=unknown) PSVC=${3#service=}', 'service=*) PSVC=stopped')]),
    'r2-O8-fence-unconfirmed': ('item 4 (O8): a fence that did not confirm the stop counts as done',
                                [('  [ "$fout" = "FENCED at epoch $1; service stopped (confirmed)" ]\n', '  true\n')]),
    'r2-O9-stale-primary-fences': ('item 5 (O9): ship fences itself on an older primary\'s word',
                                   [('    if [ "$EPOCH" -lt "$PEPOCH" ]; then', '    if true; then')]),
    'r2-O3-timers-not-moved': ('item 6 (O3): the timers stay as they were when the role changes',
                               [('  timers_on || return 0\n', '  return 0\n')]),
    'r2-O3-role-not-before-start': ('item 6 (O3): setup tells the reader to start before a role is set',
                                    [('SETUP DONE. Next:  sh orc.sh role primary  (or spare; a one-machine installation sets SINGLE_MACHINE=yes in orc.conf and says primary), then  sh orc.sh user NAME, then  sh orc.sh start',
                                      'SETUP DONE. Next:  sh orc.sh user NAME, then  sh orc.sh start')]),
    'r2-KMZX01-role-link-followed': ('item 7 (KMZX-01): a role marker that is a link is followed',
                                     [('        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_NOCTTY)', '        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOCTTY)'),
                                      # r4: the anchor follows the changed read_nofollow (same property: a link is read).
                                      ('        st = os.fstat(fd)\n        if not stat.S_ISREG(st.st_mode):\n            return 4, None\n        if st.st_size > bound:',
                                       '        st = os.fstat(fd)\n        if False:\n            return 4, None\n        if st.st_size > bound:')]),
    'r2-KMZX01-unreadable-is-none': ('item 7 (KMZX-01): an unreadable marker reads as no role',
                                     [('    *) RGWHY="the role marker $ROLEF is not a readable file"; return 1 ;;', '    *) return 0 ;;')]),
    'r2-KMZX02-dotdot-path': ('item 8 (KMZX-02): a SHA256SUMS line with .. is accepted',
                              [('        if any(part in ("", ".", "..") for part in rel[2:].split("/")):', '        if False:')]),
    'r2-KMZX02-nested-excluded': ('item 8 (KMZX-02): every file named SHA256SUMS is left out of the list, not only the root one',
                                  [('    want = present - {"./SHA256SUMS"}', '    want = {r for r in present if not r.endswith("/SHA256SUMS")}')]),
    'r2-KMZX02-receive-sums-first': ('item 8 (KMZX-02): receive runs sha256sum before the manifest is checked',
                                     [('  check_copy "$D" manifest records > /dev/null 2> "$PART/check" ||', '  true ||')]),
    'r2-KMZX02-takeover-unchecked-in-place': ('item 8 (O11) / r3 item 6: the copy is not checked again where it is used',
                                              [('  (cd "$2" && sha256sum -c --quiet --strict SHA256SUMS) >> "$5" 2>&1 || return 1', '  true')]),
    'r2-KMZX03-no-dashdash': ('item 9 (KMZX-03): ssh reads the host name as an option',
                              [('-o ConnectTimeout=10 -- "$PEER" "sh \'$PEER_ORC\' role"', '-o ConnectTimeout=10 "$PEER" "sh \'$PEER_ORC\' role"'),
                               ('  case "$PEER" in\n    -*|', '  case "$PEER" in\n    --never-matches|')]),
    'r2-KMZX03-name-unchecked': ('item 9 (KMZX-03): a project name from the record is not checked',
                                 [('        if not re.fullmatch(r"[a-z][a-z0-9]{1,23}", name):', '        if False:')]),
    'r2-KMZX03-tar-status-lost': ('item 9 (O14): ship ignores a failed tar on its side of the pipe',
                                  [('  if [ "$(cat "$P/tar.rc" 2>/dev/null)" != 0 ] || [ $xrc -ne 0 ]; then', '  if [ $xrc -ne 0 ]; then')]),
    'r2-KMZX03-systemd-unquoted': ('item 9 (O14): a path with a space or % goes into the unit as it is',
                                   [("    *' '*|*%*) printf '\"%s\"' \"$(printf '%s' \"$1\" | sed 's/%/%%/g')\" ;;", "    *' '*|*%*) printf '%s' \"$1\" ;;")]),
    'r2-O10-records-unvalidated': ('item 10 (O10): the kit validators are not run on the records',
                                   [('        admin.validate_backup_copy_run(run)\n', '        pass\n')]),
    'r2-O10-project-sets-unchecked': ('item 10 (O10): the copied set is not compared with the completed set',
                                      [('    if sorted(copied) != sorted(names):', '    if False:')]),
    'r2-O10-no-web-state-ok': ('item 10 (O10): a copy without the current web state is accepted',
                               [('    if not isinstance(http, dict) or http.get("status") != "complete":', '    if not isinstance(http, dict):')]),
    'r2-O4-cleanup-failure-passes': ('item 11 (O4): a drill whose scratch was not deleted still says PASSED',
                                     [('    drill_end "$count projects restored, check PASSED" || exit 1', '    drill_end "$count projects restored, check PASSED" || exit 0')]),
    'r2-O4-no-interrupt-handler': ('item 11 (O4): an interrupted drill leaves its scratch runtime',
                                   [("  trap 'drill_end \"FAILED: interrupted\"; exit 1' INT TERM HUP\n  \"$PY\"", '  "$PY"')]),
    'r2-O4-no-drill-port-default': ('item 11 (O4): an older orc.conf has no drill ports',
                                    [('DRILL_PORT=${DRILL_PORT:-7453}; DRILL_DBPORT=${DRILL_DBPORT:-13317}', ':')]),
    # kittrial-kmzx r2, after the full mutant run: four single mutants above survive because another check
    # stands behind them for the same property (a layered check, so the single mutant is equivalent). Each of
    # these drops every layer of that property, and must be KILLED.
    'r2-OWN-SUMS-2-all': ('KMZX-04/item 8: a malformed SHA256SUMS line passes (no --strict, and the manifest check skips it)',
                          [('(cd "$D" && sha256sum -c --quiet --strict SHA256SUMS) > "$PART/check"',
                            '(cd "$D" && sha256sum -c --quiet SHA256SUMS) > "$PART/check"'),
                           ('        if not match:\n            no(', '        if not match:\n            continue\n            no(')]),
    'r2-KMZX02-dotdot-path-all': ('item 8 (KMZX-02): a path outside the copy is read (no .. check, no listed==present check)',
                                  [('        if any(part in ("", ".", "..") for part in rel[2:].split("/")):', '        if False:'),
                                   ('    if set(listed) != want:\n', '    if False:\n')]),
    'r2-O2-put-back-unconfirmed-all': ('item 2 (O2/O8): putting back never confirms the service is stopped',
                                       [('  if [ "$(svc_state)" != stopped ]; then stop_service || return 1; fi\n  [ "$(svc_state)" = stopped ] || return 1\n',
                                         '  if [ "$(svc_state)" != stopped ]; then stop_service || true; fi\n')]),
    'r2-KMZX03-name-unchecked-all': ('item 9 (KMZX-03): a project name is never checked (orc.sh and the kit validators)',
                                     [('        if not re.fullmatch(r"[a-z][a-z0-9]{1,23}", name):', '        if False:'),
                                      ('        admin.validate_backup_status(status)\n', '        pass\n'),
                                      ('        admin.validate_backup_copy_run(run)\n', '        pass\n')]),
    'r2-O10-no-web-state-ok-all': ('item 10 (O10): a degraded web state is shipped (no web-state check, no kit validator, no record-status check)',
                                   [('    if not isinstance(http, dict) or http.get("status") != "complete":', '    if not isinstance(http, dict):'),
                                    ('        admin.validate_backup_status(status)\n', '        pass\n'),
                                    ('    if status.get("status") != "complete" or status.get("scope") != "all" \\',
                                     '    if False and status.get("status") != "complete" or status.get("scope") != "all" \\')]),
    # ---- kittrial-kmzx r3: one or more per MUST item 1-7 ----
    'r3-1-fence-without-the-lock': ('r3 item 1: fence does not wait for the lock a start holds',
                                    [('  lock_take 120\n  role_read\n  [ "$E" -gt "$EPOCH" ]', '  role_read\n  [ "$E" -gt "$EPOCH" ]')]),
    'r3-1-start-lets-go-early': ('r3 item 1: start lets the lock go before the service is registered',
                                 [('  write_config\n  managed && unit_ensure\n  gate_check "$OVR"\n',
                                   '  write_config\n  managed && unit_ensure\n  gate_check "$OVR"\n  lock_release; ORC_LOCK_HELD=$LOCKF\n')]),
    'r3-1-receive-no-role-recheck': ('r3 item 1: receive publishes without reading its role again',
                                     [('  role_get || refuse "$RGWHY"\n  case "$ROLE" in spare|fenced) ;; *) refuse "this machine became the $ROLE while the copy arrived: it is not published" ;; esac\n', '')]),
    'r3-1-receive-without-the-lock': ('r3 item 1: receive does not take the lock',
                                      [('  lock_take 300\n', '')]),
    'r3-2-journal-run-as-shell': ('r3 item 2: recover runs the journal as shell',
                                  [('  jtext=$(helper journal "$JOURNAL" "$BASE") ||', '  jtext=$(. "$JOURNAL"; helper journal "$JOURNAL" "$BASE") ||')]),
    'r3-2-archive-not-confined': ('r3 item 2: recover accepts any archive path the journal names',
                                  [('        if not re.fullmatch(re.escape(os.path.join(base, "runtime.spare-" + j["J_NOW"])) + r"(-([2-9]|[1-9][0-9]))?",\n                            aside):',
                                    '        if False:')]),
    'r3-2-archive-identity-unchecked': ('r3 item 2: the folder put back is not checked to be the one set aside',
                                        [('      if [ "$(helper id "$ASIDE")" != "$ASIDE_ID" ]; then', '      if false; then')]),
    'r3-2-unknown-step-accepted': ('r3 item 2: a journal step recover does not know is accepted',
                                   [('("J_STEP", j["J_STEP"] in STEPS)', '("J_STEP", True)')]),
    'r3-2-epoch-goes-down': ('r3 item 2: the rollback writes the epoch from before the take-over',
                             [('  [ "$HIGH" -gt "$RBE" ] && RBE=$HIGH\n  [ "$EPOCH" -gt "$RBE" ] && RBE=$EPOCH\n', '')]),
    'r3-2-marker-failure-not-rolled-back': ('r3 item 2: a primary marker that cannot be written is not rolled back',
                                            [('role_write primary "$NEW" "take-over from copy $C ($how)" || failed "the role marker $ROLEF could not be written"',
                                              'role_write primary "$NEW" "take-over from copy $C ($how)" || die "the role marker $ROLEF could not be written"')]),
    'r3-3-fence-timers-first': ('r3 item 3: fence sets the timers before it stops the service',
                                [('    role_write fenced "$E" "fenced by the other machine at epoch $E" || die "could not write the role marker $ROLEF: NOT fenced"\n',
                                  '    role_write fenced "$E" "fenced by the other machine at epoch $E" || die "could not write the role marker $ROLEF: NOT fenced"\n    timers_set fenced || die "the timers could not be set"\n')]),
    'r3-3-self-fence-timers-first': ('r3 item 3: ship fences itself and sets the timers before it stops',
                                     [('  role_write fenced "$1" "$2" || die "could not write the role marker $ROLEF (it still says $ROLE $EPOCH): stop the service by hand"\n',
                                       '  role_write fenced "$1" "$2" || die "could not write the role marker $ROLEF (it still says $ROLE $EPOCH): stop the service by hand"\n  timers_set fenced || die "the timers could not be set"\n')]),
    'r3-3-legacy-timers-ignored': ('r3 item 3: enabled timers without the record do not follow the role',
                                   [('  [ -f "$UNITDIR/$UNITNAME-ship.timer" ] || [ -f "$UNITDIR/$UNITNAME-drill.timer" ]\n', '  false\n')]),
    'r3-3-timer-failure-undoes-take-over': ('r3 item 3: a timer failure after the promotion fails the take-over',
                                            [('  timers_set primary || say "$TIMERS_WARN"\n  rm -f "$JOURNAL" "$BASE/take-over.names"',
                                              '  timers_set primary || failed "the timers could not be set"\n  rm -f "$JOURNAL" "$BASE/take-over.names"')]),
    'r3-3-warm-up-orphaned': ('r3 item 3: an interrupted take-over leaves the warm-up child running',
                              [('  warm_end\n  if [ -n "${UC:-}" ]', '  if [ -n "${UC:-}" ]')]),
    'r3-4-no-runtime-lock-evidence': ('r3 item 4: "stopped" without the runtime lock as evidence',
                                      [('  case "$rlk" in free) echo stopped ;; held) echo running ;; *) echo unknown ;; esac', '  echo stopped')]),
    'r3-4-signal-any-pid': ('r3 item 4: the stop signals a pid file without checking it names this service',
                            [('  helper argv "$sp" "$KIT/office_service.py" run --root "$RT" --logs "$2" --config "$3" --port "$4" --stop-seconds 5 || return 1\n  printf', '  printf')]),
    'r3-4-fence-reply-substring': ('r3 item 4: a fence reply that only contains the acknowledgement counts',
                                   [('  [ "$fout" = "FENCED at epoch $1; service stopped (confirmed)" ]\n',
                                     '  case "$fout" in *"FENCED at epoch $1; service stopped (confirmed)"*) return 0 ;; esac\n  return 1\n')]),
    'r3-5-ignored-gate-failure-ok': ('r3 item 5: a drop-in that ignores a failed gate ("-") passes',
                                     [('        if entry.get("ignore_errors") != "no":', '        if False:')]),
    'r3-5-gate-argv-prefix': ('r3 item 5: a gate with an added argument passes (prefix, not exact)',
                              [('        same = argv == " ".join(words)\n', '        same = argv.startswith(" ".join(words))\n')]),
    'r3-5-service-command-unchecked': ('r3 item 5: the effective ExecStart is not checked',
                                       [('    for prop, words in want.items():\n', '    for prop, words in list(want.items())[:1]:\n')]),
    'r3-5-running-process-unbound': ('r3 item 5: the running process is not bound to the restored runtime',
                                      [('  helper argv "$rpid" "$KIT/office_service.py" run --root "$RT" --logs "$LOGS" --config "$CFG" --port "$PORT" --stop-seconds 5 \\\n    || { say "the running process (pid $rpid) is not the office service of $RT"; return 1; }\n  helper serves "$rpid" "$RT" "$RTID" || return 1\n', '')]),
    'r3-6-members-unchecked': ('r3 item 6: receive extracts the stream without checking its members',
                               [('  tchk=$(helper tar-check "$PART/stream.tar" "$STAMP" 2>&1) ||', '  tchk= || true ||'),
                                ('  [ -z "$(find "$PART/x" -type f -links +1)" ] || refuse "it holds a hard link"\n', '')]),
    'r3-6-folders-unchecked': ('r3 item 6: an extra (empty) folder in a copy is accepted',
                               [('    if folders != expected:', '    if False:')]),
    'r3-6-copy-not-checked-at-use': ('r3 item 6: the private copy is not checked against its file list at use',
                                     [('  check_copy "$2" manifest records > "$4" 2> "$5" || return 1', '  check_copy "$2" records > "$4" 2> "$5" || return 1')]),
    'r3-7-generation-unchecked': ('r3 item 7: ship does not see a backup that ran during its copy',
                                  [('  cmp -s "$P/web.before" "$P/web.after" && cmp -s "$P/web.before" "$P/web.copy" \\\n', '  true \\\n')]),
    'r3-7-shipped-sha-unchecked': ('r3 item 7: a web-state file with other bytes of the same size is accepted',
                                   [('        if not isinstance(entry, dict) or entry.get("sha256") != sha(data) or entry.get("bytes") != len(data):',
                                     '        if not isinstance(entry, dict) or entry.get("bytes") != len(data):')]),
    'r3-7-no-ship-record': ('r3 item 7: the copy is accepted without the ship record',
                            [('    try:\n        shipped = json.loads(regular("orc-ship.json").decode("utf-8"))', '    print("\\n".join(names)); sys.exit(0)\n    try:\n        shipped = json.loads(regular("orc-ship.json").decode("utf-8"))')]),
    # kittrial-kmzx r4 (ADDENDUM-office2m-r4-1). A-R3-03: the five reviewer mutants of agy round 3, written against the
    # r4 code with the same intent; then one per new r4 property (A-R3-01, A-R3-02, A-R3-04).
    'r4-M1-admit-twice-skip-rename': ('A-R3-03 M1: the gate reads the admission record in place (no one-use rename)',
                                      [('  gu=$BASE/gate.admit.used-$$\n  mvnr "$ga" "$gu" 2>/dev/null || return 1\n', '  gu=$ga\n'),
                                       ('  rm -f "$gu"\n  [ $arc -eq 0 ]', '  [ $arc -eq 0 ]')]),
    'r4-M2a-admit-wrong-pid': ('A-R3-03 M2a: the record counts for a start that does not hold orc.lock itself',
                               [('        if not holds_flock(pid, lockf):\n', '        if False:\n')]),
    'r4-M2b-admit-wrong-epoch': ('A-R3-03 M2b: the record counts at another epoch than the marker',
                                 [('  [ "$ROLE" = primary ] && [ "$aepoch" = "$EPOCH" ] || return 1\n  say "gate: admitted',
                                   '  [ "$ROLE" = primary ] || return 1\n  say "gate: admitted')]),
    'r4-M3a-skip-web-after-only': ('A-R3-03 M3a: ship compares the copy with before, not the source after the copy',
                                   [('  cmp -s "$P/web.before" "$P/web.after" && cmp -s "$P/web.before" "$P/web.copy" \\\n',
                                     '  cmp -s "$P/web.before" "$P/web.copy" \\\n')]),
    'r4-M5-accept-without-orc-ship': ('A-R3-03 M5: a copy without orc-ship.json is accepted (checked when present)',
                                      [('    try:\n        shipped = json.loads(regular("orc-ship.json").decode("utf-8"))',
                                        '    if not os.path.lexists(os.path.join(top, "orc-ship.json")):\n        print("\\n".join(names)); sys.exit(0)\n    try:\n        shipped = json.loads(regular("orc-ship.json").decode("utf-8"))')]),
    'r4-1-read-one-chunk': ('A-R3-01: a web-state file is measured from its first 64 KiB only',
                            [('        while True:\n            chunk = os.read(fd, CHUNK)\n', '        for _ in (1,):\n            chunk = os.read(fd, CHUNK)\n')]),
    'r4-2-record-owner-unchecked': ('A-R3-02: an admission record of another user counts',
                                    [('        if not stat.S_ISREG(st.st_mode) or st.st_uid != euid:\n', '        if not stat.S_ISREG(st.st_mode):\n')]),
    'r4-2-base-mode-unchecked': ('A-R3-02: an admission record in a BASE that others can write counts',
                                 [('    if not stat.S_ISDIR(bst.st_mode) or bst.st_uid != euid or bst.st_mode & 0o022:\n',
                                   '    if not stat.S_ISDIR(bst.st_mode) or bst.st_uid != euid:\n')]),
    'r4-4-unmanaged-early-release': ('A-R3-04: the unmanaged start releases orc.lock before its child holds the runtime lock',
                                     [('    child_up "$cpid"; cu=$?\n', '    cu=0\n')]),
    # kittrial-kmzx r4c. A-R4-03: the three reviewer mutants of round 4 that survived; then the two halves of A-R4-01,
    # the pid file, the child's own rules, and A-R4-02.
    'r4-N3-admit-skip-argv': ('A-R4-03 N3: the record counts for any process that holds orc.lock, not only orc.sh start',
                              [('        if argv[2:3] != [b"start"] or not os.path.samefile(script, self_path):\n', '        if False:\n')]),
    'r4-N7-child-up-skip-holds': ('A-R4-03 N7: child_up does not wait for the runtime lock',
                                  [('    if svc_pid > /dev/null && helper holds "$1" "$RT/office-service.lock"; then return 0; fi\n',
                                    '    if svc_pid > /dev/null; then return 0; fi\n')]),
    'r4-N8-child-up-no-kill-on-timeout': ('A-R4-03 N8: a child slower than the bound is left running',
                                          [('    if [ $cu -eq 2 ]; then\n', '    if false; then\n')]),
    'r4c-1-no-trap': ('A-R4-01: an interrupted start does not end its child',
                      [('; die "interrupted: the service was not started"\' INT TERM HUP\n', '; die "interrupted: the service was not started"\' USR2\n')]),
    'r4c-1-child-lock-ignored': ('A-R4-01: svc_state says stopped while the child holds its lock',
                                 [('  case "$(child_lock)" in free) ;; held) echo running; return 0 ;; *) echo unknown; return 0 ;; esac\n', '')]),
    'r4c-1-child-not-awaited': ('A-R4-01: the stop does not wait until the child can be named',
                                [(' && [ $ci -lt $CHILD_UP_SECONDS ]; do sleep 1;', ' && false; do sleep 1;')]),
    'r4c-1-pid-file-by-the-start': ('A-R4-01: service.pid is written by the start, some time after the child exists',
                                    [('exec "$@"\' sh "$PIDF" \\\n', 'exec "$@"\' sh /dev/null \\\n'),
                                     ('    cpid=$!\n    exec 8>&-\n', '    cpid=$!\n    exec 8>&-\n    sleep 2; echo "$cpid" > "$PIDF"\n')]),
    'r4c-1-looking-counts-as-a-child': ('A-R4-01: a command that looks at child.lock is taken for a child',
                                        [('  flock -n -s -E 75 "$clf"', '  flock -n -E 75 "$clf"')]),
    'r4c-2-stale-record-kept': ('A-R4-02: a start leaves a stale admission record while it is not admitted yet',
                                [('  rm -f "$BASE/gate.admit"   # r4c', '  :   # r4c')]),
    # kittrial-f3bu: a take-over KILLed in its warm-up. 1: nothing says stopped while the child lives; 2: recover, stop and
    # fence end it, and only a pid with exactly its arguments is signalled; 3: a drill's child is not the service; 4: the
    # signals leave nothing.
    'f3bu-1-lock-ignored': ('property 1: svc_state does not look at the lock of the warm-up child',
                            [('  case "$(child_lock "$WARMF")" in free) ;; held) echo running; return 0 ;; *) echo unknown; return 0 ;; esac\n', '')]),
    'f3bu-1-lock-never-taken': ('property 1: the warm-up child of a take-over holds no lock',
                                [('  if [ "$1" = "$RT" ]; then\n    # (tried', '  if false; then\n    # (tried')]),
    'f3bu-2-child-not-ended': ('property 2: the stop does not end a warm-up child (the lock without a name)',
                               [('  warm_stop      # when', '  :      # when')]),
    'f3bu-2-not-under-systemd': ('property 2: with a systemd unit the warm-up child is left',
                                 [('  warm_stop      # when', '  managed || warm_stop      # when')]),
    'f3bu-2-named-by-the-wrong-settings': ('property 2: the child is looked for with the settings file of the service',
                                           [('warm_pid() { pid_named "$WARMLOGS/warm-up.pid" "$WARMLOGS" "$WARMCFG" "$PORT"; }',
                                             'warm_pid() { pid_named "$WARMLOGS/warm-up.pid" "$WARMLOGS" "$CFG" "$PORT"; }')]),
    'f3bu-2-arguments-unchecked': ('property 2: whatever process the pid file names is signalled',
                                   [('warm_pid() { pid_named "$WARMLOGS/warm-up.pid" "$WARMLOGS" "$WARMCFG" "$PORT"; }',
                                     'warm_pid() { cat "$WARMLOGS/warm-up.pid" 2>/dev/null; }')]),
    'f3bu-2-child-not-awaited': ('property 2: a child that cannot be named yet is not awaited',
                                 [(' && ! warm_pid > /dev/null && [ $wi -lt', ' && false && [ $wi -lt')]),
    'f3bu-2-pid-file-by-the-take-over': ('property 2: the pid file is written by take-over, some time after the child exists',
                                         [('sh -c \'echo "$$" > "$1" || exit 1; shift; exec "$@"\' sh "$4/warm-up.pid" \\\n',
                                           'sh -c \'shift; exec "$@"\' sh "$4/warm-up.pid" \\\n'),
                                          ('  WPID=$!; wok=no; wi=0\n  exec 8>&-\n',
                                           '  WPID=$!; wok=no; wi=0\n  exec 8>&-\n  sleep 2; echo "$WPID" > "$4/warm-up.pid"\n')]),
    'f3bu-2-no-kill-after-term': ('property 2: a child that does not end on TERM is left',
                                  [('  for wsig in TERM KILL; do', '  for wsig in TERM; do')]),
    'f3bu-2-pid-file-link-followed': ('property 2: the pid is written through a link, so the child has no name',
                                      [('  mkdir -p "$4" && rm -f "$4/warm-up.pid" || return 1', '  mkdir -p "$4" || return 1')]),
    'f3bu-3-drill-holds-the-lock': ('property 3: the warm-up child of a drill counts as the service',
                                    [('  if [ "$1" = "$RT" ]; then\n    # (tried', '  if true; then\n    # (tried')]),
    'f3bu-4-child-unknown-at-the-fork': ('signals: between the fork and WPID=$! the child is not found',
                                         [('  WPID=starting\n', '  WPID=\n')]),
    'f3bu-4-own-lock-kept': ('signals: the rollback takes its own copy of the lock for a living child',
                             [('  wer=0\n  exec 8>&-\n', '  wer=0\n')]),
    # kittrial-f3bu2: a second signal does not cut off a way back.
    'f3bu2-failed-second-signal': ('signals: a second signal cuts off the way back of a take-over',
                                   [('\nfailed() {\n  trap "" INT TERM HUP', '\nfailed() {\n  trap - INT TERM HUP')]),
    'f3bu2-drill-end-second-signal': ('signals: a second signal cuts off the end of a drill',
                                      [('\n  drill_end() {\n    trap "" INT TERM HUP',
                                        '\n  drill_end() {\n    trap - INT TERM HUP')]),
    # kittrial-f3bu3: what can hit one machine alone; one mutant per property P1 to P9, and two for rules that had no
    # test of their own (C-R4-12).
    'take-over-without-the-switch': ('P1: take-over runs although orc.conf does not say HANDOVER=on',
                                     [('    off) die "handover between two machines is not released yet', '    off) ;;\n    never) die "handover between two machines is not released yet')]),
    'the-exit-trap-outlives-the-lock': ('P2: a start that gave the lock back removes the record of a later start',
                                        [("    trap - EXIT INT TERM HUP\n  else\n", '  else\n')]),
    'project-without-the-lock': ('P3: project looks at the service and changes the runtime without orc.lock',
                                 [('  lock_take\n  running || die "start the service first:  sh orc.sh start"\n  command -v git >/dev/null || die "no git found; set GITDIR in orc.conf"\n  "$PY" "$KIT/admin.py" --root "$RT" add-project',
                                   '  running || die "start the service first:  sh orc.sh start"\n  command -v git >/dev/null || die "no git found; set GITDIR in orc.conf"\n  "$PY" "$KIT/admin.py" --root "$RT" add-project')]),
    'one-write-is-enough': ('P4: a record is published after one write, whatever that write took',
                            [('                left = left[taken:]\n', '                break\n')]),
    'the-port-must-match': ('P5: the background service is not named once PORT was changed',
                            [('svc_pid() { pid_named "$PIDF" "$LOGS" "$CFG" any; }', 'svc_pid() { pid_named "$PIDF" "$LOGS" "$CFG" "$PORT"; }')]),
    'unreadable-is-free': ('P6: a lock in a folder that cannot be looked into counts as not there',
                           [('  [ -d "${1%/*}/." ] && return 0\n', '  return 0\n')]),
    'the-log-line-decides': ('P7: a role that was written is reported as not written because its log line failed',
                             [('its line in $LOGS/role.log could not be written" >&2\n  return 0\n', 'its line in $LOGS/role.log could not be written" >&2\n  tail -n 1 "$LOGS/role.log" 2>/dev/null | grep -q "role $1 epoch $2: "\n')]),
    'the-unit-file-is-not-checked': ('P8: a timer whose file could not be written is reported as on',
                                     [('replace || { say "could not write $UNITDIR/$TNAME.timer"; return 1; }', 'replace || :')]),
    'status-read-before-the-bound': ('P9: backup-status reads the new record before its size was checked',
                                     [('  helper web-snapshot "$RT/backups" > /dev/null || die "a record of this backup cannot be used (see the line above): NOT SHIPPED"\n', '')]),
    'the-owner-of-base-is-not-asked': ('C-R4-12: an admission record in a BASE of another user counts',
                                       [('    if not stat.S_ISDIR(bst.st_mode) or bst.st_uid != euid or bst.st_mode & 0o022:\n',
                                         '    if not stat.S_ISDIR(bst.st_mode) or bst.st_mode & 0o022:\n')]),
    'stop-takes-unknown-for-stopped': ('C-R4-12: stop says not running while systemd does not answer',
                                       [('  [ "$sst" = stopped ] && { say "not running"; exit 0; }', '  [ "$sst" != running ] && { say "not running"; exit 0; }')]),
    # kittrial-q2yk: the end of a drill has a time limit.
    'q2yk-drill-end-unbounded': ('signals: the end of a drill waits without a limit for its scratch service',
                                 [('      child_stop "$DPID" 30\n',
                                   '      kill -TERM "$DPID" 2>/dev/null; wait "$DPID" 2>/dev/null\n')]),
    # kittrial-q2yk round 2: P1 to P4.
    'q2yk2-warn-on-137': ('P1: the warning goes by the status 137, whoever sent the KILL',
                          [('      child_stop "$DPID" 30\n', '      child_stop "$DPID" 30; dsr=$?\n'),
                           ('      [ -z "$CSKILL" ] || say "WARNING: the scratch',
                            '      [ $dsr -ne 137 ] || say "WARNING: the scratch')]),
    'q2yk2-25-seconds': ('P4: the limit is 25 seconds',
                         [('      child_stop "$DPID" 30\n', '      child_stop "$DPID" 25\n')]),
    # kittrial-q2yk round 3: a signal around the start of the scratch service is noted.
    'the-number-decides': ('P1: a scratch service with the number that $! held before is taken for the older process',
                           [("  DSIG=; trap 'DSIG=yes' INT TERM HUP\n", '  DSIG=; DPREV=$!; DPID=starting\n'),
                            ('    if [ -n "$DPID" ]; then\n',
                             '    if [ "$DPID" = starting ]; then DPID=$!; [ "$DPID" != "$DPREV" ] || DPID=; fi\n'
                             '    if [ -n "$DPID" ]; then\n')]),
    'the-old-number-is-signalled': ('P2: before the fork the pid in $! (the warm-up child, long ended) is signalled',
                                    [('    if [ -n "$DPID" ]; then\n', '    DPID=${DPID:-$!}\n    if [ -n "$DPID" ]; then\n')]),
    'q2yk3-not-noted': ('P1: a signal between the fork and DPID=$! ends the drill before it knows its service',
                        [("  DSIG=; trap 'DSIG=yes' INT TERM HUP\n", '  DSIG=\n')]),
    'q2yk3-ignored': ('P1: around the start a signal is ignored, by the drill and by its service',
                      [("  DSIG=; trap 'DSIG=yes' INT TERM HUP\n", "  DSIG=; trap '' INT TERM HUP\n")]),
    'q2yk3-forgotten': ('P1: a noted signal does not end the drill',
                        [('  [ -z "$DSIG" ] || { drill_end "FAILED: interrupted"; exit 1; }\n', '')]),
}
# The same for office_dolt.py.
DOLT_MUTANTS = {
    'only-parent-1-counts': ('P3: a child of a dead parent goes on when a subreaper adopted it',
                             [('    if os.getppid() != parent:\n', '    if os.getppid() == 1:\n')]),
}


def run_tests(script):
    """(exit code, the tests that failed) for the test module of ``script`` (orc.sh or office_dolt.py) run against it."""
    under, module = (('OFFICE_DOLT_UNDER_TEST', 'tests.test_office_dolt_parent_death') if script.name == DOLT.name
                     else ('ORC_SH_UNDER_TEST', 'tests.test_office_orc_sh'))
    env = dict(os.environ, **{under: str(script)})
    done = subprocess.run([sys.executable, '-m', 'unittest', module], cwd=str(KIT), env=env,
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    return done.returncode, outcomes(done.stdout.decode(errors='replace'))


def outcomes(output):
    """Each test that did not pass, as 'FAIL name' (an assertion), 'ERROR name' or 'UNEXPECTED SUCCESS name'."""
    found = []
    for line in output.splitlines():
        for tag in ('FAIL', 'ERROR', 'UNEXPECTED SUCCESS'):
            if line.startswith(tag + ': '):
                found.append('%s %s' % (tag, line[len(tag) + 2:].split()[0]))
    return found


def main(names):
    names = names or list(MUTANTS) + list(DOLT_MUTANTS)
    status = 0
    for script in [s for s, group in ((ORC, MUTANTS), (DOLT, DOLT_MUTANTS)) if any(name in group for name in names)]:
        base, failed = run_tests(script)
        print('baseline (unmutated %s): %s %s' % (script.name, 'PASS' if base == 0 else 'FAIL', ' '.join(failed)))
        if base != 0:
            status = 1
    with tempfile.TemporaryDirectory(prefix='orc-mutant-') as top:
        for name in names:
            script, (prop, changes) = (DOLT, DOLT_MUTANTS[name]) if name in DOLT_MUTANTS else (ORC, MUTANTS[name])
            text = original = script.read_text()
            missing = [old for old, _ in changes if text.count(old) != 1]
            if missing:
                print('%-38s NOT APPLIED (text not found exactly once: %r)  %s' % (name, missing[0], prop))
                status = 1
                continue
            for old, new in changes:
                text = text.replace(old, new)
            path = Path(top) / name / script.name
            path.parent.mkdir()
            path.write_text(text)
            code, failed = run_tests(path)
            killed = code != 0
            # r3: a kill counts as by assertion when at least one test FAILs (not only ERRORs).
            how = 'by assertion' if any(item.startswith('FAIL ') for item in failed) else 'NOT by assertion'
            print('%-38s %s  %s' % (name, ('KILLED %s' % how) if killed else 'SURVIVED (tests pass)', prop))
            if failed:
                print('    failed: %s' % ', '.join(failed))
            if not killed:
                status = 1
    return status


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
