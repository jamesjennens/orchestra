"""The per-test result file, ``test-results-v1`` (kittrial-2lqz slice S1).

Two writers make it: ``tests/run_ci.py`` for the kit's own suite, and ``tools/junit_results.py``
from a JUnit XML report. Each rule R1 to R7 of the plan (section 3.1) is tested for each writer it
applies to. The runner is tested as CI runs it: as a program, in a small checkout of its own, so
nothing here depends on the suite that is running this module.
"""
import hashlib
import importlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

RUNNER = ROOT / 'tests' / 'run_ci.py'
CONVERTER = ROOT / 'tools' / 'junit_results.py'
WORKFLOW = ROOT / '.github' / 'workflows' / 'tests.yml'
RESULT = 'dist/test-results.json'
NO_REASON = '(no reason given)'
OTHER_SHA = 'ab' * 20

#: One module per behaviour the runner must record. ``test_twice`` runs ONE test id twice, failing
#: first and passing second; ``test_marks_the_tree`` changes a tracked file while the suite runs.
MODULES = {
    'test_outcomes.py': '''
import unittest
from pathlib import Path
class Case(unittest.TestCase):
    def test_pass(self): pass
    def test_fail(self): self.assertEqual(1, 2, 'one is not two')
    def test_error(self): raise RuntimeError('broke here')
    def test_skip(self): self.skipTest('needs the embedded engine')
    def test_skip_empty(self): raise unittest.SkipTest('')
    @unittest.skip('   ')
    def test_skip_blank(self): pass
    @unittest.expectedFailure
    def test_expected_failure(self): self.fail('known')
    @unittest.expectedFailure
    def test_unexpected_success(self): pass
    def test_marks_the_tree(self):
        Path(__file__).resolve().parents[1].joinpath('tracked.txt').write_text('changed by a test')
class Subtests(unittest.TestCase):
    def test_all_pass(self):
        for n in range(3):
            with self.subTest(n=n): pass
    def test_one_skips(self):
        for n in range(3):
            with self.subTest(n=n):
                if n == 1: self.skipTest('no sample %d' % n)
    def test_one_fails(self):
        for n in range(3):
            with self.subTest(n=n): self.assertNotEqual(n, 0, 'zero')
class SkippedClass(unittest.TestCase):
    @classmethod
    def setUpClass(cls): raise unittest.SkipTest('engine package not installed')
    def test_one(self): pass
    def test_two(self): pass
class BrokenClass(unittest.TestCase):
    @classmethod
    def setUpClass(cls): raise RuntimeError('no database')
    def test_one(self): pass
''',
    'test_module_fixture.py': '''
import unittest
def setUpModule(): raise unittest.SkipTest('module fixture absent')
class Case(unittest.TestCase):
    def test_one(self): pass
''',
    'test_skipped_module.py': '''
import unittest
raise unittest.SkipTest('engine wheel missing')
''',
    'test_broken_module.py': 'import a_module_nobody_has_2lqz\n',
    'test_twice.py': '''
import unittest
class Case(unittest.TestCase):
    runs = 0
    def test_it(self):
        type(self).runs += 1
        self.assertGreater(self.runs, 1, 'first run')
def load_tests(loader, tests, pattern):
    return unittest.TestSuite([Case('test_it'), Case('test_it')])
''',
}
PASSING = {'test_ok.py': 'import unittest\nclass Case(unittest.TestCase):\n    def test_pass(self): pass\n'}
STOPPING = {'test_stop.py': '''
import unittest
class Case(unittest.TestCase):
    def run(self, result=None):
        super().run(result)
        result.stop()
    def test_a_runs(self): pass
    def test_b_never_starts(self): pass
'''}
INTERRUPTED = {'test_stop.py': '''
import unittest
class Case(unittest.TestCase):
    def test_a_runs(self): pass
    def test_b_interrupts(self): raise KeyboardInterrupt
    def test_c_never_starts(self): pass
'''}

#: One id planned more than once. ``STOP`` ends the run where a later occurrence was still to come.
REPEATS = """
import unittest
from pathlib import Path
class Case(unittest.TestCase):
    runs = 0
    def run(self, result=None):
        super().run(result)
        if '%(stop)s' == 'after-first': result.stop()
    def test_it(self):
        type(self).runs += 1
        if self.runs == 2 and '%(stop)s' == 'in-second': raise KeyboardInterrupt
class Subtests(unittest.TestCase):
    runs = 0
    def test_it(self):
        type(self).runs += 1
        with self.subTest(n=1): self.skipTest('no sample')
        if self.runs == 2 and '%(stop)s' == 'in-second': raise KeyboardInterrupt
class Fixture(unittest.TestCase):
    @classmethod
    def setUpClass(cls): raise unittest.SkipTest('no engine')
    def test_it(self): pass
class Between(unittest.TestCase):
    def test_it(self): pass
    def run(self, result=None):
        super().run(result)
        if '%(stop)s' == 'between': result.stop()
def load_tests(loader, tests, pattern):
    return unittest.TestSuite([%(order)s])
"""

#: A class and a module whose set-up skips and whose clean-up skips as well: unittest reports each of
#: them TWICE under the one fixture name. ``test_driver`` plans them with other tests between.
NOTIFIED_TWICE = {'fixtures_2lqz.py': """
import unittest
def told(): raise unittest.SkipTest('told by the clean-up')
class Classwide(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.addClassCleanup(told)
        raise unittest.SkipTest('told by the set-up')
    def test_it(self): pass
class Once(unittest.TestCase):
    setups = 0
    @classmethod
    def setUpClass(cls):
        cls.setups += 1
        if cls.setups == 2: raise KeyboardInterrupt
        raise unittest.SkipTest('told by the set-up')
    def test_it(self): pass
""", 'module_fixture_2lqz.py': """
import unittest
from fixtures_2lqz import told
def setUpModule():
    unittest.addModuleCleanup(told)
    raise unittest.SkipTest('told by the set-up')
class Modulewide(unittest.TestCase):
    def test_it(self): pass
"""}
DRIVER = """
import unittest
from unittest.loader import _make_skipped_test
import fixtures_2lqz, module_fixture_2lqz
class Between(unittest.TestCase):
    def test_it(self): pass
class Stop(unittest.TestCase):
    def test_it(self): pass
    def run(self, result=None):
        super().run(result)
        result.stop()
def load_tests(loader, tests, pattern):
    Classwide, Once, Modulewide = fixtures_2lqz.Classwide, fixtures_2lqz.Once, module_fixture_2lqz.Modulewide
    def unloaded(name): return next(iter(_make_skipped_test('gone', unittest.SkipTest('not installed'), unittest.TestSuite)))
    return unittest.TestSuite([%s])
"""


def git(folder, *arguments):
    environment = dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM='1')
    return subprocess.run(['git', '-C', str(folder), '-c', 'user.name=t', '-c', 'user.email=t@example.invalid',
                           '-c', 'core.autocrlf=false', *arguments], check=True, capture_output=True,
                          text=True, encoding='utf-8', env=environment).stdout.strip()


def committed(folder, name='tracked.txt'):
    """A one-commit repository in ``folder``; answers its HEAD."""
    Path(folder, name).write_text('as committed', encoding='utf-8')
    Path(folder, '.gitignore').write_text('dist/\n__pycache__/\n', encoding='utf-8')
    git(folder, 'init', '-q')
    git(folder, 'add', '-A')
    git(folder, 'commit', '-q', '-m', 'one')
    return git(folder, 'rev-parse', 'HEAD')


class Base(unittest.TestCase):
    def scratch(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        return Path(temporary.name).resolve()

    def converter(self):
        if not CONVERTER.is_file():
            self.fail('tools/junit_results.py does not exist')
        return importlib.import_module('tools.junit_results')


class RunnerBase(Base):
    def kit(self, modules, repository=True):
        """A checkout with the real runner and only ``modules`` as its suite."""
        folder = self.scratch()
        for part in ('tests', 'tools'):
            (folder / part).mkdir()
        shutil.copy(RUNNER, folder / 'tests' / 'run_ci.py')
        if CONVERTER.is_file():
            shutil.copy(CONVERTER, folder / 'tools' / 'junit_results.py')
        for name, source in modules.items():
            (folder / 'tests' / name).write_text(source, encoding='utf-8')
        return folder, (committed(folder) if repository else None)

    def run_ci(self, folder, **environment):
        clean = {key: value for key, value in os.environ.items()
                 if not key.startswith(('GITHUB_', 'GIT_')) and key != 'PYTHONPATH'}
        return subprocess.run([sys.executable, '-X', 'utf8', 'tests/run_ci.py'], cwd=str(folder), text=True,
                              capture_output=True, encoding='utf-8', timeout=120, env=dict(clean, **environment))

    def results(self, folder, done):
        path = folder / RESULT
        if not path.is_file():
            self.fail('the runner wrote no %s (exit %s)' % (RESULT, done.returncode))
        return json.loads(path.read_text(encoding='utf-8'))

    def answered(self, modules, **environment):
        folder, head = self.kit(modules)
        done = self.run_ci(folder, **environment)
        return self.results(folder, done), done, head


class RunnerOutcomeTests(RunnerBase):
    """R2, R3, R5, R6 and R7 on one run of ``MODULES``."""
    kept = None

    def document(self):
        if RunnerOutcomeTests.kept is None:
            RunnerOutcomeTests.kept = self.answered(MODULES)
        return RunnerOutcomeTests.kept[0]

    def entry(self, name):
        tests = self.document()['tests']
        self.assertIn(name, tests)
        return tests[name]

    def test_pass_fail_error_and_skip_are_told_apart(self):
        self.assertEqual(self.entry('test_outcomes.Case.test_pass'), {'outcome': 'passed'})
        failed = self.entry('test_outcomes.Case.test_fail')
        self.assertEqual(failed['outcome'], 'failed')
        self.assertIn('one is not two', failed['reason'])
        error = self.entry('test_outcomes.Case.test_error')
        self.assertEqual(error, {'outcome': 'failed', 'reason': 'RuntimeError: broke here'})
        self.assertEqual(self.entry('test_outcomes.Case.test_skip'),
                         {'outcome': 'skipped', 'reason': 'needs the embedded engine'})

    def test_expected_failure_is_its_own_outcome_and_unexpected_success_is_a_failure(self):
        self.assertEqual(self.entry('test_outcomes.Case.test_expected_failure')['outcome'], 'expected-failure')
        self.assertEqual(self.entry('test_outcomes.Case.test_unexpected_success'),
                         {'outcome': 'failed', 'reason': 'unexpected success'})

    def test_r3_a_skip_without_a_reason_is_still_a_skip(self):
        for name in ('test_skip_empty', 'test_skip_blank'):
            with self.subTest(name=name):
                self.assertEqual(self.entry('test_outcomes.Case.' + name),
                                 {'outcome': 'skipped', 'reason': NO_REASON})

    def test_r2_a_subtest_gives_its_test_the_worst_outcome(self):
        self.assertEqual(self.entry('test_outcomes.Subtests.test_all_pass')['outcome'], 'passed')
        self.assertEqual(self.entry('test_outcomes.Subtests.test_one_skips'),
                         {'outcome': 'skipped', 'reason': 'no sample 1'})
        failed = self.entry('test_outcomes.Subtests.test_one_fails')
        self.assertEqual(failed['outcome'], 'failed')
        self.assertIn('zero', failed['reason'])
        self.assertFalse([name for name in self.document()['tests'] if '(n=' in name])

    def test_r2_one_id_run_twice_keeps_the_worst_and_its_reason(self):
        entry = self.entry('test_twice.Case.test_it')
        self.assertEqual(entry['outcome'], 'failed')
        self.assertIn('first run', entry['reason'])

    def test_r6_a_class_skip_reaches_each_test_with_its_reason(self):
        for name in ('test_one', 'test_two'):
            with self.subTest(name=name):
                self.assertEqual(self.entry('test_outcomes.SkippedClass.' + name),
                                 {'outcome': 'skipped', 'reason': 'engine package not installed'})
        self.assertEqual(self.entry('test_module_fixture.Case.test_one'),
                         {'outcome': 'skipped', 'reason': 'module fixture absent'})

    def test_a_broken_class_fixture_fails_each_test(self):
        self.assertEqual(self.entry('test_outcomes.BrokenClass.test_one'),
                         {'outcome': 'failed', 'reason': 'RuntimeError: no database'})

    def test_r5_a_module_skipped_on_import_is_recorded_with_its_reason(self):
        self.assertEqual(self.document()['modules'].get('test_skipped_module'),
                         {'outcome': 'skipped', 'reason': 'engine wheel missing'})

    def test_r5_a_module_that_does_not_import_is_recorded_as_failed(self):
        entry = self.document()['modules'].get('test_broken_module')
        self.assertIsNotNone(entry)
        self.assertEqual(entry['outcome'], 'failed')
        self.assertIn('a_module_nobody_has_2lqz', entry['reason'])
        self.assertNotIn('\n', entry['reason'])

    def test_r4_ids_are_the_unittest_ids_and_no_holder_is_listed_as_a_test(self):
        tests = self.document()['tests']
        self.assertFalse([name for name in tests if name.startswith('unittest.') or '(' in name], sorted(tests))
        self.assertEqual(sorted(self.document()['modules']), ['test_broken_module', 'test_skipped_module'])
        self.assertEqual(len(tests), 17)

    def test_r1_the_tree_is_read_before_the_tests_run(self):
        """A test of this run changed a tracked file; the tree the tests started from was clean."""
        self.assertIs(self.document()['tree_clean'], True)

    def test_a_failing_suite_still_ends_with_1_and_prints_nothing_new(self):
        self.document()
        _, done, _ = RunnerOutcomeTests.kept
        self.assertEqual((done.returncode, done.stdout), (1, ''))
        self.assertNotIn('test-results', done.stderr)


class RunnerFileTests(RunnerBase):
    def test_r7_a_test_that_never_started_is_not_run(self):
        document, _, _ = self.answered(STOPPING)
        self.assertEqual(document['tests'], {'test_stop.Case.test_a_runs': {'outcome': 'passed'},
                                             'test_stop.Case.test_b_never_starts': {'outcome': 'not-run'}})

    def test_r7_an_interrupted_run_leaves_a_file_that_shows_what_did_not_run(self):
        document, done, _ = self.answered(INTERRUPTED)
        self.assertNotEqual(done.returncode, 0)
        self.assertEqual({name.rpartition('.')[2]: entry['outcome'] for name, entry in document['tests'].items()},
                         {'test_a_runs': 'passed', 'test_b_interrupts': 'not-run', 'test_c_never_starts': 'not-run'})

    def repeats(self, stop, *classes):
        document, _, _ = self.answered({'test_repeats.py': REPEATS % {
            'stop': stop, 'order': ', '.join("%s('test_it')" % name for name in classes)}})
        return {name.split('.')[1]: entry for name, entry in document['tests'].items()}

    def test_r7_a_repeat_that_never_ran_is_not_hidden_by_an_earlier_outcome(self):
        """One id planned twice, of which one passed: the file must not say that the id passed (R2, R7)."""
        self.assertEqual(self.repeats('never', 'Case', 'Case'), {'Case': {'outcome': 'passed'}})
        for stop in ('after-first', 'in-second'):
            with self.subTest(stop=stop):
                self.assertEqual(self.repeats(stop, 'Case', 'Case'), {'Case': {'outcome': 'not-run'}})
        # Some subtests of the second were heard of, but it never ended.
        with self.subTest(stop='in-second', of='subtests'):
            self.assertEqual(self.repeats('in-second', 'Subtests', 'Subtests')['Subtests'], {'outcome': 'not-run'})

    def test_r7_a_skipped_class_answers_only_for_the_tests_it_was_set_up_for(self):
        """The class is planned in two places; its fixture skipped the first, and the run stopped before the second."""
        skipped = {'outcome': 'skipped', 'reason': 'no engine'}
        order = ('Fixture', 'Fixture', 'Between', 'Fixture')
        self.assertEqual(self.repeats('never', *order), {'Fixture': skipped, 'Between': {'outcome': 'passed'}})
        self.assertEqual(self.repeats('between', *order), {'Fixture': {'outcome': 'not-run'}, 'Between': {'outcome': 'passed'}})

    def driven(self, *planned):
        document, done, _ = self.answered(dict(NOTIFIED_TWICE, **{'test_driver.py': DRIVER % ', '.join(
            "%s('test_it')" % name for name in planned)}))
        return {name.split('.')[1]: entry for name, entry in document['tests'].items()}, done.stderr

    def test_r7_a_fixture_reported_twice_answers_only_for_the_set_up_that_reported(self):
        """The second report of the first set-up must not answer for the second place, which never ran."""
        for name in ('Classwide', 'Modulewide'):
            with self.subTest(fixture=name):
                tests, said = self.driven(name, 'Between', 'Stop', name)
                self.assertEqual((said.count('told by the set-up'), said.count('told by the clean-up')), (1, 1), said)
                self.assertEqual(tests, {name: {'outcome': 'not-run'}, 'Between': {'outcome': 'passed'},
                                         'Stop': {'outcome': 'passed'}})
            with self.subTest(fixture=name, complete=True):
                tests, _ = self.driven(name, name, 'Between', name)
                self.assertEqual(tests, {name: {'outcome': 'skipped', 'reason': 'told by the set-up'},
                                         'Between': {'outcome': 'passed'}})

    def test_r7_a_module_that_never_loaded_also_parts_two_set_ups(self):
        """unittest sets a class up again after ANY other class, the stand-in of an unloaded module too."""
        tests, _ = self.driven('Once', 'unloaded', 'Once')
        self.assertEqual(tests, {'Once': {'outcome': 'not-run'}})

    def test_a_ci_run_number_the_reader_refuses_is_not_written(self):
        """The reader takes at most 2^63-1; a file with a larger number could never be named by an approval."""
        for number, expected in ((2 ** 63 - 1, 'ci:9223372036854775807'), (2 ** 63, None)):
            with self.subTest(number=number):
                self.assertEqual(self.answered(PASSING, GITHUB_RUN_ID=str(number))[0]['run_id'], expected)

    def test_the_file_names_the_commit_and_the_ci_run(self):
        """``tested_sha`` is what git says is checked out, never what the environment says."""
        document, done, head = self.answered(PASSING, GITHUB_RUN_ID='4711', GITHUB_SHA=OTHER_SHA)
        self.assertEqual((done.returncode, done.stdout), (0, ''))
        self.assertEqual({key: document[key] for key in ('schema_version', 'kind', 'run_id', 'tested_sha', 'tree_clean')},
                         {'schema_version': 1, 'kind': 'test-results-v1', 'run_id': 'ci:4711', 'tested_sha': head,
                          'tree_clean': True})
        self.assertEqual(document['modules'], {})
        for key in ('platform', 'python', 'started_at', 'finished_at'):
            self.assertTrue(document[key] and isinstance(document[key], str), key)
        self.assertRegex(document['started_at'], r'^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$')

    def test_outside_ci_there_is_no_run_id_to_claim(self):
        document, _, _ = self.answered(PASSING)
        self.assertIsNone(document['run_id'])

    def test_failures_are_still_printed_as_annotations(self):
        _, done, _ = self.answered(dict(PASSING, **{'test_no.py': MODULES['test_broken_module.py']}),
                                   GITHUB_ACTIONS='true')
        self.assertEqual(done.returncode, 1)
        self.assertEqual(done.stdout.count('::error::'), 1)

    def test_r1_a_changed_tracked_file_is_not_clean_and_an_untracked_one_is(self):
        for name, clean in (('tracked.txt', False), ('untracked.txt', True)):
            with self.subTest(name=name):
                folder, _ = self.kit(PASSING)
                (folder / name).write_text('edited', encoding='utf-8')
                self.assertIs(self.results(folder, self.run_ci(folder))['tree_clean'], clean)

    def test_r1_without_a_checkout_of_its_own_nothing_is_claimed(self):
        """An exported copy of the kit inside another repository must not borrow that one's commit."""
        folder, _ = self.kit(PASSING, repository=False)
        document = self.results(folder, self.run_ci(folder))
        self.assertEqual((document['tested_sha'], document['tree_clean']), (None, False))
        host = self.scratch()
        committed(host)
        inner = host / 'copy'
        shutil.copytree(folder, inner, ignore=shutil.ignore_patterns('dist'))
        document = self.results(inner, self.run_ci(inner))
        self.assertEqual((document['tested_sha'], document['tree_clean']), (None, False))


class JunitTests(Base):
    """R1 to R4 for the converter, through its command."""

    def convert(self, cases, *, sha=None, run_id='ci:9', change=None, raw=None, extra=()):
        module = self.converter()
        folder = self.scratch()
        head = committed(folder)
        if change:
            (folder / change).write_text('edited', encoding='utf-8')
        report = self.scratch() / 'report.xml'
        text = raw if raw is not None else (
            '<?xml version="1.0"?>\n<testsuites><testsuite name="s" timestamp="2026-01-02T03:04:05">\n'
            + cases + '\n</testsuite></testsuites>\n')
        report.write_text(text, encoding='utf-8')
        output = report.with_name('results.json')
        arguments = ['--report', str(report), '--tested-sha', sha or head, '--checkout', str(folder),
                     '--output', str(output), *extra]
        if run_id is not None:
            arguments += ['--run-id', run_id]
        said = []
        code = module.main(arguments, say=said.append)
        document = json.loads(output.read_text(encoding='utf-8')) if output.is_file() else None
        return code, document, ' '.join(said), head

    def outcomes(self, cases):
        code, document, said, _ = self.convert(cases)
        self.assertEqual(code, 0, said)
        return document['tests']

    def refused(self, *arguments, **options):
        code, document, said, _ = self.convert(*arguments, **options)
        self.assertEqual((code, document), (1, None), said)
        return said

    def test_each_outcome(self):
        self.assertEqual(self.outcomes(
            '<testcase classname="m.C" name="ok" time="1"/>'
            '<testcase classname="m.C" name="out"><system-out>text</system-out></testcase>'
            '<testcase classname="m.C" name="bad"><failure message="one is not two">trace</failure></testcase>'
            '<testcase classname="m.C" name="err"><error message="broke"/></testcase>'
            '<testcase classname="m.C" name="skip"><skipped message="needs the engine"/></testcase>'
            '<testcase classname="m.C" name="body"><skipped>said\n in the body</skipped></testcase>'
            '<testcase classname="m.C" name="known"><skipped type="pytest.xfail" message="bug 7"/></testcase>'), {
                'm.C.ok': {'outcome': 'passed'}, 'm.C.out': {'outcome': 'passed'},
                'm.C.bad': {'outcome': 'failed', 'reason': 'one is not two'},
                'm.C.err': {'outcome': 'failed', 'reason': 'broke'},
                'm.C.skip': {'outcome': 'skipped', 'reason': 'needs the engine'},
                'm.C.body': {'outcome': 'skipped', 'reason': 'said in the body'},
                'm.C.known': {'outcome': 'expected-failure', 'reason': 'bug 7'}})

    def test_r3_a_skip_without_a_reason_is_still_a_skip(self):
        for element in ('<skipped/>', '<skipped message=""/>', '<skipped message="  "> </skipped>'):
            with self.subTest(element=element):
                self.assertEqual(self.outcomes('<testcase classname="m" name="t">%s</testcase>' % element),
                                 {'m.t': {'outcome': 'skipped', 'reason': NO_REASON}})

    def test_r2_a_repeated_testcase_keeps_the_worst_whatever_the_order(self):
        passed, skipped = '<testcase classname="m" name="t"/>', '<testcase classname="m" name="t"><skipped message="s"/></testcase>'
        failed = '<testcase classname="m" name="t"><failure message="f"/></testcase>'
        for cases, outcome, reason in ((failed + passed, 'failed', 'f'), (passed + failed, 'failed', 'f'),
                                       (skipped + passed, 'skipped', 's'), (skipped + failed + skipped, 'failed', 'f')):
            with self.subTest(cases=cases):
                self.assertEqual(self.outcomes(cases), {'m.t': {'outcome': outcome, 'reason': reason}})

    def test_r2_a_rerun_recorded_inside_a_testcase_counts(self):
        """Some runners mark a test that failed and then passed with a child element of its own name."""
        for element in ('flakyFailure', 'flakyError', 'rerunFailure', 'rerunError'):
            with self.subTest(element=element):
                self.assertEqual(self.outcomes('<testcase classname="m" name="t"><%s message="first try"/></testcase>' % element),
                                 {'m.t': {'outcome': 'failed', 'reason': 'first try'}})

    def test_a_status_that_says_the_test_did_not_run_is_not_a_pass(self):
        """GoogleTest and CTest mark a disabled test in an attribute and give it no child element."""
        for status, outcome in (('notrun', 'not-run'), ('disabled', 'skipped'), ('skipped', 'skipped'), ('fail', 'failed')):
            with self.subTest(status=status):
                entry = self.outcomes('<testcase classname="m" name="t" status="%s"/>' % status).get('m.t')
                self.assertEqual((entry or {}).get('outcome'), outcome)
        self.assertEqual(self.outcomes('<testcase classname="m" name="t" status="run" result="completed"/>'),
                         {'m.t': {'outcome': 'passed'}})
        self.assertIn('line 3', self.refused('<testcase classname="m" name="t" status="purple"/>'))

    def test_the_reason_of_a_skip_is_the_elements_not_the_status(self):
        """A report may say a skip twice, in the status and in an element; only the element knows why."""
        for element, reason in (('<skipped message="no engine"/>', 'no engine'), ('<skipped>in the body</skipped>', 'in the body'),
                                ('<skipped/>', NO_REASON), ('<skipped message=" "/>', NO_REASON)):
            for status in ('skipped', 'disabled'):
                with self.subTest(element=element, status=status):
                    self.assertEqual(self.outcomes('<testcase classname="m" name="t" status="%s">%s</testcase>' % (status, element)),
                                     {'m.t': {'outcome': 'skipped', 'reason': reason}})
        # The worst still wins, whichever of the two says it.
        self.assertEqual(self.outcomes('<testcase classname="m" name="t" status="notrun"><skipped message="s"/></testcase>'),
                         {'m.t': {'outcome': 'not-run', 'reason': 'status="notrun"'}})

    def test_r4_parameters_are_kept_and_folded_under_the_plain_id(self):
        self.assertEqual(self.outcomes('<testcase classname="Pkg.M" name="t[a-1]"/>'
                                    '<testcase classname="Pkg.M" name="t[b[0]]"><skipped message="no b"/></testcase>'
                                    '<testcase classname="Pkg.M" name="t[c]"/>'
                                    '<testcase classname="Pkg/M" name="T"/>'), {
            'Pkg.M.t[a-1]': {'outcome': 'passed'}, 'Pkg.M.t[c]': {'outcome': 'passed'},
            'Pkg.M.t[b[0]]': {'outcome': 'skipped', 'reason': 'no b'},
            'Pkg.M.t': {'outcome': 'skipped', 'reason': 'no b'},
            'Pkg/M.T': {'outcome': 'passed'}})

    def test_r4_a_testcase_without_a_classname_is_refused_with_its_line(self):
        said = self.refused('<testcase classname="m" name="a"/>\n<testcase name="b"/>')
        self.assertIn('line 4', said)
        self.assertIn('classname', said)
        self.assertIn('line 3', self.refused('<testcase classname="m"/>'))

    def test_a_module_that_was_not_collected_is_recorded_as_a_module(self):
        """pytest writes a module skipped or broken at collection with an EMPTY classname. That is where
        the reason for a missing engine package stands, so it must not be lost, and never reads passed."""
        code, document, said, _ = self.convert(
            '<testcase classname="" name="pkg.test_engine"><skipped message="collection skipped">no engine</skipped></testcase>'
            '<testcase classname="" name="pkg.test_bad"><error message="collection failure"/></testcase>')
        self.assertEqual(code, 0, said)
        self.assertEqual((document['tests'], document['modules']), ({}, {
            'pkg.test_engine': {'outcome': 'skipped', 'reason': 'collection skipped: no engine'},
            'pkg.test_bad': {'outcome': 'failed', 'reason': 'collection failure'}}))
        self.assertIn('line 3', self.refused('<testcase classname="" name="pkg.test_fine"/>'))

    def test_r1_the_sha_must_be_the_checkouts_head(self):
        said = self.refused('<testcase classname="m" name="t"/>', sha=OTHER_SHA)
        self.assertIn(OTHER_SHA, said)
        self.assertRegex(said, r'\b(?!abab)[0-9a-f]{40}\b')
        self.assertIn('40', self.refused('<testcase classname="m" name="t"/>', sha='abc1234'))

    def test_r1_tree_clean_is_read_from_the_checkout(self):
        for change, clean in ((None, True), ('tracked.txt', False), ('untracked.txt', True)):
            with self.subTest(change=change):
                code, document, said, head = self.convert('<testcase classname="m" name="t"/>', change=change)
                self.assertEqual((code, document['tested_sha'], document['tree_clean']), (0, head, clean), said)

    def test_the_run_id_is_the_callers_or_absent(self):
        case = '<testcase classname="m" name="t"/>'
        self.assertEqual(self.convert(case)[1]['run_id'], 'ci:9')
        self.assertIsNone(self.convert(case, run_id=None)[1]['run_id'])
        for wrong in ('9', 'ci:', 'ci:0', 'ci:x', 'log:' + 'a' * 64):
            with self.subTest(run_id=wrong):
                self.assertIn('ci:', self.refused(case, run_id=wrong))

    def test_the_run_id_has_the_readers_limit(self):
        import run_evidence
        case = '<testcase classname="m" name="t"/>'
        code, document, said, _ = self.convert(case, run_id='ci:%d' % (2 ** 63 - 1))
        self.assertEqual(code, 0, said)
        self.assertEqual(document['run_id'], 'ci:9223372036854775807')
        for number in (2 ** 63, 10 ** 19 - 1):
            with self.subTest(number=number):
                self.assertIn('ci:', self.refused(case, run_id='ci:%d' % number))
        # Two files hold the limit; they must hold the same one.
        self.assertEqual(getattr(self.converter(), 'CI_RUN_MAX', None), run_evidence.CI_RUN_MAX)

    def test_the_head_of_the_file(self):
        document = self.convert('<testcase classname="m" name="t"/>')[1]
        self.assertEqual((document['schema_version'], document['kind']), (1, 'test-results-v1'))
        self.assertEqual(set(document), {'schema_version', 'kind', 'run_id', 'tested_sha', 'tree_clean', 'platform',
                                         'python', 'started_at', 'finished_at', 'tests', 'modules'})
        # What the report says of the host that ran the tests; the converting host is not that host.
        self.assertEqual((document['started_at'], document['platform'], document['python'], document['finished_at']),
                         ('2026-01-02T03:04:05', None, None, None))

    def test_what_is_not_a_junit_report_is_refused(self):
        for raw, word in (('not xml', 'line 1'), ('<html/>', 'testsuite'), ('<testsuites/>', 'testcase'),
                          ('<!DOCTYPE t [<!ENTITY a "b">]><testsuite><testcase classname="m" name="&a;"/></testsuite>', 'DOCTYPE'),
                          ('<testsuite><testcase classname="m" name="a"><testcase classname="m" name="b"/></testcase></testsuite>',
                           'inside')):
            with self.subTest(raw=raw[:20]):
                self.assertIn(word, self.refused('', raw=raw))


class SharedTests(Base):
    def test_both_writers_make_the_same_shape(self):
        module = self.converter()
        self.assertIn('junit_results', RUNNER.read_text(encoding='utf-8'))
        outcomes = module.Outcomes()
        outcomes.test('b', 'passed')
        outcomes.test('a', 'skipped', ' two\n lines ')
        document = module.document(outcomes, run_id=None, tested_sha=None, tree_clean=False)
        self.assertEqual(document['tests'], {'a': {'outcome': 'skipped', 'reason': 'two lines'}, 'b': {'outcome': 'passed'}})
        path = self.scratch() / 'new' / 'results.json'
        module.write(path, document)
        written = path.read_bytes()
        self.assertEqual(json.loads(written), document)
        self.assertNotIn(b'\r', written)
        module.write(path, document)
        self.assertEqual(hashlib.sha256(path.read_bytes()).digest(), hashlib.sha256(written).digest())

    def test_an_outcome_nobody_defined_is_not_recorded(self):
        module = self.converter()
        with self.assertRaises(ValueError):
            module.Outcomes().test('a', 'fine')

    def test_the_converter_imports_without_the_posix_modules(self):
        self.converter()
        done = subprocess.run([sys.executable, '-c', 'import sys\nsys.modules["fcntl"] = sys.modules["pwd"] = None\n'
                               'sys.path.insert(0, sys.argv[1])\nimport tools.junit_results\n', str(ROOT)],
                              capture_output=True, text=True, timeout=60)
        self.assertEqual((done.returncode, done.stderr), (0, ''))

    def test_the_documented_command_works(self):
        module = self.converter()
        command = re.search(r"python3 -c '([^']+)' --report", module.__doc__)
        self.assertIsNotNone(command, 'the docstring gives the command')
        done = subprocess.run([sys.executable, '-c', command.group(1), '--help'], cwd=str(ROOT), capture_output=True,
                              text=True, encoding='utf-8', timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn('--tested-sha', done.stdout)

    def test_the_workflow_keeps_the_file_of_every_run(self):
        """Without the upload the file is lost with the CI machine; a red run's file is kept too."""
        text = WORKFLOW.read_text(encoding='utf-8')
        unit = text[text.index('  unit:'):text.index('  clock-shift:')]
        steps = unit.split('\n      - ')
        runs = [n for n, step in enumerate(steps) if 'tests/run_ci.py' in step]
        uploads = [n for n, step in enumerate(steps) if 'actions/upload-artifact@' in step]
        self.assertEqual((len(runs), len(uploads)), (1, 1), 'one run and one upload in the unit job')
        self.assertGreater(uploads[0], runs[0])
        step = steps[uploads[0]]
        self.assertRegex(step, r'if: (\$\{\{ )?always\(\)')
        self.assertIn('path: ' + RESULT, step)
        # Four jobs of one run each upload a file, so each needs a name of its own.
        self.assertIn('${{ matrix.os }}', step)
        self.assertIn('${{ matrix.python }}', step)


if __name__ == '__main__':
    unittest.main()
