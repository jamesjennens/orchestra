"""Mutants for the reader of list flags. Run from the repository root: python3 tests/quoted_labels_mutants.py

Each mutant undoes one part of the change in a temporary copy of the kit, made of hardlinks (TMPDIR on the same disk); four copies are judged at a time. It is
killed only when test_quoted_labels_rtuv fails by assertion with no error. Exit 0 means the unchanged copy passes and
every mutant was killed.
"""
import os
import re
import shutil
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MODULE = 'tests.test_quoted_labels_rtuv'
SPLIT_WITHOUT_QUOTES = "    if '\"' not in value:\n        return value.split(',')\n"
# name, file, exact text, replacement
MUTANTS = (
    ('P1-comma-split-in-the-label-check', 'reserved_comments.py',
     'for part in list_flag_values(flag, value):', "for part in value.split(','):"),
    ('P1-the-end-of-a-joined-value-is-lost', 'reserved_comments.py',
     'return [(name, value) for name, value in flags if name in LABEL_WRITE_FLAGS[command]',
     "return [(name, value.partition('=')[0]) for name, value in flags if name in LABEL_WRITE_FLAGS[command]"),
    ('P2-comma-split-in-the-decision-gate', 'decision_attest.py',
     'for word in list_flag_values(name, value) if word]', "for word in str(value or '').split(',') if word]"),
    ('P2-spaces-stripped-in-the-decision-gate', 'decision_attest.py',
     'words = [word for word in list_flag', 'words = [word.strip() for word in list_flag'),
    ('P3-unreadable-list-passes', 'reserved_comments.py',
     "        if value[position] != ',':\n            raise UnreadableList(flag, value)\n",
     "        if value[position] != ',':\n            return value.split(',')\n"),
    ('P3-a-line-break-passes', 'reserved_comments.py',
     "    if '\\n' in value or '\\r' in value:\n", '    if False:\n'),
    ('P3-a-quote-inside-a-word-passes', 'reserved_comments.py', '|([^",]*)', '|([^,]*)'),
    ('P4-comma-split-in-the-id-check', 'reserved_comments.py',
     '    entries = list_flag_values(flag, value)\n', "    entries = value.split(',')\n"),
    ('P4-a-comma-inside-an-id-passes', 'reserved_comments.py',
     "any('\"' in entry or ',' in entry for entry in entries)", 'False'),
    ('P5-every-quote-is-refused', 'reserved_comments.py',
     SPLIT_WITHOUT_QUOTES, SPLIT_WITHOUT_QUOTES + '    raise UnreadableList(flag, value)\n'),
    ('P5-spaces-lost-without-quotes', 'reserved_comments.py',
     SPLIT_WITHOUT_QUOTES, SPLIT_WITHOUT_QUOTES.replace('value.split', 'value.strip().split')),
    ('P6-type-alias-is-no-decision', 'reserved_comments.py', "'dec': 'decision', 'adr': 'decision', ", ''),
    ('P6-type-alias-case', 'reserved_comments.py', '_TYPE_ALIASES.get(value.lower(), value)', '_TYPE_ALIASES.get(value, value)'),
    ('P6-the-gate-takes-the-type-as-written', 'decision_attest.py', '= stored_type(value)', '= value'),
    ('P6-remove-before-add', 'decision_attest.py',
     "[label for label in labels + change['add'] if label not in change['remove']]",
     "[label for label in labels if label not in change['remove']] + change['add']"),
    ('P7-dropped-token', 'reserved_comments.py',
     '                unknown.append(token)   # `-=x` names no flag\n', '                pass\n'),
    ('P7-dropped-token-in-a-comment', 'reserved_comments.py',
     '            return None                 # `-=x` names no flag, and bd refuses it\n', '            pass\n'),
    ('P7-dropped-token-in-the-operator-flags', 'reserved_comments.py',
     '        return token                    # `-=x` names no flag: ambiguous, as an unknown shorthand\n', '        pass\n'),
    ('P7-dropped-token-in-the-file-flags', 'reserved_comments.py',
     '    if not chars:\n        return token\n', ''),
    ('P7-help-scan-drops-it', 'http_authority.py',
     "            if not letters:\n                return None                              # `-=x` names no flag, and bd refuses it\n", ''),
    ('P7-read-scan-drops-it', 'reserved_comments.py',
     '            if not letters:             # `-=x` names no flag, and bd refuses it\n', '            if False:\n'),
    ('P7-subcommand-scan-drops-it', 'reserved_comments.py', "if token == '--' or token.startswith('-='):", "if token == '--':"),
    ('P7-global-value-flags-dropped', 'reserved_comments.py',
     "value_long = BD_LONG_VALUE_FLAGS.get(command, set()) | BD_GLOBAL_VALUE_FLAGS\n",
     'value_long = BD_LONG_VALUE_FLAGS.get(command, set())\n'),
    ('P8-last-colon', 'reserved_comments.py',
     "kind, colon, rest = part.partition(':')", "kind, colon, rest = ('', ':', part.rpartition(':')[2])"),
    ('P8-id-not-stripped', 'reserved_comments.py', 'rest.strip() if colon else kind', 'rest if colon else kind'),
    ('P9-the-refusal-has-its-own-name', 'endpoint.py', '(raw_lifecycle.Refusal,UnreadableList)', 'raw_lifecycle.Refusal'),
    ('P9-no-text-is-no-list', 'reserved_comments.py',
     "    if value is None or value == '':\n", '    if not value:\n'),
    ('P6-two-aliases-missing', 'reserved_comments.py', ", 'feat': 'feature', 'enhancement': 'feature'}", '}'),
    ('P6-a-type-that-is-no-text', 'reserved_comments.py', ' if isinstance(value, str) else value\n\n\ndef _label_values', '\n\n\ndef _label_values'),
    ('P8-external-without-a-colon', 'reserved_comments.py', "if part.startswith('external:'):", "if part.partition(':')[0] == 'external':"),
    ('P9-no-value-for-the-ids', 'reserved_comments.py', '    if not entries:\n        return []\n', ''),
    ('P10-empty-join-takes-the-next', 'reserved_comments.py',
     'letter, rest = token[1], _joined_value(token[2:])', "letter, rest = token[1], _joined_value(token[2:]) if token[2:] != '=' else ''"),
    ('P10-empty-join-takes-the-next-in-the-shared-scan', 'reserved_comments.py',
     'if position < len(body) - 1:', "if position < len(body) - 1 and body[position + 1:] != '=':"),
    ('P10-an-empty-join-is-empty', 'reserved_comments.py', "rest[1:] if len(rest) > 1 and rest[0] == '='", "rest[1:] if rest[:1] == '='"),
    ('P11-strips-every-equals-sign', 'reserved_comments.py', "return rest[1:] if len(rest) > 1 and rest[0] == '=' else rest", "return rest.lstrip('=') or rest[:1]"),
    ('P11-strips-every-equals-sign-in-dep', 'reserved_comments.py',
     'letter, rest = token[1], _joined_value(token[2:])', "letter, rest = token[1], token[2:].lstrip('=')"),
    ('P11-strips-every-equals-sign-in-the-shared-scan', 'reserved_comments.py',
     'value = _joined_value(body[position + 1:])', "value = body[position + 1:].lstrip('=') or '='"),
    ('P10-the-offset-of-a-value', 'reserved_comments.py', 'prefix = len(token) - len(value)', 'prefix = end + 2 if end > 0 else position + 2'),
    ('P12-a-flag-before-the-subcommand-takes-nothing', 'reserved_comments.py',
     '                and token not in _BOOL_FLAGS_BEFORE_A_SUBCOMMAND:\n            index += 1\n',
     '                and token not in _BOOL_FLAGS_BEFORE_A_SUBCOMMAND:\n            pass\n'),
    ('P12-help-takes-nothing', 'reserved_comments.py', "(BD_GLOBAL_BOOL_FLAGS - {'--help', '-h'})", 'BD_GLOBAL_BOOL_FLAGS'),
    ('P12-a-hidden-add-is-a-read', 'reserved_comments.py', "if subcommand != 'add' and _subcommand_word(args) == 'add':", 'if False:'),
    ('P12-a-lone-dash-is-the-subcommand', 'reserved_comments.py', "        if not token.startswith('-'):\n            return token\n",
     "        if not token.startswith('-') or token == '-':\n            return token\n"),
    ('P12-an-empty-argument-is-the-subcommand', 'reserved_comments.py', "if not isinstance(token, str) or token == '':", 'if not isinstance(token, str):'),
    ('P12-a-dropped-type-counts', 'reserved_comments.py', "if spec is None or body.startswith('test.', position):", 'if spec is None:'),
    ('P12-the-bound-misses-a-cluster', 'endpoint.py',
     "return any(name in ('--description','-d','--body-file')", "return any('-qd' not in ' '.join(args) and name in ('--description','-d','--body-file')"),
)


def judge(mutant):
    """(passed, FAIL names, ERROR names, first assertion) of the module on one changed copy."""
    name, path, old, new = mutant
    with tempfile.TemporaryDirectory(prefix='list-flag-mutant-') as folder:
        copy = Path(folder) / 'kit'
        shutil.copytree(ROOT, copy, ignore=shutil.ignore_patterns('.git', '__pycache__'), copy_function=os.link)
        if path:
            source = (copy / path).read_bytes()
            if source.count(old.encode()) != 1:
                raise SystemExit('%s: the text to change must occur exactly once' % name)
            (copy / path).unlink()                      # a hardlink: the kit's own file stays as it is
            (copy / path).write_bytes(source.replace(old.encode(), new.encode()))
        environment = dict(os.environ, PYTHONPATH=os.pathsep.join((str(copy), str(copy / 'tests'))),
                           PYTHONDONTWRITEBYTECODE='1')
        run = subprocess.run([sys.executable, '-m', 'unittest', MODULE], cwd=copy, env=environment,
                             capture_output=True, text=True, timeout=600)
    failed = sorted(set(re.findall(r'^FAIL: (\w+)', run.stderr, re.M)))
    errors = sorted(set(re.findall(r'^ERROR: (\w+)', run.stderr, re.M)))
    said = next((line[:200] for line in run.stderr.splitlines() if line.startswith('AssertionError')), '')
    return run.returncode == 0, failed, errors, said


def main():
    survived = 0
    with ThreadPoolExecutor(max_workers=4) as pool:
        unchanged, *judged = pool.map(judge, (('unchanged', None, '', ''), *MUTANTS))
    if not unchanged[0]:
        raise SystemExit('the unchanged copy does not pass: FAIL %s ERROR %s' % unchanged[1:3])
    for mutant, (passed, failed, errors, said) in zip(MUTANTS, judged):
        killed = not passed and bool(failed) and not errors
        survived += not killed
        print('%s %s: FAIL %s ERROR %s\n%s' % ('KILLED' if killed else 'NOT KILLED', mutant[0], failed, errors, said))
    print('%d mutants, %d not killed' % (len(MUTANTS), survived))
    return 1 if survived else 0


if __name__ == '__main__':
    sys.exit(main())
