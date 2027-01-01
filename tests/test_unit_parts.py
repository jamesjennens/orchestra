"""Tests for split CI unit jobs, OS-specific weight tables, and completeness merge verification."""
import collections
import hashlib
import json
import os
import re
import shutil
import statistics
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TESTS_DIR = ROOT / 'tests'
WORKFLOW = ROOT / '.github' / 'workflows' / 'tests.yml'

if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

import review_workflow  # noqa: E402
import run_ci  # noqa: E402
import run_evidence  # noqa: E402

SYSTEM_PLANS = (
    ('ubuntu-latest', 4, run_ci.UNIT_SHARD_WEIGHTS_PATH),
    ('windows-latest', 5, run_ci.UNIT_WINDOWS_SHARD_WEIGHTS_PATH),
)

ONE = (
    'import unittest\n'
    'class %s(unittest.TestCase):\n'
    '    def test_a(self): pass\n'
    '    def test_b(self): pass\n'
)
MINI_SUITE = {
    'test_alpha.py': ONE % 'Alpha',
    'test_beta.py': ONE % 'Beta',
    'test_gamma.py': ONE % 'Gamma',
    'test_delta.py': ONE % 'Delta',
    'test_borrows.py': 'from test_alpha import Alpha\n' + (ONE % 'Borrows'),
}
MINI_WEIGHTS = {
    'source_runs': ['mini'],
    'unit': 'seconds',
    'timing_method': 'synthetic',
    'aggregation': 'synthetic',
    'generator': 'test_unit_parts.py',
    'weights': {
        'test_alpha': 10,
        'test_beta': 15,
        'test_gamma': 20,
        'test_delta': 12,
        'test_borrows': 8,
    },
}


class UnitPartPlanningTests(unittest.TestCase):
    """Planned parts of each system hold every module and test ID exactly once."""

    def test_planned_parts_of_each_system_cover_every_module_and_test_once(self):
        disk_modules = {p.stem for p in TESTS_DIR.glob('test_*.py')}
        for system_name, shard_count, weights_path in SYSTEM_PLANS:
            with self.subTest(system=system_name, shards=shard_count):
                payload = run_ci.load_shard_weights_data(weights_path)
                weights = payload['weights']
                self.assertEqual(
                    run_ci.find_stale_weight_entries(weights, TESTS_DIR),
                    [],
                    f'{weights_path.name} contains stale module entries',
                )
                groups, full_suite = run_ci.discover_module_groups(
                    TESTS_DIR, fail_on_load_error=False, shard_weights=weights,
                )
                shards = run_ci.assign_shards(groups, shard_count)
                self.assertEqual(len(shards), shard_count)

                # Every discovered module group appears in exactly one part.
                seen_groups = collections.Counter(g['name'] for shard in shards for g in shard)
                self.assertEqual(set(seen_groups), {g['name'] for g in groups})
                self.assertTrue(
                    all(count == 1 for count in seen_groups.values()),
                    f'{system_name}: duplicate module group(s) across parts',
                )

                # Every test_*.py file on disk is accounted for (cannot forget a new test file).
                discovered_mods = set()
                for g in groups:
                    discovered_mods.add(g['name'])
                    discovered_mods.update(g['modules'])
                missing_from_discovery = sorted(disk_modules - discovered_mods)
                self.assertEqual(
                    missing_from_discovery,
                    [],
                    f'{system_name}: test file(s) missing from planned parts: {missing_from_discovery}',
                )

                # Union of test occurrences matches full discovery and part ID sets are pairwise disjoint.
                full_occ = collections.Counter(run_ci.test_id(c) for c in run_ci.iter_cases(full_suite))
                part_occ = collections.Counter(cid for shard in shards for g in shard for cid in g['case_ids'])
                self.assertEqual(part_occ, full_occ)
                id_sets = [set(cid for g in shard for cid in g['case_ids']) for shard in shards]
                for left in range(len(id_sets)):
                    self.assertTrue(id_sets[left], f'{system_name} part {left + 1} is empty')
                    for right in range(left + 1, len(id_sets)):
                        self.assertFalse(
                            id_sets[left] & id_sets[right],
                            f'{system_name} parts {left + 1} and {right + 1} share test IDs',
                        )

                # Shard balance: max <= 1.25x median.
                loads = [sum(g['weight'] for g in shard) for shard in shards]
                med = statistics.median(loads)
                self.assertGreater(med, 0)
                self.assertLessEqual(
                    max(loads),
                    1.25 * med,
                    f'{system_name} shard loads imbalanced: {loads}',
                )

    def test_unweighted_module_gets_median_and_is_named(self):
        with tempfile.TemporaryDirectory(prefix='unit-parts-unweighted-') as tmp:
            root = Path(tmp)
            suite_dir = root / 'suite'
            suite_dir.mkdir()
            for name, src in (
                ('test_known_a.py', ONE % 'KnownA'),
                ('test_known_b.py', ONE % 'KnownB'),
                ('test_known_c.py', ONE % 'KnownC'),
                ('test_brand_new.py', ONE % 'BrandNew'),
            ):
                (suite_dir / name).write_text(src, encoding='utf-8')
            weights_file = root / 'weights.json'
            weights_file.write_text(
                json.dumps({
                    'weights': {
                        'test_known_a': 10,
                        'test_known_b': 30,
                        'test_known_c': 90,
                    }
                }),
                encoding='utf-8',
            )
            env = {k: v for k, v in os.environ.items() if k != 'PYTHONPATH' and not k.startswith(('GITHUB_', 'GIT_'))}
            listed = subprocess.run(
                [
                    sys.executable, '-X', 'utf8', str(TESTS_DIR / 'run_ci.py'),
                    '--list-shards', '--shards', '2',
                    '--start-dir', str(suite_dir),
                    '--weights', str(weights_file),
                ],
                cwd=str(ROOT), capture_output=True, text=True, encoding='utf-8', env=env, timeout=60,
            )
            self.assertEqual(listed.returncode, 0, listed.stdout + listed.stderr)
            self.assertIn('Unweighted module(s) using median weight (30s): test_brand_new', listed.stdout)
            # Total weight = 10 + 30 + 90 + 30 (median) = 160 -> two shards of 90 and 70.
            weights_seen = [int(m.group(1)) for m in re.finditer(r'weight=(\d+)', listed.stdout)]
            self.assertEqual(sorted(weights_seen), [70, 90], listed.stdout)

            # Running a shard also names the unweighted module on stdout.
            out_file = root / 'part1.json'
            ran = subprocess.run(
                [
                    sys.executable, '-X', 'utf8', str(TESTS_DIR / 'run_ci.py'),
                    '--shard', '1', '--shards', '2',
                    '--start-dir', str(suite_dir),
                    '--weights', str(weights_file),
                    '--result-file', str(out_file),
                ],
                cwd=str(ROOT), capture_output=True, text=True, encoding='utf-8', env=env, timeout=60,
            )
            self.assertEqual(ran.returncode, 0, ran.stdout + ran.stderr)
            self.assertIn('Unweighted module(s) using median weight (30s): test_brand_new', ran.stdout)


class UnitPartsCompletenessTests(unittest.TestCase):
    """Completeness merge proof and all six planted faults."""

    def _make_kit(self, modules=None, weights=None):
        tmp = tempfile.TemporaryDirectory(prefix='unit-parts-kit-')
        self.addCleanup(tmp.cleanup)
        folder = Path(tmp.name).resolve() / 'kit'
        for part in ('tests', 'tools'):
            (folder / part).mkdir(parents=True)
        for rel in ('tests/run_ci.py', 'tools/junit_results.py'):
            shutil.copy(ROOT / rel, folder / rel)
        (folder / 'tests' / 'unit_shard_weights.json').write_text(
            json.dumps(MINI_WEIGHTS if weights is None else weights, indent=2) + '\n',
            encoding='utf-8',
        )
        for name, src in (MINI_SUITE if modules is None else modules).items():
            (folder / 'tests' / name).write_text(src, encoding='utf-8')
        (folder / '.gitignore').write_text('dist/\n__pycache__/\n', encoding='utf-8')
        self._git(folder, 'init', '-q')
        self._git(folder, 'add', '-A')
        self._git(folder, 'commit', '-q', '-m', 'init')
        return folder, self._git(folder, 'rev-parse', 'HEAD')

    def _env(self, **extra):
        kept = {
            k: v for k, v in os.environ.items()
            if not k.startswith(('GITHUB_', 'GIT_')) and k not in ('PYTHONPATH', 'ORCHESTRA_BD_BIN')
        }
        kept.update(extra)
        return kept

    def _git(self, folder, *args):
        return subprocess.run(
            [
                'git', '-C', str(folder),
                '-c', 'user.name=t', '-c', 'user.email=t@example.invalid',
                '-c', 'core.autocrlf=false', *args,
            ],
            check=True, capture_output=True, text=True, encoding='utf-8',
            env=self._env(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM='1'),
        ).stdout.strip()

    def _run_ci(self, folder, *args, run_id='4711'):
        env = self._env()
        if run_id is not None:
            env['GITHUB_RUN_ID'] = str(run_id)
        return subprocess.run(
            [sys.executable, '-X', 'utf8', 'tests/run_ci.py', *args],
            cwd=str(folder), capture_output=True, text=True, encoding='utf-8',
            env=env, timeout=120,
        )

    def _run_all_parts(self, folder, shards=3, prefix='test-results-unit-ubuntu-latest-3.10-part-', run_id='4711'):
        parts_dir = folder / 'dist' / 'unit-parts'
        parts_dir.mkdir(parents=True, exist_ok=True)
        for idx in range(1, shards + 1):
            dest = parts_dir / f'{prefix}{idx}' / 'test-results.json'
            done = self._run_ci(
                folder,
                '--shard', str(idx), '--shards', str(shards),
                '--weights', 'tests/unit_shard_weights.json',
                '--result-file', str(dest),
                run_id=run_id,
            )
            self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
            self.assertTrue(dest.is_file())
        return parts_dir

    def _merge(self, folder, parts_dir, *, shards=3, prefix='test-results-unit-ubuntu-latest-3.10-part-',
               expected_sha=None, expected_run_id='ci:4711'):
        args = [
            '--merge-parts', str(parts_dir),
            '--part-prefix', prefix,
            '--shards', str(shards),
            '--weights', 'tests/unit_shard_weights.json',
        ]
        if expected_sha is not None:
            args.extend(['--expected-sha', expected_sha])
        if expected_run_id is not None:
            args.extend(['--expected-run-id', expected_run_id])
        return self._run_ci(folder, *args, run_id=None)

    def test_happy_merge_matches_unsharded_run_and_validates_with_run_evidence(self):
        folder, head = self._make_kit()
        old_out = folder / 'dist' / 'old.json'
        old_done = self._run_ci(folder, '--result-file', str(old_out))
        self.assertEqual(old_done.returncode, 0, old_done.stdout + old_done.stderr)

        parts_dir = self._run_all_parts(folder, shards=3)
        merged_done = self._merge(folder, parts_dir, shards=3, expected_sha=head)
        self.assertEqual(merged_done.returncode, 0, merged_done.stdout + merged_done.stderr)
        merged_path = folder / 'dist' / 'test-results.json'
        self.assertTrue(merged_path.is_file())

        raw = merged_path.read_bytes()
        parsed = run_evidence.read_results(raw, hashlib.sha256(raw).hexdigest())
        old_doc = json.loads(old_out.read_text(encoding='utf-8'))
        self.assertEqual(parsed['tests'], old_doc['tests'])
        self.assertEqual(parsed['modules'], old_doc['modules'])
        self.assertEqual(parsed['tested_sha'], head)
        self.assertEqual(parsed['run_id'], 'ci:4711')
        self.assertTrue(parsed['tree_clean'])

    def test_planted_fault_1_missing_part_file_is_found_and_named(self):
        folder, head = self._make_kit()
        parts_dir = self._run_all_parts(folder, shards=3)
        prefix = 'test-results-unit-ubuntu-latest-3.10-part-'
        (parts_dir / f'{prefix}2' / 'test-results.json').unlink()
        merged_path = folder / 'dist' / 'test-results.json'
        merged_path.write_text('{"stale": true}', encoding='utf-8')

        done = self._merge(folder, parts_dir, shards=3, expected_sha=head)
        self.assertNotEqual(done.returncode, 0)
        self.assertIn('COMPLETENESS FAILED: missing result file for part 2/3', done.stderr)
        self.assertFalse(merged_path.exists())

    def test_planted_fault_2_duplicate_test_across_parts_and_within_file_is_found_and_named(self):
        folder, head = self._make_kit()
        parts_dir = self._run_all_parts(folder, shards=3)
        prefix = 'test-results-unit-ubuntu-latest-3.10-part-'
        p1_path = parts_dir / f'{prefix}1' / 'test-results.json'
        p2_path = parts_dir / f'{prefix}2' / 'test-results.json'
        p1_doc = json.loads(p1_path.read_text(encoding='utf-8'))
        p2_doc = json.loads(p2_path.read_text(encoding='utf-8'))

        # (a) Same test ID in both part 1 and part 2.
        dup_id = sorted(p1_doc['tests'])[0]
        p2_copy = dict(p2_doc)
        p2_copy['tests'] = dict(p2_doc['tests'])
        p2_copy['tests'][dup_id] = {'outcome': 'passed'}
        p2_path.write_text(json.dumps(p2_copy), encoding='utf-8')
        done = self._merge(folder, parts_dir, shards=3, expected_sha=head)
        self.assertNotEqual(done.returncode, 0)
        self.assertIn('COMPLETENESS FAILED: duplicate test(s) across parts', done.stderr)
        self.assertIn(dup_id, done.stderr)
        self.assertFalse((folder / 'dist' / 'test-results.json').exists())

        # (b) Duplicate JSON key inside a single part file.
        p2_path.write_text(json.dumps(p2_doc), encoding='utf-8')
        raw_p1 = p1_path.read_text(encoding='utf-8')
        needle = f'"{dup_id}": '
        raw_dup = raw_p1.replace(needle, f'{needle}{{"outcome": "failed"}}, {needle}', 1)
        p1_path.write_text(raw_dup, encoding='utf-8')
        done_in_file = self._merge(folder, parts_dir, shards=3, expected_sha=head)
        self.assertNotEqual(done_in_file.returncode, 0)
        self.assertIn('duplicate JSON key', done_in_file.stderr)
        self.assertIn(dup_id, done_in_file.stderr)

    def test_planted_fault_3_missing_test_is_found_and_named(self):
        folder, head = self._make_kit()
        parts_dir = self._run_all_parts(folder, shards=3)
        prefix = 'test-results-unit-ubuntu-latest-3.10-part-'
        p3_path = parts_dir / f'{prefix}3' / 'test-results.json'
        p3_doc = json.loads(p3_path.read_text(encoding='utf-8'))
        dropped = sorted(p3_doc['tests'])[0]
        del p3_doc['tests'][dropped]
        p3_path.write_text(json.dumps(p3_doc), encoding='utf-8')

        done = self._merge(folder, parts_dir, shards=3, expected_sha=head)
        self.assertNotEqual(done.returncode, 0)
        self.assertIn('COMPLETENESS FAILED: part 3/3 is missing 1 expected test(s)', done.stderr)
        self.assertIn(dropped, done.stderr)
        self.assertFalse((folder / 'dist' / 'test-results.json').exists())

    def test_planted_fault_4_another_commit_is_found_and_named(self):
        folder, head = self._make_kit()
        parts_dir = self._run_all_parts(folder, shards=3)
        prefix = 'test-results-unit-ubuntu-latest-3.10-part-'
        p1_path = parts_dir / f'{prefix}1' / 'test-results.json'
        p1_doc = json.loads(p1_path.read_text(encoding='utf-8'))
        other_sha = 'f' * 40
        p1_doc['tested_sha'] = other_sha
        p1_path.write_text(json.dumps(p1_doc), encoding='utf-8')

        done = self._merge(folder, parts_dir, shards=3, expected_sha=head)
        self.assertNotEqual(done.returncode, 0)
        self.assertIn('COMPLETENESS FAILED: commit mismatch in part 1/3', done.stderr)
        self.assertIn(other_sha, done.stderr)
        self.assertIn(head, done.stderr)
        self.assertFalse((folder / 'dist' / 'test-results.json').exists())

    def test_planted_fault_5_part_killed_in_the_middle_is_found_and_named(self):
        folder, head = self._make_kit()
        parts_dir = self._run_all_parts(folder, shards=3)
        prefix = 'test-results-unit-ubuntu-latest-3.10-part-'
        p2_path = parts_dir / f'{prefix}2' / 'test-results.json'
        p2_doc = json.loads(p2_path.read_text(encoding='utf-8'))
        # (a) Interrupted mid-run: Recorder writes remaining planned tests as 'not-run'.
        interrupted_id = sorted(p2_doc['tests'])[-1]
        p2_doc['tests'][interrupted_id] = {'outcome': 'not-run'}
        p2_path.write_text(json.dumps(p2_doc), encoding='utf-8')

        done = self._merge(folder, parts_dir, shards=3, expected_sha=head)
        self.assertNotEqual(done.returncode, 0)
        self.assertIn('COMPLETENESS FAILED: part 2/3 ended early (1 not-run test(s)', done.stderr)
        self.assertIn(interrupted_id, done.stderr)
        self.assertFalse((folder / 'dist' / 'test-results.json').exists())

        # (b) Hard kill mid-test (os._exit(9)) leaves no result file for that part.
        kill_modules = dict(MINI_SUITE)
        kill_modules['test_delta.py'] = (
            'import os, unittest\n'
            'class Delta(unittest.TestCase):\n'
            '    def test_a(self): pass\n'
            '    def test_b(self): os._exit(9)\n'
        )
        folder2, head2 = self._make_kit(modules=kill_modules)
        parts_dir2 = folder2 / 'dist' / 'unit-parts'
        killed_part = None
        for idx in range(1, 4):
            dest = parts_dir2 / f'{prefix}{idx}' / 'test-results.json'
            proc = self._run_ci(
                folder2, '--shard', str(idx), '--shards', '3',
                '--weights', 'tests/unit_shard_weights.json', '--result-file', str(dest),
            )
            if proc.returncode != 0:
                killed_part = idx
                self.assertFalse(dest.exists())
        self.assertIsNotNone(killed_part)
        done2 = self._merge(folder2, parts_dir2, shards=3, expected_sha=head2)
        self.assertNotEqual(done2.returncode, 0)
        self.assertIn(f'COMPLETENESS FAILED: missing result file for part {killed_part}/3', done2.stderr)

    def test_planted_fault_6_part_exited_0_without_running_everything_is_found_and_named(self):
        folder, head = self._make_kit()
        parts_dir = self._run_all_parts(folder, shards=3)
        prefix = 'test-results-unit-ubuntu-latest-3.10-part-'
        # Replace part 1 with a real exit-0 run over a subset directory (only one module ran, exit code 0).
        subset = folder / 'subset_tests'
        subset.mkdir()
        p1_path = parts_dir / f'{prefix}1' / 'test-results.json'
        p1_orig = json.loads(p1_path.read_text(encoding='utf-8'))
        first_mod = sorted({tid.split('.')[0] for tid in p1_orig['tests']})[0]
        shutil.copy(folder / 'tests' / f'{first_mod}.py', subset / f'{first_mod}.py')
        # Keep only one of its two tests so even a single-module shard is genuinely short, and exits 0.
        (subset / f'{first_mod}.py').write_text(
            f'import unittest\nclass {sorted(p1_orig["tests"])[0].split(".")[1]}(unittest.TestCase):\n'
            f'    def test_a(self): pass\n',
            encoding='utf-8',
        )
        short_run = self._run_ci(folder, '--start-dir', str(subset), '--result-file', str(p1_path))
        self.assertEqual(short_run.returncode, 0, short_run.stdout + short_run.stderr)

        done = self._merge(folder, parts_dir, shards=3, expected_sha=head)
        self.assertNotEqual(done.returncode, 0)
        self.assertIn('COMPLETENESS FAILED: part 1/3 is missing', done.stderr)
        self.assertFalse((folder / 'dist' / 'test-results.json').exists())

    def test_merge_keeps_complete_failed_run_file_and_exits_nonzero(self):
        modules = dict(MINI_SUITE)
        modules['test_gamma.py'] = (
            'import unittest\n'
            'class Gamma(unittest.TestCase):\n'
            '    def test_a(self): pass\n'
            '    def test_b(self): self.fail("boom")\n'
        )
        folder, head = self._make_kit(modules=modules)
        parts_dir = folder / 'dist' / 'unit-parts'
        prefix = 'test-results-unit-ubuntu-latest-3.10-part-'
        codes = []
        for idx in range(1, 4):
            dest = parts_dir / f'{prefix}{idx}' / 'test-results.json'
            proc = self._run_ci(
                folder, '--shard', str(idx), '--shards', '3',
                '--weights', 'tests/unit_shard_weights.json', '--result-file', str(dest),
            )
            codes.append(proc.returncode)
            self.assertTrue(dest.is_file())
        self.assertIn(1, codes)

        done = self._merge(folder, parts_dir, shards=3, expected_sha=head)
        self.assertEqual(done.returncode, 1)
        merged_path = folder / 'dist' / 'test-results.json'
        self.assertTrue(merged_path.is_file())
        raw = merged_path.read_bytes()
        parsed = run_evidence.read_results(raw, hashlib.sha256(raw).hexdigest())
        self.assertEqual(parsed['tests']['test_gamma.Gamma.test_b']['outcome'], 'failed')
        self.assertEqual(len(parsed['tests']), 10)

    def test_extra_part_and_run_id_and_python_mismatches_are_refused(self):
        folder, head = self._make_kit()
        parts_dir = self._run_all_parts(folder, shards=3)
        prefix = 'test-results-unit-ubuntu-latest-3.10-part-'

        # Extra unexpected part 4 directory.
        extra_dir = parts_dir / f'{prefix}4'
        extra_dir.mkdir()
        shutil.copy(parts_dir / f'{prefix}1' / 'test-results.json', extra_dir / 'test-results.json')
        done_extra = self._merge(folder, parts_dir, shards=3, expected_sha=head)
        self.assertNotEqual(done_extra.returncode, 0)
        self.assertIn('unexpected extra part artifact(s)', done_extra.stderr)
        shutil.rmtree(extra_dir)

        # run_id mismatch.
        p2_path = parts_dir / f'{prefix}2' / 'test-results.json'
        p2_orig = p2_path.read_text(encoding='utf-8')
        p2_doc = json.loads(p2_orig)
        p2_doc['run_id'] = 'ci:9999'
        p2_path.write_text(json.dumps(p2_doc), encoding='utf-8')
        done_run = self._merge(folder, parts_dir, shards=3, expected_sha=head, expected_run_id='ci:4711')
        self.assertNotEqual(done_run.returncode, 0)
        self.assertIn('run_id mismatch', done_run.stderr)

        # python version mismatch.
        p2_doc = json.loads(p2_orig)
        p2_doc['python'] = '3.13.99'
        p2_path.write_text(json.dumps(p2_doc), encoding='utf-8')
        done_py = self._merge(folder, parts_dir, shards=3, expected_sha=head, expected_run_id='ci:4711')
        self.assertNotEqual(done_py.returncode, 0)
        self.assertIn('python version mismatch', done_py.stderr)


class WorkflowContractTests(unittest.TestCase):
    """Pin workflow triggers, permissions, action pins, job counts, and release dependency."""

    def test_triggers_permissions_secrets_and_action_pins_unchanged(self):
        text = WORKFLOW.read_text(encoding='utf-8')
        header = text.split('\njobs:\n', 1)[0]
        self.assertIn('  push:\n    branches: [main]\n    tags: [\'v*\']\n  pull_request:\n  workflow_dispatch:\n', header)
        self.assertIn('\npermissions:\n  contents: read', header)
        self.assertNotIn('secrets.', text)
        self.assertNotIn('actions/cache', text)

        uses = sorted(set(re.findall(r'uses:\s*([^\s#]+)', text)))
        self.assertEqual(
            uses,
            [
                'actions/checkout@v7',
                'actions/download-artifact@v6',
                'actions/setup-node@v7',
                'actions/setup-python@v7',
                'actions/upload-artifact@v6',
            ],
        )

    def test_total_ci_job_count_stays_within_ci_jobs_max(self):
        # 8 Ubuntu unit-part + 10 Windows unit-part + 4 unit merge + 8 native + 1 clock-shift = 31 <= 32.
        ubuntu_parts = 4
        windows_parts = 5
        total_jobs = (2 * ubuntu_parts) + (2 * windows_parts) + 4 + 8 + 1
        self.assertLessEqual(total_jobs, review_workflow.CI_JOBS_MAX)
        text = WORKFLOW.read_text(encoding='utf-8')
        self.assertIn('part: [1, 2, 3, 4]', text)
        self.assertIn('part: 5', text)
        self.assertIn('needs: [unit-part]', text)
        self.assertIn('needs: [unit, native, clock-shift]', text)


if __name__ == '__main__':
    unittest.main()
