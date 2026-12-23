"""Mutant runner for office-install/orc.sh (kittrial-kmzx).

Each mutant is one exact text change to a copy of orc.sh that breaks one property the tests in
tests/test_office_orc_sh.py guard. The runner applies it, runs that test module against the copy
(ORC_SH_UNDER_TEST), and expects it to FAIL. A mutant whose text is not found is reported, not
skipped silently. Exit 0 only when the unmutated script passes and every mutant is killed.

    python3 tests/office_orc_sh_mutants.py [NAME ...]
"""
import os
import subprocess
import sys
import tempfile
from pathlib import Path

KIT = Path(__file__).resolve().parents[1]
ORC = KIT / 'office-install' / 'orc.sh'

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
                       [('rm -rf "$COPIES/$old"', 'rm -rf "$COPIES/$old"*')]),
    'keep-49': ('slice 2: a 49th copy is kept', [('KEEP=48', 'KEEP=49')]),
    'checksums-not-checked': ('slice 2: the spare does not verify the checksums',
                              [('(cd "$D" && sha256sum -c --quiet --strict SHA256SUMS)', '(cd "$D" && true)')]),
    'file-list-not-checked': ('slice 2: a file not in SHA256SUMS is accepted',
                              [('        if set(listed) != want:\n', '        if False:\n')]),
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
                         [('[ -e "$COPIES/$STAMP" ] && die', '[ -e "$COPIES/$STAMP" ] && false && die')]),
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
                                              [('role_write "$ROLE0" "$EPOCH0" "take-over failed: $1"',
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
                                 [('    mv "$RT" "$ASIDE" && [ -d "$ASIDE" ]', '    rm -rf "$RT" && mkdir "$ASIDE" && [ -d "$ASIDE" ]')]),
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
                           [('    rm -rf "$SCR"\n', '')]),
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
                   [('(cd "$D" && sha256sum -c --quiet --strict SHA256SUMS) > "$PART.check"',
                     '(cd "$D" && sha256sum -c --quiet SHA256SUMS) > "$PART.check"')]),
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
                               [('  [ "$(svc_state)" = stopped ] || pb_ok=no\n', '')]),
    'r2-O2-no-journal': ('item 2 (O2): an unfinished take-over leaves no record, so a start is not blocked',
                         [('  [ -e "$JOURNAL" ] || [ -L "$JOURNAL" ] || return 1\n  jp=', '  return 1\n  jp=')]),
    'r2-O2-no-interrupt-handler': ('item 2 (O2): an interrupted take-over does not put things back',
                                   [("  trap 'failed \"interrupted\"' INT TERM HUP\n", '')]),
    'r2-O6-legacy-unit-kept': ('item 3 (O6): a unit without the gate is left as it is',
                               [('  managed || return 0\n  uexp=', '  return 0\n  uexp=')]),
    'r2-O6-loaded-not-verified': ('item 3 (O6): the unit is not checked as loaded after the reload',
                                  [('  unit_loaded_ok || die "systemd does not run the role gate', '  true || die "systemd does not run the role gate')]),
    'r2-O7-override-any-process': ('item 3 (O7): any override file passes the gate, whoever wrote it',
                                   [('      *"$ME start --spare-is-stopped "*)\n        if [ "$oepoch" = "$EPOCH" ]; then',
                                     '      *)\n        if true; then')]),
    'r2-O7-override-kept': ('item 3 (O7): the override is not removed after its start',
                            [("    trap 'rm -f \"$BASE/gate.override\"' EXIT\n", ''),
                             ('    rm -f "$BASE/gate.override"\n    ocmd=', '    ocmd=')]),
    'r2-O7-empty-peer-passes': ('item 3 (O7): an empty PEER passes without SINGLE_MACHINE=yes',
                                [('    [ "$SINGLE_MACHINE" = yes ] || die "no other machine is named', '    true || die "no other machine is named')]),
    'r2-O8-unknown-is-stopped': ('item 4 (O8): a systemd that does not answer counts as stopped',
                                 [('      *) echo unknown ;;\n    esac\n    return 0', '      *) echo stopped ;;\n    esac\n    return 0')]),
    'r2-O8-peer-token-unchecked': ('item 4 (O8): any service word from the other machine counts as stopped',
                                   [('service=running|service=stopped|service=unknown) PSVC=${3#service=}', 'service=*) PSVC=stopped')]),
    'r2-O8-fence-unconfirmed': ('item 4 (O8): a fence that did not confirm the stop counts as done',
                                [('  case "$fout" in *"FENCED at epoch $1; service stopped (confirmed)"*) return 0 ;; esac\n  return 1',
                                  '  return 0')]),
    'r2-O9-stale-primary-fences': ('item 5 (O9): ship fences itself on an older primary\'s word',
                                   [('    if [ "$EPOCH" -lt "$PEPOCH" ]; then', '    if true; then')]),
    'r2-O3-timers-not-moved': ('item 6 (O3): the timers stay as they were when the role changes',
                               [('  [ "$(cat "$TIMERS" 2>/dev/null)" = on ] || return 0\n', '  return 0\n')]),
    'r2-O3-role-not-before-start': ('item 6 (O3): setup tells the reader to start before a role is set',
                                    [('SETUP DONE. Next:  sh orc.sh role primary  (or spare; a one-machine installation sets SINGLE_MACHINE=yes in orc.conf and says primary), then  sh orc.sh user NAME, then  sh orc.sh start',
                                      'SETUP DONE. Next:  sh orc.sh user NAME, then  sh orc.sh start')]),
    'r2-KMZX01-role-link-followed': ('item 7 (KMZX-01): a role marker that is a link is followed',
                                     [('  [ -L "$ROLEF" ] && die "the role marker $ROLEF is a symbolic link', '  false && die "the role marker $ROLEF is a symbolic link')]),
    'r2-KMZX01-unreadable-is-none': ('item 7 (KMZX-01): an unreadable marker reads as no role',
                                     [('    [ -f "$ROLEF" ] && [ -r "$ROLEF" ] || die "the role marker $ROLEF is not a readable file"\n    ROLE=; EPOCH=\n    { read -r ROLE EPOCH _ < "$ROLEF"; } 2>/dev/null\n    [ -n "$ROLE" ] || die',
                                       '    [ -r "$ROLEF" ] || return 0\n    ROLE=; EPOCH=\n    { read -r ROLE EPOCH _ < "$ROLEF"; } 2>/dev/null\n    [ -n "$ROLE" ] || die')]),
    'r2-KMZX02-dotdot-path': ('item 8 (KMZX-02): a SHA256SUMS line with .. is accepted',
                              [('        if any(part in ("", ".", "..") for part in rel[2:].split("/")):', '        if False:')]),
    'r2-KMZX02-nested-excluded': ('item 8 (KMZX-02): every file named SHA256SUMS is left out of the list, not only the root one',
                                  [('        want = present - {"./SHA256SUMS"}', '        want = {r for r in present if not r.endswith("/SHA256SUMS")}')]),
    'r2-KMZX02-receive-sums-first': ('item 8 (KMZX-02): receive runs sha256sum before the manifest is checked',
                                     [('  check_copy "$D" manifest records > /dev/null 2> "$PART.check" ||', '  true ||')]),
    'r2-KMZX02-takeover-unchecked-in-place': ('item 8 (O11): take-over does not check the copy again where it lies',
                                              [('  (cd "$RT/backups" && sha256sum -c --quiet --strict SHA256SUMS) >> "$LOGS/take-over-check.err" 2>&1 \\\n    ||',
                                                '  true \\\n    ||')]),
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
                                   [("  trap 'drill_end \"FAILED: interrupted\"; exit 1' INT TERM HUP\n", '')]),
    'r2-O4-no-drill-port-default': ('item 11 (O4): an older orc.conf has no drill ports',
                                    [('DRILL_PORT=${DRILL_PORT:-7453}; DRILL_DBPORT=${DRILL_DBPORT:-13317}', ':')]),
    # kittrial-kmzx r2, after the full mutant run: four single mutants above survive because another check
    # stands behind them for the same property (a layered check, so the single mutant is equivalent). Each of
    # these drops every layer of that property, and must be KILLED.
    'r2-OWN-SUMS-2-all': ('KMZX-04/item 8: a malformed SHA256SUMS line passes (no --strict, and the manifest check skips it)',
                          [('(cd "$D" && sha256sum -c --quiet --strict SHA256SUMS) > "$PART.check"',
                            '(cd "$D" && sha256sum -c --quiet SHA256SUMS) > "$PART.check"'),
                           ('        if not found:\n            no(', '        if not found:\n            continue\n            no(')]),
    'r2-KMZX02-dotdot-path-all': ('item 8 (KMZX-02): a path outside the copy is read (no .. check, no listed==present check)',
                                  [('        if any(part in ("", ".", "..") for part in rel[2:].split("/")):', '        if False:'),
                                   ('        if set(listed) != want:\n', '        if False:\n')]),
    'r2-O2-put-back-unconfirmed-all': ('item 2 (O2/O8): putting back never confirms the service is stopped',
                                       [('  if [ "$pbs" != stopped ]; then stop_service || pb_ok=no; fi\n',
                                         '  if [ "$pbs" != stopped ]; then stop_service || true; fi\n'),
                                        ('  [ "$(svc_state)" = stopped ] || pb_ok=no\n', '')]),
    'r2-KMZX03-name-unchecked-all': ('item 9 (KMZX-03): a project name is never checked (orc.sh and the kit validators)',
                                     [('        if not re.fullmatch(r"[a-z][a-z0-9]{1,23}", name):', '        if False:'),
                                      ('        admin.validate_backup_status(status)\n', '        pass\n'),
                                      ('        admin.validate_backup_copy_run(run)\n', '        pass\n')]),
    'r2-O10-no-web-state-ok-all': ('item 10 (O10): a degraded web state is shipped (no web-state check, no kit validator, no record-status check)',
                                   [('    if not isinstance(http, dict) or http.get("status") != "complete":', '    if not isinstance(http, dict):'),
                                    ('        admin.validate_backup_status(status)\n', '        pass\n'),
                                    ('    if status.get("status") != "complete" or status.get("scope") != "all" \\',
                                     '    if False and status.get("status") != "complete" or status.get("scope") != "all" \\')]),
}


def run_tests(script):
    """(exit code, the tests that failed) for the test module run against ``script``."""
    env = dict(os.environ, ORC_SH_UNDER_TEST=str(script))
    done = subprocess.run([sys.executable, '-m', 'unittest', 'tests.test_office_orc_sh'], cwd=str(KIT), env=env,
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    failed = [line.split()[1] for line in done.stdout.decode(errors='replace').splitlines()
              if line.startswith(('FAIL: ', 'ERROR: ', 'UNEXPECTED SUCCESS: '))]
    return done.returncode, failed


def main(names):
    original = ORC.read_text()
    status = 0
    base, failed = run_tests(ORC)
    print('baseline (unmutated orc.sh): %s %s' % ('PASS' if base == 0 else 'FAIL', ' '.join(failed)))
    if base != 0:
        status = 1
    with tempfile.TemporaryDirectory(prefix='orc-mutant-') as top:
        for name in names or MUTANTS:
            prop, changes = MUTANTS[name]
            text = original
            missing = [old for old, _ in changes if text.count(old) != 1]
            if missing:
                print('%-38s NOT APPLIED (text not found exactly once: %r)  %s' % (name, missing[0], prop))
                status = 1
                continue
            for old, new in changes:
                text = text.replace(old, new)
            path = Path(top) / name / 'orc.sh'
            path.parent.mkdir()
            path.write_text(text)
            code, failed = run_tests(path)
            killed = code != 0
            print('%-38s %s  %s' % (name, 'KILLED (tests FAIL)' if killed else 'SURVIVED (tests pass)', prop))
            if failed:
                print('    failed: %s' % ', '.join(failed))
            if not killed:
                status = 1
    return status


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
