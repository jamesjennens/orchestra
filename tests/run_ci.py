"""Run the portable suite and surface individual failures as CI annotations.

Every run also writes ``dist/test-results.json``, the per-test result file an approval can name
(kittrial-2lqz): how each test ended, on which commit, and whether the checkout was clean. The rules
that file follows are in ``tools/junit_results.py``. The output and the exit code are the suite's own.
"""
import os
import platform
import re
import sys
import time
import unittest
from pathlib import Path

root=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(root))
from tools import junit_results

RESULT=root/'dist'/'test-results.json'


def now():
    return time.strftime('%Y-%m-%dT%H:%M:%SZ',time.gmtime())


def warn_outside_slot(environment,stream):
    """One line when a whole suite starts outside helper/heavy-run.sh (kittrial-5bb.687.2). It only warns.

    A CI runner has its own machine and no slots, so CI hears nothing."""
    if any(environment.get(name) for name in ('HEAVY_RUN_SLOT','CI','GITHUB_ACTIONS')):return
    print('WARN: whole suite running outside a heavy-run slot (on a shared host, start it through helper/heavy-run.sh)',
          file=stream,flush=True)


def cases(suite):
    for each in suite:
        if isinstance(each,unittest.TestSuite):yield from cases(each)
        elif each is not None:yield each


def unloaded(test):
    """The module a loader's stand-in speaks for (R5), else None: the module's own tests were never listed."""
    kind=type(test)
    return test._testMethodName if kind.__module__=='unittest.loader' and kind.__name__ in ('ModuleSkipped','_FailedTest') else None


def first_line(error):
    """``Type: first line of the message``; for a module that did not import, of the error that stopped it."""
    lines=(str(error[1]) or '').splitlines()
    starts=[n for n,line in enumerate(lines) if line.startswith('Traceback (most recent call last)')]
    if starts and lines[0].startswith('Failed to '):
        told=[line for line in lines[starts[-1]+1:] if line.strip() and not line.startswith(' ')]
        if told:return told[0]
    return error[0].__name__+(': '+lines[0] if lines else '')


class Recorder(unittest.TextTestResult):
    """The usual text result, which also keeps each test's outcome for the result file."""

    def listed(self,suite):
        self.outcomes=junit_results.Outcomes()
        # Every planned occurrence in the order it will run, one id as often as it is planned, and the
        # places in that order of those that have not ended yet.
        self.planned=[]
        self.groups={}
        for test in cases(suite):
            kind=type(test)
            # A loader's stand-in belongs to no group, but it has its place: a class after it is set up again.
            groups=() if unloaded(test) is not None else (kind.__module__,'%s.%s'%(kind.__module__,kind.__qualname__))
            self.planned.append((test.id(),groups))
            for group in groups:self.groups.setdefault(group,set()).add(test.id())
        self.waiting=dict.fromkeys(range(len(self.planned)))
        return self

    def stopTest(self,test):
        super().stopTest(test)
        # unittest calls this while an interrupt passes through as well; that test did not end.
        if sys.exc_info()[0] is None:
            self.waiting.pop(next((n for n in self.waiting if self.planned[n][0]==test.id()),None),None)

    def set_up_failed(self,group):
        """The tests a class or module fixture was being set up for will not run: those of the group next in line, in a row.

        Only those next in line: a set-up can be reported more than once (its clean-up failed too), and by the
        second report they are gone from the line. A later place of the same group is another set-up's."""
        n=next(iter(self.waiting),None)
        while n in self.waiting and group in self.planned[n][1]:
            del self.waiting[n]
            n+=1

    def keep(self,test,outcome,reason=''):
        module=unloaded(test)
        if module is not None:
            self.outcomes.module(module,outcome,reason)
            return
        # A subtest speaks for its test (R2).
        name=(test.test_case if isinstance(test,unittest.case._SubTest) else test).id()
        fixture=re.fullmatch(r'(setUp|tearDown)(?:Class|Module) \((.*)\)',name)
        if fixture and fixture.group(1)=='setUp':self.set_up_failed(fixture.group(2))
        # A class or module fixture speaks for every test of that class or module (R6).
        for each in self.groups.get(fixture.group(2),()) if fixture else (name,):
            self.outcomes.test(each,outcome,reason)

    def document(self):
        # A planned occurrence that never started, or never ended, counts whatever another one of the
        # same id did (R2, R7); so does an id that ended with nothing heard of it.
        for n,(name,groups) in enumerate(self.planned):
            if not groups:continue
            if n in self.waiting or name not in self.outcomes.tests:self.outcomes.test(name,'not-run')
        return self.outcomes

    def addSuccess(self,test):
        super().addSuccess(test);self.keep(test,'passed')

    def addError(self,test,err):
        super().addError(test,err);self.keep(test,'failed',first_line(err))

    def addFailure(self,test,err):
        super().addFailure(test,err);self.keep(test,'failed',first_line(err))

    def addSkip(self,test,reason):
        super().addSkip(test,reason);self.keep(test,'skipped',reason)

    def addExpectedFailure(self,test,err):
        super().addExpectedFailure(test,err);self.keep(test,'expected-failure',first_line(err))

    def addUnexpectedSuccess(self,test):
        super().addUnexpectedSuccess(test);self.keep(test,'failed','unexpected success')

    def addSubTest(self,test,subtest,err):
        super().addSubTest(test,subtest,err)
        if err is not None:self.keep(test,'failed',first_line(err))


warn_outside_slot(os.environ,sys.stderr)
# Both read before anything of the suite is imported or run: a test may change the tree (R1).
started=now()
tested_sha,tree_clean=junit_results.checkout_state(root)
suite=unittest.defaultTestLoader.discover(str(root/'tests'))
recorders=[]
def recorder(*arguments,**options):
    recorders.append(Recorder(*arguments,**options).listed(suite))
    return recorders[-1]
try:
    result=unittest.TextTestRunner(verbosity=2,resultclass=recorder).run(suite)
finally:
    if recorders:
        run=os.environ.get('GITHUB_RUN_ID','')
        try:
            junit_results.write(RESULT,junit_results.document(
                recorders[-1].document(),run_id='ci:'+run if junit_results.is_ci_run('ci:'+run) else None,
                tested_sha=tested_sha,tree_clean=tree_clean,platform=platform.platform(),python=platform.python_version(),
                started_at=started,finished_at=now()))
        except OSError as error:
            # The suite's own answer stands; an acceptance that needs the file will miss it and say so.
            print('The result file was not written: %s'%error,file=sys.stderr)
if os.environ.get('GITHUB_ACTIONS')=='true':
    for case,trace in result.failures+result.errors:
        message=(str(case)+'\n'+trace).replace('%','%25').replace('\r','%0D').replace('\n','%0A')
        print('::error::'+message,flush=True)
raise SystemExit(0 if result.wasSuccessful() else 1)
