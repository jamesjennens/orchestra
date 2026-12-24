"""The per-test result file ``test-results-v1`` (kittrial-2lqz), and a converter from JUnit XML.

An approval names the tests that matter and a file that says how each of them ended. This module
holds the rules every writer of that file follows; ``tests/run_ci.py`` uses them for the kit's own
suite, and ``main`` here applies them to a JUnit XML report another test runner wrote. From the
kit's folder, with the project's checkout anywhere:

    python3 -c 'from tools.junit_results import main; raise SystemExit(main())' --report report.xml \\
        --tested-sha SHA --checkout /path/to/checkout --output test-results.json [--run-id ci:NUMBER]

``python3 tools/junit_results.py`` with the same arguments does the same.

The rules:

* R1: ``tree_clean`` is true only when git shows no change to a tracked file and HEAD is
  ``tested_sha``. For a converted report that describes the checkout the CONVERTER ran against. It
  cannot see the host that ran the tests, so it says nothing about that host.
* R2: an id seen more than once keeps its worst outcome, with the reason that goes with it.
* R3: a skip without a reason is still a skip.
* R4: an id is ``classname.name`` as the report writes it. A name with pytest parameters,
  ``name[...]``, is kept, and folded by R2 under the name without them as well.

What only a test runner knows (a skipped class or module, a test that never started: R5 to R7) is in
``tests/run_ci.py``. A module pytest could not collect does reach a report, as a test case with an
EMPTY classname; it is recorded under ``modules``, so the reason (a missing package, usually) is kept.

Imports nothing that Windows has not. The kit's readers are in ``run_evidence.py``, not here.
"""
import sys
if sys.version_info < (3, 10):
    # Before every other import, and in syntax Python 3.6 reads: an older interpreter failed in
    # an import further down, with a traceback that hid the cause (kittrial-5bb.191).
    sys.stderr.write('junit_results.py needs Python 3.10 or newer and was started with Python %d.%d.%d (%s). '
                     'Nothing was carried out. Run it with Python 3.10 or newer.\n'
                     % (sys.version_info[0], sys.version_info[1], sys.version_info[2], sys.executable))
    sys.exit(2)
import argparse
import json
import os
import re
import subprocess
from pathlib import Path
from xml.parsers import expat

KIND = 'test-results-v1'
#: Worst first (R2). An error counts as ``failed``. Only ``passed`` is a pass.
WORST_FIRST = ('failed', 'not-run', 'skipped', 'expected-failure', 'passed')
NO_REASON = '(no reason given)'
REASON_MAX = 500
RUN_ID = re.compile(r'ci:([1-9][0-9]{0,18})')
#: The reader's limit (``run_evidence.CI_RUN_MAX``); a test compares the two.
CI_RUN_MAX = (1 << 63) - 1
COMMIT = re.compile(r'(?:[0-9a-f]{40}|[0-9a-f]{64})')
GIT_TIMEOUT = 60


class ReportError(ValueError):
    """The report or an argument cannot be turned into a result file; nothing was written."""


def is_ci_run(value):
    """Whether ``value`` is a run id the reader of the file takes: ``ci:`` and a number of 1 to CI_RUN_MAX."""
    found = RUN_ID.fullmatch(value)
    return found is not None and int(found.group(1)) <= CI_RUN_MAX


def one_line(text):
    """A reason as one bounded line; '' for nothing but white space."""
    flat = ' '.join(str(text or '').split())
    return flat if len(flat) <= REASON_MAX else flat[:REASON_MAX - 3] + '...'


class Outcomes:
    """Outcomes by test id and by module, folded by R2 as they arrive."""

    def __init__(self):
        self.tests, self.modules = {}, {}

    def test(self, name, outcome, reason=''):
        self._add(self.tests, name, outcome, reason)

    def module(self, name, outcome, reason=''):
        self._add(self.modules, name, outcome, reason)

    @staticmethod
    def _add(table, name, outcome, reason):
        rank = WORST_FIRST.index(outcome)               # ValueError: an outcome nobody defined
        had = table.get(name)
        if had is not None and WORST_FIRST.index(had['outcome']) <= rank:
            return
        entry = {'outcome': outcome}
        reason = one_line(reason) or (NO_REASON if outcome == 'skipped' else '')
        if reason and outcome != 'passed':
            entry['reason'] = reason
        table[name] = entry


def checkout_state(folder):
    """``(HEAD, clean)`` of the checkout whose top folder is ``folder``; ``(None, False)`` without one.

    The top folder must be ``folder`` itself: a copy of a project inside another repository would
    otherwise answer with that repository's commit, and clean, because its files are untracked there.
    """
    def git(*arguments):
        done = subprocess.run(['git', '-C', str(folder), *arguments], stdin=subprocess.DEVNULL, capture_output=True,
                              timeout=GIT_TIMEOUT, env=dict(os.environ, GIT_OPTIONAL_LOCKS='0'))
        if done.returncode:
            raise OSError('git failed')
        return done.stdout.decode('utf-8', 'replace').strip()
    try:
        if not os.path.samefile(git('rev-parse', '--show-toplevel'), folder):
            return None, False
        head = git('rev-parse', 'HEAD').lower()
        if not COMMIT.fullmatch(head):
            return None, False
        return head, git('status', '--porcelain', '--untracked-files=no') == ''
    except (OSError, subprocess.SubprocessError):
        return None, False


def document(outcomes, *, run_id, tested_sha, tree_clean, platform=None, python=None, started_at=None, finished_at=None):
    return {'schema_version': 1, 'kind': KIND, 'run_id': run_id, 'tested_sha': tested_sha, 'tree_clean': tree_clean,
            'platform': platform, 'python': python, 'started_at': started_at, 'finished_at': finished_at,
            'tests': outcomes.tests, 'modules': outcomes.modules}


def write(path, value):
    """The same document gives the same bytes on every platform, so its SHA-256 can be compared."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    unfinished = path.with_name(path.name + '.part')
    unfinished.write_bytes((json.dumps(value, indent=1, sort_keys=True) + '\n').encode('ascii'))
    os.replace(unfinished, path)


#: What a child element of a test case says of it. The flaky and rerun elements mark a test that failed
#: and was run again; the worst counts (R2), so it failed.
CHILD_OUTCOMES = {'failure': 'failed', 'error': 'failed', 'skipped': 'skipped', 'flakyFailure': 'failed',
                  'flakyError': 'failed', 'rerunFailure': 'failed', 'rerunError': 'failed'}
#: The ``status`` attribute some runners write. A disabled GoogleTest or CTest test has no child
#: element, so without this it would read passed. A word not listed is refused, not guessed.
STATUS_OUTCOMES = {'run': 'passed', 'passed': 'passed', 'pass': 'passed', 'success': 'passed', 'ok': 'passed',
                   'completed': 'passed', 'notrun': 'not-run', 'disabled': 'skipped', 'skipped': 'skipped',
                   'fail': 'failed', 'failed': 'failed', 'failure': 'failed', 'error': 'failed'}


class _Report:
    """One pass over a JUnit report. expat rather than ElementTree: it gives line numbers, and a
    DOCTYPE is refused before any entity in it can expand."""

    def __init__(self):
        self.outcomes = Outcomes()
        self.started_at = None
        self.stack = []
        self.case = self.child = None
        self.count = 0
        self.parser = expat.ParserCreate()
        self.parser.buffer_text = True
        self.parser.StartElementHandler = self.start
        self.parser.EndElementHandler = self.end
        self.parser.CharacterDataHandler = self.characters
        self.parser.StartDoctypeDeclHandler = self.doctype

    def refuse(self, text, line=None):
        raise ReportError('line %d: %s' % (line or self.parser.CurrentLineNumber, text))

    def doctype(self, *_):
        self.refuse('a DOCTYPE is not accepted in a report')

    def start(self, tag, attributes):
        if not self.stack and tag not in ('testsuites', 'testsuite'):
            self.refuse('the first element is <%s>, not <testsuites> or <testsuite>' % tag)
        parent = self.stack[-1] if self.stack else None
        self.stack.append(tag)
        if tag == 'testsuite' and self.started_at is None:
            self.started_at = one_line(attributes.get('timestamp')) or None
        elif tag == 'testcase':
            if self.case is not None:
                self.refuse('a <testcase> stands inside another')
            self.case = dict(line=self.parser.CurrentLineNumber, attributes=attributes, found=[])
        elif self.case is not None and parent == 'testcase' and tag in CHILD_OUTCOMES:
            self.child = dict(tag=tag, attributes=attributes, text=[])

    def characters(self, text):
        if self.child is not None and self.stack[-1] == self.child['tag']:
            self.child['text'].append(text)

    def end(self, tag):
        self.stack.pop()
        if self.child is not None and self.stack[-1] == 'testcase':
            child, self.child = self.child, None
            outcome = CHILD_OUTCOMES[child['tag']]
            if outcome == 'skipped' and child['attributes'].get('type') == 'pytest.xfail':
                outcome = 'expected-failure'
            self.case['found'].append((outcome, one_line(child['attributes'].get('message')), one_line(''.join(child['text']))))
        elif tag == 'testcase':
            case, self.case = self.case, None
            self.record(case)

    def record(self, case):
        attributes, line = case['attributes'], case['line']
        self.count += 1
        name, classname = attributes.get('name'), attributes.get('classname')
        if not name or not name.strip():
            self.refuse('a <testcase> has no name', line)
        if classname is None:
            self.refuse('<testcase name="%s"> has no classname, so its id is not known' % one_line(name), line)
        status = attributes.get('status', '').strip().lower()
        if status and status not in STATUS_OUTCOMES:
            self.refuse('<testcase name="%s"> has the unknown status "%s"' % (one_line(name), one_line(status)), line)
        found = Outcomes()
        # The elements first: of two equal outcomes the first keeps its reason, and only an element gives a real one.
        for outcome, message, body in case['found']:
            found.test(name, outcome, message or body)
        found.test(name, STATUS_OUTCOMES.get(status, 'passed'), 'status="%s"' % status)
        if not classname.strip():
            if found.tests[name]['outcome'] == 'passed':
                self.refuse('<testcase name="%s"> has an empty classname, so its id is not known' % one_line(name), line)
            for outcome, message, body in case['found']:
                # pytest says only "collection skipped" in the message; the reason is in the text.
                self.outcomes.module(name, outcome, ': '.join(part for part in (message, body) if part))
            if not case['found']:
                self.outcomes.module(name, found.tests[name]['outcome'], found.tests[name].get('reason'))
            return
        plain = name.partition('[')[0]
        for each in {name, plain or name}:
            entry = found.tests[name]
            self.outcomes.test(classname + '.' + each, entry['outcome'], entry.get('reason'))


def convert(data):
    """``(Outcomes, started_at)`` from the bytes of one JUnit report; ReportError names the line."""
    report = _Report()
    try:
        report.parser.Parse(data, True)
    except expat.ExpatError as error:
        raise ReportError('line %d: not well-formed XML (%s)' % (error.lineno, expat.ErrorString(error.code))) from None
    if not report.count:
        raise ReportError('the report has no <testcase>')
    return report.outcomes, report.started_at


def main(argv=None, say=print):
    parser = argparse.ArgumentParser(prog='junit_results', description='Convert a JUnit XML report to a %s file.' % KIND)
    parser.add_argument('--report', required=True, help='the JUnit XML file')
    parser.add_argument('--tested-sha', required=True, help='the full commit id the tests ran on; it must be the HEAD of the checkout')
    parser.add_argument('--checkout', default='.', help='the top folder of a checkout of that commit (default: this folder)')
    parser.add_argument('--run-id', help='ci:NUMBER of the CI run; leave it out for a run outside CI')
    parser.add_argument('--output', default='test-results.json', help='the file to write (default: test-results.json)')
    given = parser.parse_args(argv)
    try:
        sha = given.tested_sha.lower()
        if not COMMIT.fullmatch(sha):
            raise ReportError('--tested-sha must be a full commit id of 40 or 64 hexadecimal characters')
        if given.run_id is not None and not is_ci_run(given.run_id):
            raise ReportError('--run-id must be ci:NUMBER, at most 2^63-1; leave it out for a run outside CI')
        head, clean = checkout_state(given.checkout)
        if head != sha:
            raise ReportError('--tested-sha %s is not the HEAD of the checkout %s (%s)'
                              % (sha, given.checkout, head or 'not the top folder of a git checkout'))
        outcomes, started_at = convert(Path(given.report).read_bytes())
        write(given.output, document(outcomes, run_id=given.run_id, tested_sha=sha, tree_clean=clean, started_at=started_at))
    except (ReportError, OSError) as error:
        say('junit_results: %s. Nothing was written.' % error)
        return 1
    say('%s: %d tests, %d modules, tree_clean %s' % (given.output, len(outcomes.tests), len(outcomes.modules), str(clean).lower()))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
