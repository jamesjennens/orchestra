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
                              [('[ "$listed" = "$present" ] ||', 'true ||')]),
    'partial-run-accepted': ('slice 2: the spare accepts a partial copy run',
                             [('get("status")!="complete")\' "$D/backup-copy-run.json"',
                               'get("status")=="never")\' "$D/backup-copy-run.json"')]),
    'copy-overwritten': ('slice 2: the spare replaces a copy it already holds',
                         [('[ -e "$COPIES/$STAMP" ] && die', '[ -e "$COPIES/$STAMP" ] && false && die')]),
    # slices 3-4 (S0 point 1, the role marker and fencing; take-over)
    'gate-not-in-unit': ('slice 4: systemd skips the gate (no ExecStartPre)',
                         [('      echo "ExecStartPre=/bin/sh $SELF gate"\n', '')]),
    'spare-marker-ignored': ('slice 4: the gate ignores a spare marker',
                             [('    spare) die "this machine is the spare: its service starts only through  sh orc.sh take-over" ;;',
                               '    spare) ;;')]),
    'gate-unreachable-as-stopped': ('slice 4: the gate takes an unreachable spare as stopped',
                                    [('  echo \'primary: NOT STARTED, spare unreachable; type: sh orc.sh start --spare-is-stopped "reason"\' > "$BASE/status.line"',
                                      '  exit 0')]),
    'epoch-reversed': ('slice 4: the epoch comparison is reversed',
                       [('if [ "$PEPOCH" -gt "$EPOCH" ]; then', 'if [ "$PEPOCH" -lt "$EPOCH" ]; then')]),
    'ship-continues-peer-primary': ('slice 4: ship carries on when the other machine is primary',
                                    [('  if [ "$PROLE" = primary ]; then\n    running && sh "$SELF" stop',
                                      '  if false; then\n    running && sh "$SELF" stop')]),
    'receive-on-primary': ('slice 4: receive is accepted while the local marker is primary',
                           [('spare|fenced) ;; *) die "this machine is the $ROLE, not a spare: it takes no copy" ;;',
                             '*) ;;')]),
    'takeover-unreachable-alone': ('slice 3: take-over accepts an unreachable primary alone',
                                   [('[ -n "$OFF" ] || die "the other machine does not answer.', 'true || die "the other machine does not answer.')]),
    'takeover-running-peer': ('slice 3: take-over ignores a primary that answers running',
                              [('[ "$PSVC" = stopped ] || die "the other machine answers and its service is running',
                                'true || die "the other machine answers and its service is running')]),
    'takeover-failed-start-keeps-primary': ('slice 3: a failed take-over leaves the marker as primary',
                                            [('role_write "$ROLE0" "$EPOCH0" "take-over failed at start"', ':')]),
    'takeover-failed-restore-keeps-primary': ('slice 3: a failed restore flips the marker anyway',
                                              [('role_write "$ROLE0" "$EPOCH0" "take-over failed: $1"',
                                                'role_write primary "$((EPOCH0+1))" "take-over failed: $1"')]),
    'takeover-second-allowed': ('slice 3: a second take-over is allowed while primary',
                                [('    primary) die "this machine is already the primary (epoch $EPOCH): a second take-over is refused; fail back first" ;;',
                                  '    primary) ;;')]),
    'takeover-no-fence': ('slice 3: take-over does not fence the old primary',
                          [('"sh \'$PEER_ORC\' fence $NEW"', '"true"')]),
    'takeover-copy-unchecked': ('slice 3: take-over uses the newest copy without checking it',
                                [('    if copy_good "$COPIES/$c"; then C=$c; break; fi\n    say "copy $c does not check out; passing over it"\n  done\n  [ -n "$C" ] || die "no copy here checks out: nothing to take over from.',
                                  '    if true; then C=$c; break; fi\n    say "copy $c does not check out; passing over it"\n  done\n  [ -n "$C" ] || die "no copy here checks out: nothing to take over from.')]),
    'takeover-no-stub': ('slice 3: take-over runs on a kit without --same-name',
                         [('--root "$RT" restore-new --help 2>/dev/null | grep -q -- \'--same-name\'', '--root "$RT" restore-new --help 2>/dev/null | true')]),
    'takeover-continues-after-failure': ('slice 3: take-over carries on past a failed project restore',
                                         [('|| failed "the restore of $n failed; see $LOGS/take-over-restore.out"',
                                           '|| true')]),
    'takeover-runtime-dropped': ('slice 3: the old runtime is deleted, not kept',
                                 [('if [ -e "$RT" ]; then mv "$RT" "$BASE/runtime.spare-$NOW" || failed "could not set $RT aside"; fi',
                                   'if [ -e "$RT" ]; then rm -rf "$RT"; fi')]),
    'takeover-http-state-missing': ('slice 3: the web state is not restored with the last project',
                                    [('--same-name --restore-http-state --credentials "$CRED"', '--same-name')]),
    'takeover-no-warm-up': ('slice 3: take-over restores into a runtime that never started',
                            [('  warm_up "$NEXT" "$PORT" "$BASE/runtime.next.json" "$LOGS/take-over-warm-up" ||', '  true ||')]),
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
                               [('extra="--restore-http-state --credentials revoke"', 'extra="--restore-http-state --credentials keep"')]),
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
