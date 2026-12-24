"""Run evidence: the test run an acceptance names, and the shapes that say it (kittrial-2lqz).

An ``approve`` or a ``tested=passed`` fact can name the run behind it: ``run_evidence`` is the run id,
the commit the run tested and the SHA-256 of a per-test result file (``test-results-v1``, written by
``tests/run_ci.py`` or ``tools/junit_results.py``). The deliverer names the tests that matter in the
contribution's ``accepted_tests``. ``run_evidence_override`` is an operator's explicit way round it, and
``acceptance_stamp`` is what the server records beside an approval.

This module holds the shapes and the readers. The READERS of stored records accept any value under these
names, because one bad field must not make a task's history unreadable; whoever judges an acceptance
applies the checks here and calls a bad value invalid. The writers check a sent field in full before
anything is stored, whether or not the project requires one (``check``).

The file is client-attested: the checks compare it with the claim, never with the CI service.
"""
import hashlib
import json
import re

import record_json
from requirements import _unique_object, canonical_bytes

ACCEPTED_TESTS = 'accepted_tests'
RUN_EVIDENCE = 'run_evidence'
OVERRIDE = 'run_evidence_override'
STAMP = 'acceptance_stamp'
#: The review operations whose stored record may carry each field.
REVIEW_FIELDS = {'contribute': frozenset({ACCEPTED_TESTS}), 'approve': frozenset({RUN_EVIDENCE, OVERRIDE, STAMP})}
#: The fields a lifecycle fact may carry, and only ``tested`` with ``passed`` may.
FACT_FIELDS = (RUN_EVIDENCE, OVERRIDE)

ACCEPTED_TESTS_MAX = 50
TEST_ID_MAX = 200
REASON_MAX = 1000
ADD_PATHS_MAX = 50
PATH_MAX = 300
RESULT_MAX_BYTES = 16 * 1024 * 1024
EVIDENCE_KEYS = ('run_id', 'tested_sha', 'file_sha256')
OVERRIDE_RECORD = 'OVERRIDE'

RESULT_KIND = 'test-results-v1'
#: Worst first. ``tools/junit_results.py`` writes by the same order; a test compares the two.
WORST_FIRST = ('failed', 'not-run', 'skipped', 'expected-failure', 'passed')
#: The answer for a named test the file says nothing about.
MISSING = 'missing'
NO_REASON = '(no reason given)'
RESULT_REQUIRED = ('schema_version', 'kind', 'run_id', 'tested_sha', 'tree_clean', 'tests', 'modules')
#: How much of one skip reason a refusal repeats, so that fifty of them fit in one.
REASON_SHOWN = 160
#: What the writer says of its host and its clock. Shown, never judged.
RESULT_OPTIONAL = ('platform', 'python', 'started_at', 'finished_at')

CI_RUN = re.compile(r'ci:([1-9][0-9]{0,18})')
CI_RUN_MAX = (1 << 63) - 1
LOG_RUN = re.compile(r'log:[0-9a-f]{64}')
COMMIT = re.compile(r'(?:[0-9a-fA-F]{40}|[0-9a-fA-F]{64})')
DIGEST = re.compile(r'[0-9a-f]{64}')
CONTROL = re.compile(r'[\x00-\x1f\x7f]')
DRIVE = re.compile(r'[A-Za-z]:')


class _NotPassed:
    """A gate argument the caller left out. Not ``None``, which says that a gate could not be read."""

    def __repr__(self):
        return '_NOT_PASSED'


_NOT_PASSED = _NotPassed()


class RunEvidenceRefusal(ValueError):
    """Run evidence, or a field that goes with it, that cannot be accepted. The endpoint marks it as
    ``refused: run-evidence``, so that a long list of skipped tests reaches the caller whole."""


def _plain(value, name):
    """The kit's plain-text rule for text another worker reads."""
    from review_workflow import plain_text          # imported here: review_workflow imports this module
    try:
        plain_text(value, name)
    except ValueError as error:
        raise RunEvidenceRefusal(str(error)) from None


def _ci_run(value):
    found = CI_RUN.fullmatch(value) if isinstance(value, str) else None
    return found is not None and int(found.group(1)) <= CI_RUN_MAX


def check_accepted_tests(value):
    """The contribution's list of exact test ids; answers it, or raises RunEvidenceRefusal."""
    if not isinstance(value, list) or not 1 <= len(value) <= ACCEPTED_TESTS_MAX:
        raise RunEvidenceRefusal('accepted_tests must be a list of 1 to %d test ids' % ACCEPTED_TESTS_MAX)
    seen = set()
    for number, name in enumerate(value):
        where = 'accepted_tests[%d]' % number
        if not isinstance(name, str) or not name.strip() or len(name) > TEST_ID_MAX or CONTROL.search(name):
            raise RunEvidenceRefusal('%s must be a test id of 1 to %d characters on one line' % (where, TEST_ID_MAX))
        _plain(name, where)
        if name in seen:
            raise RunEvidenceRefusal('%s repeats an earlier test id' % where)
        seen.add(name)
    return value


def check_run_evidence(value, operation):
    """The shape of ``run_evidence``. ``operation`` is ``approve`` or ``tested=passed`` and leads each refusal."""
    refused = operation + ' refused: '
    if value is None:
        raise RunEvidenceRefusal(refused + 'run_evidence is missing: ' + ', '.join(EVIDENCE_KEYS))
    if not isinstance(value, dict):
        raise RunEvidenceRefusal(refused + 'run_evidence must be an object with ' + ', '.join(EVIDENCE_KEYS))
    for key in EVIDENCE_KEYS:
        if value.get(key) is None or value[key] == '':
            raise RunEvidenceRefusal('%srun_evidence.%s is missing' % (refused, key))
    # A fact stores no scope of files, so only an approval may add paths to one.
    allowed = EVIDENCE_KEYS + (('add_paths',) if operation == 'approve' else ())
    unknown = sorted(str(key) for key in value if key not in allowed)
    if unknown:
        raise RunEvidenceRefusal('%srun_evidence does not take: %s' % (refused, ', '.join(unknown)))
    run_id = value['run_id']
    if not _ci_run(run_id) and not (isinstance(run_id, str) and LOG_RUN.fullmatch(run_id)):
        raise RunEvidenceRefusal(refused + 'run_evidence.run_id must be ci:NUMBER, or log:SHA256 of the result file '
                                           '(lower case) for a run outside CI')
    if not isinstance(value['tested_sha'], str) or not COMMIT.fullmatch(value['tested_sha']):
        raise RunEvidenceRefusal(refused + 'run_evidence.tested_sha must be a full commit id of 40 or 64 hexadecimal characters')
    if not isinstance(value['file_sha256'], str) or not DIGEST.fullmatch(value['file_sha256']):
        raise RunEvidenceRefusal(refused + 'run_evidence.file_sha256 must be 64 lower-case hexadecimal characters')
    if 'add_paths' in value:
        check_add_paths(value['add_paths'])
    return value


def check_override(value, operation):
    """The shape of ``run_evidence_override``; who may send one is judged elsewhere."""
    refused = operation + ' refused: run_evidence_override '
    if not isinstance(value, dict) or set(value) != {'record', 'reason'} or value['record'] != OVERRIDE_RECORD:
        raise RunEvidenceRefusal(refused + 'must be {"record": "OVERRIDE", "reason": "..."}')
    reason = value['reason']
    if not isinstance(reason, str) or not reason.strip() or len(reason) > REASON_MAX:
        raise RunEvidenceRefusal('%sneeds a reason of 1 to %d characters' % (refused, REASON_MAX))
    _plain(reason, refused + 'reason')
    return value


def check_sent_fields(payload, operation):
    """The shapes of whichever of the two fields a caller sent. A null was sent: it is refused, not ignored."""
    if RUN_EVIDENCE in payload and OVERRIDE in payload:
        raise RunEvidenceRefusal(operation + ' refused: run_evidence and run_evidence_override are both present; send one')
    if RUN_EVIDENCE in payload:
        check_run_evidence(payload[RUN_EVIDENCE], operation)
    if OVERRIDE in payload:
        check_override(payload[OVERRIDE], operation)


def check_add_paths(value):
    """Paths a caller adds to the files git lists. Each must already be in git's own form.

    Nothing is normalised: were ``./a`` taken for ``a``, one file could enter the list twice and two
    writers could hash different strings for the same scope.
    """
    if not isinstance(value, list) or len(value) > ADD_PATHS_MAX:
        raise RunEvidenceRefusal('add_paths must be a list of at most %d paths' % ADD_PATHS_MAX)
    seen = set()
    for number, path in enumerate(value):
        where = 'add_paths[%d] ' % number
        if not isinstance(path, str) or not path:
            raise RunEvidenceRefusal(where + 'must be a path relative to the top of the repository')
        if len(path) > PATH_MAX:
            raise RunEvidenceRefusal('%sis longer than %d characters' % (where, PATH_MAX))
        if CONTROL.search(path):
            raise RunEvidenceRefusal(where + 'holds a control character')
        if path.startswith(('/', '\\')) or DRIVE.match(path):
            raise RunEvidenceRefusal(where + 'is absolute; give it relative to the top of the repository')
        if '\\' in path:
            raise RunEvidenceRefusal(where + 'holds a backslash; use /')
        if any(part in ('', '.', '..') for part in path.split('/')):
            raise RunEvidenceRefusal(where + 'holds an empty, "." or ".." part')
        if path in seen:
            raise RunEvidenceRefusal(where + 'repeats an earlier path')
        seen.add(path)
    return value


def paths_sha256(git_paths, add_paths=()):
    """One digest for a scope of files: the union, in code point order, one path a line, in UTF-8."""
    return hashlib.sha256('\n'.join(sorted(set(git_paths) | set(add_paths))).encode('utf-8')).hexdigest()


def read_results(data, file_sha256):
    """The result file in ``data``, checked; every refusal names ``file_sha256``, the digest it was asked for by.

    ``tree_clean`` false is a statement the file may make, so it is read here and refused by the caller.
    """
    def refuse(text):
        raise RunEvidenceRefusal('the result file of file_sha256 %s %s' % (file_sha256, text))
    if len(data) > RESULT_MAX_BYTES:
        refuse('is larger than %d MiB' % (RESULT_MAX_BYTES >> 20))
    try:
        # A repeated key is refused: a plain parse keeps the last, so a skip followed by a pass would pass.
        document = record_json.loads(data.decode('utf-8'), object_pairs_hook=_unique_object)
    except UnicodeDecodeError:
        refuse('is not UTF-8 text')
    except json.JSONDecodeError as error:
        refuse('is not JSON (%s)' % error)
    except ValueError as error:
        refuse('cannot be read: %s' % error)
    if not isinstance(document, dict):
        refuse('does not hold a JSON object')
    missing = [key for key in RESULT_REQUIRED if key not in document]
    if missing:
        refuse('lacks ' + ', '.join(missing))
    unknown = sorted(set(document) - set(RESULT_REQUIRED) - set(RESULT_OPTIONAL))
    if unknown:
        refuse('has unknown fields: ' + ', '.join(unknown))
    if type(document['schema_version']) is not int or document['schema_version'] != 1:
        refuse('has a schema_version this kit does not know')
    if document['kind'] != RESULT_KIND:
        refuse('has a kind other than ' + RESULT_KIND)
    if document['run_id'] is not None and not _ci_run(document['run_id']):
        refuse('has a run_id that is neither ci:NUMBER nor null')
    if not isinstance(document['tested_sha'], str) or not COMMIT.fullmatch(document['tested_sha']):
        refuse('names no commit in tested_sha')
    if type(document['tree_clean']) is not bool:
        refuse('has a tree_clean that is neither true nor false')
    for key in RESULT_OPTIONAL:
        if document.get(key) is not None and not isinstance(document[key], str):
            refuse('has a %s that is not text' % key)
    for table in ('tests', 'modules'):
        if not isinstance(document[table], dict):
            refuse('has a %s that is not an object' % table)
        for name, entry in document[table].items():
            if (not isinstance(entry, dict) or not set(entry) <= {'outcome', 'reason'} or entry.get('outcome') not in WORST_FIRST
                    or not isinstance(entry.get('reason', ''), str)):
                refuse('has an invalid entry for %s in %s' % (name[:TEST_ID_MAX], table))
            if entry['outcome'] == 'skipped' and not entry.get('reason', '').strip():
                entry['reason'] = NO_REASON
    return document


def named_outcomes(document, names):
    """``[(id, outcome, reason)]`` for each named test, in order. Only ``passed`` is a pass.

    An id matches exactly. One without parameters also stands for every ``id[...]`` in the file, and
    the worst of them is its outcome. A test the file does not list, of a module that never loaded,
    reads as that module does, with its reason; anything else is ``missing``.
    """
    tests, modules = document['tests'], document['modules']
    families = {}
    for name in tests:
        families.setdefault(name.partition('[')[0], []).append(name)
    answer = []
    for name in names:
        found = [tests[name]] if name in tests else []
        if '[' not in name:
            found += [tests[each] for each in families.get(name, ()) if each != name]
        if not found:
            above = name.split('.')[:-1]
            while above and '.'.join(above) not in modules:
                above.pop()
            module = modules['.'.join(above)] if above else None
            # A module entry can say why a test did not run. It can never show that one passed.
            found = [module] if module is not None and module['outcome'] != 'passed' else [{'outcome': MISSING}]
            worst = found[0]
        else:
            worst = min(found, key=lambda entry: WORST_FIRST.index(entry['outcome']))
        answer.append((name, worst['outcome'], worst.get('reason', '')))
    return answer


def check_review_fields(payload):
    """The fields of one sent review record, by shape and by operation. A null was sent: it is refused."""
    if STAMP in payload:
        raise RunEvidenceRefusal('acceptance_stamp is set by the server and cannot be written here')
    operation = payload.get('operation')
    taken = REVIEW_FIELDS.get(operation, ()) if isinstance(operation, str) else ()
    for name in (ACCEPTED_TESTS, RUN_EVIDENCE, OVERRIDE):
        if name in payload and name not in taken:
            raise RunEvidenceRefusal('%s is not a field of this review operation' % name)
    if ACCEPTED_TESTS in payload:
        check_accepted_tests(payload[ACCEPTED_TESTS])
    check_sent_fields(payload, 'approve')


def refuse_override_here(payload):
    """The web service takes no override, as it takes no hold."""
    if OVERRIDE in payload:
        raise RunEvidenceRefusal('run_evidence_override is accepted over SSH only')


def require_accepted_tests(payload):
    """What a required gate asks of a contribution, on every path that writes one."""
    if ACCEPTED_TESTS not in payload:
        raise RunEvidenceRefusal('contribute refused: this project requires accepted_tests, the 1 to %d exact ids of the '
                                 'tests that show this work; an approval then needs a run in which they all passed'
                                 % ACCEPTED_TESTS_MAX)


def _shown(text, limit):
    """Text of a file somebody attached, on one line and without characters a terminal obeys."""
    flat = ''.join(each if each.isprintable() else '?' for each in ' '.join(text.split()))
    return flat if len(flat) <= limit else flat[:limit - 3] + '...'


NO_STORE = 'run_evidence cannot be checked: the task\'s files are not available to this writer'


def attached_file(files, task, sha256):
    """``(bytes, journal entry)`` of one live file of the task; every refusal names ``file_sha256``."""
    import task_files                               # imported here: most readers of this module open no file

    def refuse(text):
        raise RunEvidenceRefusal('the file of file_sha256 %s %s' % (sha256, text))
    try:
        entry = next((each for each in task_files.live(files, task) if each['sha256'] == sha256), None)
        if entry is None:
            refuse('is not attached to this task')
        if entry.get('purged'):
            refuse('was purged by an operator')
        if entry['bytes'] > RESULT_MAX_BYTES:
            refuse('is larger than %d MiB' % (RESULT_MAX_BYTES >> 20))
        with task_files.open_blob(files, sha256) as handle:
            data = handle.read(RESULT_MAX_BYTES + 1)
    except RunEvidenceRefusal:
        raise
    except (OSError, ValueError):
        refuse('is missing or damaged in the task\'s files')
    if hashlib.sha256(data).hexdigest() != sha256:
        refuse('is missing or damaged in the task\'s files')
    return data, entry


def verify(evidence, *, accepted_sha, contribution, files, task, ci_run_id=None):
    """The claim against the attached file. Answers what the stamp keeps; raises without the operation's lead."""
    claimed = evidence['tested_sha']
    if claimed.lower() != str(accepted_sha or '').lower():
        raise RunEvidenceRefusal('tested_sha %s is not the accepted commit %s' % (claimed, accepted_sha))
    names = contribution.get(ACCEPTED_TESTS)
    if ACCEPTED_TESTS not in contribution:
        raise RunEvidenceRefusal('contribution %s names no accepted_tests' % contribution.get('comment_id'))
    try:
        check_accepted_tests(names)
    except RunEvidenceRefusal as error:
        raise RunEvidenceRefusal('contribution %s names no valid accepted_tests (%s)'
                                 % (contribution.get('comment_id'), error)) from None
    data, entry = attached_file(files, task, evidence['file_sha256'])
    document = read_results(data, evidence['file_sha256'])
    run_id, stated = evidence['run_id'], document['run_id']
    if run_id.startswith('log:'):
        if run_id != 'log:' + evidence['file_sha256']:
            raise RunEvidenceRefusal('run_id %s does not match the result file log:%s' % (run_id, evidence['file_sha256']))
        if stated is not None:
            # Taken as a log it would escape the comparison with ci.run_id below.
            raise RunEvidenceRefusal('run_id %s does not match the result file %s' % (run_id, stated))
    else:
        if run_id != stated:
            raise RunEvidenceRefusal('run_id %s does not match the result file %s' % (run_id, stated or 'which names no run'))
        if ci_run_id is not None and run_id != 'ci:%s' % ci_run_id:
            raise RunEvidenceRefusal('run_id %s does not match ci.run_id %s' % (run_id, ci_run_id))
    if document['tested_sha'].lower() != claimed.lower():
        raise RunEvidenceRefusal('tested_sha %s is not the tested_sha of the result file, %s' % (claimed, document['tested_sha']))
    if document['tree_clean'] is not True:
        raise RunEvidenceRefusal('the result file says tree_clean is false; run the tests on a clean checkout of %s' % claimed)
    bad = [row for row in named_outcomes(document, names) if row[1] != 'passed']
    if bad:
        raise RunEvidenceRefusal('%d of %d accepted_tests did not pass in the result file: %s' % (len(bad), len(names), '; '.join(
            '%s (%s%s)' % (name, outcome, ': ' + _shown(reason, REASON_SHOWN) if reason.strip() else '')
            for name, outcome, reason in bad)))
    return {'tests': {'named': len(names), 'passed': len(names)},
            'file': {'attached_by': entry['by'], 'attached_at': entry['at']}, 'attested': 'client'}


def override_problem(actor, author, assignees, operators, owners):
    """Why ``actor`` may not use the override, or None. The kit's one listed-operator rule, and never the party
    of the work's author or assignee. What cannot be read refuses: nothing here falls back to names or to the
    environment."""
    from review_workflow import listed_operator_actor, load_party_owners, named_rule_actor, same_party
    if operators is None:
        return 'the operator list is unreadable'
    owners, problem = load_party_owners(owners)
    if problem:
        return 'the session registry is unreadable'
    if not listed_operator_actor(actor, operators, owners):
        return 'only a listed operator may use run_evidence_override, and %s is not one' % named_rule_actor(actor)
    for role, name in [('author', author)] + [('assignee', each) for each in assignees]:
        if isinstance(name, str) and name and same_party(actor, name, owners):
            return ('nobody overrides for their own work, and %s is the party of the %s'
                    % (named_rule_actor(actor), 'contribution\'s author' if role == 'author' else 'task\'s assignee'))
    return None


def check(operation, payload, contribution, gate, *, accepted_sha, actor, assignee, files, task, operators, owners,
          no_store=NO_STORE):
    """Judge the evidence of one ``approve`` or ``tested=passed`` before its only native write.

    Evidence or an override that was SENT is checked in full whatever the gate says, so no wrong claim is
    stored. With the gate ``required`` a missing one is refused, but for the approval of a contribution that
    names no ``accepted_tests`` at all (ruling Q-16): that reads NO-LOG and not accepted. Answers what
    :func:`verify` found, or None when there is no evidence to describe.
    """
    lead = operation + ' refused: '
    check_sent_fields(payload, operation)
    if OVERRIDE in payload:
        problem = override_problem(actor, contribution.get('author'), (assignee,), operators, owners)
        if problem:
            raise RunEvidenceRefusal(lead + problem)
        return None
    if RUN_EVIDENCE not in payload:
        if gate.get('mode') == 'required' and (operation != 'approve' or ACCEPTED_TESTS in contribution):
            check_run_evidence(None, operation)
        return None
    if files is None:
        raise RunEvidenceRefusal(lead + no_store)
    ci = payload.get('ci')
    try:
        return verify(payload[RUN_EVIDENCE], accepted_sha=accepted_sha, contribution=contribution, files=files, task=task,
                      ci_run_id=ci.get('run_id') if isinstance(ci, dict) else None)
    except RunEvidenceRefusal as error:
        raise RunEvidenceRefusal(lead + str(error)) from None


SCOPE_TOO_LARGE = {'state': 'UNKNOWN', 'reason': 'record too large to hold the scope'}
#: Until the files an approval covers are computed from git (slice S6).
SCOPE_NOT_COMPUTED = {'state': 'UNKNOWN', 'reason': 'this kit does not compute the scoped files yet'}


def stamped(payload, *, accepted_sha, gate, found, scope, limit):
    """The approve with the server's ``acceptance_stamp``, within ``limit`` canonical bytes.

    Called last, so that what is measured is the record that will be written. The scope gives way first:
    its paths, then all of it. If even that does not fit, an approve with evidence or an override is
    refused, and one without is written with no stamp, as before this field existed.
    """
    stamp = dict({'schema_version': 1, 'accepted_sha': accepted_sha,
                  'gate': {'mode': gate['mode'], 'source': gate.get('source', 'file')}}, **(found or {}))
    for each in (scope, {key: value for key, value in scope.items() if key != 'paths'}, SCOPE_TOO_LARGE):
        record = dict(payload, **{STAMP: dict(stamp, scope=each)})
        size = len(canonical_bytes(record))
        if size <= limit:
            return record
    if RUN_EVIDENCE in payload or OVERRIDE in payload:
        raise RunEvidenceRefusal('approve refused: the record is %d bytes with its acceptance stamp; the limit is %d'
                                 % (size, limit))
    return payload


def refuse_unchecked(payload):
    """Refuse a sent field this kit reads but does not check yet, before anything is written."""
    if STAMP in payload:
        raise RunEvidenceRefusal('acceptance_stamp is set by the server and cannot be written here')
    for name in (ACCEPTED_TESTS, RUN_EVIDENCE, OVERRIDE):
        if name in payload:
            raise RunEvidenceRefusal('%s is not accepted yet: this kit reads the field in a stored record but does not '
                                     'check a sent one. Nothing was written; send the record without it' % name)


def annotate_show(stdout, blocks):
    """bd's answer to ``show ID --json`` with ``blocks(row)`` added to its one row.

    bd prints a JSON ARRAY of rows. Any other answer (an error object, no row, several rows, text, a row
    nested too deeply to parse) is handed on byte for byte, and so is a row ``blocks`` has nothing for.
    """
    if not isinstance(stdout, str) or stdout.lstrip()[:1] != '[':
        return stdout
    try:
        rows = record_json.loads_array_rows(stdout)
    except ValueError:
        return stdout
    if len(rows) != 1 or not isinstance(rows[0], dict) or rows[0].get('malformed'):
        return stdout
    added = blocks(rows[0])
    return json.dumps([dict(rows[0], **added)]) + '\n' if added else stdout
