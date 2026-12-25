"""Mutants for the wake follow-ups. Run from the repository root: python3 tests/wake_followups_mutants.py

Each mutant undoes one part of the change, or is one that survived before it (A-P1OO-01 to -03), in a temporary copy
of the kit, one process at a time. It is killed only when test_wake_followups fails by assertion with no error. Exit 0
means every mutant was killed.
"""
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MODULE = 'tests.test_wake_followups'
# name, file, exact text, replacement
MUTANTS = (
    ('R665-60-bindings-trust-the-block', 'wake_delivery.py',
     "(block.items() if isinstance(block, dict) else ())", '(block or {}).items()'),
    ('R665-60-bindings-trust-the-entry', 'http_service.py',
     "        sound = wake_delivery.sound_enrollments(self.service.state.get('wake_enrollments'))\n"
     "        return {entry['recipient']: entry for entry in sound.values()\n"
     "                if entry['project'] == project and entry['owner']",
     "        block = self.service.state.get('wake_enrollments')\n"
     "        sound = {key: entry for key, entry in (block.items() if isinstance(block, dict) else ())\n"
     "                 if isinstance(entry, dict)}\n"
     "        return {entry['recipient']: entry for entry in sound.values()\n"
     "                if entry['project'] == project and entry['owner']"),
    ('R665-60-reads-complete', 'http_service.py',
     "body.update(complete=False, wake_error=", 'body.update(wake_error='),
    ('R665-60-looks-only-before-the-read', 'http_service.py',
     "        with self.service.store.lock:\n"
     "            wakes_damaged = wakes_damaged or self._wake_enrollments_damaged()\n", ''),
    ('R665-60-an-empty-damaged-block-is-no-wakes', 'http_service.py',
     "block = self.service.state.get('wake_enrollments', {})\n",
     "block = self.service.state.get('wake_enrollments') or {}\n"),
    ('R665-62-accepted-leaves-the-mark', 'http_service.py',
     "if recorded and row.get('task'):\n",
     "if recorded and bindings[row['recipient']]['kind'] == 'inbox' and row.get('task'):\n"),
    ('R665-62-any-result-clears-the-mark', 'overdue_inbox.py',
     "(result == 'accepted' and state.get(key)", '(result and state.get(key)'),
    ('R665-62-a-left-mark-stays', 'http_service.py',
     "and crossing.get('active') and crossing.get('delivered')):\n", 'and False):\n'),
    ('bhyw-2-3-hidden-moves-not-named', 'http_service.py', "        queue.hide(hidden)\n", ''),
    ('bhyw-2-row-withdrawn', 'wake_delivery.py',
     "                                                   and key not in kept):",
     "                                                   and key not in preserve_keys):"),
    ('bhyw-2-kept-rows-fill-the-limit', 'wake_delivery.py',
     "\n                                and key not in self.hidden)", ')'),
    ('bhyw-3-marker-dropped', 'wake_delivery.py',
     "and not uncertain(marker) and key not in kept):", 'and not uncertain(marker) and key not in preserve_keys):'),
    ('bhyw-3-overdue-not-named', 'wake_delivery.py',
     "for reason in (move['reason'], 'overdue'))", "for reason in (move['reason'],))"),
    ('bhyw-3-notes-not-named', 'wake_delivery.py',
     "move['source'], move.get('task') or move.get('note'), reason)\n            for",
     "move['source'], move.get('task'), reason)\n            for"),
    ('bhyw-2-in-flight-outcome-refused', 'http_service.py',
     "begun_before = step == 'outcome' and key in queue.hidden\n", 'begun_before = False\n'),
    ('bhyw-2-kept-wake-begins-on-the-inbox', 'http_service.py',
     "begun_before = step == 'outcome' and key in queue.hidden\n", 'begun_before = key in queue.hidden\n'),
    ('bhyw-2-in-flight-outcome-judged-as-inbox', 'http_service.py',
     "kind = None if begun_before else bindings[row['recipient']]['kind']\n",
     "kind = bindings[row['recipient']]['kind']\n"),
    # The key as well: the damaged entries of test_wake_followups stand under a key that alone makes them damaged.
    ('R665-60-an-inbox-entry-without-its-user-is-sound', 'wake_delivery.py',
     "\n            and (entry['kind'] != 'inbox' or inbox_uid(entry.get('unix_uid')))"
     "\n            and key == identity(entry['project'], entry['recipient'], 'enrollment', None, 'recipient'))\n",
     ')\n'),
    ('A-P1OO-01-attempted-rows-deleted', 'wake_delivery.py',
     "and row['state'] in ('pending', 'claimed') and row['attempts'] == 0):\n                del",
     "and row['state'] in ('pending', 'claimed')):\n                del"),
    ('A-P1OO-02-desktop-slowed', 'http_service.py',
     "if bindings[gap['recipient']]['kind'] != 'inbox'\n", "if bindings[gap['recipient']]['kind'] == 'parked'\n"),
    ('A-P1OO-03-any-owner-of-the-gap', 'http_service.py', " and entry.get('owed_by') == 'named_move'\n", '\n'),
    ('bhyw-4-unreadable-start', 'http_service.py',
     "and entry.get('source') is None and entry.get('since') is None}", "and entry.get('source') is None}"),
    ('bhyw-4-known-source', 'http_service.py',
     "and entry.get('source') is None and entry.get('since') is None}", "and entry.get('since') is None}"),
    ('item-05-inherited-tests-run-again', 'tests/test_review_r4_665.py',
     "        locals()[_name] = None\n", '        pass\n'),
)


def main():
    survived = 0
    with tempfile.TemporaryDirectory(prefix='wake-fu-mutants-') as folder:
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
                                     capture_output=True, text=True, timeout=600)
            finally:
                target.write_bytes(source)
            failed = re.findall(r'^FAIL: (\w+)', run.stderr, re.M)
            errors = re.findall(r'^ERROR: (\w+)', run.stderr, re.M)
            killed = run.returncode != 0 and bool(failed) and not errors
            survived += not killed
            print('%s %s: FAIL %s ERROR %s' % ('KILLED' if killed else 'NOT KILLED', name,
                                               sorted(set(failed)), errors))
            print('\n'.join(line[:200] for line in run.stderr.splitlines() if line.startswith('AssertionError')),
                  flush=True)
    print('%d mutants, %d not killed' % (len(MUTANTS), survived))
    return 1 if survived else 0


if __name__ == '__main__':
    sys.exit(main())
