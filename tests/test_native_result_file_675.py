"""The per-test result file under ``--native`` (kittrial-5bb.675 with kittrial-2lqz).

Only what the two make together: each native shard writes ``dist/test-results.json`` for its own
tests. The file's rules are tested in test_result_file_2lqz.py, the shards in test_native_ci.py.
"""
import collections
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / '.github' / 'workflows' / 'tests.yml'

ONE = 'import unittest\nclass %s(unittest.TestCase):\n    def test_a(self): pass\n    def test_b(self): pass\n'
#: ``test_borrows`` lists the tests of ``test_alpha`` a second time, under the same ids.
SUITE = {
    'test_alpha.py': ONE % 'Alpha',
    'test_beta.py': ONE % 'Beta',
    'test_borrows.py': 'from test_alpha import Alpha\n' + ONE % 'Own',
    'test_gamma.py': ONE % 'Gamma',
}
SKIPPING = {'test_skips.py': 'import unittest\nclass Case(unittest.TestCase):\n'
                             '    def test_ok(self): pass\n'
                             '    def test_skip(self): self.skipTest("nobody listed this")\n'}


class NativeResultFileTests(unittest.TestCase):
    def kit(self, modules):
        """A one-commit checkout with the real runner, stand-in binaries and only ``modules`` as its suite."""
        temporary = tempfile.TemporaryDirectory(prefix='native-result-')
        self.addCleanup(temporary.cleanup)
        folder = Path(temporary.name).resolve() / 'kit'
        for part in ('tests', 'tools'):
            (folder / part).mkdir(parents=True)
        for part in ('tests/run_ci.py', 'tests/native_shard_weights.json', 'tools/junit_results.py'):
            shutil.copy(ROOT / part, folder / part)
        for name, source in modules.items():
            (folder / 'tests' / name).write_text(source, encoding='utf-8')
        (folder / '.gitignore').write_text('dist/\n__pycache__/\n', encoding='utf-8')
        self.binaries = folder.parent / 'bin'
        self.binaries.mkdir()
        for name in ('bd', 'dolt'):
            (self.binaries / name).write_bytes(b'#!/bin/sh\nexit 0\n')
            (self.binaries / name).chmod(0o755)
        self.git(folder, 'init', '-q')
        self.git(folder, 'add', '-A')
        self.git(folder, 'commit', '-q', '-m', 'one')
        return folder, self.git(folder, 'rev-parse', 'HEAD')

    def environment(self, **more):
        kept = {key: value for key, value in os.environ.items()
                if not key.startswith(('GITHUB_', 'GIT_')) and key not in ('PYTHONPATH', 'ORCHESTRA_WEB_TEST_BROWSER')}
        return dict(kept, **more)

    def git(self, folder, *arguments):
        return subprocess.run(['git', '-C', str(folder), '-c', 'user.name=t', '-c', 'user.email=t@example.invalid',
                               '-c', 'core.autocrlf=false', *arguments], check=True, capture_output=True, text=True,
                              encoding='utf-8', env=self.environment(GIT_CONFIG_GLOBAL=os.devnull,
                                                                     GIT_CONFIG_NOSYSTEM='1')).stdout.strip()

    def shard(self, folder, index, count, code=0):
        result = folder / 'dist' / 'test-results.json'
        if result.exists():
            result.unlink()
        done = subprocess.run([sys.executable, '-X', 'utf8', 'tests/run_ci.py', '--native', '--shard', str(index),
                               '--shards', str(count)], cwd=str(folder), capture_output=True, text=True,
                              encoding='utf-8', timeout=120,
                              env=self.environment(ORCHESTRA_BD_BIN=str(self.binaries / 'bd'), GITHUB_RUN_ID='4711'))
        self.assertEqual(done.returncode, code, done.stdout + done.stderr)
        self.assertTrue(result.is_file(), done.stderr)
        return json.loads(result.read_text(encoding='utf-8'))

    def test_every_test_is_in_the_file_of_exactly_one_shard(self):
        folder, head = self.kit(SUITE)
        documents = [self.shard(folder, index, 3) for index in (1, 2, 3)]
        seen = collections.Counter(name for document in documents for name in document['tests'])
        self.assertEqual(seen, {'%s.%s.%s' % (module, kind, test): 1 for module, kind in (
            ('test_alpha', 'Alpha'), ('test_beta', 'Beta'), ('test_borrows', 'Own'), ('test_gamma', 'Gamma'))
            for test in ('test_a', 'test_b')})
        for document in documents:
            self.assertTrue(document['tests'])
            self.assertEqual({entry['outcome'] for entry in document['tests'].values()}, {'passed'})
            self.assertEqual([document[key] for key in ('kind', 'run_id', 'tested_sha', 'tree_clean', 'modules')],
                             ['test-results-v1', 'ci:4711', head, True, {}])

    def test_a_shard_refused_for_a_skip_still_leaves_its_file(self):
        """The refusal comes after the run: the file says which test skipped, and why. The tree is not clean here."""
        folder, head = self.kit(SKIPPING)
        with (folder / 'tests' / 'test_skips.py').open('a', encoding='utf-8') as handle:
            handle.write('# edited\n')
        document = self.shard(folder, 1, 1, code=1)
        self.assertEqual(document['tests'], {
            'test_skips.Case.test_ok': {'outcome': 'passed'},
            'test_skips.Case.test_skip': {'outcome': 'skipped', 'reason': 'nobody listed this'}})
        self.assertEqual((document['tested_sha'], document['tree_clean']), (head, False))

    def test_the_workflow_keeps_the_file_of_every_shard_and_a_release_waits_for_every_job(self):
        text = WORKFLOW.read_text(encoding='utf-8')
        native = text[text.index('\n  native:\n'):]
        upload = native[native.index('--native --shard'):]
        self.assertIn('actions/upload-artifact@', upload)
        self.assertIn('if: always()', upload)
        self.assertIn('name: test-results-native-${{ matrix.shard }}\n', upload)
        self.assertIn('path: dist/test-results.json\n', upload)
        self.assertIn('if-no-files-found: error', upload)
        needs = text[text.index('\n  release:\n'):].split('needs: [', 1)[1].split(']', 1)[0]
        self.assertEqual(set(needs.split(', ')), {'unit', 'native', 'clock-shift'})


if __name__ == '__main__':
    unittest.main()
