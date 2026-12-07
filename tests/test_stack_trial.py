"""tools/stack_trial.py: the cumulative stack trial of a batch order (kittrial-5bb.682).

Tests that run merge-tree --write-tree need git >= 2.38 and SKIP with that reason below it.
Everything else (the version gate, the marker-only proof, the identity and object-store rules) runs on any git.
"""
import hashlib
import importlib.util
import io
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

KIT = Path(__file__).resolve().parents[1]
TOOL_PATH = KIT / 'tools' / 'stack_trial.py'
BASE_SHA_PIN = '75ecc0a77291177feda56eaada4106c9216d695c'


def _tool():
    spec = importlib.util.spec_from_file_location('stack_trial', TOOL_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _git_version():
    text = subprocess.run(['git', '--version'], capture_output=True, text=True).stdout
    match = re.search(r'git version (\d+)\.(\d+)', text)
    return (int(match.group(1)), int(match.group(2))) if match else (0, 0)


GIT = _git_version()
GIT_TEXT = '.'.join(str(part) for part in GIT)
NEEDS_MERGE_TREE = unittest.skipUnless(
    GIT >= (2, 38), 'git %s has no merge-tree --write-tree (needs 2.38); these run where git >= 2.38' % GIT_TEXT)

FIXTURE_ENV = dict(GIT_AUTHOR_NAME='fixture', GIT_AUTHOR_EMAIL='fixture@localhost',
                   GIT_COMMITTER_NAME='fixture', GIT_COMMITTER_EMAIL='fixture@localhost',
                   GIT_AUTHOR_DATE='@1700000000 +0000', GIT_COMMITTER_DATE='@1700000000 +0000',
                   GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL=os.devnull, GIT_TERMINAL_PROMPT='0')


def git(repo, *args, data=None):
    env = {k: v for k, v in os.environ.items() if not k.startswith('GIT_')}
    env.update(FIXTURE_ENV)
    done = subprocess.run(['git', '-C', str(repo), *args], input=data, capture_output=True, env=env, check=False)
    if done.returncode:
        raise AssertionError('git %s failed: %s' % (' '.join(args), done.stderr.decode(errors='replace')))
    return done.stdout.decode().strip()


def snapshot(root):
    """Path, size and sha256 of every file under root: content, not mtimes."""
    out = {}
    for path in sorted(Path(root).rglob('*')):
        if path.is_file():
            out[str(path.relative_to(root))] = (path.stat().st_size, hashlib.sha256(path.read_bytes()).hexdigest())
    return out



class Fixture:
    """A repository built with plumbing only: flat files, fixed identity and dates."""

    def __init__(self, root):
        self.repo = Path(root) / 'repo'
        self.repo.mkdir()
        git(self.repo, 'init', '-q')

    def tree(self, files):
        rows = []
        for name in sorted(files):
            blob = git(self.repo, 'hash-object', '-w', '--stdin', data=files[name])
            rows.append('100644 blob %s\t%s' % (blob, name))
        return git(self.repo, 'mktree', data=('\n'.join(rows) + '\n').encode())

    def commit(self, files, parents=(), message='fixture'):
        args = ['commit-tree', self.tree(files), '-m', message]
        for parent in parents:
            args += ['-p', parent]
        return git(self.repo, *args)

    def ref(self, name, sha):
        git(self.repo, 'update-ref', 'refs/heads/' + name, sha)
        return sha


def _ids(steps):
    return [step['status'] for step in steps]


BASE_F = b'one\ntwo\nthree\n'


class VersionGate(unittest.TestCase):
    def test_old_git_refused_and_nothing_written(self):
        tool = _tool()
        with tempfile.TemporaryDirectory() as root:
            fixture = Fixture(root)
            before = snapshot(fixture.repo / '.git')
            with patch.object(tool, '_run_git_probe', return_value=(0, 'git version 2.34.1\n')), \
                    patch.object(tool.tempfile, 'mkdtemp', side_effect=AssertionError('nothing may be created')):
                err = io.StringIO()
                with redirect_stderr(err):
                    with self.assertRaises(tool.ToolError) as caught:
                        tool.check_git_version()
            self.assertIn('2.34.1', str(caught.exception))
            self.assertIn('2.38', str(caught.exception))
            self.assertIn('Nothing was carried out', str(caught.exception))
            self.assertEqual(snapshot(fixture.repo / '.git'), before)

    def test_main_exits_2_on_old_git(self):
        tool = _tool()
        with tempfile.TemporaryDirectory() as root:
            fixture = Fixture(root)
            base = fixture.commit({'f.txt': BASE_F})
            fixture.ref('kmain', base)
            with patch.object(tool, '_run_git_probe', return_value=(0, 'git version 2.34.1\n')):
                out, err = io.StringIO(), io.StringIO()
                with redirect_stdout(out), redirect_stderr(err):
                    code = tool.main(['--repo', str(fixture.repo), '--base', 'kmain', 'kmain'])
            self.assertEqual(code, 2)
            self.assertEqual(out.getvalue(), '')
            self.assertIn('2.38', err.getvalue())

    def test_new_git_accepted(self):
        tool = _tool()
        with patch.object(tool, '_run_git_probe', return_value=(0, 'git version 2.38.0\n')):
            self.assertIn('2.38.0', tool.check_git_version())

    @unittest.skipUnless(GIT < (2, 38), 'needs an installed git older than 2.38 (goomba and koopa have 2.34.1)')
    def test_real_old_git_is_refused(self):
        tool = _tool()
        with self.assertRaises(tool.ToolError) as caught:
            tool.check_git_version()
        self.assertIn('2.38', str(caught.exception))

    @unittest.skipUnless(os.name == 'posix', 'a fake git script on PATH is posix only; Windows is covered by the patched probe')
    def test_fake_git_on_path_refused(self):
        tool = _tool()
        with tempfile.TemporaryDirectory() as root:
            fake = Path(root) / 'git'
            fake.write_text('#!/bin/sh\necho "git version 2.34.1"\n')
            fake.chmod(0o755)
            env = dict(os.environ, PATH=root + os.pathsep + os.environ.get('PATH', ''))
            done = subprocess.run([sys.executable, str(TOOL_PATH), '--base', 'x', 'y'], env=env,
                                  capture_output=True, text=True)
            self.assertEqual(done.returncode, 2)
            self.assertIn('2.34.1', done.stderr)
            self.assertEqual(done.stdout, '')


class ProofRules(unittest.TestCase):
    """The marker-only proof on bytes, no git needed."""

    A = (b'keep\n<<<<<<< ours\nleft\n=======\nright\n>>>>>>> theirs\nend\n')
    R = b'keep\nleft\nright\nend\n'

    def prove(self, r, a=None, a_mode='100644', r_mode='100644'):
        tool = _tool()
        return tool.prove_path('f.txt', self.A if a is None else a, r, a_mode, r_mode)

    def test_marker_removal_is_accepted(self):
        result = self.prove(self.R)
        self.assertTrue(result.ok, result.reason)
        self.assertEqual((result.hunks, result.marker_lines, result.extra), (1, 3, []))

    def test_resolution_equal_to_automatic_merge_is_refused(self):
        # M1: the unresolved file itself, markers and all, must never pass.
        result = self.prove(self.A)
        self.assertFalse(result.ok)
        self.assertIn('still contains conflict markers', result.reason)

    def test_resolution_keeping_one_marker_line_is_refused(self):
        result = self.prove(b'keep\n=======\nleft\nright\nend\n')
        self.assertFalse(result.ok)
        self.assertIn('still contains conflict markers', result.reason)

    def test_added_line_is_refused_with_the_hunk(self):
        result = self.prove(b'keep\nleft\nright\nextra\nend\n')
        self.assertFalse(result.ok)
        self.assertTrue(any(line.startswith('+extra') for line in result.extra), result.extra)

    def test_changed_line_is_refused(self):
        result = self.prove(b'keep\nleft\nRIGHT\nend\n')
        self.assertFalse(result.ok)

    def test_dropped_side_is_refused(self):
        result = self.prove(b'keep\nleft\nend\n')
        self.assertFalse(result.ok)

    def test_path_without_a_hunk_is_refused(self):
        result = self.prove(b'x\n', a=b'no markers here\n')
        self.assertFalse(result.ok)
        self.assertIn('no marker-only proof possible', result.reason)

    def test_mode_change_is_refused(self):
        result = self.prove(self.R, r_mode='100755')
        self.assertFalse(result.ok)

    def test_separator_inside_a_side_is_ambiguous_and_refused(self):
        a = b'<<<<<<< ours\nx\n=======\ny\n=======\nz\n>>>>>>> theirs\n'
        result = self.prove(b'x\ny\n=======\nz\n', a=a)
        self.assertFalse(result.ok)
        self.assertIn('ambiguous', result.reason)

    def test_stray_marker_line_outside_every_hunk_is_refused(self):
        a = b'=======\n<<<<<<< ours\nx\n=======\ny\n>>>>>>> theirs\n'
        result = self.prove(b'=======\nx\ny\n', a=a)
        self.assertFalse(result.ok)


class ParsersAndLocks(unittest.TestCase):
    def test_merge_tree_clean_output(self):
        tool = _tool()
        merge = tool.parse_merge_tree(0, b'a' * 40 + b'\n')
        self.assertTrue(merge.clean)
        self.assertEqual((merge.tree, merge.paths), ('a' * 40, []))

    def test_merge_tree_conflict_paths_stop_at_the_blank_line(self):
        tool = _tool()
        out = ('b' * 40 + '\nhttp_auth.py\ndir/x y.py\n\nAuto-merging http_auth.py\n').encode()
        merge = tool.parse_merge_tree(1, out)
        self.assertFalse(merge.clean)
        self.assertEqual(merge.paths, ['dir/x y.py', 'http_auth.py'])

    def test_merge_tree_conflict_with_no_path_is_refused(self):
        tool = _tool()
        with self.assertRaises(tool.ToolError):
            tool.parse_merge_tree(1, b'b' * 40 + b'\n')

    def test_git_failure_is_a_tool_error(self):
        tool = _tool()
        with tempfile.TemporaryDirectory() as root:
            fixture = Fixture(root)
            with self.assertRaises(tool.ToolError):
                tool.Git(fixture.repo).run(['no-such-subcommand'])

    def test_commit_tree_uses_the_tool_identity_under_the_scrubbed_environment(self):
        # M2: no configured identity anywhere, and a foreign GIT_AUTHOR_NAME in the caller's environment.
        tool = _tool()
        with tempfile.TemporaryDirectory() as root:
            fixture = Fixture(root)
            base = fixture.commit({'f.txt': BASE_F})
            tree = fixture.tree({'f.txt': b'changed\n'})
            home = Path(root) / 'home'
            home.mkdir()
            with patch.dict(os.environ, {'GIT_AUTHOR_NAME': 'injected', 'GIT_AUTHOR_EMAIL': 'x@y',
                                         'HOME': str(home)}):
                with tool.Scratch(tool.Git(fixture.repo)) as scratch:
                    commit = tool.commit_tree(scratch.git, tree, base, base, 'probe')
                    header = scratch.git.run(['cat-file', '-p', commit])[1].decode().split('\n')
                    author = [line for line in header if line.startswith('author ')][0]
            self.assertEqual(author, 'author stack-trial <stack-trial@localhost> 0 +0000')

    def test_environment_scrub_keeps_only_the_tool_git_variables(self):
        tool = _tool()
        with patch.dict(os.environ, {'GIT_DIR': '/elsewhere', 'GIT_INDEX_FILE': 'x'}):
            env = tool.scrubbed_env({})
        self.assertNotIn('GIT_DIR', env)
        self.assertNotIn('GIT_INDEX_FILE', env)
        self.assertEqual(env['GIT_CONFIG_GLOBAL'], os.devnull)
        self.assertEqual(env['GIT_AUTHOR_NAME'], 'stack-trial')

    def test_object_store_is_a_temporary_directory_and_the_repository_is_untouched(self):
        # C1: every new object lands in the temporary store; the repository's files do not change.
        tool = _tool()
        with tempfile.TemporaryDirectory() as root:
            fixture = Fixture(root)
            base = fixture.commit({'f.txt': BASE_F})
            tree = fixture.tree({'f.txt': b'new\n'})
            before = snapshot(fixture.repo / '.git')
            with tool.Scratch(tool.Git(fixture.repo)) as scratch:
                commit = tool.commit_tree(scratch.git, tree, base, base, 'probe')
                self.assertTrue(Path(scratch.dir, 'objects').is_dir())
                self.assertNotEqual(git(fixture.repo, 'cat-file', '-t', tree), '')
            self.assertEqual(snapshot(fixture.repo / '.git'), before)
            done = subprocess.run(['git', '-C', str(fixture.repo), 'cat-file', '-e', commit],
                                  capture_output=True)
            self.assertNotEqual(done.returncode, 0, 'the new commit must not be in the repository')
            self.assertFalse(Path(scratch.dir).exists())


@NEEDS_MERGE_TREE
class FixtureTrials(unittest.TestCase):
    """Trials on fixture repositories (git >= 2.38). Every commit carries f.txt, g.txt and h.txt."""

    def setUp(self):
        self.tool = _tool()
        self._tmp = tempfile.TemporaryDirectory()
        self.fixture = Fixture(self._tmp.name)
        self.base = self.fixture.commit(self.files())
        self.fixture.ref('kmain', self.base)

    def tearDown(self):
        self._tmp.cleanup()

    @staticmethod
    def files(f=BASE_F, g=b'alpha\n', h=b'beta\n'):
        return {'f.txt': f, 'g.txt': g, 'h.txt': h}

    def commit(self, name, parent, **changes):
        return self.fixture.ref(name, self.fixture.commit(self.files(**changes), [parent]))

    def run_tool(self, items, resolutions=(), compare=None):
        argv = ['--repo', str(self.fixture.repo), '--base', 'kmain', '--json']
        for spec in resolutions:
            argv += ['--resolution', spec]
        if compare:
            argv += ['--compare', compare]
        argv += list(items)
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = self.tool.main(argv)
        return code, (json.loads(out.getvalue()) if out.getvalue() else None), err.getvalue(), out.getvalue()

    def test_t0_merge_tree_conflict_paths_parse_from_real_git(self):
        self.commit('ka', self.base, f=b'alpha\ntwo\nthree\n')
        self.commit('kc', self.base, f=b'charlie\ntwo\nthree\n')
        merge = self.tool.merge_tree(self.tool.Git(self.fixture.repo), self.fixture.ref('ka', self.fixture.repo and git(self.fixture.repo, 'rev-parse', 'ka')), git(self.fixture.repo, 'rev-parse', 'kc'))
        self.assertFalse(merge.clean)
        self.assertEqual(merge.paths, ['f.txt'])
        self.assertRegex(merge.tree, r'^[0-9a-f]{40}$')

    def test_t1_clean_stack_has_the_tree_of_the_merged_content(self):
        self.commit('ka', self.base, f=b'one-a\ntwo\nthree\n')
        self.commit('kb', self.base, g=b'gamma\n')
        self.commit('kc', self.base, h=b'delta\n')
        code, report, _, _ = self.run_tool(['ka', 'kb', 'kc'])
        self.assertEqual(code, 0)
        self.assertEqual(_ids(report['items']), ['clean', 'clean', 'clean'])
        expected = self.fixture.tree(self.files(f=b'one-a\ntwo\nthree\n', g=b'gamma\n', h=b'delta\n'))
        self.assertEqual(report['trial_tree'], expected)

    def test_t2_pairwise_clean_cumulative_conflict_is_named_cumulative_only(self):
        base2 = self.fixture.ref('kmain', self.fixture.commit(self.files(f=b'echo\ndelta\necho\ndelta\n')))
        self.commit('ka', base2, f=b'delta\necho\ndelta\necho\ndelta\n')
        self.commit('kb', base2, f=b'echo\ndelta\ndelta\n')
        self.commit('kc', base2, f=b'echo\nfoxtrot\ndelta\necho\ndelta\n')
        self.fixture.ref('kmain', base2)
        self.base = base2
        git_ = self.tool.Git(self.fixture.repo)
        for x, y in (('ka', 'kb'), ('ka', 'kc'), ('kb', 'kc')):
            self.assertTrue(self.tool.merge_tree(git_, git(self.fixture.repo, 'rev-parse', x),
                                                 git(self.fixture.repo, 'rev-parse', y)).clean, 'item pairs are clean')
        code, report, _, _ = self.run_tool(['ka', 'kb', 'kc'])
        self.assertEqual(code, 1)
        self.assertEqual(_ids(report['items']), ['clean', 'clean', 'conflict'])
        collides = {(c_['item'], c_['kind']) for c_ in report['items'][2]['collides']}
        self.assertEqual(collides, {('ka', 'cumulative-only'), ('kb', 'cumulative-only')})

    def test_t2b_pairwise_conflict_names_the_earlier_item_with_own_ownership(self):
        ka = self.commit('ka', self.base, f=b'alpha\ntwo\nthree\n')
        self.commit('kc', self.base, f=b'charlie\ntwo\nthree\n')
        code, report, _, _ = self.run_tool(['ka', 'kc'])
        self.assertEqual(code, 1)
        collide = report['items'][1]['collides']
        self.assertEqual(collide, [{'item': 'ka', 'sha': ka, 'kind': 'pairwise', 'paths': ['f.txt'],
                                    'ownership': 'own', 'inherited_from': None}])

    def test_t2c_conflict_carried_by_an_ancestor_is_inherited_from_it(self):
        self.commit('ky', self.base, f=b'y\ntwo\nthree\n')
        kx1 = self.commit('kx1', self.base, f=b'x\ntwo\nthree\n')
        self.fixture.ref('kx2', self.fixture.commit(self.files(f=b'x\ntwo\nthree\n', g=b'more\n'), [kx1]))
        code, report, _, _ = self.run_tool(['ky', 'kx1', 'kx2'])
        self.assertEqual(code, 1)
        own = {c_['item']: c_ for c_ in report['items'][2]['collides']}
        self.assertEqual(own['ky']['ownership'], 'inherited')
        self.assertEqual(own['ky']['inherited_from'], 'kx1')
        self.assertEqual(report['items'][1]['collides'][0]['ownership'], 'own')

    def test_s2_the_base_is_a_collider_and_is_reported_as_base(self):
        # The item was cut from an older main (self.base); the current main changed the same line.
        # The pairwise check against earlier items cannot see this; the base must be tested as a collider.
        older_main = self.base
        self.base = self.fixture.ref('kmain', self.fixture.commit(self.files(f=b'ONE\ntwo\nthree\n'), [older_main]))
        self.fixture.ref('kx', self.fixture.commit(self.files(f=b'one-x\ntwo\nthree\n'), [older_main]))
        code, report, _, _ = self.run_tool(['kx'])
        self.assertEqual(code, 1)
        collide = report['items'][0]['collides']
        self.assertEqual([(c_['item'], c_['kind'], c_['ownership']) for c_ in collide], [('base', 'pairwise', 'own')])

    def _marker_resolution(self, drop_markers=True, extra=None):
        """A resolution commit for the pair (ka, kc), built from git's own merge-tree output."""
        ka = self.commit('ka', self.base, f=b'alpha\ntwo\nthree\n')
        kc = self.commit('kc', self.base, f=b'charlie\ntwo\nthree\n')
        tree = git(self.fixture.repo, 'merge-tree', '--write-tree', '--name-only', ka, kc).split('\n')[0]
        marked = self.tool.Git(self.fixture.repo).run(['cat-file', 'blob', tree + ':f.txt'])[1]
        if not drop_markers:
            return ka, kc, self.fixture.commit(self.files(f=marked), [ka, kc]), marked
        lines = [line for line in marked.splitlines(keepends=True)
                 if not re.match(rb'^(<<<<<<<|=======$|>>>>>>>)', line)]
        content = b''.join(lines) + (extra or b'')
        return ka, kc, self.fixture.commit(self.files(f=content), [ka, kc]), marked

    def test_t3_known_resolution_is_proved_and_its_blob_taken(self):
        ka, kc, resolution, _ = self._marker_resolution()
        code, report, _, _ = self.run_tool(['ka', 'kc'], resolutions=['kc=' + resolution])
        self.assertEqual(code, 0, json.dumps(report['items'][1]['resolution'], indent=1))
        step = report['items'][1]
        self.assertEqual(step['status'], 'resolved')
        self.assertTrue(step['resolution']['marker_only'])
        self.assertEqual(step['resolution']['marker_lines'], 3)
        self.assertEqual(report['trial_tree'], git(self.fixture.repo, 'rev-parse', resolution + '^{tree}'))

    def test_t4_resolution_with_one_added_line_is_rejected_with_exit_3(self):
        ka, kc, resolution, _ = self._marker_resolution(extra=b'extra\n')
        code, report, _, _ = self.run_tool(['ka', 'kc'], resolutions=['kc=' + resolution])
        self.assertEqual(code, 3)
        step = report['items'][1]
        self.assertEqual(step['status'], 'rejected')
        self.assertTrue(any(line.startswith('+extra') for line in step['resolution']['extra_hunks']))

    def test_t4b_resolution_still_holding_markers_is_rejected_with_exit_3(self):
        ka, kc, resolution, marked = self._marker_resolution(drop_markers=False)
        code, report, _, _ = self.run_tool(['ka', 'kc'], resolutions=['kc=' + resolution])
        self.assertEqual(code, 3)
        self.assertEqual(report['items'][1]['status'], 'rejected')
        self.assertIn('still contains conflict markers', json.dumps(report['items'][1]['resolution']))

    def test_t5_resolution_is_keyed_to_the_pair_not_the_item_name(self):
        # kd changes a neighbouring line before the pair is merged: the recomputed merge of this stack
        # differs from the one the resolution was made on, so the resolution must not be taken on the name.
        _, _, resolution, _ = self._marker_resolution()
        self.commit('kd', self.base, f=b'one\ntwo-changed\nthree\n')
        code, report, _, _ = self.run_tool(['kd', 'ka', 'kc'], resolutions=['kc=' + resolution])
        self.assertNotEqual(report['items'][2]['status'], 'resolved')
        self.assertEqual(code, 3 if report['items'][2]['status'] == 'rejected' else 1)

    def test_t6_compare_equal_and_different(self):
        self.commit('ka', self.base, f=b'one-a\ntwo\nthree\n')
        equal = self.fixture.ref('kequal', self.fixture.commit(self.files(f=b'one-a\ntwo\nthree\n'), [self.base]))
        code, report, _, _ = self.run_tool(['ka'], compare=equal)
        self.assertEqual(code, 0)
        self.assertTrue(report['compare']['equal'])
        code, report, _, _ = self.run_tool(['ka'], compare=self.base)
        self.assertEqual(code, 1)
        self.assertFalse(report['compare']['equal'])
        self.assertEqual(report['compare']['first_difference'], 'f.txt')

    def test_t8_read_only_repository(self):
        _, _, resolution, _ = self._marker_resolution()
        before = snapshot(self.fixture.repo / '.git')
        self.run_tool(['ka', 'kc'], resolutions=['kc=' + resolution], compare=self.base)
        self.assertEqual(snapshot(self.fixture.repo / '.git'), before)

    def test_t9_same_command_twice_gives_identical_json(self):
        self.commit('ka', self.base, f=b'alpha\ntwo\nthree\n')
        self.commit('kc', self.base, f=b'charlie\ntwo\nthree\n')
        first = self.run_tool(['ka', 'kc'])[3]
        second = self.run_tool(['ka', 'kc'])[3]
        self.assertEqual(first, second)

    def test_t10_unknown_ref_exits_2_with_no_output(self):
        code, report, err, out = self.run_tool(['no-such-item'])
        self.assertEqual(code, 2)
        self.assertEqual(out, '')
        self.assertIn('no-such-item', err)

    @unittest.skipUnless(os.environ.get('STACK1207_BUNDLE'),
                         'set STACK1207_BUNDLE to stack1207-evidence.bundle (the coordinator runs this on git >= 2.38)')
    def test_c2_acceptance_replays_the_1207_stack(self):
        bundle = os.environ['STACK1207_BUNDLE']
        with tempfile.TemporaryDirectory() as root:
            repo = Path(root) / 'clone'
            subprocess.run(['git', 'clone', '-q', '--mirror', bundle, str(repo)], check=True)
            # M4: every item pinned by full SHA. The nine are the batch order of the 1207 manual trial:
            # fast-forward heads, then the second parent of each --no-ff merge of the stack.
            items = ['e619cda478cfaeaadc8144e893f3f0a302da6c4c', '1e6edeb713091ca29bdf399897d9a4b728712cdf', '802932e6885332fc9996f8cec88a920af0d3c45f',
                     '29d16022b890fcb5b8d4ce9cf1262fb1aa35e131',
                     '717919009720505c6b07585bb6c20eadc9a164e2',
                     '5351e61051a9749940ecee399e4b3b8c7f7b5bba',
                     'd71c05b91234fc3766012b54302ede472bf8b48a',
                     '4ec9e9cc839fb031cde1bbb1bc2986053726e2ee',
                     'dc297b4521e17f3fab798b436cb76172fccc5393']
            self.assertEqual(len(items), 9)
            self.assertEqual(git(repo, 'rev-parse', BASE_SHA_PIN), BASE_SHA_PIN)
            argv = ['--repo', str(repo), '--base', BASE_SHA_PIN, '--json',
                    '--resolution', items[5] + '=50c21651', '--compare', 'kstack1207']
            out = io.StringIO()
            with redirect_stdout(out):
                code = self.tool.main(argv + items)
            report = json.loads(out.getvalue())
            self.assertEqual(code, 0)
            self.assertEqual(report['trial_tree'], '12fec22765b0e889201590c77aa32da37e796c37')
            self.assertTrue(report['items'][5]['resolution']['marker_only'])
            self.assertTrue(report['compare']['equal'])


class ExitCodes(unittest.TestCase):
    def test_priority_is_3_then_1_then_0(self):
        tool = _tool()
        self.assertEqual(tool.exit_code(rejected=True, unresolved=True, compare_equal=False), 3)
        self.assertEqual(tool.exit_code(rejected=True, unresolved=False, compare_equal=True), 3)
        self.assertEqual(tool.exit_code(rejected=False, unresolved=True, compare_equal=True), 1)
        self.assertEqual(tool.exit_code(rejected=False, unresolved=False, compare_equal=False), 1)
        self.assertEqual(tool.exit_code(rejected=False, unresolved=False, compare_equal=None), 0)
        self.assertEqual(tool.exit_code(rejected=False, unresolved=False, compare_equal=True), 0)


if __name__ == '__main__':
    unittest.main()
