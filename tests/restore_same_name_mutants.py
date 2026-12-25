"""Mutant runner for restore-new --same-name (kittrial-9oyn).

Copies this checkout once (without .git) into a new folder, then for each mutant writes one exact text
change into that copy's admin.py, runs tests/test_restore_same_name.py there, expects it to FAIL, and
puts admin.py back. A mutant whose text is not found exactly once is reported NOT APPLIED. Exit 0 only
when the unmutated copy passes and every mutant is killed.

    python3 tests/restore_same_name_mutants.py WORK_DIR [NAME ...]      (WORK_DIR must not exist)
"""
import os
import shutil
import subprocess
import sys
from pathlib import Path

KIT = Path(__file__).resolve().parents[1]
MODULE = 'tests.test_restore_same_name'

# name: (property, [(old, new), ...]) in admin.py
MUTANTS = {
    'r1-removed': ('R1: --same-name accepted with two different names',
                   [("if args.same_name and args.project!=args.destination:", "if False:")]),
    'r9-removed': ('R9: --same-name combined with --without-coordination',
                   [("if args.same_name and args.without_coordination:", "if False:")]),
    'r3-removed': ('R3: a live project or creation record of the name is not refused',
                   [("    if held or project_creation.read_record(root,name) is not None:", "    if False:")]),
    'r5-removed': ('R5: an archived web project of the name is not refused',
                   [("                    and project['archived'] is True:", "                    and False:")]),
    'r6-removed': ('R6: a database of the name on the server is not refused',
                   [("    if name in names:", "    if False:")]),
    'r7-removed': ('R7: --same-name does not hold the office lock or check for a running web service',
                   [("    same_name=getattr(args,'same_name',False) and not getattr(args,'restore_http_state',False)",
                     "    same_name=False")]),
    'first-backup-not-skipped': ('the first backup is not skipped (the source backup is overwritten, the lock taken twice)',
                                 [("add_project(root,args.destination,requirements_default=False,first_backup=False)",
                                   "add_project(root,args.destination,requirements_default=False,first_backup=True)")]),
    'initialize-ignores-flag': ('initialize_project takes the first backup even with first_backup=False',
                                [("    if first_backup:\n        at('first-backup')", "    if True:\n        at('first-backup')")]),
    'held-copy-skipped': ('no held copy of the source family',
                          [("args.held=hold_same_name_source(root,args.project)", "args.held=None")]),
    'held-copy-open-modes': ('the held copy keeps the modes it was copied with',
                             [("            os.chmod(str(path),0o700 if path.is_dir() else 0o600)", "            pass")]),
    'old-warning-for-same-name': ('the old "DO NOT confer" warning is printed for a same-name restore',
                                  [("    if getattr(args,'same_name',False) and mark_family['entries']:",
                                    "    if False and mark_family['entries']:")]),
    'new-notice-for-other-name': ('the "keep their binding" notice is printed for a different name',
                                  [("    if getattr(args,'same_name',False) and mark_family['entries']:",
                                    "    if mark_family['entries']:")]),
    'mismatched-mark-kept': ('a mark that does not match its restored native event is kept',
                             [("        if record['project']==destination and marks.matches(entry,destination,native.get(record['event_id'])):",
                               "        if True:")]),
    'foreign-mark-kept': ('a mark bound to another project is kept',
                          [("        if record['project']==destination and marks.matches(entry,destination,native.get(record['event_id'])):",
                            "        if marks.matches(entry,record['project'],native.get(record['event_id'])):")]),
    'damaged-family-accepted': ('a damaged mark family no longer refuses under --same-name',
                                [("    marks.validate_backup(files)\n    members=", "    members=")]),
    'dropped-not-named': ('dropped marks are not named',
                          [("    if getattr(args,'same_name',False) and dropped_marks:", "    if False:")]),
    # kittrial-9oyn r2 (SN1 = 9OYN-01, SN2, T3)
    'r2-held-set-before-mkdir': ('SN1: a same-stamp collision takes the earlier held copy as its own and removes it (r1)',
                                 [("            except FileExistsError:\n                continue\n",
                                   "            except FileExistsError:\n                held=target\n                raise\n")]),
    'r2-empty-parent-left': ('SN1: an empty restore-held/ this call made is left after a mid-copy failure',
                             [("            parent.mkdir(mode=0o700)\n            made_parent=True\n",
                               "            parent.mkdir(mode=0o700)\n")]),
    'r2-family-every-name': ('SN1: the held family takes every NAME.* (staging and temporary names too)',
                             [("    return sorted(backups/(name+suffix) for suffix in SAME_NAME_FAMILY_SUFFIXES\n"
                               "                  if os.path.lexists(str(backups/(name+suffix))))",
                               "    return sorted(entry for entry in backups.iterdir() if entry.name==name or "
                               "entry.name.startswith(name+'.') and not entry.name.endswith('.lock'))")]),
    'r2-no-check-under-lock': ('SN2: R3/R5 run only before the office lock',
                               [("            if args.same_name:refuse_same_name_held(root,args.destination,locked='backup')",
                                 "            pass")]),
    'r2-missing-configured-state-empty': ('SN2: a configured web state that is missing counts as empty',
                                          [("        problem='the configured file is missing'", "        return {}")]),
    'r2-malformed-map-empty': ('SN2: a project map that is not a map counts as empty',
                               [("                problem='its projects are not a map'", "                return {}")]),
    'r2-locks-unnamed': ('SN2: a refusal under the locks still says "Nothing was changed."',
                         [("    created=[lock for lock in locks if RESTORE_NEW_LOCKS.get(lock,True)]\n",
                           "    return 'Nothing was changed.'\n")]),
    # kittrial-9oyn r3 item 8 (MUST): strict discovery
    'r3-default-is-file': ('item 8: in strict mode a default that is not a regular file is taken as absent',
                           [("        try:\n            os.lstat(str(default))\n        except FileNotFoundError:\n"
                             "            return None,None\n        return default,'default'\n",
                             "        if not default.is_file():return None,None\n        return default,'default'\n")]),
    'r3-archived-not-boolean-ok': ('item 8: an archived field that is not a JSON boolean is accepted',
                                   [("            elif not all(type(project.get('archived')) is bool for project in projects.values()):",
                                     "            elif False:")]),
    # kittrial-9oyn r3 item 10 (SHOULD)
    'r3-interface-lock-unnamed': ('item 10: the interface lock this run created is not named',
                                  [("    locks=[INTERFACE_LOCK_NAME] if INTERFACE_LOCK_NAME in RESTORE_NEW_LOCKS else []",
                                    "    locks=[]")]),
    'r3-held-kept-unnamed': ('item 10: a held copy that could not be removed is not named',
                             [("'%s'%(str(error)[:200],same_name_locks_note(name,'restore',kept=kept))",
                               "'%s'%(str(error)[:200],same_name_locks_note(name,'restore'))")]),
    'r3-office-lock-unnamed-with-state': ('item 10 (A-R2-04): a --restore-http-state refusal says nothing changed after creating the office lock',
                                          [("            refuse_running_http_service(root,live if live is not None else root/HTTP_STATE_JSON,\n"
                                            "                                        tail=same_name_locks_note(args.destination,'office'))",
                                            "            refuse_running_http_service(root,live if live is not None else root/HTTP_STATE_JSON)")]),
    # CI addendum W-02
    'w02-partial-fcntl-taken-as-posix': ('W-02: an fcntl without LOCK_NB is used as a POSIX lock (AttributeError)',
                                         [("        if not (hasattr(fcntl,'flock') and hasattr(fcntl,'LOCK_EX') and hasattr(fcntl,'LOCK_NB')):\n",
                                           "        if False:\n")]),
}


def run(copy):
    done = subprocess.run([sys.executable, '-m', 'unittest', MODULE], cwd=str(copy), stdout=subprocess.PIPE,
                          stderr=subprocess.STDOUT, env=dict(os.environ, PYTHONDONTWRITEBYTECODE='1'))
    failed = [line.split()[1] for line in done.stdout.decode(errors='replace').splitlines()
              if line.startswith(('FAIL: ', 'ERROR: '))]
    return done.returncode, failed


def main(argv):
    if not argv:
        sys.exit(__doc__)
    work = Path(argv[0]).resolve()
    if work.exists():
        sys.exit('%s exists: give a new folder' % work)
    copy = work / 'kit'
    shutil.copytree(str(KIT), str(copy), ignore=shutil.ignore_patterns('.git', '__pycache__'))
    admin = copy / 'admin.py'
    original = admin.read_text()
    status = 0
    code, failed = run(copy)
    print('baseline (unmutated admin.py): %s %s' % ('PASS' if code == 0 else 'FAIL', ' '.join(failed)))
    if code:
        status = 1
    for name in argv[1:] or MUTANTS:
        prop, changes = MUTANTS[name]
        missing = [old for old, _ in changes if original.count(old) != 1]
        if missing:
            print('%-28s NOT APPLIED (text not found exactly once: %r)  %s' % (name, missing[0][:60], prop))
            status = 1
            continue
        text = original
        for old, new in changes:
            text = text.replace(old, new)
        admin.write_text(text)
        try:
            code, failed = run(copy)
        finally:
            admin.write_text(original)
        killed = code != 0
        print('%-28s %s  %s' % (name, 'KILLED (tests FAIL)' if killed else 'SURVIVED (tests pass)', prop))
        if failed:
            print('    failed: %s' % ', '.join(failed))
        if not killed:
            status = 1
    shutil.rmtree(str(copy))
    return status


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
