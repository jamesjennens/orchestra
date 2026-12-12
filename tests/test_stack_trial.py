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
NEEDS_MERGE_TREE_PROBE = NEEDS_MERGE_TREE

FIXTURE_ENV = dict(GIT_AUTHOR_NAME='fixture', GIT_AUTHOR_EMAIL='fixture@localhost',
                   GIT_COMMITTER_NAME='fixture', GIT_COMMITTER_EMAIL='fixture@localhost',
                   GIT_AUTHOR_DATE='@1700000000 +0000', GIT_COMMITTER_DATE='@1700000000 +0000',
                   GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL=os.devnull, GIT_TERMINAL_PROMPT='0')


def git(repo, *args, data=None):
    env = {k: v for k, v in os.environ.items() if not k.startswith('GIT_')}
    env.update(FIXTURE_ENV)
    done = subprocess.run(['git', '-C', str(repo), *args], input=data, capture_output=True, env=env, check=False)
    if done.returncode:
        # kittrial-5bb.682 r2 (k1): merge-tree --write-tree exits 1 for a conflicting pair, and that is the result
        # the fixture asks for. Only that: exit 1 from merge-tree --write-tree, with a tree id on line 1 and at least
        # one conflicted path after it. Any other failure, in any other command, stays fatal.
        if args[:2] == ('merge-tree', '--write-tree') and done.returncode == 1:
            lines = done.stdout.decode(errors='replace').split('\n')
            if re.fullmatch(r'[0-9a-f]{40}|[0-9a-f]{64}', lines[0] or '') and len(lines) > 1 and lines[1].strip():
                return done.stdout.decode().strip()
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
        # r3 (r2-1, r2-2, r2-5): NUL-terminated records (mktree -z) so a tab, a newline or a space in a name is a
        # name, not a separator; an empty tree is an empty input, not a blank line.
        rows = []
        for name in sorted(files):
            blob = git(self.repo, 'hash-object', '-w', '--stdin', data=files[name])
            rows.append(b'100644 blob ' + blob.encode() + b'\t' + name.encode('utf-8') + b'\0')
        return git(self.repo, 'mktree', '-z', data=b''.join(rows))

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
        # k1: the tree id is the one the tool computes for this pair, and the pair conflicts.
        merged = self.tool.merge_tree(self.tool.Git(self.fixture.repo), ka, kc)
        self.assertFalse(merged.clean)
        self.assertEqual(merged.tree, tree)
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
        # s5: the realized prefix (kd, ka clean), the pair (current, kc) conflicts, and no resolved status.
        _, _, resolution, _ = self._marker_resolution()
        self.commit('kd', self.base, f=b'one\ntwo-changed\nthree\n')
        code, report, err, _ = self.run_tool(['kd', 'ka', 'kc'], resolutions=['kc=' + resolution])
        self.assertIsNotNone(report, err)
        self.assertEqual([step['status'] for step in report['items']], ['clean', 'conflict', 'rejected'])
        self.assertEqual(report['items'][2]['realized_prefix'], ['kd'])
        self.assertTrue(report['items'][2]['files'], 'the pair must conflict')
        self.assertEqual(code, 3)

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
        # c2: the whole fixture, worktree files included, is byte-identical; the CLI exit is 3 (rejected), not
        # an early error. kittrial-5bb.682 r2 (c2, s5).
        _, _, resolution, _ = self._marker_resolution()
        (self.fixture.repo / 'worktree.txt').write_bytes(b'worktree file\n')
        before = snapshot(self.fixture.repo)
        code, report, err, _ = self.run_tool(['ka', 'kc'], resolutions=['kc=' + resolution], compare=self.base)
        self.assertEqual(err, '')
        self.assertIsNotNone(report)
        self.assertIn(code, (1, 3))
        self.assertEqual(snapshot(self.fixture.repo), before)

    def test_t9_same_command_twice_gives_identical_json(self):
        self.commit('ka', self.base, f=b'alpha\ntwo\nthree\n')
        self.commit('kc', self.base, f=b'charlie\ntwo\nthree\n')
        code1, report1, _, first = self.run_tool(['ka', 'kc'])
        code2, report2, _, second = self.run_tool(['ka', 'kc'])
        # s5: both runs produced a parsed report with the conflict exit before their bytes are compared.
        self.assertEqual((code1, code2), (1, 1))
        self.assertIsNotNone(report1)
        self.assertIsNotNone(report2)
        self.assertEqual(report1['result'], 'conflict')
        self.assertEqual(first, second)

    def test_t10_unknown_ref_exits_2_with_no_output(self):
        code, report, err, out = self.run_tool(['no-such-item'])
        self.assertEqual(code, 2)
        self.assertEqual(out, '')
        self.assertIn('no-such-item', err)


    # --- kittrial-5bb.682 r2: codexrev's PC probes, as tests (git >= 2.38; the coordinator runs them) ----------
    def mk(self, files, parents=()):
        return self.fixture.commit(files, list(parents))

    @NEEDS_MERGE_TREE_PROBE
    def test_actual_merge_preserves_literal_example(self):
        ex = b'<<<<<<< local\nfirst\n=======\nsecond\n>>>>>>> remote\n'
        prefix = ex + b'context\n' * 12
        base = self.mk({'guide': prefix + b'base\n'})
        self.use_base(base)
        a = self.mk({'guide': prefix + b'A\n'}, [base])
        b = self.mk({'guide': prefix + b'B\n'}, [base])
        bad = self.mk({'guide': b'first\nsecond\n' + b'context\n' * 12 + b'A\nB\n'})
        code, result, _, _ = self.run_tool([self.ref_of(a), self.ref_of(b)], ['%s=%s' % (self.ref_of(b), bad)])
        self.assertEqual((code, result['items'][-1]['status']), (3, 'rejected'))

    @NEEDS_MERGE_TREE_PROBE
    def test_non_content_conflicts_are_never_resolved_by_deletion(self):
        ex = b'<<<<<<< local\nfirst\n=======\nsecond\n>>>>>>> remote\n'
        for label, payload in [('modify-delete', ex), ('binary', b'\x00binary\n' + ex)]:
            with self.subTest(label=label):
                base = self.mk({'guide': b'x\n'})
                self.use_base(base)
                a = self.mk({'guide': payload}, [base])
                b = self.mk({} if label == 'modify-delete' else {'guide': b'\x00other\n'}, [base])
                bad = self.mk({'guide': payload.replace(ex, b'first\nsecond\n')})
                code, result, _, _ = self.run_tool([self.ref_of(a), self.ref_of(b)], ['%s=%s' % (self.ref_of(b), bad)])
                self.assertEqual((code, result['items'][-1]['status']), (3, 'rejected'))

    @NEEDS_MERGE_TREE_PROBE
    def test_raw_path_identity_and_only_resolved_path_taken(self):
        for path in ['space name.txt', 'caf\u00e9.txt', 'a\tb.txt', 'line\nbreak.txt']:
            with self.subTest(path=path):
                def files(body, note=b'unchanged\n'):
                    return {path: body, 'note': note}
                base = self.mk(files(b'base\n'))
                self.use_base(base)
                a = self.mk(files(b'A\n'), [base])
                b = self.mk(files(b'B\n'), [base])
                res = self.mk(files(b'A\nB\n', b'unrelated\n'))
                expected = self.mk(files(b'A\nB\n'))
                code, report, err, _ = self.run_tool([self.ref_of(a), self.ref_of(b)],
                                                     ['%s=%s' % (self.ref_of(b), res)], expected)
                self.assertIsNotNone(report, err)
                self.assertEqual(report['items'][-1]['files'], [path])
                self.assertEqual(code, 0)
                self.assertTrue(report['compare']['equal'])

    @NEEDS_MERGE_TREE_PROBE
    def test_rename_rename_is_conflict(self):
        base = self.mk({'old name': b'unchanged\n'})
        self.use_base(base)
        a = self.mk({'new left': b'unchanged\n'}, [base])
        b = self.mk({'new right': b'unchanged\n'}, [base])
        code, result, _, _ = self.run_tool([self.ref_of(a), self.ref_of(b)])
        self.assertEqual(code, 1)
        step = result['items'][-1]
        self.assertEqual(step['status'], 'conflict')
        self.assertTrue({'new left', 'new right'} <= set(step['files']), step)

    @NEEDS_MERGE_TREE_PROBE
    def test_mixed_pairwise_and_cumulative_files(self):
        f = b'echo\ndelta\necho\ndelta\n'
        base = self.mk({'sequence': f, 'single': b'base\n'})
        self.use_base(base)
        a = self.mk({'sequence': b'delta\n' + f, 'single': b'A\n'}, [base])
        b = self.mk({'sequence': b'echo\ndelta\ndelta\n', 'single': b'base\n'}, [base])
        c = self.mk({'sequence': b'echo\nfoxtrot\ndelta\necho\ndelta\n', 'single': b'C\n'}, [base])
        for name, sha in zip(['ma', 'mb', 'mc'], (a, b, c)):
            self.fixture.ref(name, sha)
        self.use_base(base)
        code, result, _, _ = self.run_tool(['ma', 'mb', 'mc'])
        step = result['items'][-1]
        self.assertEqual(code, 1)
        self.assertEqual(set(step['files']), {'single', 'sequence'})
        rows = {(r['sha'], r['kind'], p) for r in step['collides'] for p in r['paths']}
        self.assertIn((a, 'pairwise', 'single'), rows)
        self.assertIn((b, 'cumulative-only', 'sequence'), rows)

    @NEEDS_MERGE_TREE_PROBE
    def test_skipped_candidate_not_a_collider_in_realized_stack(self):
        base = self.mk({'f': b'base\n'})
        self.use_base(base)
        a, b, c = [self.mk({'f': v + b'\n'}, [base]) for v in (b'A', b'B', b'C')]
        for name, sha in zip(['sa', 'sb', 'sc'], (a, b, c)):
            self.fixture.ref(name, sha)
        self.use_base(base)
        code, report, _, _ = self.run_tool(['sa', 'sb', 'sc'])
        self.assertEqual(code, 1)
        self.assertEqual([x['status'] for x in report['items']], ['clean', 'conflict', 'conflict'])
        self.assertEqual([r['sha'] for r in report['items'][-1]['collides']], [a])

    @NEEDS_MERGE_TREE_PROBE
    def test_identify_clean_descendant_of_skipped_item(self):
        base = self.mk({'f': b'0\n'})
        self.use_base(base)
        a = self.mk({'f': b'A\n'}, [base])
        b = self.mk({'f': b'B\n', 'only-in-B': b'carried\n'}, [base])
        d = self.mk({'f': b'A\n', 'only-in-B': b'carried\n', 'd': b'new\n'}, [b])
        for name, sha in zip(['ia', 'ib', 'id'], (a, b, d)):
            self.fixture.ref(name, sha)
        self.use_base(base)
        code, report, _, _ = self.run_tool(['ia', 'ib', 'id'], compare=d)
        self.assertEqual(code, 1)
        self.assertTrue(report['compare']['equal'])
        last = report['items'][-1]
        self.assertTrue(last['status'] != 'clean' or b in json.dumps(last),
                        'clean descendant carries content from omitted B without naming B')

    def use_base(self, base):
        """The probe's own base is the stack's base: the tool's --base names it (kmain)."""
        self.base = base
        self.fixture.ref('kmain', base)

    def ref_of(self, sha):
        """A branch name for a commit (fixture refs are named by the test, not by the sha)."""
        name = 'probe-' + sha[:12]
        self.fixture.ref(name, sha)
        return name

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


# --- kittrial-5bb.682 r2: tests that run on any git (fakes or plain git; no merge-tree --write-tree) -----------

EX = b'<<<<<<< local\nfirst\n=======\nsecond\n>>>>>>> remote\n'
CONTEXT = b'context\n' * 12


def merge_file(current, base, other, width=7):
    """git merge-file's own output for three byte strings (the automatic-merge oracle for the stage tests)."""
    import tempfile as _tf
    with _tf.TemporaryDirectory() as td:
        paths = []
        for name, data in (('current', current), ('base', base), ('other', other)):
            path = os.path.join(td, name)
            with open(path, 'wb') as handle:
                handle.write(data)
            paths.append(path)
        env = {k: v for k, v in os.environ.items() if not k.startswith('GIT_')}
        env.update(GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL=os.devnull)
        done = subprocess.run(['git', 'merge-file', '-p', '--marker-size=%d' % width, *paths],
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env, check=False)
        assert done.returncode in (0, 1), done.stderr
        return done.stdout


class StageProvenance(unittest.TestCase):
    """c1: the marker proof takes the generated delimiters from the index stages, or refuses."""

    def setUp(self):
        self.tool = _tool()

    def test_stages_keep_a_literal_example_and_take_only_the_hunk(self):
        base, ours, theirs = EX + CONTEXT + b'base\n', EX + CONTEXT + b'A\n', EX + CONTEXT + b'B\n'
        automatic = merge_file(ours, base, theirs)
        self.assertIn(EX, automatic)
        resolution = EX + CONTEXT + b'A\nB\n'
        result = self.tool.prove_path('guide', automatic, resolution, '100644', '100644',
                                      stages=(base, ours, theirs))
        self.assertTrue(result.ok, result.reason)
        self.assertEqual((result.hunks, result.marker_lines), (1, 3))

    def test_stages_refuse_removing_the_literal_example_with_the_generated_hunk(self):
        # The codexrev case: a literal example in the source, a real conflict, and a candidate that removes both
        # blocks' delimiters. Stage provenance names the real delimiters only, so the example must stay.
        base, ours, theirs = EX + CONTEXT + b'base\n', EX + CONTEXT + b'A\n', EX + CONTEXT + b'B\n'
        automatic = merge_file(ours, base, theirs)
        candidate = b'first\nsecond\n' + CONTEXT + b'A\nB\n'
        result = self.tool.prove_path('guide', automatic, candidate, '100644', '100644', stages=(base, ours, theirs))
        self.assertFalse(result.ok)

    def test_stages_refuse_modify_delete_and_binary_conflicts(self):
        automatic = merge_file(b'x\n', b'x\n', b'x\n')
        self.assertFalse(self.tool.prove_path('g', EX, b'first\nsecond\n', '100644', '100644',
                                              stages=(b'x\n', EX, None)).ok)
        binary = b'\x00binary\n' + EX
        self.assertFalse(self.tool.prove_path('g', binary, b'\x00binary\nfirst\nsecond\n', '100644', '100644',
                                              stages=(b'\x00b\n', binary, b'\x00o\n')).ok)
        self.assertIsNotNone(automatic)

    def test_stages_refuse_a_non_default_marker_width(self):
        base, ours, theirs = b'base\n', b'A\n', b'B\n'
        automatic9 = merge_file(ours, base, theirs, width=9)
        self.assertNotEqual(automatic9, merge_file(ours, base, theirs))
        result = self.tool.prove_path('g', automatic9, b'A\nB\n', '100644', '100644', stages=(base, ours, theirs))
        self.assertFalse(result.ok)

    def test_blob_only_two_blocks_are_ambiguous_and_refused(self):
        # Without stages, one balanced block is all that can be read exactly. A literal block next to the
        # generated one is ambiguous, and must never be deleted.
        marked = EX + CONTEXT + b'<<<<<<< left\nA\n=======\nB\n>>>>>>> right\n'
        candidate = b'first\nsecond\n' + CONTEXT + b'A\nB\n'
        result = self.tool.prove_path('guide', marked, candidate, '100644', '100644')
        self.assertFalse(result.ok)
        self.assertIn('ambiguous', result.reason)


class RawNames(unittest.TestCase):
    """s2: merge-tree's NUL-delimited output keeps every path byte; a quoted presentation name is never the key."""

    def test_nul_delimited_names_keep_their_bytes(self):
        tool = _tool()
        out = ('b' * 40).encode() + b'\x00' + 'café.txt'.encode() + b'\x00' + b'a\tb.txt\x00' \
              + b'space name.txt\x00\x00' + b'Auto-merging x\n'
        merge = tool.parse_merge_tree(1, out)
        self.assertFalse(merge.clean)
        self.assertEqual(merge.paths, sorted(['café.txt', 'a\tb.txt', 'space name.txt']))

    def test_a_quoted_presentation_name_is_not_taken_for_the_tree_key(self):
        tool = _tool()
        merge = tool.parse_merge_tree(1, ('b' * 40 + '\n"caf\\303\\251.txt"\n\n').encode())
        self.assertEqual(merge.paths, ['"caf\\303\\251.txt"'])
        self.assertNotIn('café.txt', merge.paths)


class Attribution(unittest.TestCase):
    """c3: each conflicting path is accounted for on its own; a pairwise path does not hide another path's carrier."""

    def setUp(self):
        self.tool = _tool()

    def test_pairwise_and_cumulative_paths_are_accounted_per_path(self):
        from unittest import mock
        tool = self.tool
        merges = {('A', 'C'): tool.Merge(False, 'T1', ['single']),
                  ('B0', 'C'): tool.Merge(True, 'T2', []),
                  ('Bx', 'C'): tool.Merge(True, 'T3', [])}
        touched = {('B0', 'A'): {'sequence', 'single'}, ('B0', 'Bx'): {'sequence'}}
        analysis = tool.Analysis(None)
        with mock.patch.object(tool, 'merge_tree', side_effect=lambda git, a, b: merges[(a, b)]), \
                mock.patch.object(tool.Analysis, 'touched', side_effect=lambda base, item: touched[(base, item)]), \
                mock.patch.object(tool.Analysis, 'is_ancestor', return_value=False):
            found = analysis.collisions('B0', 'C', ['sequence', 'single'],
                                        [('base', 'B0'), ('a', 'A'), ('b', 'Bx')])
        rows = {(row['item'], row['kind'], tuple(row['paths'])) for row in found}
        self.assertIn(('a', 'pairwise', ('single',)), rows)
        self.assertIn(('b', 'cumulative-only', ('sequence',)), rows)
        carrier = [row for row in found if row['kind'] == 'cumulative-only'][0]
        self.assertTrue(carrier.get('candidate'), carrier)
        self.assertEqual(carrier['ownership'], 'undetermined')


class RealizedPrefix(unittest.TestCase):
    """s1: colliders come from the realized prefix only; an omitted item is an inheritance witness, never a collider."""

    def fake_run(self, merges, commits=None):
        from unittest import mock
        tool = self.tool
        counter = {'n': 0}

        def commit_tree(git, tree, parent, item, label):
            counter['n'] += 1
            return 'R%d' % counter['n']

        patches = [mock.patch.object(tool, 'merge_tree', side_effect=lambda git, a, b: merges[(a, b)]),
                   mock.patch.object(tool, 'commit_tree', side_effect=commit_tree),
                   mock.patch.object(tool, 'resolve_tree', side_effect=lambda git, commit: 'TREE-' + commit),
                   mock.patch.object(tool.Analysis, 'is_ancestor', return_value=False),
                   mock.patch.object(tool.Analysis, 'touched', return_value=set())]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)
        return tool.run_trial(None, 'BASE', commits or [('a', 'A'), ('b', 'B'), ('c', 'C')], {})

    def setUp(self):
        self.tool = _tool()

    def test_omitted_item_is_not_a_collider_of_a_later_item(self):
        tool = self.tool
        merges = {('BASE', 'A'): tool.Merge(True, 'TA', []),
                  ('BASE', 'B'): tool.Merge(True, 'TBB', []),
                  ('A', 'B'): tool.Merge(True, 'TAB', []),
                  ('R1', 'B'): tool.Merge(False, 'TB', ['f']),
                  ('R1', 'C'): tool.Merge(False, 'TC', ['f']),
                  ('A', 'C'): tool.Merge(False, 'TAC', ['f']),
                  ('B', 'C'): tool.Merge(False, 'TBC', ['f']),
                  ('BASE', 'C'): tool.Merge(True, 'TBASEC', [])}
        steps, _ = self.fake_run(merges)
        self.assertEqual([s['collides'] and [r['sha'] for r in s['collides']] for s in steps][2], ['A'])
        self.assertEqual(steps[2]['realized_prefix'], ['a'])
        self.assertEqual(steps[2]['omitted'], ['b'])
        self.assertEqual(steps[2]['realized_prefix_commits'], ['A'])
        self.assertEqual(steps[2]['omitted_commits'], ['B'])

    def test_a_clean_descendant_of_an_omitted_item_names_it(self):
        tool = self.tool
        merges = {('BASE', 'A'): tool.Merge(True, 'TA', []),
                  ('BASE', 'B'): tool.Merge(True, 'TBB', []),
                  ('A', 'B'): tool.Merge(True, 'TAB', []),
                  ('R1', 'B'): tool.Merge(False, 'TB', ['f']),
                  ('R1', 'D'): tool.Merge(True, 'TD', [])}
        steps, _ = self.fake_run(merges, commits=[('a', 'A'), ('b', 'B'), ('d', 'D')])
        self.assertEqual(steps[2]['status'], 'clean')
        self.assertEqual(steps[2]['relative_to'], ['a'])
        self.assertEqual(steps[2]['omitted'], ['b'])


class RenderedAttribution(unittest.TestCase):
    """s1, s3 in the human output: every step names its realized prefix and what it omitted."""

    def test_render_names_the_realized_prefix_of_a_step(self):
        tool = _tool()
        report = {'base': 'B', 'base_ref': 'kmain', 'trial_tree': 'T', 'result': 'conflict', 'unresolved': 1,
                  'compare': None, 'resolution_scope': 'scope', 'items': [
                      {'ref': 'c', 'commit': 'C', 'position': 1, 'status': 'clean', 'files': [], 'collides': [],
                       'resolution': None, 'trial_commit': 'R', 'realized_prefix': [], 'omitted': [],
                       'relative_to': []}]}
        self.assertIn('relative to realized prefix', tool.render(report))


class ProofIgnoredDifferences(unittest.TestCase):
    """s3: an unconflicted difference in a resolution is listed, and only the proved blobs are taken."""

    def test_unconflicted_difference_is_listed_not_taken(self):
        from unittest import mock
        tool = _tool()
        a_entries = {'f': ('100644', 'blob', 'fa'), 'g': ('100644', 'blob', 'ga')}
        r_entries = {'f': ('100644', 'blob', 'fr'), 'g': ('100644', 'blob', 'gr-changed')}
        blobs = {'fa': EX.replace(b'first', b'first'), 'fr': b'first\nsecond\n'}
        blobs = {'fa': b'keep\n<<<<<<< ours\nleft\n=======\nright\n>>>>>>> theirs\nend\n',
                 'fr': b'keep\nleft\nright\nend\n'}

        class FakeGit:
            def run(self, args, ok=(0,), data=None):
                if args[0] == 'cat-file':
                    return 0, blobs[args[2]]
                raise AssertionError(args)

        with mock.patch.object(tool, 'list_tree', side_effect=lambda git, tree: a_entries if tree == 'TA' else r_entries), \
                mock.patch.object(tool, 'resolve_tree', return_value='TR'), \
                mock.patch.object(tool, 'pair_stages', return_value=None), \
                mock.patch.object(tool, 'tree_with_blobs', return_value='NEW'):
            ok, tree, details = tool.apply_resolution(FakeGit(), 'TA', ['f'], 'RES', pair=('CUR', 'ITEM'))
        self.assertTrue(ok, details)
        self.assertEqual(tree, 'NEW')
        self.assertEqual([entry['path'] for entry in details['ignored']], ['g'])


class RefSpellings(unittest.TestCase):
    """s4: each ref spelling is resolved once per invocation."""

    def test_each_spelling_is_resolved_once(self):
        from unittest import mock
        tool = _tool()
        with tempfile.TemporaryDirectory() as root:
            fixture = Fixture(root)
            base = fixture.commit({'f.txt': BASE_F})
            fixture.ref('kx', base)
            spy = mock.patch.object(tool, 'resolve_commit', wraps=tool.resolve_commit)
            version = mock.patch.object(tool, 'check_git_version', return_value='git version 2.38.0')
            with version, mock.patch.object(tool, 'run_trial', return_value=([], base)), spy as counted:
                out = io.StringIO()
                with redirect_stdout(out):
                    tool.main(['--repo', str(fixture.repo), '--base', 'kx', '--json',
                               '--resolution', 'kx=kx', '--compare', 'kx', 'kx'])
            spelled = [call.args[1] for call in counted.call_args_list]
            self.assertEqual(spelled.count('kx'), 1, spelled)


class GitConfigIsPinned(unittest.TestCase):
    """c2: every git command runs with core.splitIndex=false, so no split index is written into the repository."""

    def test_split_index_config_leaves_no_shared_index_in_the_repository(self):
        tool = _tool()
        with tempfile.TemporaryDirectory() as root:
            fixture = Fixture(root)
            base = fixture.commit({'f.txt': BASE_F})
            git(fixture.repo, 'config', 'core.splitIndex', 'true')
            tree = fixture.tree({'f.txt': b'changed\n'})
            blob = git(fixture.repo, 'hash-object', '-w', '--stdin', data=b'new\n')
            before = snapshot(fixture.repo)
            with tool.Scratch(tool.Git(fixture.repo)) as scratch:
                tool.tree_with_blobs(scratch.git, base, [('100644', blob, 'f.txt')])
            leftovers = [name for name in snapshot(fixture.repo) if 'sharedindex' in name]
            self.assertEqual(leftovers, [])
            self.assertTrue(any(c.lower().startswith('core.splitindex=') for c in tool.PINNED_CONFIG))
            self.assertEqual(snapshot(fixture.repo).keys() - before.keys(), set())
            self.assertIsNotNone(tree)


class FixturePlumbing(unittest.TestCase):
    """r3 (r2-1, r2-2, r2-5): object-only fixtures. No worktree is written, so these run on every platform."""

    NAMES = ['space name.txt', 'caf\u00e9.txt', 'a\tb.txt', 'line\nbreak.txt']

    def test_names_with_tab_and_newline_round_trip_through_a_fixture_tree(self):
        tool = _tool()
        with tempfile.TemporaryDirectory() as root:
            fixture = Fixture(root)
            tree = fixture.tree({name: b'x\n' for name in self.NAMES})
            entries = tool.list_tree(tool.Git(fixture.repo), tree)
            self.assertEqual(sorted(entries), sorted(self.NAMES))

    def test_names_with_tab_and_newline_round_trip_through_the_scratch_index(self):
        tool = _tool()
        with tempfile.TemporaryDirectory() as root:
            fixture = Fixture(root)
            base = fixture.tree({name: b'base\n' for name in self.NAMES})
            with tool.Scratch(tool.Git(fixture.repo)) as scratch:
                oid = git(fixture.repo, 'hash-object', '-w', '--stdin', data=b'new\n')
                tree = tool.tree_with_blobs(scratch.git, base, [('100644', oid, 'a\tb.txt'),
                                                               ('100644', oid, 'line\nbreak.txt')])
                entries = tool.list_tree(scratch.git, tree)
            self.assertEqual(entries['a\tb.txt'][2], oid)
            self.assertEqual(entries['line\nbreak.txt'][2], oid)
            self.assertEqual(sorted(entries), sorted(self.NAMES))

    def test_an_empty_tree_is_a_valid_fixture(self):
        tool = _tool()
        with tempfile.TemporaryDirectory() as root:
            fixture = Fixture(root)
            tree = fixture.tree({})
            self.assertEqual(tool.list_tree(tool.Git(fixture.repo), tree), {})


class ObjectStoreTreeBuilder(unittest.TestCase):
    """r4 (Option A, rc-682r3): tree_with_blobs rebuilds the result tree in the object store. No index is read,
    written or named (no read-tree, update-index or write-tree), so tab and newline names work on Windows too."""

    def _fixture_with_modes(self, root):
        fixture = Fixture(root)

        def blob(data):
            return git(fixture.repo, 'hash-object', '-w', '--stdin', data=data).encode()

        target = fixture.commit({'x': b'x\n'})
        inner = git(fixture.repo, 'mktree', '-z', data=b'100644 blob ' + blob(b'deep\n') + b'\tdeep.txt\0')
        dir_tree = git(fixture.repo, 'mktree', '-z', data=b'040000 tree ' + inner.encode() + b'\tinner\0')
        root_rows = (b'100644 blob ' + blob(b'plain\n') + b'\tplain.txt\0'
                     + b'100755 blob ' + blob(b'#!/bin/sh\n') + b'\texec.sh\0'
                     + b'120000 blob ' + blob(b'plain.txt') + b'\tlink\0'
                     + b'160000 commit ' + target.encode() + b'\tsub\0'
                     + b'040000 tree ' + dir_tree.encode() + b'\tdir\0'
                     + b'100644 blob ' + blob(b'sibling\n') + b'\tdir.txt\0')
        base = git(fixture.repo, 'mktree', '-z', data=root_rows)
        replacements = [('100755', blob(b'new exec\n').decode(), 'exec.sh'),
                        ('120000', blob(b'other.txt').decode(), 'link'),
                        ('100644', blob(b'changed\n').decode(), 'dir/inner/deep.txt'),
                        ('100644', blob(b'new\n').decode(), 'plain.txt')]
        return fixture, base, replacements

    def _index_built(self, tool, fixture, base, replacements):
        """Reference only: the r3 index-based builder, kept to prove the object-store tree id is the same."""
        with tool.Scratch(tool.Git(fixture.repo)) as scratch:
            scratch.git.run(['read-tree', base])
            info = ''.join('%s %s\t%s\0' % (m, o, p) for m, o, p in replacements).encode('utf-8', 'surrogateescape')
            scratch.git.run(['update-index', '-z', '--index-info'], data=info)
            _, out = scratch.git.run(['write-tree'])
        return out.decode().strip()

    def test_object_store_tree_id_equals_index_built_id_with_modes_preserved(self):
        tool = _tool()
        with tempfile.TemporaryDirectory() as root:
            fixture, base, replacements = self._fixture_with_modes(root)
            built = tool.tree_with_blobs(tool.Git(fixture.repo), base, replacements)
            self.assertEqual(built, self._index_built(tool, fixture, base, replacements))
            entries = tool.list_tree(tool.Git(fixture.repo), built)
            self.assertEqual(entries['exec.sh'][0], '100755')
            self.assertEqual(entries['link'][0], '120000')
            self.assertEqual(entries['sub'][0], '160000')
            self.assertEqual(entries['sub'][1], 'commit')
            self.assertEqual(entries['dir/inner/deep.txt'][0], '100644')
            self.assertEqual(entries['dir/inner/deep.txt'][2], replacements[2][1])
            self.assertEqual(entries['plain.txt'][2], replacements[3][1])
            self.assertEqual(sorted(entries), sorted(tool.list_tree(tool.Git(fixture.repo), base)))

    def test_tree_is_built_without_any_index(self):
        tool = _tool()
        with tempfile.TemporaryDirectory() as root:
            fixture, base, replacements = self._fixture_with_modes(root)
            calls = []
            real_run = tool.Git.run

            def recording(git_self, args, ok=(0,), data=None):
                calls.append(args[0])
                return real_run(git_self, args, ok=ok, data=data)

            with patch.object(tool.Git, 'run', recording):
                tool.tree_with_blobs(tool.Git(fixture.repo), base, replacements)
            for forbidden in ('read-tree', 'update-index', 'write-tree'):
                self.assertNotIn(forbidden, calls)
            self.assertFalse((Path(fixture.repo) / '.git' / 'index').exists())

    def test_replacement_that_collides_with_a_directory_is_refused(self):
        tool = _tool()
        with tempfile.TemporaryDirectory() as root:
            fixture, base, _ = self._fixture_with_modes(root)
            blob = git(fixture.repo, 'hash-object', '-w', '--stdin', data=b'clash\n')
            with self.assertRaises(tool.ToolError):
                tool.tree_with_blobs(tool.Git(fixture.repo), base, [('100644', blob, 'dir')])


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
