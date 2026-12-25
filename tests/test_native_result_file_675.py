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


#: A stand-in for bootstrap.py that "provisions" two scripts and their receipts.
BOOTSTRAP = """import sys
from pathlib import Path
folder = Path(sys.argv[sys.argv.index('--root') + 1]) / 'bin'
folder.mkdir(parents=True)
for name in ('bd', 'dolt'):
    (folder / name).write_bytes(b'#!/bin/sh\\nexit 0\\n')
    (folder / name).chmod(0o755)
    (folder / (name + '.receipt.json')).write_text('{}')
"""
PASSING = {'test_alpha.py': ONE % 'Alpha'}
#: An older run's file that says everything passed.
OLD = (b'{"kind": "test-results-v1", "modules": {}, "schema_version": 1, "tested_sha": "%s", '
       b'"tests": {"test_old.T.test_pass": {"outcome": "passed"}}, "tree_clean": true}\n' % (b'ab' * 20))
#: Whether a folder's mode can refuse this user a write.
MODES_BIND = os.name == 'posix' and os.geteuid() != 0


class NoFalsePassTests(unittest.TestCase):
    """F1 and F2 of REVIEW-k675r7agy: ``dist/test-results.json`` is this run's file, or there is none."""
    kit = NativeResultFileTests.kit
    git = NativeResultFileTests.git
    environment = NativeResultFileTests.environment

    def checkout(self, modules=PASSING):
        """A checkout in which an older run left a passing file."""
        folder, _ = self.kit(modules)
        self.stub = folder.parent / 'stub.py'
        self.stub.write_text(BOOTSTRAP, encoding='utf-8')
        result = folder / 'dist' / 'test-results.json'
        result.parent.mkdir()
        result.write_bytes(OLD)
        return folder, result

    def run_ci(self, folder, *options, bd=True):
        environment = self.environment()
        environment.pop('ORCHESTRA_BD_BIN', None)
        if bd:
            environment['ORCHESTRA_BD_BIN'] = str(self.binaries / 'bd')
        return subprocess.run([sys.executable, '-X', 'utf8', 'tests/run_ci.py', *options], cwd=str(folder),
                              capture_output=True, text=True, encoding='utf-8', timeout=120, env=environment)

    def test_a_refused_run_leaves_no_older_file(self):
        """A real passing run first, then runs that are refused before any test starts."""
        folder, result = self.checkout()
        native = ('--native', '--shard', '1', '--shards', '1')
        failing = folder.parent / 'failing.py'
        failing.write_text('raise SystemExit(3)\n', encoding='utf-8')
        broken = folder.parent / 'broken'
        broken.mkdir()
        (broken / 'test_broken.py').write_text('import a_module_nobody_has_675\n', encoding='utf-8')
        for name, options, bd in (
                ('no bd', native, False),
                ('empty shard', ('--native', '--shard', '2', '--shards', '2'), True),
                ('module that does not load', (*native, '--start-dir', str(broken)), True),
                ('provisioning failed', ('--provision', str(folder.parent / 'none'), '--bootstrap-script', str(failing)), True),
                ('half a shard option', ('--shard', '1'), True),
                ('unknown option', ('--no-such-option',), True)):
            with self.subTest(refused=name):
                done = self.run_ci(folder, *native)
                self.assertEqual(done.returncode, 0, done.stderr)
                self.assertEqual({entry['outcome'] for entry in json.loads(result.read_bytes())['tests'].values()}, {'passed'})
                done = self.run_ci(folder, *options, bd=bd)
                self.assertNotEqual(done.returncode, 0, done.stdout)
                self.assertFalse(result.exists(), done.stderr)

    def test_a_run_that_dies_leaves_no_older_file(self):
        """It dies at once, without the interpreter's own ending: while a module is imported, and inside a test."""
        for place, source in (('import', 'import os\nos._exit(%d)\n'),
                              ('test', 'import os, unittest\nclass T(unittest.TestCase):\n    def test_a(self): os._exit(%d)\n')):
            for code in (0, 7):
                for options in ((), ('--native',)):
                    with self.subTest(place=place, code=code, options=options):
                        folder, result = self.checkout({'test_dies.py': source % code})
                        self.assertEqual(self.run_ci(folder, *options).returncode, code)
                        self.assertFalse(result.exists())

    def test_provision_only_and_list_shards_keep_the_file(self):
        folder, result = self.checkout()
        for options in (('--list-shards', '--shards', '1'),
                        ('--provision', str(folder.parent / 'root'), '--provision-only', '--bootstrap-script', str(self.stub))):
            with self.subTest(options=options[0]):
                done = self.run_ci(folder, *options)
                self.assertEqual(done.returncode, 0, done.stderr)
                self.assertEqual(result.read_bytes(), OLD)

    def test_a_dist_that_cannot_be_written_never_exits_0(self):
        """The suite itself passes in every case."""
        def is_a_file(result):
            shutil.rmtree(result.parent)
            result.parent.write_bytes(b'')

        def result_is_a_folder(result):
            result.unlink()
            result.mkdir()

        def closed_and_empty(result):
            result.unlink()
            result.parent.chmod(0o555)

        def closed(result):
            result.parent.chmod(0o555)

        def closed_with_a_read_only_file(result):
            result.chmod(0o444)
            result.parent.chmod(0o555)

        ways = [is_a_file, result_is_a_folder] + (
            [closed_and_empty, closed, closed_with_a_read_only_file] if MODES_BIND else [])
        for way in ways:
            for options in ((), ('--native',)):
                with self.subTest(dist=way.__name__, options=options):
                    folder, result = self.checkout()
                    way(result)
                    if result.parent.is_dir():
                        self.addCleanup(result.parent.chmod, 0o755)
                    done = self.run_ci(folder, *options)
                    self.assertNotEqual(done.returncode, 0, done.stdout + done.stderr)
                    self.assertIn('The result file', done.stderr)
                    if way not in (is_a_file, closed_and_empty):      # an older file is there and stays: nothing is run
                        self.assertNotIn('\nRan ', done.stderr)
                    # What cannot be removed no longer says that anything passed.
                    self.assertNotIn(b'passed', result.read_bytes() if result.is_file() else b'')

    def test_a_dist_lost_during_the_run_never_exits_0(self):
        folder, result = self.checkout({'test_dist.py': 'import unittest\nfrom pathlib import Path\n'
                                        'class T(unittest.TestCase):\n    def test_a(self):\n'
                                        '        dist = Path(__file__).resolve().parents[1] / "dist"\n'
                                        '        dist.rmdir()\n        dist.write_bytes(b"")\n'})
        done = self.run_ci(folder)
        self.assertIn('\nOK\n', done.stderr)
        self.assertIn('The result file was not written', done.stderr)
        self.assertEqual(done.returncode, 1)

    def test_a_read_only_older_file_is_removed(self):
        """Windows refuses to remove a read-only file until its mode is changed."""
        folder, result = self.checkout()
        result.chmod(0o444)
        self.assertEqual(self.run_ci(folder, '--native', bd=False).returncode, 1)
        self.assertFalse(result.exists())

    @unittest.skipIf(os.name == 'nt', 'POSIX symlinks')
    def test_an_older_file_behind_a_link_is_gone_too(self):
        for linked in ('dist', 'file'):
            with self.subTest(linked=linked):
                folder, result = self.checkout()
                elsewhere = folder.parent / 'elsewhere'
                if linked == 'dist':
                    result.parent.rename(elsewhere)
                    result.parent.symlink_to(elsewhere, target_is_directory=True)
                else:
                    result.rename(elsewhere)
                    result.symlink_to(elsewhere)
                self.assertEqual(self.run_ci(folder, '--native', bd=False).returncode, 1)
                self.assertFalse(result.exists())
                if linked == 'file':      # only the link was the older result; its target is somebody's file
                    self.assertEqual(elsewhere.read_bytes(), OLD)

    def test_result_file_moves_the_file_and_leaves_dist_alone(self):
        folder, result = self.checkout()
        own = folder.parent / 'own' / 'results.json'
        done = self.run_ci(folder, '--native', '--result-file', str(own))
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(set(json.loads(own.read_bytes())['tests']), {'test_alpha.Alpha.test_a', 'test_alpha.Alpha.test_b'})
        self.assertEqual(result.read_bytes(), OLD)
        done = self.run_ci(folder, '--native', '--result-file', str(own), bd=False)
        self.assertEqual(done.returncode, 1)
        self.assertFalse(own.exists())
        self.assertEqual(result.read_bytes(), OLD)

    def test_test_native_ci_leaves_the_file_of_its_checkout_alone(self):
        """The whole module in a copy of this checkout: every run_ci.py it starts writes in a folder of its own."""
        temporary = tempfile.TemporaryDirectory(prefix='native-result-copy-')
        self.addCleanup(temporary.cleanup)
        folder = Path(temporary.name).resolve() / 'kit'
        shutil.copytree(ROOT, folder, symlinks=True, ignore=shutil.ignore_patterns('.git', 'dist', '__pycache__', '.runtime'))
        result = folder / 'dist' / 'test-results.json'
        result.parent.mkdir()
        result.write_bytes(OLD)
        done = subprocess.run([sys.executable, '-X', 'utf8', '-m', 'unittest', 'tests.test_native_ci'], cwd=str(folder),
                              capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=900,
                              env=self.environment(PYTHONDONTWRITEBYTECODE='1'))
        self.assertEqual(done.returncode, 0, done.stderr[-4000:])
        self.assertEqual(os.listdir(result.parent), ['test-results.json'])
        self.assertEqual(result.read_bytes(), OLD)

    def test_only_a_run_with_no_options_prints_its_summary_on_stderr(self):
        folder, _ = self.checkout()
        done = self.run_ci(folder)
        self.assertEqual((done.returncode, done.stdout), (0, ''), done.stderr)
        self.assertIn('\nCI summary: mode=portable ', done.stderr)
        done = self.run_ci(folder, '--provision', str(folder.parent / 'root'), '--bootstrap-script', str(self.stub))
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn('\nCI summary: mode=portable ', done.stdout)
        self.assertNotIn('CI summary:', done.stderr)


if __name__ == '__main__':
    unittest.main()
