"""The heavy-run rule reaches every lane, and a whole suite outside a slot says so (kittrial-5bb.687.2).

GET /v1/projects/P/guidance serves the kit's own lines, and tests/run_ci.py warns and carries on.
"""
import ast
import io
import os
import shutil
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock

KIT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(KIT), str(KIT / 'tests')]
import guidance
import test_http_review_fixes as fixtures

LANE_LINE = (
    "On a shared host, at most the installation's slot count of whole test suites or long replays run at once "
    "across all lanes: start each one through the installation's heavy-run gate (helper/heavy-run.sh, with "
    "HEAVY_RUN_DIR set by the installation), and run one whole suite per lane at a time, at low priority (nice) "
    "and with thread caps.")
COORDINATOR_LINE = (
    "Start queued suites through the installation's heavy-run gate (helper/heavy-run.sh), never beside it.")
WARNING = ('WARN: whole suite running outside a heavy-run slot '
           '(on a shared host, start it through helper/heavy-run.sh)')


class ServedLineTests(fixtures.Harness):

    def setUp(self):
        super().setUp()
        self.addCleanup(self._stop_server)
        self.admin = self.admin_token()
        self.pid = self.create_project(self.admin, 'Heavy runs', 'heavyruns')
        self.backend.guidance_command = Mock(return_value={'present': True, 'version': 'a' * 64, 'text': 'Project text.'})
        self.tokens = {}
        for role in ('viewer', 'contributor', 'coordinator'):
            name = 'heavy' + role
            uid = self.create_account(self.admin, name, name + '-password-1')
            reply = self.request('PUT', '/v1/projects/%s/members/%s' % (self.pid, uid), {'role': role}, token=self.admin)
            self.assertEqual(reply.status, 200, reply.data)
            self.tokens[role] = self.login(name, name + '-password-1')[0]
        self.tokens['worker'] = self.issue_credential(self.admin, self.pid, label='heavy-worker', actor='heavy-worker',
                                                      scopes=['tasks'])['secret']

    def test_every_lane_gets_the_rule_and_only_a_coordinator_the_second_line(self):
        for role, token in self.tokens.items():
            with self.subTest(role=role):
                got = self.request('GET', '/v1/projects/%s/guidance' % self.pid, token=token)
                self.assertEqual(got.status, 200, got.data)
                self.assertEqual(got.data.get('heavy_run_guidance'), LANE_LINE)
                self.assertEqual(got.data['can_coordinate'], role == 'coordinator')
                if role == 'coordinator':
                    self.assertEqual(got.data.get('heavy_run_coordinator_guidance'), COORDINATOR_LINE)
                else:
                    self.assertNotIn('heavy_run_coordinator_guidance', got.data)
                self.assertEqual((got.data['text'], got.data['version']), ('Project text.', 'a' * 64))


class LineTests(unittest.TestCase):

    def test_neither_line_names_an_installation_or_a_slot_count(self):
        for name in ('HEAVY_RUN_GUIDANCE_LINE', 'HEAVY_RUN_COORDINATOR_GUIDANCE_LINE'):
            with self.subTest(line=name):
                line = getattr(guidance, name, None)
                self.assertIsNotNone(line, 'guidance.%s does not exist' % name)
                self.assertNotIn('\n', line)
                for fact in ('/data', 'goomba', 'scratch'):
                    self.assertNotIn(fact, line.lower())
                self.assertNotRegex(line, r'\d')


class SuiteWarningTests(unittest.TestCase):

    def warned(self, **environment):
        """What the runner's own function prints. run_ci.py runs the suite when imported, so it is taken out."""
        tree = ast.parse((KIT / 'tests' / 'run_ci.py').read_text(encoding='utf-8'))
        found = [node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == 'warn_outside_slot']
        self.assertEqual(len(found), 1, 'tests/run_ci.py has no warn_outside_slot')
        names = {}
        exec(compile(ast.Module(found, []), 'run_ci.py', 'exec'), names)
        stream = io.StringIO()
        try:
            self.assertIsNone(names['warn_outside_slot'](environment, stream))
        except SystemExit as stopped:
            self.fail('the warning ended the run with %r' % stopped.code)
        return stream.getvalue()

    def test_one_line_outside_a_slot_and_none_in_a_slot_or_on_ci(self):
        self.assertEqual(self.warned(), WARNING + '\n')
        self.assertEqual(self.warned(HEAVY_RUN_SLOT=''), WARNING + '\n')
        for name, value in (('HEAVY_RUN_SLOT', '2'), ('CI', 'true'), ('GITHUB_ACTIONS', 'true')):
            with self.subTest(name=name):
                self.assertEqual(self.warned(**{name: value}), '')

    def test_the_runner_carries_on_and_keeps_its_exit_code(self):
        """The real runner over a suite of one test, never the kit's own."""
        for passes, code in ((True, 0), (False, 1)):
            for slot in (None, '1'):
                with self.subTest(passes=passes, slot=slot), TemporaryDirectory(prefix='heavy-run-ci-') as scratch:
                    root = Path(scratch)
                    for part in ('tests/run_ci.py', 'tools/junit_results.py'):
                        (root / part).parent.mkdir()
                        shutil.copy(KIT / part, root / part)
                    (root / 'tests' / 'test_one.py').write_text(
                        'import unittest\nclass One(unittest.TestCase):\n'
                        '    def test_one(self):self.assertTrue(%r)\n' % passes, encoding='utf-8')
                    environment = {key: value for key, value in os.environ.items()
                                   if key not in ('CI', 'HEAVY_RUN_SLOT', 'PYTHONPATH')
                                   and not key.startswith(('GITHUB_', 'GIT_'))}
                    if slot:
                        environment['HEAVY_RUN_SLOT'] = slot
                    done = subprocess.run([sys.executable, '-X', 'utf8', 'tests/run_ci.py'], cwd=str(root),
                                          env=environment, capture_output=True, text=True, encoding='utf-8', timeout=120)
                    self.assertIn('Ran 1 test', done.stderr)
                    self.assertEqual(done.returncode, code, done.stderr)
                    lines = done.stderr.splitlines()
                    self.assertEqual([line for line in lines if line.startswith('WARN:')], [] if slot else [WARNING])
                    if not slot:
                        self.assertEqual(lines[0], WARNING)


if __name__ == '__main__':
    unittest.main()
