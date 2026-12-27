"""Mutant runner for a backup that tells the truth (kittrial-qq4o).

Copies this checkout once (without .git) into a new folder, then for each mutant writes its exact text
changes into that copy, runs the named classes of tests/test_backup_truth_qq4o.py (or ORC) there, expects them to
FAIL, and puts the file back. A mutant whose text is not found exactly once is reported NOT APPLIED. Exit 0
only when the unmutated copy passes and every mutant is killed by a failing assertion.

    python3 tests/backup_truth_mutants.py WORK_DIR [NAME ...]      (WORK_DIR must not exist)
"""
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

KIT = Path(__file__).resolve().parents[1]
MODULE = 'tests.test_backup_truth_qq4o'
ORC = 'tests.test_office_orc_sh.FailedPartsQq4o'      # a class of another module is named in full

# name: (property, file, classes, [(old, new), ...])
MUTANTS = {
    'failed-part-is-complete': ('P1: a failed part does not make the run incomplete', 'admin.py', 'FailedPart',
                                [("    if entry.get('status')!='complete':return []\n    return [(words",
                                  "    return []\n    return [(words")]),
    'failed-part-exits-1': ('P13: a failed part ends with 1', 'admin.py', 'FailedPart',
                            [("        raise SystemExit(BACKUP_PART_FAILED)\n", "        raise SystemExit(1)\n")]),
    'part-wins-over-the-pair': ('P13: a failed part wins over a failed pair', 'admin.py', 'FailedPart',
                                [("    if incomplete:\n        raise SystemExit('backup incomplete for: '", "    if False:\n        raise SystemExit('backup incomplete for: '")]),
    'exit-code-ignores-the-part': ('P1: the exit code does not say it', 'admin.py', 'FailedPart',
                                   [("for entry in results if failed_backup_parts(entry)]", "for entry in ()]")]),
    'older-record-not-reported': ('P1: --require-complete goes by the status word of the record', 'admin.py', 'FailedPart',
                                  [("        failed=failed_parts_text(entry)\n",
                                    "        failed=failed_parts_text(entry) if record['status']!='complete' else ''\n")]),
    'failed-part-skips-the-copy': ('P2: backup-copy skips a project with a failed part', 'admin.py', 'CopyWithAFailedPart',
                                   [("        elif entry['status']!='complete':\n            add(name,'the last run recorded %s, not complete'%entry['status'])\n    return sorted",
                                     "        elif entry['status']!='complete' or failed_backup_parts(entry):\n            add(name,'the last run recorded %s, not complete'%entry['status'])\n    return sorted")]),
    'age-is-ignored': ('P3: the age is ignored', 'admin.py', 'Age',
                       [("    if age>limit*3600:\n", "    if False:\n")]),
    'future-is-fresh': ('P3: a time in the future is fresh', 'admin.py', 'Age',
                        [("    if age<-BACKUP_FUTURE_SECONDS:\n", "    if False:\n")]),
    'bad-setting-is-the-default': ('P3: a bad setting is read as the default', 'admin.py', 'Age',
                                   [("        raise ValueError('backup_max_age_hours in deployment.private.json must be a whole number from %d to %d, not %s'\n                         %(low,high,ascii(value)[:40]))",
                                     "        return BACKUP_MAX_AGE_HOURS")]),
    'age-stops-the-copy': ('ruling 3: the age is part of require_complete_problems', 'admin.py', 'Age',
                           [("    return problems+web_state_problems(root,record)+[text",
                             "    return problems+web_state_problems(root,record)+[p for p in [backup_age_problem(root,record)] if p]+[text")]),
    'stale-stops-the-drill': ('ruling 3: stale fails office_verify', 'tools/office_verify.py', 'Age',
                              [("    if only_stale:\n", "    if False:\n")]),
    'json-first': ('P4: the JSON half is renamed before the records half is made', 'admin.py', 'WebStatePair',
                   [("            if os.path.lexists(str(records)):\n                made.append",
                     "            shutil=__import__('shutil');shutil.copy2(made[0][1],str(backups/HTTP_STATE_JSON))\n"
                     "            if os.path.lexists(str(records)):\n                made.append")]),
    'first-rename-stays': ('P4: a failed second rename leaves the first', 'admin.py', 'WebStatePair',
                           [("            if saved is not None:os.replace(saved,str(first))\n            elif len(made)>1:first.unlink()\n",
                             "            pass\n")]),
    'default-state-mixes-halves': ('P9: a state without its records file replaces the JSON half', 'admin.py', 'WebStatePair',
                                   [("                if os.path.lexists(str(backups/HTTP_STATE_RECORDS)):raise ValueError(missing)\n", "")]),
    'missing-records-is-complete': ('P9: a state without its records file is complete', 'admin.py', 'WebStatePair',
                                    [("                entry.update(status='degraded',reason=missing+", "                entry.update(reason=missing+")]),
    'broken-link-is-absent': ('P9: a broken link or a folder at the usual place is absent', 'admin.py', 'UsualPlace',
                              [("        try:os.lstat(str(source))\n", "        try:os.stat(str(source)+'.none')\n")]),
    'halves-not-compared': ('P5: the sums are not compared', 'admin.py', 'WebStatePair',
                            [("        if digest and file_sha256(path)!=digest:\n", "        if False:\n")]),
    'degraded-web-state-passes': ('P7: a degraded web state passes', 'admin.py', 'CopyLeavesWhatIsBad',
                                  [("        return ['the web state: the last run recorded it degraded (%s)'%http_state.get('reason')]\n",
                                    "        return []\n")]),
    'record-is-believed': ('P8: the record is believed, not the disk', 'admin.py', 'CopyLeavesWhatIsBad',
                           [("    if entry.get('status')!='complete':return problems\n", "    return problems\n")]),
    'left-part-is-exit-0': ('P8: a copy that left a part ends with 0', 'admin.py', 'CopyLeavesWhatIsBad',
                            [("    if skipped or left:\n        # The summary line", "    if skipped:\n        # The summary line")]),
    'damaged-attachment-is-silent': ('P10: a damaged attachment is not said', 'admin.py', 'DamagedAttachments',
                                     [("    if not isinstance(files,dict) or not files.get('problems'):return ''\n", "    return ''\n")]),
    'health-gives-no-reason': ('P11: health does not say why', 'office_service.py', 'FailedPart',
                               [("            backup_reason = _bounded(problems[0] if problems else", "            backup_reason = '' and _bounded(problems[0] if problems else")]),
    'restore-hides-failed-files': ('P12: restore-new does not say that the task files failed', 'admin.py', 'RestoreSaysTheAge',
                                   [("    if failed is None:return warning\n", "    return warning\n")]),
    'future-is-zero-age': ('P6: a backup from the future has the age 0', 'admin.py', 'RestoreSaysTheAge',
                           [("    now=time.time() if now is None else now;ahead=when-now\n",
                             "    now=time.time() if now is None else now;ahead=0\n")]),
    'web-state-future-is-zero-age': ('P6: a web state from the future has the age 0', 'admin.py', 'RestoreSaysTheAge',
                                     [("    stamp=_utc_text(when);ahead=when-now\n", "    stamp=_utc_text(when);ahead=0\n")]),
    'age-not-said': ('P6: restore-new does not say the age', 'admin.py', 'RestoreSaysTheAge',
                     [("            print(age_line)\n", "")]),
    'copied-sidecar-looks-new': ('ruling 5: a sidecar that is put back has the time of the copying', 'admin.py',
                                 'RestoreSaysTheAge',
                                 [("    os.utime(str(destination),ns=(when.st_atime_ns,when.st_mtime_ns))\n", "")]),
    'failed-interviews-end-with-0': ('P14: failed interviews of the backup end with 0', 'admin.py', 'RestoreCodes',
                                     [("    failed=None if without_interviews else recorded_failed_part(root,source,'interviews')\n",
                                       "    failed=None\n")]),
    'a-failed-part-ends-with-3': ('P14: a failed part ends with 3, as rights do', 'admin.py', 'RestoreCodes',
                                  [("RESTORE_PART_FAILED=4\n", "RESTORE_PART_FAILED=3\n")]),
    'left-out-interviews-end-with-4': ('P14: --without-interviews does not count as a choice', 'admin.py', 'RestoreCodes',
                                       [("    failed=None if without_interviews else recorded", "    failed=recorded")]),
    'the-line-names-no-way': ('take-over: the last line does not say how to go on', 'office-install/orc.sh', ORC,
                              [('      GOON="$GOON --accept-failed-parts"\n', '      GOON=\n')]),
    'stops-at-the-first-part': ('take-over: only the first project is named', 'office-install/orc.sh', ORC,
                                [('missing_add "$n" "$LOGS/take-over-restore.out" ;;',
                                  'missing_add "$n" "$LOGS/take-over-restore.out"; [ "$ACCEPT" = yes ] || break ;;')]),
    'every-failure-is-accepted': ('take-over: the option accepts every failure', 'office-install/orc.sh', ORC,
                                  [('      *) failed "the restore of $n$web failed;', '      *) [ "$ACCEPT" = yes ] || failed "the restore of $n$web failed;')]),
    'accepted-parts-are-not-said': ('take-over: the role log does not name what is missing', 'office-install/orc.sh', ORC,
                                    [('    role_log "take-over: --accept-failed-parts: goes', '    : "take-over: --accept-failed-parts: goes')]),
    'no-copy-after-1': ('P15: the nightly unit does not copy after 1', 'docs/OPERATIONS.md', 'NightlyUnit',
                        [('"$$EXIT_STATUS" in 0|1|3)', '"$$EXIT_STATUS" in 0|3)')]),
    'only-the-last-run-speaks': ('P17: a copy run drops the entries of the copies it left', 'admin.py', 'LaterRuns',
                                 [("                                              kept_copy_entries(destination,copied))\n",
                                   "                                              ())\n")]),
    'any-older-entry-is-kept': ('P17: an entry is kept whatever sidecar stands there', 'admin.py', 'LaterRuns',
                                [("        if same:kept.append(", "        kept.append(")]),
    'copied-and-kept': ('P17: the validator takes a project in copied and in kept', 'admin.py', 'LaterRuns',
                        [("        earlier=set(seen) ", "        earlier=set() ")]),
    'backup-names-no-sidecar': ('P17: backup does not record the sidecar it made', 'admin.py', 'LaterRuns',
                                [("                entry['coordination_sha256']=item['coordination_sha256']\n", "                pass\n")]),
    'an-older-kit-is-believed': ('P16: a record that says nothing of failed parts counts as good', 'admin.py', 'OffMachineCopy',
                                 [("            if 'failed_parts' in entry or 'failed_parts_recorded' in record]\n", "            ]\n")]),
    'the-copy-names-no-part': ('P16: backup-copy does not record the failed parts', 'admin.py', 'OffMachineCopy',
                               [("    return {'failed_parts':parts} if parts else {}\n", "    return {}\n")]),
    'the-copy-record-is-not-read': ('P16: restore-new does not read the copy record', 'admin.py', 'OffMachineCopy',
        [("    copied=next((entry for entry in copy_run_entries(raw) if entry['name']==source),None)\n",
          '    copied=None\n')]),
    'any-pair-of-that-name': ('P16: the copy record speaks for any pair of that name', 'admin.py', 'OffMachineCopy',
        [("    if copied is not None and copied['generation']['coordination_sha256']==sidecar:\n",
          '    if copied is not None:\n')]),
    'the-old-failure-stays': ('P16: a good copy does not end the warning', 'admin.py', 'OffMachineCopy',
        [("    if copied is not None and copied['generation']['coordination_sha256']==sidecar:\n",
          "    if copied is not None and copied['generation']['coordination_sha256']==sidecar and 'failed_parts' in copied:\n")]),
    'a-bad-copy-record-stops-the-restore': ('P16: a bad copy record is an error of the restore', 'admin.py', 'OffMachineCopy',
        [('    except (ValueError,RecursionError):return []\n',
          '    except KeyError:return []\n')]),
    'a-part-twice-is-valid': ('P16: the validator takes a part twice', 'admin.py', 'OffMachineCopy',
        [("\n        and len({part['part'] for part in parts})==len(parts))\n",
          ')\n')]),
    'the-age-of-the-older-copy': ('P16: the age is that of the last full copy', 'admin.py', 'OffMachineCopy',
        [('    said=recorded_backup(root,source)\n    if said is not None:when,how=',
          "    said=next((dict(entry,record=BACKUP_STATUS_NAME) for entry in read_backup_status(root)['projects']\n               if entry['name']==source and entry['status']=='complete'),None)\n    if said is not None:when,how=")]),
    'kept-is-not-read': ('P17: restore-new does not look in kept', 'admin.py', 'LaterRuns',
        [("    copied=next((entry for entry in copy_run_entries(raw) if entry['name']==source),None)\n",
          "    copied=next((entry for entry in copy_run_entries(raw)[:2] if entry['name']==source),None)\n")]),
    'the-put-back-copy-always-wins': ('P17: an own newer backup never decides', 'admin.py', 'LaterRuns',
        [('        if not made_here:\n',
          '        if True:\n')]),
    'a-failed-own-pair-decides': ('P17: an own run that failed decides', 'admin.py', 'LaterRuns',
        [('        if not made_here:\n',
          '        if not made_here and own is not None:\n')]),
    'the-time-still-decides': ('P18: an own backup decides only when its time is later', 'admin.py', 'NoClock',
        [("        made_here=(own is not None and own.get('coordination_sha256')==sidecar\n                   and own.get('copy_run_sha256')==hashlib.sha256(raw).hexdigest())\n",
          "        made_here=(own is not None and own.get('coordination_sha256')==sidecar\n                   and own.get('copy_run_sha256')==hashlib.sha256(raw).hexdigest())\n        made_here=made_here and utc_epoch(own['completed_at'])>(utc_epoch(copied['generation'].get('completed_at')) or 0)\n")]),
    'the-sidecar-alone-decides': ('P18: an own backup from before the put-back decides', 'admin.py', 'NoClock',
        [("        made_here=(own is not None and own.get('coordination_sha256')==sidecar\n                   and own.get('copy_run_sha256')==hashlib.sha256(raw).hexdigest())\n",
          "        made_here=own is not None and own.get('coordination_sha256')==sidecar\n")]),
    'the-copy-record-alone-decides': ('P18: an own backup of another sidecar decides', 'admin.py', 'NoClock',
        [("        made_here=(own is not None and own.get('coordination_sha256')==sidecar\n                   and own.get('copy_run_sha256')==hashlib.sha256(raw).hexdigest())\n",
          "        made_here=own is not None and own.get('copy_run_sha256')==hashlib.sha256(raw).hexdigest()\n")]),
    'backup-names-no-copy-record': ('P18: backup does not record the copy record that stands there', 'admin.py', 'NoClock',
        [("                entry['copy_run_sha256']=item['copy_run_sha256']\n",
          '                pass\n')]),
    'the-copy-record-is-read-each-time': ('P18: a restore reads the copy record more than once', 'admin.py', 'NoClock',
        [('    if held is not None and held[0]==Path(folder):return held[1]\n',
          '')]),
    'standing-lasts-one-night': ('P19: standing is taken from a complete entry only', 'admin.py', 'FailedNights',
        [("    sidecar=restore_sidecar_sha256(root,entry['name']);standing=pair_said(previous,sidecar)\n",
          "    sidecar=restore_sidecar_sha256(root,entry['name']);standing=pair_said(previous,sidecar)\n    if previous is not None and previous['status']!='complete':standing=None\n")]),
    'any-standing-counts': ('P19: standing counts for any sidecar', 'admin.py', 'FailedNights',
        [("        return standing if standing is not None and standing['coordination_sha256']==sidecar else None\n",
          '        return standing\n')]),
    'standing-is-taken-for-any-sidecar': ('P19: backup takes standing whatever sidecar is there', 'admin.py', 'FailedNights',
        [("    if standing is None or sidecar is None or standing.get('coordination_sha256')!=sidecar:return entry\n",
          "    if standing is None or 'coordination_sha256' not in standing:return entry\n")]),
    'standing-names-no-part': ('P19: standing does not name the failed parts', 'admin.py', 'FailedNights',
        [("    said['failed_parts']=recorded_failed_parts(entry)\n    return said\n",
          "    said['failed_parts']=[] if sidecar else recorded_failed_parts(entry)\n    return said\n")]),
    'standing-counts-as-complete': ('P19: the gate takes an entry with standing for complete', 'admin.py', 'FailedNights',
        [("        elif entry['status']!='complete':\n            add(name,'%s: the last",
          "        elif entry['status']!='complete' and 'standing' not in entry:\n            add(name,'%s: the last")]),
    'standing-is-copied': ('P19: backup-copy takes an entry with standing for complete', 'admin.py', 'FailedNights',
        [("        elif entry['status']!='complete':\n            add(name,'the last",
          "        elif entry['status']!='complete' and 'standing' not in entry:\n            add(name,'the last")]),
    'standing-is-not-checked': ('P19: the validator does not look at standing', 'admin.py', 'FailedNights',
        [("            if 'standing' in entry:validate_standing(name,entry['standing'])\n",
          '')]),
    'standing-in-a-complete-entry': ('P19: a complete entry may have standing', 'admin.py', 'FailedNights',
        [("                raise ValueError('Complete backup status for %s must not carry standing'%name)\n",
          '                pass\n')]),
}


def run(copy, classes):
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE='1')
    for name in ('PYTHONPATH', 'ORC_SH_UNDER_TEST'):
        env.pop(name, None)
    done = subprocess.run([sys.executable, '-m', 'unittest'] + [name if '.' in name else '%s.%s' % (MODULE, name) for name in classes],
                          cwd=str(copy), env=env, capture_output=True, text=True)
    return done.returncode, done.stderr


def main(argv):
    if not argv:
        sys.exit(__doc__)
    work, names = Path(argv[0]).resolve(), argv[1:] or list(MUTANTS)
    unknown = [name for name in names if name not in MUTANTS]
    if unknown:
        sys.exit('no such mutant: ' + ' '.join(unknown))
    work.mkdir(parents=True)
    copy = work / 'kit'
    shutil.copytree(str(KIT), str(copy), ignore=shutil.ignore_patterns('.git', '__pycache__'))
    code, err = run(copy, sorted({MUTANTS[name][2] for name in names}))
    print('unmutated: %s' % ('passes' if code == 0 else 'FAILS\n' + err[-2000:]), flush=True)
    bad = [] if code == 0 else ['unmutated']
    for name in names if code == 0 else []:
        what, rel, classes, changes = MUTANTS[name]
        path = copy / rel
        text = changed = path.read_text(encoding='utf-8')
        applied = True
        for old, new in changes:
            applied = applied and changed.count(old) == 1
            changed = changed.replace(old, new)
        if not applied:
            print('NOT APPLIED %s (%s)' % (name, what), flush=True)
            bad.append(name)
            continue
        path.write_text(changed, encoding='utf-8')
        try:
            code, err = run(copy, [classes])
        finally:
            path.write_text(text, encoding='utf-8')
        failed = re.findall(r'^FAIL: (\S+)', err, re.M)
        errors = re.findall(r'^ERROR: (\S+)', err, re.M)
        killed = code != 0 and failed and not errors
        print('%s %s (%s): %s' % ('killed' if killed else 'SURVIVED' if code == 0 else 'ERROR, NO VERDICT', name, what,
                                  ', '.join(sorted(set(failed or errors)))), flush=True)
        if not killed:
            bad.append(name)
    print('%d mutants, %d not killed%s' % (len(names), len(bad), ': ' + ' '.join(bad) if bad else ''))
    return 1 if bad else 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
