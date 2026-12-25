"""Reverse mutants for kittrial-p1oo. Run from the repository root: python3 tests/inbox_switch_on_mutants.py

Each mutant undoes one part of the change in a temporary copy of the kit, one process at a time. It is killed only
when test_inbox_switch_on_p1oo fails by assertion with no error. Exit 0 means every mutant was killed.
"""
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MODULE = 'tests.test_inbox_switch_on_p1oo'
# name, file, exact text, replacement
MUTANTS = (
    ('60-withdraw-instead-of-delete', 'http_service.py',
     "        queue.forget_ordinary(project, inbox)\n", ''),
    ('61a-attention-unfiltered', 'http_service.py',
     "                            candidates = self._inbox_wake_candidates(queue, pid, bindings, candidates)\n", ''),
    ('61b-every-gap-polls-fast', 'http_service.py',
     "not self._gaps_worth_polling(queue, project, bindings, owed_gaps, owed_entries)", 'not owed_gaps'),
    ('61b-slows-other-transports', 'http_service.py',
     "return [gap for gap in gaps if bindings[gap['recipient']]['kind'] != 'inbox'\n                or ",
     "return [gap for gap in gaps if "),
    ('61b-forgets-undelivered-request', 'http_service.py',
     "\n                or (gap['recipient'], gap['task']) in undelivered]", ']'),
    ('61b-reuses-a-feed-with-a-gap', 'http_service.py',
     'if idle and bindings and not owed_gaps:', 'if idle and bindings:'),
    ('60-deletes-delivered-requests', 'wake_delivery.py',
     "                    and row['state'] in ('pending', 'claimed') and row['attempts'] == 0):\n"
     "                del self.rows[key]", "                    ):\n                del self.rows[key]"),
)


def main():
    survived = 0
    with tempfile.TemporaryDirectory(prefix='p1oo-mutants-') as folder:
        copy = Path(folder) / 'kit'
        shutil.copytree(ROOT, copy, ignore=shutil.ignore_patterns('.git', '__pycache__'))
        environment = dict(os.environ, PYTHONPATH=os.pathsep.join((str(copy), str(copy / 'tests'))),
                           PYTHONDONTWRITEBYTECODE='1')
        for name, path, old, new in MUTANTS:
            target = copy / path
            source = target.read_bytes()
            if source.count(old.encode()) != 1:
                raise SystemExit('%s: the text to change must occur exactly once' % name)
            target.write_bytes(source.replace(old.encode(), new.encode()))
            try:
                run = subprocess.run([sys.executable, '-m', 'unittest', MODULE], cwd=copy, env=environment,
                                     capture_output=True, text=True, timeout=300)
            finally:
                target.write_bytes(source)
            failed = re.findall(r'^FAIL: (\w+)', run.stderr, re.M)
            errors = re.findall(r'^ERROR: (\w+)', run.stderr, re.M)
            killed = run.returncode != 0 and bool(failed) and not errors
            survived += not killed
            print('%s %s: FAIL %s ERROR %s' % ('KILLED' if killed else 'NOT KILLED', name, failed, errors))
            print('\n'.join(line[:200] for line in run.stderr.splitlines() if line.startswith('AssertionError')),
                  flush=True)
    print('%d mutants, %d not killed' % (len(MUTANTS), survived))
    return 1 if survived else 0


if __name__ == '__main__':
    sys.exit(main())
