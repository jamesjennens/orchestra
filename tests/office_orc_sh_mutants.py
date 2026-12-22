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
    'delete-by-glob': ('slice 2: pruning deletes by a pattern',
                       [('rm -rf "$COPIES/$old"', 'rm -rf "$COPIES/$old"*')]),
    'keep-49': ('slice 2: a 49th copy is kept', [('KEEP=48', 'KEEP=49')]),
    'checksums-not-checked': ('slice 2: the spare does not verify the checksums',
                              [('sha256sum -c --quiet --strict SHA256SUMS', 'true')]),
    'file-list-not-checked': ('slice 2: a file not in SHA256SUMS is accepted',
                              [('[ "$listed" = "$present" ] ||', 'true ||')]),
    'partial-run-accepted': ('slice 2: the spare accepts a partial copy run',
                             [('get("status")!="complete")\' "$D/backup-copy-run.json"',
                               'get("status")=="never")\' "$D/backup-copy-run.json"')]),
    'copy-overwritten': ('slice 2: the spare replaces a copy it already holds',
                         [('[ -e "$COPIES/$STAMP" ] && die', '[ -e "$COPIES/$STAMP" ] && false && die')]),
}


def run_tests(script):
    env = dict(os.environ, ORC_SH_UNDER_TEST=str(script))
    return subprocess.run([sys.executable, '-m', 'unittest', 'tests.test_office_orc_sh'], cwd=str(KIT), env=env,
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT).returncode


def main(names):
    original = ORC.read_text()
    status = 0
    base = run_tests(ORC)
    print('baseline (unmutated orc.sh): %s' % ('PASS' if base == 0 else 'FAIL'))
    if base != 0:
        status = 1
    with tempfile.TemporaryDirectory(prefix='orc-mutant-') as top:
        for name in names or MUTANTS:
            prop, changes = MUTANTS[name]
            text = original
            missing = [old for old, _ in changes if text.count(old) != 1]
            if missing:
                print('%-26s NOT APPLIED (text not found exactly once: %r)  %s' % (name, missing[0], prop))
                status = 1
                continue
            for old, new in changes:
                text = text.replace(old, new)
            path = Path(top) / name / 'orc.sh'
            path.parent.mkdir()
            path.write_text(text)
            killed = run_tests(path) != 0
            print('%-26s %s  %s' % (name, 'KILLED (tests FAIL)' if killed else 'SURVIVED (tests pass)', prop))
            if not killed:
                status = 1
    return status


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
