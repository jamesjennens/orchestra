"""Tests for split CI unit jobs, OS-specific weight tables, and completeness merge verification."""
import collections
import contextlib
import hashlib
import importlib
import io
import json
import os
import platform
import re
import shlex
import shutil
import statistics
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
TESTS_DIR = ROOT / 'tests'
WORKFLOWS_DIR = ROOT / '.github' / 'workflows'
WORKFLOW = WORKFLOWS_DIR / 'tests.yml'

_YAML_BLOCK_SCALAR_HEADER_RE = re.compile(r'^[|>](?:[+-]|\d+[+-]?|[+-]\d+)?(?:\s+#.*)?$')
_YAML_MAPPING_ENTRY_RE = re.compile(
    r"""^((?:'(?:[^']|'')*'|"(?:[^"\\]|\\.)*"|[^:#\s](?:[^:]|:(?![ \t]|$))*)):(?:[ \t]+(.*)|[ \t]*)$"""
)
_YAML_PLAIN_FORBIDDEN_START = frozenset(',[]{}#&*!|>\'"%@`')
_YAML_PLAIN_SPACE_FORBIDDEN_START = ('-', '?', ':')
_YAML_FLOW_FORBIDDEN_CHARS = frozenset(',[]{}')


def _load_pyyaml():
    """Return the ``yaml`` module if installed, or ``None``."""
    try:
        import yaml  # type: ignore
    except ImportError:
        return None
    return yaml


def _is_valid_single_quoted_yaml(value):
    if not value.startswith("'"):
        return False
    i = 1
    n = len(value)
    while i < n:
        if value[i] == "'":
            if i + 1 < n and value[i + 1] == "'":
                i += 2
                continue
            rest = value[i + 1:]
            return rest == '' or (rest[0] in (' ', '\t') and rest.lstrip(' \t').startswith('#'))
        i += 1
    return False


def _is_valid_double_quoted_yaml(value):
    if not value.startswith('"'):
        return False
    i = 1
    n = len(value)
    while i < n:
        ch = value[i]
        if ch == '\\':
            if i + 1 >= n:
                return False
            i += 2
            continue
        if ch == '"':
            rest = value[i + 1:]
            return rest == '' or (rest[0] in (' ', '\t') and rest.lstrip(' \t').startswith('#'))
        i += 1
    return False


def _split_yaml_flow_sequence(value):
    """If *value* is a closed single-line flow sequence ``[...]``, return its raw items; else ``None``."""
    if not value.startswith('['):
        return None
    items = []
    buf = []
    depth = 0
    in_single = False
    in_double = False
    i = 0
    n = len(value)
    while i < n:
        ch = value[i]
        if in_single:
            buf.append(ch)
            if ch == "'":
                if i + 1 < n and value[i + 1] == "'":
                    buf.append("'")
                    i += 2
                    continue
                in_single = False
            i += 1
            continue
        if in_double:
            buf.append(ch)
            if ch == '\\':
                if i + 1 >= n:
                    return None
                buf.append(value[i + 1])
                i += 2
                continue
            if ch == '"':
                in_double = False
            i += 1
            continue
        if ch == "'":
            in_single = True
            buf.append(ch)
        elif ch == '"':
            in_double = True
            buf.append(ch)
        elif ch == '[':
            depth += 1
            if depth > 1:
                buf.append(ch)
        elif ch == ']':
            depth -= 1
            if depth == 0:
                rest = value[i + 1:]
                if rest and not (rest[0] in (' ', '\t') and rest.lstrip(' \t').startswith('#')):
                    return None
                tail = ''.join(buf).strip()
                if tail:
                    items.append(tail)
                return items
            buf.append(ch)
        elif ch == ',' and depth == 1:
            items.append(''.join(buf).strip())
            buf = []
        else:
            buf.append(ch)
        i += 1
    return None


def _check_plain_yaml_scalar(value, *, in_flow=False):
    """Return an error reason if *value* is an invalid or ambiguous plain YAML scalar, else ``None``."""
    if not value:
        return None
    if value[0] in _YAML_PLAIN_FORBIDDEN_START:
        return f'plain value begins with reserved YAML indicator {value[0]!r}'
    if value[0] in _YAML_PLAIN_SPACE_FORBIDDEN_START and (len(value) == 1 or value[1] in (' ', '\t')):
        return f'plain value begins with reserved YAML indicator {value[0]!r}'
    if ': ' in value or ':\t' in value or value.endswith(':'):
        return "plain value contains ': ' (or trailing ':') outside quotes/block scalar"
    if ' #' in value or '\t#' in value:
        return "plain value contains ' #' outside quotes/block scalar"
    if in_flow and any(ch in _YAML_FLOW_FORBIDDEN_CHARS for ch in value):
        return 'plain flow value contains reserved YAML flow indicator'
    return None


def _validate_yaml_value(value, *, in_flow=False):
    """Validate one extracted YAML value (quoted, flow sequence, or plain); return reason or ``None``."""
    if not value:
        return None
    if _is_valid_single_quoted_yaml(value) or _is_valid_double_quoted_yaml(value):
        return None
    flow_items = _split_yaml_flow_sequence(value)
    if flow_items is not None:
        for item in flow_items:
            err = _validate_yaml_value(item, in_flow=True)
            if err is not None:
                return err
        return None
    if value == '{}':
        return None
    return _check_plain_yaml_scalar(value, in_flow=in_flow)


def _validate_workflow_yaml_plain_values(text, filename='<workflow>'):
    """Check every plain (unquoted, not block) value in a workflow YAML file without third-party packages."""
    errors = []
    in_block = False
    block_parent_indent = -1

    for line_no, raw in enumerate(text.splitlines(), 1):
        stripped = raw.strip()
        if not stripped:
            continue
        indent = len(raw) - len(raw.lstrip(' '))
        if in_block:
            if indent > block_parent_indent:
                continue
            in_block = False
            block_parent_indent = -1
        if stripped.startswith('#'):
            continue
        if '\t' in raw[:indent + 1]:
            errors.append(f'{filename}:{line_no}: tab character in indentation')
            continue

        body = stripped
        key_col = indent
        while body == '-' or body.startswith('- '):
            if body == '-':
                body = ''
                break
            after_dash = body[1:]
            spaces = len(after_dash) - len(after_dash.lstrip(' '))
            key_col += 1 + spaces
            body = after_dash[spaces:]

        if not body or body.startswith('#'):
            continue

        match = _YAML_MAPPING_ENTRY_RE.match(body)
        if match:
            val = (match.group(2) or '').strip()
            if not val:
                continue
            if _YAML_BLOCK_SCALAR_HEADER_RE.match(val):
                in_block = True
                block_parent_indent = key_col
                continue
            err = _validate_yaml_value(val)
            if err is not None:
                errors.append(f'{filename}:{line_no}: {err}: {raw.strip()}')
        else:
            if _YAML_BLOCK_SCALAR_HEADER_RE.match(body):
                in_block = True
                block_parent_indent = key_col
                continue
            err = _validate_yaml_value(body)
            if err is not None:
                errors.append(f'{filename}:{line_no}: {err}: {raw.strip()}')

    return errors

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
WEIGHT_FILES_HINT = 'tests/unit_shard_weights.json and tests/unit_windows_shard_weights.json'
STREAM_GUARD_MODULE = 'test_zz_stream_guard'
STREAM_GUARD_TEST_IDS = (
    'test_zz_stream_guard.StreamReplacementGuardTests.test_no_earlier_test_module_left_sys_stderr_replaced',
    'test_zz_stream_guard.StreamReplacementGuardTests.test_no_earlier_test_module_left_sys_stdout_replaced',
)
KIT_FILES = (
    'tests/run_ci.py',
    'tools/junit_results.py',
    'run_evidence.py',
    'record_json.py',
    'requirements.py',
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


def _host_os_label():
    fam = run_ci._os_family_from_platform(platform.platform())
    return {'linux': 'ubuntu-latest', 'windows': 'windows-latest', 'darwin': 'macos-latest'}.get(fam, 'ubuntu-latest')


def _host_python_mm():
    return f'{sys.version_info[0]}.{sys.version_info[1]}'


def _host_prefix():
    return f'test-results-unit-{_host_os_label()}-{_host_python_mm()}-part-'


def _parse_scalar(text):
    value = text.strip()
    if value.startswith('[') and value.endswith(']'):
        inner = value[1:-1].strip()
        if not inner:
            return []
        return [_parse_scalar(item) for item in inner.split(',')]
    if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
        return value[1:-1]
    if value == 'true':
        return True
    if value == 'false':
        return False
    if re.fullmatch(r'-?\d+', value):
        return int(value)
    return value


def _split_workflow_jobs(text):
    """Split ``jobs:`` in ``.github/workflows/tests.yml`` into ``{job_name: block_text}``."""
    lines = text.splitlines(keepends=True)
    in_jobs = False
    current = None
    blocks = {}
    for line in lines:
        if not in_jobs:
            if line.strip() == 'jobs:':
                in_jobs = True
            continue
        if line and not line.startswith((' ', '\t', '#', '\n', '\r')):
            break
        match = re.match(r'^  ([A-Za-z0-9_-]+):\s*\r?\n?$', line)
        if match:
            current = match.group(1)
            blocks[current] = [line]
        elif current is not None:
            blocks[current].append(line)
    return {name: ''.join(parts) for name, parts in blocks.items()}


def _parse_job_block(block_text):
    """Parse one job block from ``tests.yml`` (all job keys, strategy/matrix/include, and every step key/value)."""
    lines = block_text.splitlines()
    job = {'top': {}, 'matrix': {}, 'include': [], 'steps': [], 'comments': []}
    section = None
    in_matrix = False
    in_include = False
    current_inc = None
    current_step = None
    nested_step_key = None
    in_run_block = False

    for raw in lines[1:]:
        stripped = raw.strip()
        if not stripped:
            continue
        if stripped.startswith('#'):
            job['comments'].append(stripped)
            continue
        indent = len(raw) - len(raw.lstrip(' '))

        if in_run_block and indent >= 10:
            current_step['run'] = (current_step.get('run', '') + '\n' + stripped).strip()
            continue
        in_run_block = False

        if indent == 4:
            in_matrix = False
            in_include = False
            current_inc = None
            current_step = None
            nested_step_key = None
            key, sep, val = stripped.partition(':')
            if not sep:
                raise ValueError(f'unexpected job line: {raw!r}')
            key = key.strip()
            val = val.strip()
            if key in job['top']:
                raise ValueError(f'duplicate job key: {key!r}')
            section = key
            job['top'][key] = _parse_scalar(val) if val else None
            continue

        if section == 'strategy':
            if indent == 6:
                in_include = False
                current_inc = None
                key, sep, val = stripped.partition(':')
                if not sep:
                    raise ValueError(f'unexpected strategy line: {raw!r}')
                key = key.strip()
                val = val.strip()
                if key == 'matrix':
                    in_matrix = True
                else:
                    in_matrix = False
                    full_key = f'strategy.{key}'
                    if full_key in job['top']:
                        raise ValueError(f'duplicate strategy key: {key!r}')
                    job['top'][full_key] = _parse_scalar(val) if val else None
            elif indent == 8 and in_matrix:
                key, sep, val = stripped.partition(':')
                if not sep:
                    raise ValueError(f'unexpected matrix line: {raw!r}')
                key = key.strip()
                val = val.strip()
                if key == 'include':
                    in_include = True
                else:
                    in_include = False
                    if key in job['matrix']:
                        raise ValueError(f'duplicate matrix key: {key!r}')
                    job['matrix'][key] = _parse_scalar(val) if val else None
            elif indent >= 10 and in_include:
                if stripped.startswith('- '):
                    current_inc = {}
                    job['include'].append(current_inc)
                    rest = stripped[2:].strip()
                    k, sep, v = rest.partition(':')
                    if not sep:
                        raise ValueError(f'unexpected matrix include item: {raw!r}')
                    current_inc[k.strip()] = _parse_scalar(v)
                elif current_inc is not None:
                    k, sep, v = stripped.partition(':')
                    if not sep:
                        raise ValueError(f'unexpected matrix include line: {raw!r}')
                    current_inc[k.strip()] = _parse_scalar(v)
                else:
                    raise ValueError(f'unexpected matrix include line: {raw!r}')
            else:
                raise ValueError(f'unexpected line in strategy section: {raw!r}')
            continue

        if section == 'steps':
            if indent == 6 and stripped.startswith('- '):
                nested_step_key = None
                current_step = {}
                job['steps'].append(current_step)
                rest = stripped[2:].strip()
                k, sep, v = rest.partition(':')
                if not sep:
                    raise ValueError(f'unexpected step line: {raw!r}')
                k = k.strip()
                v = v.strip()
                if k == 'run' and v in ('|', '|-', '|+', '>', '>-', '>+'):
                    current_step['run'] = ''
                    in_run_block = True
                elif v == '':
                    current_step[k] = {}
                    nested_step_key = k
                else:
                    current_step[k] = _parse_scalar(v)
            elif indent == 8 and current_step is not None:
                k, sep, v = stripped.partition(':')
                if not sep:
                    raise ValueError(f'unexpected step field: {raw!r}')
                k = k.strip()
                v = v.strip()
                if k in current_step:
                    raise ValueError(f'duplicate step key: {k!r}')
                if k == 'run' and v in ('|', '|-', '|+', '>', '>-', '>+'):
                    nested_step_key = None
                    current_step['run'] = ''
                    in_run_block = True
                elif v == '':
                    current_step[k] = {}
                    nested_step_key = k
                else:
                    nested_step_key = None
                    current_step[k] = _parse_scalar(v)
            elif indent >= 10 and current_step is not None and nested_step_key is not None:
                k, sep, v = stripped.partition(':')
                if not sep:
                    raise ValueError(f'unexpected nested step line: {raw!r}')
                k = k.strip()
                if k in current_step[nested_step_key]:
                    raise ValueError(f'duplicate nested step key: {nested_step_key}.{k}')
                current_step[nested_step_key][k] = _parse_scalar(v)
            else:
                raise ValueError(f'unexpected line in steps section: {raw!r}')
            continue

        if section is not None and indent >= 6:
            if job['top'][section] is None:
                job['top'][section] = []
            job['top'][section].append((indent, stripped))
            continue

        raise ValueError(f'unexpected line in job block: {raw!r}')

    return job


def _expand_matrix_cells(parsed_job):
    """Expand a job's ``matrix`` product + ``include`` entries into a list of cell dicts."""
    matrix = parsed_job['matrix']
    if not matrix:
        return [{}]
    keys = list(matrix.keys())
    cells = [{}]
    for key in keys:
        vals = matrix[key]
        cells = [{**cell, key: val} for cell in cells for val in vals]
    for inc in parsed_job['include']:
        cells.append(dict(inc))
    return cells


def validate_unit_plan(tests_dir, system_name, shard_count, weights_path):
    """Validate one system's unit shard plan and return actionable messages naming both weight files."""
    payload = run_ci.load_shard_weights_data(weights_path)
    weights = payload['weights']
    disk_modules = {p.stem for p in Path(tests_dir).glob('test_*.py')}
    groups, full_suite = run_ci.discover_module_groups(
        tests_dir, fail_on_load_error=False, shard_weights=weights,
    )
    unweighted = run_ci.unweighted_modules(groups)
    stale = run_ci.find_stale_weight_entries(weights, tests_dir)
    if stale:
        if unweighted:
            raise AssertionError(
                f'{system_name} ({weights_path.name}): stale weight key(s) {stale} no longer match any tests/test_*.py '
                f'while new module(s) {unweighted} are unweighted. Rename key(s) {stale} -> {unweighted} '
                f'(or take out {stale} and optionally add {unweighted}) in both {WEIGHT_FILES_HINT}.'
            )
        raise AssertionError(
            f'{system_name} ({weights_path.name}): stale weight key(s) {stale} no longer exist under tests/. '
            f'Take out key(s) {stale} from both {WEIGHT_FILES_HINT} (and tests/native_shard_weights.json if present).'
        )

    shards = run_ci.assign_shards(groups, shard_count)
    if len(shards) != shard_count:
        raise AssertionError(f'{system_name}: expected {shard_count} shards, got {len(shards)}')

    seen_groups = collections.Counter(g['name'] for shard in shards for g in shard)
    if set(seen_groups) != {g['name'] for g in groups} or any(count != 1 for count in seen_groups.values()):
        raise AssertionError(f'{system_name}: duplicate or missing module group(s) across parts')

    discovered_mods = set()
    for g in groups:
        discovered_mods.add(g['name'])
        discovered_mods.update(g['modules'])
    missing_from_discovery = sorted(disk_modules - discovered_mods)
    if missing_from_discovery:
        raise AssertionError(
            f'{system_name}: test file(s) missing from planned parts: {missing_from_discovery}. '
            f'Add at least one discoverable unittest.TestCase in {missing_from_discovery} or take out the empty file; '
            f'if renamed or removed, update key(s) {missing_from_discovery} in both {WEIGHT_FILES_HINT}.'
        )

    full_occ = collections.Counter(run_ci.test_id(c) for c in run_ci.iter_cases(full_suite))
    part_occ = collections.Counter(cid for shard in shards for g in shard for cid in g['case_ids'])
    if part_occ != full_occ:
        raise AssertionError(f'{system_name}: planned test occurrences differ from full discovery')

    id_sets = [set(cid for g in shard for cid in g['case_ids']) for shard in shards]
    for left in range(len(id_sets)):
        if not id_sets[left]:
            raise AssertionError(f'{system_name} part {left + 1} is empty')
        for right in range(left + 1, len(id_sets)):
            if id_sets[left] & id_sets[right]:
                raise AssertionError(f'{system_name} parts {left + 1} and {right + 1} share test IDs')

    loads = [sum(g['weight'] for g in shard) for shard in shards]
    med = statistics.median(loads)
    if med <= 0 or max(loads) > 1.25 * med:
        heaviest_idx = max(range(len(shards)), key=lambda i: loads[i])
        heaviest_mod = max(shards[heaviest_idx], key=lambda g: g['weight'])
        raise AssertionError(
            f'{system_name} shard loads imbalanced ({loads}, max={max(loads)} > 1.25 * median={med}; '
            f'heaviest key {heaviest_mod["name"]!r}={heaviest_mod["weight"]}s): '
            f'add or update measured key {heaviest_mod["name"]!r} (or split that slow module) '
            f'in both {WEIGHT_FILES_HINT}.'
        )
    return groups, shards, full_occ


class UnitPartPlanningTests(unittest.TestCase):
    """Planned parts of each system hold every module and test ID exactly once."""

    def test_planned_parts_of_each_system_cover_every_module_and_test_once(self):
        for system_name, shard_count, weights_path in SYSTEM_PLANS:
            with self.subTest(system=system_name, shards=shard_count):
                _, shards, full_occ = validate_unit_plan(TESTS_DIR, system_name, shard_count, weights_path)
                # Point 4: the two existing stream-guard test IDs stay, each once, and run last in their part.
                for tid in STREAM_GUARD_TEST_IDS:
                    self.assertEqual(full_occ[tid], 1, f'{system_name}: {tid} must appear exactly once')
                guard_shards = [
                    shard for shard in shards if any(g['name'] == STREAM_GUARD_MODULE for g in shard)
                ]
                self.assertEqual(len(guard_shards), 1)
                self.assertEqual(
                    guard_shards[0][-1]['name'],
                    STREAM_GUARD_MODULE,
                    f'{system_name}: {STREAM_GUARD_MODULE} must run last in its assigned part',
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
            # Point 10: a new valid test file without a weight stays green in plan validation.
            validate_unit_plan(suite_dir, 'ubuntu-latest', 2, weights_file)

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
            self.assertIn(WEIGHT_FILES_HINT, listed.stdout)
            weights_seen = [int(m.group(1)) for m in re.finditer(r'weight=(\d+)', listed.stdout)]
            self.assertEqual(sorted(weights_seen), [70, 90], listed.stdout)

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

    def test_point_10_weight_red_messages_say_both_files_and_which_key_to_change(self):
        saved_path = list(sys.path)
        synthetic = (
            'test_words_a', 'test_words_b', 'test_words_c',
            'test_words_added', 'test_words_renamed', 'test_words_empty',
        )
        try:
            with tempfile.TemporaryDirectory(prefix='unit-parts-words-') as tmp:
                root = Path(tmp)
                suite_dir = root / 'suite'
                suite_dir.mkdir()
                for name, cls in (('test_words_a.py', 'A'), ('test_words_b.py', 'B'), ('test_words_c.py', 'C')):
                    (suite_dir / name).write_text(ONE % cls, encoding='utf-8')
                weights_file = root / 'unit_shard_weights.json'
                base_weights = {'weights': {'test_words_a': 10, 'test_words_b': 10, 'test_words_c': 10}}

                # (a) New valid test file without a weight stays green.
                (suite_dir / 'test_words_added.py').write_text(ONE % 'Added', encoding='utf-8')
                weights_file.write_text(json.dumps(base_weights), encoding='utf-8')
                importlib.invalidate_caches()
                validate_unit_plan(suite_dir, 'ubuntu-latest', 2, weights_file)
                (suite_dir / 'test_words_added.py').unlink()

                # (b) Deleted weighted file -> names both weight files and which key to take out.
                deleted_w = {
                    'weights': {
                        'test_words_a': 10, 'test_words_b': 10, 'test_words_c': 10, 'test_removed_mod': 5,
                    }
                }
                weights_file.write_text(json.dumps(deleted_w), encoding='utf-8')
                with self.assertRaises(AssertionError) as ctx_del:
                    validate_unit_plan(suite_dir, 'ubuntu-latest', 2, weights_file)
                msg_del = str(ctx_del.exception)
                self.assertIn('test_removed_mod', msg_del)
                self.assertIn('Take out', msg_del)
                self.assertIn(WEIGHT_FILES_HINT, msg_del)

                # (c) Renamed weighted file -> names both files, old key and new key to rename.
                (suite_dir / 'test_words_renamed.py').write_text(ONE % 'Renamed', encoding='utf-8')
                importlib.invalidate_caches()
                with self.assertRaises(AssertionError) as ctx_ren:
                    validate_unit_plan(suite_dir, 'ubuntu-latest', 2, weights_file)
                msg_ren = str(ctx_ren.exception)
                self.assertIn('test_removed_mod', msg_ren)
                self.assertIn('test_words_renamed', msg_ren)
                self.assertIn('Rename', msg_ren)
                self.assertIn(WEIGHT_FILES_HINT, msg_ren)
                (suite_dir / 'test_words_renamed.py').unlink()

                # (d) Empty test file -> names missing file and both weight files.
                empty_dir = root / 'suite_empty'
                empty_dir.mkdir()
                for name, cls in (('test_emp_a.py', 'EA'), ('test_emp_b.py', 'EB')):
                    (empty_dir / name).write_text(ONE % cls, encoding='utf-8')
                (empty_dir / 'test_words_empty.py').write_text('# no tests\n', encoding='utf-8')
                empty_weights = root / 'unit_shard_weights_empty.json'
                empty_weights.write_text(
                    json.dumps({'weights': {'test_emp_a': 10, 'test_emp_b': 10}}), encoding='utf-8',
                )
                importlib.invalidate_caches()
                with self.assertRaises(AssertionError) as ctx_empty:
                    validate_unit_plan(empty_dir, 'ubuntu-latest', 2, empty_weights)
                msg_empty = str(ctx_empty.exception)
                self.assertIn('test_words_empty', msg_empty)
                self.assertIn(WEIGHT_FILES_HINT, msg_empty)

                # (e) Extreme imbalance -> names the heavy key to add/update and both weight files.
                heavy_w = {'weights': {'test_words_a': 10000, 'test_words_b': 10, 'test_words_c': 10}}
                weights_file.write_text(json.dumps(heavy_w), encoding='utf-8')
                with self.assertRaises(AssertionError) as ctx_heavy:
                    validate_unit_plan(suite_dir, 'ubuntu-latest', 2, weights_file)
                msg_heavy = str(ctx_heavy.exception)
                self.assertIn('test_words_a', msg_heavy)
                self.assertIn(WEIGHT_FILES_HINT, msg_heavy)
        finally:
            sys.path[:] = saved_path
            for mod_name in synthetic + ('test_emp_a', 'test_emp_b'):
                sys.modules.pop(mod_name, None)


class UnitPartsCompletenessTests(unittest.TestCase):
    """Completeness merge proof, round-two hardening (Points 1-9), and planted faults."""

    def _make_kit(self, modules=None, weights=None):
        tmp = tempfile.TemporaryDirectory(prefix='unit-parts-kit-')
        self.addCleanup(tmp.cleanup)
        folder = Path(tmp.name).resolve() / 'kit'
        for part in ('tests', 'tools'):
            (folder / part).mkdir(parents=True)
        for rel in KIT_FILES:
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

    def _run_ci(self, folder, *args, run_id='4711', extra_env=None):
        env = self._env(**(extra_env or {}))
        if run_id is not None:
            env['GITHUB_RUN_ID'] = str(run_id)
        return subprocess.run(
            [sys.executable, '-X', 'utf8', 'tests/run_ci.py', *args],
            cwd=str(folder), capture_output=True, text=True, encoding='utf-8',
            env=env, timeout=120,
        )

    def _run_all_parts(self, folder, shards=3, prefix=None, run_id='4711'):
        if prefix is None:
            prefix = _host_prefix()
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

    def _merge(
        self,
        folder,
        parts_dir,
        *,
        shards=3,
        prefix=None,
        expected_sha=None,
        expected_run_id='ci:4711',
        expected_os=None,
        expected_python=None,
        github_output=None,
    ):
        if prefix is None:
            prefix = _host_prefix()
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
        if expected_os is not None:
            args.extend(['--expected-os', expected_os])
        if expected_python is not None:
            args.extend(['--expected-python', expected_python])
        extra_env = {'GITHUB_OUTPUT': str(github_output)} if github_output is not None else None
        return self._run_ci(folder, *args, run_id=None, extra_env=extra_env)

    def test_happy_merge_matches_unsharded_run_and_validates_with_run_evidence(self):
        folder, head = self._make_kit()
        old_out = folder / 'dist' / 'old.json'
        old_done = self._run_ci(folder, '--result-file', str(old_out))
        self.assertEqual(old_done.returncode, 0, old_done.stdout + old_done.stderr)

        parts_dir = self._run_all_parts(folder, shards=3)
        gh_out = folder.parent / 'github_output.txt'
        merged_done = self._merge(
            folder, parts_dir, shards=3, expected_sha=head,
            expected_os=_host_os_label(), expected_python=_host_python_mm(),
            github_output=gh_out,
        )
        self.assertEqual(merged_done.returncode, 0, merged_done.stdout + merged_done.stderr)
        merged_path = folder / 'dist' / 'test-results.json'
        self.assertTrue(merged_path.is_file())
        self.assertIn('wrote_result=true', gh_out.read_text(encoding='utf-8'))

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
        prefix = _host_prefix()
        parts_dir = self._run_all_parts(folder, shards=3, prefix=prefix)
        (parts_dir / f'{prefix}2' / 'test-results.json').unlink()
        merged_path = folder / 'dist' / 'test-results.json'
        merged_path.write_text('{"stale": true}', encoding='utf-8')
        gh_out = folder.parent / 'github_output.txt'

        done = self._merge(folder, parts_dir, shards=3, prefix=prefix, expected_sha=head, github_output=gh_out)
        self.assertNotEqual(done.returncode, 0)
        self.assertIn('COMPLETENESS FAILED: missing result file for part 2/3', done.stderr)
        self.assertFalse(merged_path.exists())
        self.assertFalse(gh_out.exists())

    def test_planted_fault_2_duplicate_test_across_parts_and_within_file_is_found_and_named(self):
        folder, head = self._make_kit()
        prefix = _host_prefix()
        parts_dir = self._run_all_parts(folder, shards=3, prefix=prefix)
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
        done = self._merge(folder, parts_dir, shards=3, prefix=prefix, expected_sha=head)
        self.assertNotEqual(done.returncode, 0)
        self.assertIn('COMPLETENESS FAILED: duplicate test(s) across parts', done.stderr)
        self.assertIn(dup_id, done.stderr)
        self.assertFalse((folder / 'dist' / 'test-results.json').exists())

        # (b) Duplicate JSON key inside a single part file (refused by run_evidence.read_results).
        p2_path.write_text(json.dumps(p2_doc), encoding='utf-8')
        raw_p1 = p1_path.read_text(encoding='utf-8')
        needle = f'"{dup_id}": '
        raw_dup = raw_p1.replace(needle, f'{needle}{{"outcome": "failed"}}, {needle}', 1)
        p1_path.write_text(raw_dup, encoding='utf-8')
        done_in_file = self._merge(folder, parts_dir, shards=3, prefix=prefix, expected_sha=head)
        self.assertNotEqual(done_in_file.returncode, 0)
        self.assertIn('duplicate JSON field', done_in_file.stderr)
        self.assertIn(dup_id, done_in_file.stderr)

    def test_planted_fault_3_missing_test_is_found_and_named(self):
        folder, head = self._make_kit()
        prefix = _host_prefix()
        parts_dir = self._run_all_parts(folder, shards=3, prefix=prefix)
        p3_path = parts_dir / f'{prefix}3' / 'test-results.json'
        p3_doc = json.loads(p3_path.read_text(encoding='utf-8'))
        dropped = sorted(p3_doc['tests'])[0]
        del p3_doc['tests'][dropped]
        p3_path.write_text(json.dumps(p3_doc), encoding='utf-8')

        done = self._merge(folder, parts_dir, shards=3, prefix=prefix, expected_sha=head)
        self.assertNotEqual(done.returncode, 0)
        self.assertIn('COMPLETENESS FAILED: part 3/3 is missing 1 expected test(s)', done.stderr)
        self.assertIn(dropped, done.stderr)
        self.assertFalse((folder / 'dist' / 'test-results.json').exists())

    def test_planted_fault_4_another_commit_is_found_and_named(self):
        folder, head = self._make_kit()
        prefix = _host_prefix()
        parts_dir = self._run_all_parts(folder, shards=3, prefix=prefix)
        p1_path = parts_dir / f'{prefix}1' / 'test-results.json'
        p1_doc = json.loads(p1_path.read_text(encoding='utf-8'))
        other_sha = 'f' * 40
        p1_doc['tested_sha'] = other_sha
        p1_path.write_text(json.dumps(p1_doc), encoding='utf-8')

        done = self._merge(folder, parts_dir, shards=3, prefix=prefix, expected_sha=head)
        self.assertNotEqual(done.returncode, 0)
        self.assertIn('COMPLETENESS FAILED: commit mismatch in part 1/3', done.stderr)
        self.assertIn(other_sha, done.stderr)
        self.assertIn(head, done.stderr)
        self.assertFalse((folder / 'dist' / 'test-results.json').exists())

    def test_planted_fault_5_part_killed_in_the_middle_is_found_and_named(self):
        folder, head = self._make_kit()
        prefix = _host_prefix()
        parts_dir = self._run_all_parts(folder, shards=3, prefix=prefix)
        p2_path = parts_dir / f'{prefix}2' / 'test-results.json'
        p2_doc = json.loads(p2_path.read_text(encoding='utf-8'))
        interrupted_id = sorted(p2_doc['tests'])[-1]
        p2_doc['tests'][interrupted_id] = {'outcome': 'not-run'}
        p2_path.write_text(json.dumps(p2_doc), encoding='utf-8')

        done = self._merge(folder, parts_dir, shards=3, prefix=prefix, expected_sha=head)
        self.assertNotEqual(done.returncode, 0)
        self.assertIn('COMPLETENESS FAILED: part 2/3 ended early (1 not-run test(s)', done.stderr)
        self.assertIn(interrupted_id, done.stderr)
        self.assertFalse((folder / 'dist' / 'test-results.json').exists())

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
        done2 = self._merge(folder2, parts_dir2, shards=3, prefix=prefix, expected_sha=head2)
        self.assertNotEqual(done2.returncode, 0)
        self.assertIn(f'COMPLETENESS FAILED: missing result file for part {killed_part}/3', done2.stderr)

    def test_planted_fault_6_part_exited_0_without_running_everything_is_found_and_named(self):
        folder, head = self._make_kit()
        prefix = _host_prefix()
        parts_dir = self._run_all_parts(folder, shards=3, prefix=prefix)
        subset = folder / 'subset_tests'
        subset.mkdir()
        p1_path = parts_dir / f'{prefix}1' / 'test-results.json'
        p1_orig = json.loads(p1_path.read_text(encoding='utf-8'))
        first_mod = sorted({tid.split('.')[0] for tid in p1_orig['tests']})[0]
        shutil.copy(folder / 'tests' / f'{first_mod}.py', subset / f'{first_mod}.py')
        (subset / f'{first_mod}.py').write_text(
            f'import unittest\nclass {sorted(p1_orig["tests"])[0].split(".")[1]}(unittest.TestCase):\n'
            f'    def test_a(self): pass\n',
            encoding='utf-8',
        )
        short_run = self._run_ci(folder, '--start-dir', str(subset), '--result-file', str(p1_path))
        self.assertEqual(short_run.returncode, 0, short_run.stdout + short_run.stderr)

        done = self._merge(folder, parts_dir, shards=3, prefix=prefix, expected_sha=head)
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
        prefix = _host_prefix()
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

        gh_out = folder.parent / 'github_output.txt'
        done = self._merge(folder, parts_dir, shards=3, prefix=prefix, expected_sha=head, github_output=gh_out)
        self.assertEqual(done.returncode, 1)
        merged_path = folder / 'dist' / 'test-results.json'
        self.assertTrue(merged_path.is_file())
        self.assertIn('wrote_result=true', gh_out.read_text(encoding='utf-8'))
        raw = merged_path.read_bytes()
        parsed = run_evidence.read_results(raw, hashlib.sha256(raw).hexdigest())
        self.assertEqual(parsed['tests']['test_gamma.Gamma.test_b']['outcome'], 'failed')
        self.assertEqual(len(parsed['tests']), 10)

    def test_point_1_signal_after_passing_file_merges_for_diagnosis_and_fails_unit_gate(self):
        """Point 1: producer dying by signal after writing a passing file still merges for diagnosis, then fails gate."""
        src = (ONE % 'A') + 'def tearDownModule(): raise KeyboardInterrupt\n'
        folder, head = self._make_kit(modules={'test_x.py': src}, weights={'weights': {'test_x': 5}})
        prefix = _host_prefix()
        parts_dir = folder / 'dist' / 'unit-parts'
        part_file = parts_dir / f'{prefix}1' / 'test-results.json'

        producer = self._run_ci(
            folder, '--shard', '1', '--shards', '1',
            '--weights', 'tests/unit_shard_weights.json',
            '--result-file', str(part_file),
        )
        # Producer exited non-zero (signal 2 on POSIX) despite writing a complete passing file.
        self.assertNotEqual(producer.returncode, 0)
        self.assertTrue(part_file.is_file())
        part_doc = json.loads(part_file.read_text(encoding='utf-8'))
        self.assertEqual(
            {k: v['outcome'] for k, v in part_doc['tests'].items()},
            {'test_x.A.test_a': 'passed', 'test_x.A.test_b': 'passed'},
        )

        # Merge still writes the diagnostic merged file and marks wrote_result=true for upload.
        gh_out = folder.parent / 'github_output.txt'
        merged = self._merge(folder, parts_dir, shards=1, prefix=prefix, expected_sha=head, github_output=gh_out)
        self.assertEqual(merged.returncode, 0, merged.stdout + merged.stderr)
        self.assertTrue((folder / 'dist' / 'test-results.json').is_file())
        self.assertIn('wrote_result=true', gh_out.read_text(encoding='utf-8'))

        # Workflow final step fails the unit job whenever needs.unit-part.result != 'success'.
        jobs = _split_workflow_jobs(WORKFLOW.read_text(encoding='utf-8'))
        unit_job = _parse_job_block(jobs['unit'])
        gate_step = unit_job['steps'][-1]
        self.assertEqual(gate_step.get('if'), "${{ !cancelled() && needs.unit-part.result != 'success' }}")
        for bad_result in ('failure', 'cancelled', 'skipped'):
            rendered = gate_step['run'].replace('${{ needs.unit-part.result }}', bad_result)
            argv = shlex.split(rendered)
            self.assertEqual(argv[0], 'python')
            argv[0] = sys.executable
            gate = subprocess.run(
                argv, cwd=str(folder), capture_output=True, text=True, encoding='utf-8', timeout=30,
            )
            self.assertNotEqual(gate.returncode, 0, f'gate must fail for {bad_result}')
            self.assertIn(f'result={bad_result}', gate.stdout + gate.stderr)

    def test_point_2_target_os_and_python_checks_allow_patch_diff_refuse_mismatch_or_null(self):
        """Point 2: parts must carry expected OS & major.minor Python; patch diffs ok; null/unknown/wrong refused."""
        folder, head = self._make_kit()
        prefix = _host_prefix()
        parts_dir = self._run_all_parts(folder, shards=3, prefix=prefix)
        p2_path = parts_dir / f'{prefix}2' / 'test-results.json'
        p2_orig = p2_path.read_text(encoding='utf-8')

        # (a) Different patch version on part 2 is accepted.
        p2_doc = json.loads(p2_orig)
        p2_doc['python'] = f'{_host_python_mm()}.99'
        p2_path.write_text(json.dumps(p2_doc), encoding='utf-8')
        ok_patch = self._merge(folder, parts_dir, shards=3, prefix=prefix, expected_sha=head)
        self.assertEqual(ok_patch.returncode, 0, ok_patch.stdout + ok_patch.stderr)
        merged_doc = json.loads((folder / 'dist' / 'test-results.json').read_text(encoding='utf-8'))
        self.assertEqual(merged_doc['python'], _host_python_mm())

        # (b) Wrong OS on part 2 is refused and names part 2/3.
        other_plat = 'Windows-10-10.0.26100-SP0' if _host_os_label() != 'windows-latest' else 'Linux-6.8.0-x86_64'
        p2_doc = json.loads(p2_orig)
        p2_doc['platform'] = other_plat
        p2_path.write_text(json.dumps(p2_doc), encoding='utf-8')
        bad_os = self._merge(folder, parts_dir, shards=3, prefix=prefix, expected_sha=head)
        self.assertNotEqual(bad_os.returncode, 0)
        self.assertIn('platform mismatch in part 2/3', bad_os.stderr)

        # (c) Wrong major.minor Python on part 2 is refused and names part 2/3.
        other_py = '3.13.18' if _host_python_mm() != '3.13' else '3.10.22'
        p2_doc = json.loads(p2_orig)
        p2_doc['python'] = other_py
        p2_path.write_text(json.dumps(p2_doc), encoding='utf-8')
        bad_py = self._merge(folder, parts_dir, shards=3, prefix=prefix, expected_sha=head)
        self.assertNotEqual(bad_py.returncode, 0)
        self.assertIn('python version mismatch in part 2/3', bad_py.stderr)

        # (d) Null or unknown platform/python (even uniformly across all parts) is refused.
        for field, bad_val, expected_msg in (
            ('platform', None, 'platform missing or unknown in part 1/3'),
            ('platform', 'Solaris-9', 'platform missing or unknown in part 1/3'),
            ('python', None, 'python version missing or unknown in part 1/3'),
            ('python', 'unknown', 'python version missing or unknown in part 1/3'),
        ):
            for idx in range(1, 4):
                pp = parts_dir / f'{prefix}{idx}' / 'test-results.json'
                d = json.loads(pp.read_text(encoding='utf-8'))
                d[field] = bad_val
                pp.write_text(json.dumps(d), encoding='utf-8')
            res = self._merge(folder, parts_dir, shards=3, prefix=prefix, expected_sha=head)
            self.assertNotEqual(res.returncode, 0, f'{field}={bad_val!r} must be refused')
            self.assertIn(expected_msg, res.stderr)
            parts_dir = self._run_all_parts(folder, shards=3, prefix=prefix)

        # (e) Wrong merge host target (e.g. Windows 3.13 label on Linux 3.10) is refused immediately.
        wrong_os = 'windows-latest' if _host_os_label() != 'windows-latest' else 'ubuntu-latest'
        wrong_py = '3.13' if _host_python_mm() != '3.13' else '3.10'
        bad_host = self._merge(
            folder, parts_dir, shards=3, prefix=f'test-results-unit-{wrong_os}-{wrong_py}-part-',
            expected_sha=head, expected_os=wrong_os, expected_python=wrong_py,
        )
        self.assertNotEqual(bad_host.returncode, 0)
        self.assertIn('merge host OS mismatch', bad_host.stderr)

    def test_point_3_partial_rerun_folders_accept_good_earlier_parts_and_fail_on_failed_latest_attempt(self):
        """Point 3: made-up rerun folders allow reusing earlier good parts; latest attempt failure turns job red."""
        folder, head = self._make_kit()
        prefix = _host_prefix()
        # Attempt 1: parts 1, 2, 3 all pass.
        attempt1_dir = self._run_all_parts(folder, shards=3, prefix=prefix, run_id='4711')
        attempt1_p2_bytes = (attempt1_dir / f'{prefix}2' / 'test-results.json').read_bytes()

        # Attempt 2 (re-run failed jobs): part 2 is refreshed in the same run (ci:4711) and passes.
        rerun_dir = folder.parent / 'rerun-good-parts'
        shutil.copytree(attempt1_dir, rerun_dir)
        refreshed_p2 = rerun_dir / f'{prefix}2' / 'test-results.json'
        refreshed = self._run_ci(
            folder, '--shard', '2', '--shards', '3',
            '--weights', 'tests/unit_shard_weights.json',
            '--result-file', str(refreshed_p2),
            run_id='4711',
            extra_env={'GITHUB_RUN_ATTEMPT': '2'},
        )
        self.assertEqual(refreshed.returncode, 0, refreshed.stdout + refreshed.stderr)
        merged_ok = self._merge(folder, rerun_dir, shards=3, prefix=prefix, expected_sha=head, expected_run_id='ci:4711')
        self.assertEqual(merged_ok.returncode, 0, merged_ok.stdout + merged_ok.stderr)

        # Attempt 2 failed part 2: even if attempt 1's passing file is still present in the folder,
        # needs.unit-part.result is 'failure' and the workflow gate fails the unit job.
        stale_dir = folder.parent / 'rerun-stale-failed-parts'
        shutil.copytree(attempt1_dir, stale_dir)
        (stale_dir / f'{prefix}2' / 'test-results.json').write_bytes(attempt1_p2_bytes)
        merged_diag = self._merge(folder, stale_dir, shards=3, prefix=prefix, expected_sha=head, expected_run_id='ci:4711')
        self.assertEqual(merged_diag.returncode, 0, merged_diag.stdout + merged_diag.stderr)
        jobs = _split_workflow_jobs(WORKFLOW.read_text(encoding='utf-8'))
        gate_step = _parse_job_block(jobs['unit'])['steps'][-1]
        rendered = gate_step['run'].replace('${{ needs.unit-part.result }}', 'failure')
        argv = shlex.split(rendered)
        self.assertEqual(argv[0], 'python')
        argv[0] = sys.executable
        gate = subprocess.run(argv, cwd=str(folder), capture_output=True, text=True, timeout=30)
        self.assertNotEqual(gate.returncode, 0)

    def test_point_4_stream_guard_fails_every_part_that_replaces_stdout_or_stderr(self):
        """Point 4: stream replacement check runs at the end of EVERY part and fails that part."""
        for stream_name in ('stdout', 'stderr'):
            with self.subTest(stream=stream_name):
                modules = {
                    'test_a.py': ONE % 'A',
                    'test_leak.py': (
                        'import io, sys, unittest\n'
                        'class Leak(unittest.TestCase):\n'
                        f'    def test_x(self): sys.{stream_name} = io.StringIO()\n'
                    ),
                    'test_zz_stream_guard.py': (ROOT / 'tests' / 'test_zz_stream_guard.py').read_text(encoding='utf-8'),
                }
                weights = {'weights': {'test_a': 3, 'test_leak': 6, 'test_zz_stream_guard': 1}}
                folder, _ = self._make_kit(modules=modules, weights=weights)
                # Shard 1 gets test_leak (weight 6) alone; shard 2 gets test_a + test_zz_stream_guard.
                p1_out = folder / 'dist' / 'p1.json'
                p2_out = folder / 'dist' / 'p2.json'
                r1 = self._run_ci(
                    folder, '--shard', '1', '--shards', '2',
                    '--weights', 'tests/unit_shard_weights.json', '--result-file', str(p1_out),
                )
                r2 = self._run_ci(
                    folder, '--shard', '2', '--shards', '2',
                    '--weights', 'tests/unit_shard_weights.json', '--result-file', str(p2_out),
                )
                self.assertEqual(r1.returncode, 1, r1.stdout + r1.stderr)
                self.assertIn('STREAM GUARD FAILED', r1.stderr)
                self.assertIn(f'sys.{stream_name}', r1.stderr)
                self.assertEqual(r2.returncode, 0, r2.stdout + r2.stderr)

    def test_point_6_dirty_part_fails_merge_keeps_file_and_checks_merge_checkout_head(self):
        """Point 6: dirty part makes merge exit 1 while keeping file (tree_clean=false); merge checks own HEAD."""
        folder, head = self._make_kit()
        prefix = _host_prefix()
        parts_dir = self._run_all_parts(folder, shards=3, prefix=prefix)

        # (a) One dirty part (parts 1 & 3 clean, part 2 dirty) -> fails merge, keeps file with tree_clean=False.
        # Also catches Mutation #6 (changing all() to any() on tree_clean).
        p2_path = parts_dir / f'{prefix}2' / 'test-results.json'
        p2_doc = json.loads(p2_path.read_text(encoding='utf-8'))
        p2_doc['tree_clean'] = False
        p2_path.write_text(json.dumps(p2_doc), encoding='utf-8')
        gh_out = folder.parent / 'github_output.txt'
        done_dirty = self._merge(folder, parts_dir, shards=3, prefix=prefix, expected_sha=head, github_output=gh_out)
        self.assertEqual(done_dirty.returncode, 1)
        self.assertIn('dirty working tree before tests in part(s) 2/3', done_dirty.stderr)
        merged_path = folder / 'dist' / 'test-results.json'
        self.assertTrue(merged_path.is_file(), 'dirty merged result file must be kept for diagnosis')
        self.assertIn('wrote_result=true', gh_out.read_text(encoding='utf-8'))
        merged_doc = json.loads(merged_path.read_text(encoding='utf-8'))
        self.assertIs(merged_doc['tree_clean'], False)

        # (b) With --expected-sha given, merge compares its own checkout HEAD with it too.
        wrong_sha = 'a' * 40 if head != 'a' * 40 else 'b' * 40
        done_head = self._merge(folder, parts_dir, shards=3, prefix=prefix, expected_sha=wrong_sha)
        self.assertNotEqual(done_head.returncode, 0)
        self.assertIn('merge checkout HEAD mismatch', done_head.stderr)
        self.assertFalse(merged_path.exists())

    def test_point_7_merge_timestamps_earliest_start_latest_finish_and_malformed_refused(self):
        """Point 7 (Mutation #7): merged started_at is min, finished_at is max; malformed/inverted stamps refused."""
        folder, head = self._make_kit()
        prefix = _host_prefix()
        parts_dir = self._run_all_parts(folder, shards=3, prefix=prefix)
        stamps = {
            1: ('2027-01-01T10:00:00Z', '2027-01-01T10:05:00Z'),
            2: ('2027-01-01T10:02:00Z', '2027-01-01T10:12:00Z'),
            3: ('2027-01-01T10:01:00Z', '2027-01-01T10:08:00Z'),
        }
        for idx, (s_at, f_at) in stamps.items():
            pp = parts_dir / f'{prefix}{idx}' / 'test-results.json'
            d = json.loads(pp.read_text(encoding='utf-8'))
            d['started_at'] = s_at
            d['finished_at'] = f_at
            pp.write_text(json.dumps(d), encoding='utf-8')
        done = self._merge(folder, parts_dir, shards=3, prefix=prefix, expected_sha=head)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        merged = json.loads((folder / 'dist' / 'test-results.json').read_text(encoding='utf-8'))
        self.assertEqual(merged['started_at'], '2027-01-01T10:00:00Z')
        self.assertEqual(merged['finished_at'], '2027-01-01T10:12:00Z')

        # Malformed non-empty timestamp is refused.
        p1 = parts_dir / f'{prefix}1' / 'test-results.json'
        d1 = json.loads(p1.read_text(encoding='utf-8'))
        d1['started_at'] = 'not-a-timestamp'
        p1.write_text(json.dumps(d1), encoding='utf-8')
        bad_ts = self._merge(folder, parts_dir, shards=3, prefix=prefix, expected_sha=head)
        self.assertNotEqual(bad_ts.returncode, 0)
        self.assertIn('invalid UTC started_at', bad_ts.stderr)

    def test_point_8_oversized_part_and_oversized_merged_output_refused_by_reader(self):
        """Point 8: both an oversized part and individually-valid parts exceeding 16 MiB merged are refused."""
        folder, head = self._make_kit()
        prefix = _host_prefix()
        parts_dir = self._run_all_parts(folder, shards=3, prefix=prefix)

        # (a) Individually valid parts (~6 MiB each) whose combined merged bytes exceed 16 MiB.
        for idx in range(1, 4):
            pp = parts_dir / f'{prefix}{idx}' / 'test-results.json'
            d = json.loads(pp.read_text(encoding='utf-8'))
            first_tid = next(iter(d['tests']))
            d['tests'][first_tid] = {'outcome': 'skipped', 'reason': 'z' * (6 << 20)}
            pp.write_text(json.dumps(d), encoding='utf-8')
        gh_out = folder.parent / 'github_output.txt'
        done_merged_big = self._merge(folder, parts_dir, shards=3, prefix=prefix, expected_sha=head, github_output=gh_out)
        self.assertNotEqual(done_merged_big.returncode, 0)
        self.assertIn('refused by run_evidence.read_results', done_merged_big.stderr)
        self.assertIn('larger than 16 MiB', done_merged_big.stderr)
        self.assertFalse((folder / 'dist' / 'test-results.json').exists())
        self.assertFalse(gh_out.exists())

        # (b) Single part exceeding 16 MiB (Example B).
        p1 = parts_dir / f'{prefix}1' / 'test-results.json'
        d1 = json.loads(p1.read_text(encoding='utf-8'))
        d1['tests'][next(iter(d1['tests']))] = {'outcome': 'skipped', 'reason': 'z' * (16 << 20)}
        p1.write_text(json.dumps(d1), encoding='utf-8')
        done_part_big = self._merge(folder, parts_dir, shards=3, prefix=prefix, expected_sha=head)
        self.assertNotEqual(done_part_big.returncode, 0)
        self.assertIn('16 MiB', done_part_big.stderr)
        self.assertFalse((folder / 'dist' / 'test-results.json').exists())

    def test_point_9_symlinks_and_unexpected_entries_are_refused(self):
        """Point 9: part files must be ordinary files with no symlinks or unexpected entries."""
        folder, head = self._make_kit()
        prefix = _host_prefix()
        parts_dir = self._run_all_parts(folder, shards=3, prefix=prefix)

        # (a) Unexpected unrelated file directly in parts_dir.
        stray = parts_dir / 'stray.txt'
        stray.write_text('surprise', encoding='utf-8')
        res_stray = self._merge(folder, parts_dir, shards=3, prefix=prefix, expected_sha=head)
        self.assertNotEqual(res_stray.returncode, 0)
        self.assertIn('unexpected entry in parts directory', res_stray.stderr)
        stray.unlink()

        # (b) Unexpected extra file inside part 1 directory.
        inner_stray = parts_dir / f'{prefix}1' / 'extra.json'
        inner_stray.write_text('{}', encoding='utf-8')
        res_inner = self._merge(folder, parts_dir, shards=3, prefix=prefix, expected_sha=head)
        self.assertNotEqual(res_inner.returncode, 0)
        self.assertIn('unexpected entry in part 1/3 directory', res_inner.stderr)
        inner_stray.unlink()

        # (c) Symlink replacing a part file (POSIX / symlink-capable host).
        p1_file = parts_dir / f'{prefix}1' / 'test-results.json'
        real_copy = folder.parent / 'real_part1.json'
        real_copy.write_bytes(p1_file.read_bytes())
        p1_file.unlink()
        try:
            p1_file.symlink_to(real_copy)
        except OSError:
            p1_file.write_bytes(real_copy.read_bytes())
        else:
            res_link = self._merge(folder, parts_dir, shards=3, prefix=prefix, expected_sha=head)
            self.assertNotEqual(res_link.returncode, 0)
            self.assertIn('symlink', res_link.stderr)
            p1_file.unlink()
            p1_file.write_bytes(real_copy.read_bytes())

        # (c2) Hard link replacing a part file (more than one name -> st_nlink > 1 from fstat) is refused.
        try:
            p1_file.unlink()
            os.link(real_copy, p1_file)
        except OSError as exc:
            print(
                f'Skipping live hard-link merge check: os.link unavailable on this filesystem ({exc}).',
                file=sys.stderr,
                flush=True,
            )
            if not p1_file.exists():
                p1_file.write_bytes(real_copy.read_bytes())
        else:
            try:
                nlink = os.stat(p1_file).st_nlink
                if nlink <= 1:
                    print(
                        f'Skipping live hard-link merge check: filesystem reports st_nlink={nlink} after os.link (no useful link count).',
                        file=sys.stderr,
                        flush=True,
                    )
                else:
                    res_hardlink = self._merge(folder, parts_dir, shards=3, prefix=prefix, expected_sha=head)
                    self.assertNotEqual(res_hardlink.returncode, 0)
                    self.assertIn(f'is a hard link ({nlink} links), not an ordinary file', res_hardlink.stderr)
                    self.assertFalse((folder / 'dist' / 'test-results.json').exists())
            finally:
                p1_file.unlink()
                p1_file.write_bytes(real_copy.read_bytes())

        # (c3) Link count is read from the OPENED descriptor (os.fstat), not by path (lstat),
        # and a system reporting st_nlink == 0 (no useful count) does not falsely reject an ordinary file.
        real_fstat = os.fstat

        def _fstat_with_nlink(nlink_val):
            def _wrapped(fd):
                orig = real_fstat(fd)
                return os.stat_result((
                    orig.st_mode, orig.st_ino, orig.st_dev, nlink_val,
                    orig.st_uid, orig.st_gid, orig.st_size, orig.st_atime, orig.st_mtime, orig.st_ctime,
                ))
            return _wrapped

        self.assertLessEqual(p1_file.lstat().st_nlink, 1)
        with mock.patch.object(run_ci.os, 'fstat', side_effect=_fstat_with_nlink(2)), \
                contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(run_ci.CompletenessError) as ctx:
                run_ci._read_part_result(p1_file, 'part 1/3', base_root=parts_dir.resolve())
        self.assertIn('is a hard link (2 links), not an ordinary file', str(ctx.exception))

        with mock.patch.object(run_ci.os, 'fstat', side_effect=_fstat_with_nlink(0)):
            doc_zero = run_ci._read_part_result(p1_file, 'part 1/3', base_root=parts_dir.resolve())
        self.assertEqual(doc_zero['kind'], 'test-results-v1')

        # (d) Extra numbered part artifact directory.
        extra_dir = parts_dir / f'{prefix}4'
        extra_dir.mkdir()
        shutil.copy(p1_file, extra_dir / 'test-results.json')
        done_extra = self._merge(folder, parts_dir, shards=3, prefix=prefix, expected_sha=head)
        self.assertNotEqual(done_extra.returncode, 0)
        self.assertIn('unexpected extra part artifact(s)', done_extra.stderr)
        shutil.rmtree(extra_dir)

        # (e) run_id mismatch.
        p2_path = parts_dir / f'{prefix}2' / 'test-results.json'
        p2_doc = json.loads(p2_path.read_text(encoding='utf-8'))
        p2_doc['run_id'] = 'ci:9999'
        p2_path.write_text(json.dumps(p2_doc), encoding='utf-8')
        done_run = self._merge(folder, parts_dir, shards=3, prefix=prefix, expected_sha=head, expected_run_id='ci:4711')
        self.assertNotEqual(done_run.returncode, 0)
        self.assertIn('run_id mismatch', done_run.stderr)

    def test_point_9_fresh_parts_folder_step_makes_unique_dir_and_fails_with_one_sentence(self):
        """Fresh parts folder step makes a unique dir in RUNNER_TEMP, never reuses/deletes, fails clearly."""
        jobs = _split_workflow_jobs(WORKFLOW.read_text(encoding='utf-8'))
        prep_step = _parse_job_block(jobs['unit'])['steps'][2]
        self.assertEqual(prep_step.get('id'), 'parts')
        argv = shlex.split(prep_step['run'])
        self.assertEqual(argv[0], 'python')
        argv[0] = sys.executable

        folder, head = self._make_kit()
        prefix = _host_prefix()
        src_parts = self._run_all_parts(folder, shards=3, prefix=prefix)

        runner_temp = folder.parent / 'runner_temp'
        runner_temp.mkdir()
        # Plant a non-removable 0555 leftover directory (review R9 reproduction).
        locked = runner_temp / 'unit-parts' / 'locked'
        locked.mkdir(parents=True)
        (locked / 'stray.txt').write_text('leftover', encoding='utf-8')
        if os.name == 'posix':
            locked.chmod(0o555)
            (runner_temp / 'unit-parts').chmod(0o555)
        try:
            gh_out1 = folder.parent / 'gh_out_1.txt'
            env1 = dict(os.environ, RUNNER_TEMP=str(runner_temp), GITHUB_OUTPUT=str(gh_out1))
            r1 = subprocess.run(argv, cwd=str(folder), env=env1, capture_output=True, text=True, timeout=30)
            self.assertEqual(r1.returncode, 0, r1.stdout + r1.stderr)
            out_lines1 = gh_out1.read_text(encoding='utf-8').splitlines()
            self.assertEqual(len(out_lines1), 1)
            self.assertTrue(out_lines1[0].startswith('dir='))
            dir1 = Path(out_lines1[0].split('=', 1)[1])
            self.assertTrue(dir1.is_dir())
            self.assertEqual(dir1.parent.resolve(), runner_temp.resolve())
            self.assertEqual(list(dir1.iterdir()), [])
            self.assertTrue((locked / 'stray.txt').exists(), 'old leftover must not be deleted or reused')

            # Copying fresh passing parts into the new unique dir merges green.
            for idx in range(1, 4):
                shutil.copytree(src_parts / f'{prefix}{idx}', dir1 / f'{prefix}{idx}')
            merged_ok = self._merge(folder, dir1, shards=3, prefix=prefix, expected_sha=head)
            self.assertEqual(merged_ok.returncode, 0, merged_ok.stdout + merged_ok.stderr)

            # A second invocation creates a brand-new distinct directory (no reuse).
            gh_out2 = folder.parent / 'gh_out_2.txt'
            env2 = dict(os.environ, RUNNER_TEMP=str(runner_temp), GITHUB_OUTPUT=str(gh_out2))
            r2 = subprocess.run(argv, cwd=str(folder), env=env2, capture_output=True, text=True, timeout=30)
            self.assertEqual(r2.returncode, 0, r2.stdout + r2.stderr)
            dir2 = Path(gh_out2.read_text(encoding='utf-8').strip().split('=', 1)[1])
            self.assertTrue(dir2.is_dir())
            self.assertNotEqual(dir2.resolve(), dir1.resolve())
        finally:
            if os.name == 'posix':
                (runner_temp / 'unit-parts').chmod(0o755)
                locked.chmod(0o755)

        # Uncreatable folder (missing RUNNER_TEMP, nonexistent path, and unwritable 0555 dir) -> red with one sentence.
        gh_out_bad = folder.parent / 'gh_out_bad.txt'
        missing_temp = folder.parent / 'does_not_exist_temp'
        bad_cases = [
            ('nonexistent RUNNER_TEMP', dict(os.environ, RUNNER_TEMP=str(missing_temp), GITHUB_OUTPUT=str(gh_out_bad))),
            ('empty RUNNER_TEMP', dict(os.environ, RUNNER_TEMP='', GITHUB_OUTPUT=str(gh_out_bad))),
            ('empty GITHUB_OUTPUT', dict(os.environ, RUNNER_TEMP=str(runner_temp), GITHUB_OUTPUT='')),
        ]
        if os.name == 'posix' and os.geteuid() != 0:
            ro_temp = folder.parent / 'readonly_temp'
            ro_temp.mkdir()
            ro_temp.chmod(0o555)
            bad_cases.append(('readonly RUNNER_TEMP', dict(os.environ, RUNNER_TEMP=str(ro_temp), GITHUB_OUTPUT=str(gh_out_bad))))
        else:
            ro_temp = None
        try:
            for label, bad_env in bad_cases:
                with self.subTest(case=label):
                    if gh_out_bad.exists():
                        gh_out_bad.unlink()
                    res = subprocess.run(argv, cwd=str(folder), env=bad_env, capture_output=True, text=True, timeout=30)
                    self.assertNotEqual(res.returncode, 0, label)
                    err_lines = [line for line in res.stderr.splitlines() if line.strip()]
                    self.assertEqual(len(err_lines), 1, f'expected one sentence for {label}, got {res.stderr!r}')
                    self.assertIn('Could not create fresh unit parts folder:', err_lines[0])
                    self.assertNotIn('Traceback', res.stderr)
                    self.assertFalse(gh_out_bad.exists())
        finally:
            if ro_temp is not None and ro_temp.exists():
                ro_temp.chmod(0o755)


EXPECTED_PREPARE_PARTS_RUN = (
    'python -X utf8 -c "import os, sys, tempfile; '
    "fail = lambda m: (print('::error::' + m, flush=True), print(m, file=sys.stderr, flush=True)); "
    "sys.excepthook = lambda t, e, tb: fail('Could not create fresh unit parts folder: ' + str(e) + '.'); "
    "root = os.environ.get('RUNNER_TEMP', ''); "
    "(root.strip() and chr(10) not in root and chr(13) not in root) or "
    "(fail('Could not create fresh unit parts folder: RUNNER_TEMP is unset or invalid.'), sys.exit(1)); "
    "out = os.environ.get('GITHUB_OUTPUT', ''); "
    "out.strip() or (fail('Could not create fresh unit parts folder: GITHUB_OUTPUT is unset or empty.'), sys.exit(1)); "
    "path = tempfile.mkdtemp(prefix='unit-parts-', dir=root); "
    "f = open(out, 'a', encoding='utf-8'); f.write('dir=' + path + chr(10)); f.close()\""
)
EXPECTED_UNIT_PART_RUN = (
    'python -X utf8 tests/run_ci.py '
    '--shard "${{ matrix.part }}" '
    '--shards "${{ matrix.os == \'windows-latest\' && 5 || 4 }}" '
    '--weights "${{ matrix.os == \'windows-latest\' && \'tests/unit_windows_shard_weights.json\' || \'tests/unit_shard_weights.json\' }}"'
)
EXPECTED_UNIT_MERGE_RUN = (
    'python -X utf8 tests/run_ci.py '
    '--merge-parts "${{ steps.parts.outputs.dir }}" '
    '--part-prefix "test-results-unit-${{ matrix.os }}-${{ matrix.python }}-part-" '
    '--shards "${{ matrix.os == \'windows-latest\' && 5 || 4 }}" '
    '--weights "${{ matrix.os == \'windows-latest\' && \'tests/unit_windows_shard_weights.json\' || \'tests/unit_shard_weights.json\' }}" '
    '--expected-os "${{ matrix.os }}" '
    '--expected-python "${{ matrix.python }}" '
    '--expected-sha "${{ github.sha }}" '
    '--expected-run-id "ci:${{ github.run_id }}"'
)
EXPECTED_UNIT_GATE_RUN = (
    'python -X utf8 -c "import sys; msg = \'unit-part did not succeed (result=${{ needs.unit-part.result }})\'; '
    "print('::error::' + msg); sys.exit(msg)\""
)


class WorkflowContractTests(unittest.TestCase):
    """Pin workflow triggers, permissions, action pins, whole unit-part/unit job blocks, and exact job counts."""

    def _assert_unit_jobs_exact(self, workflow_text):
        """Assert exact job-level keys/values and exact per-step keys/values for unit-part and unit."""
        jobs = _split_workflow_jobs(workflow_text)
        self.assertEqual(set(jobs), {'unit-part', 'unit', 'clock-shift', 'release', 'native'})

        # --- unit-part whole block (exact job keys/values + exact step keys/values) ---
        up = _parse_job_block(jobs['unit-part'])
        self.assertEqual(
            up['top'],
            {
                'strategy': None,
                'strategy.fail-fast': False,
                'runs-on': '${{ matrix.os }}',
                'steps': None,
            },
        )
        self.assertEqual(
            up['matrix'],
            {
                'os': ['ubuntu-latest', 'windows-latest'],
                'python': ['3.10', '3.13'],
                'part': [1, 2, 3, 4],
            },
        )
        self.assertEqual(
            up['include'],
            [
                {'os': 'windows-latest', 'python': '3.10', 'part': 5},
                {'os': 'windows-latest', 'python': '3.13', 'part': 5},
            ],
        )

        up_cells = _expand_matrix_cells(up)
        up_tuples = [(c['os'], c['python'], c['part']) for c in up_cells]
        expected_up = (
            [('ubuntu-latest', '3.10', p) for p in (1, 2, 3, 4)]
            + [('ubuntu-latest', '3.13', p) for p in (1, 2, 3, 4)]
            + [('windows-latest', '3.10', p) for p in (1, 2, 3, 4, 5)]
            + [('windows-latest', '3.13', p) for p in (1, 2, 3, 4, 5)]
        )
        self.assertEqual(len(up_tuples), len(set(up_tuples)), 'duplicate cell in unit-part matrix')
        self.assertEqual(set(up_tuples), set(expected_up), 'expanded unit-part matrix mismatch')

        expected_up_steps = [
            {
                'uses': 'actions/checkout@v7',
                'with': {'persist-credentials': False, 'fetch-depth': 0},
            },
            {
                'uses': 'actions/setup-python@v7',
                'with': {'python-version': '${{ matrix.python }}'},
            },
            {
                'name': "Run unit part ${{ matrix.part }} of ${{ matrix.os == 'windows-latest' && 5 || 4 }}",
                'run': EXPECTED_UNIT_PART_RUN,
            },
            {
                'uses': 'actions/upload-artifact@v6',
                'if': 'always()',
                'with': {
                    'name': 'test-results-unit-${{ matrix.os }}-${{ matrix.python }}-part-${{ matrix.part }}',
                    'path': 'dist/test-results.json',
                    'if-no-files-found': 'error',
                },
            },
        ]
        self.assertEqual(up['steps'], expected_up_steps)
        self.assertEqual(
            shlex.split(up['steps'][2]['run']),
            [
                'python', '-X', 'utf8', 'tests/run_ci.py',
                '--shard', '${{ matrix.part }}',
                '--shards', "${{ matrix.os == 'windows-latest' && 5 || 4 }}",
                '--weights',
                "${{ matrix.os == 'windows-latest' && 'tests/unit_windows_shard_weights.json' || 'tests/unit_shard_weights.json' }}",
            ],
        )

        # --- unit whole block (exact job keys/values + exact step keys/values) ---
        unit = _parse_job_block(jobs['unit'])
        self.assertEqual(
            unit['top'],
            {
                'needs': ['unit-part'],
                'if': '${{ !cancelled() }}',
                'strategy': None,
                'strategy.fail-fast': False,
                'runs-on': '${{ matrix.os }}',
                'steps': None,
            },
        )
        self.assertEqual(
            unit['matrix'],
            {
                'os': ['ubuntu-latest', 'windows-latest'],
                'python': ['3.10', '3.13'],
            },
        )
        self.assertEqual(unit['include'], [])

        # Point 3 (round 2): workflow comments explain why partial rerun reuse + needs.unit-part.result is right.
        comment_text = ' '.join(unit['comments'])
        self.assertIn('Re-run failed jobs', comment_text)
        self.assertIn('needs.unit-part.result', comment_text)

        unit_cells = [(c['os'], c['python']) for c in _expand_matrix_cells(unit)]
        self.assertEqual(
            set(unit_cells),
            {
                ('ubuntu-latest', '3.10'),
                ('ubuntu-latest', '3.13'),
                ('windows-latest', '3.10'),
                ('windows-latest', '3.13'),
            },
        )
        self.assertEqual(len(unit_cells), 4)

        expected_unit_steps = [
            {
                'uses': 'actions/checkout@v7',
                'with': {'persist-credentials': False, 'fetch-depth': 0},
            },
            {
                'uses': 'actions/setup-python@v7',
                'with': {'python-version': '${{ matrix.python }}'},
            },
            {
                'name': 'Prepare fresh parts folder',
                'id': 'parts',
                'run': EXPECTED_PREPARE_PARTS_RUN,
            },
            {
                'uses': 'actions/download-artifact@v6',
                'with': {
                    'pattern': 'test-results-unit-${{ matrix.os }}-${{ matrix.python }}-part-*',
                    'path': '${{ steps.parts.outputs.dir }}',
                },
            },
            {
                'name': 'Verify completeness and merge unit parts',
                'id': 'merge',
                'run': EXPECTED_UNIT_MERGE_RUN,
            },
            {
                'uses': 'actions/upload-artifact@v6',
                'if': "${{ always() && steps.merge.outputs.wrote_result == 'true' }}",
                'with': {
                    'name': 'test-results-${{ matrix.os }}-${{ matrix.python }}',
                    'path': 'dist/test-results.json',
                    'if-no-files-found': 'error',
                },
            },
            {
                'name': 'Require all unit parts to succeed',
                'if': "${{ !cancelled() && needs.unit-part.result != 'success' }}",
                'run': EXPECTED_UNIT_GATE_RUN,
            },
        ]
        self.assertEqual(unit['steps'], expected_unit_steps)
        self.assertEqual(
            shlex.split(unit['steps'][4]['run']),
            [
                'python', '-X', 'utf8', 'tests/run_ci.py',
                '--merge-parts', '${{ steps.parts.outputs.dir }}',
                '--part-prefix', 'test-results-unit-${{ matrix.os }}-${{ matrix.python }}-part-',
                '--shards', "${{ matrix.os == 'windows-latest' && 5 || 4 }}",
                '--weights',
                "${{ matrix.os == 'windows-latest' && 'tests/unit_windows_shard_weights.json' || 'tests/unit_shard_weights.json' }}",
                '--expected-os', '${{ matrix.os }}',
                '--expected-python', '${{ matrix.python }}',
                '--expected-sha', '${{ github.sha }}',
                '--expected-run-id', 'ci:${{ github.run_id }}',
            ],
        )

    def test_triggers_permissions_secrets_and_action_pins_unchanged(self):
        text = WORKFLOW.read_text(encoding='utf-8')
        header = text.split('\njobs:\n', 1)[0]
        self.assertIn("  push:\n    branches: [main]\n    tags: ['v*']\n  pull_request:\n  workflow_dispatch:\n", header)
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

    def test_unit_part_and_unit_job_blocks_whole_contract(self):
        """Exact job-level and per-step keys and values for both unit-part and unit."""
        self._assert_unit_jobs_exact(WORKFLOW.read_text(encoding='utf-8'))

    def _check_all_workflow_files_yaml(self):
        workflow_files = sorted(p for p in WORKFLOWS_DIR.iterdir() if p.is_file())
        self.assertIn(WORKFLOW, workflow_files)

        all_errors = []
        texts = {}
        for path in workflow_files:
            text = path.read_text(encoding='utf-8')
            texts[path] = text
            all_errors.extend(_validate_workflow_yaml_plain_values(text, path.name))
        self.assertEqual(all_errors, [], '\n'.join(all_errors))

        yaml_mod = _load_pyyaml()
        if yaml_mod is None:
            print(
                'PyYAML is not installed; skipping yaml.safe_load cross-check (stdlib plain-value check ran).',
                file=sys.stderr,
                flush=True,
            )
            return

        for path, text in texts.items():
            doc = yaml_mod.safe_load(text)
            self.assertIsInstance(doc, dict, f'{path.name} did not parse to a YAML mapping')
            if path == WORKFLOW:
                small_jobs = _split_workflow_jobs(text)
                for job_name in ('unit-part', 'unit'):
                    small_steps = _parse_job_block(small_jobs[job_name])['steps']
                    pyyaml_steps = doc['jobs'][job_name]['steps']
                    self.assertEqual(
                        pyyaml_steps,
                        small_steps,
                        f'{path.name} job {job_name!r} steps differ between PyYAML safe_load and small reader',
                    )

    def test_workflow_yaml_plain_values_and_optional_pyyaml_crosscheck(self):
        """Every file in .github/workflows/ passes plain-value YAML checks, plus PyYAML cross-check if present."""
        self._check_all_workflow_files_yaml()

    def test_plain_yaml_validator_rejects_ambiguous_values_and_runs_without_pyyaml(self):
        """Plain-value validator catches ': ', ' #', and YAML-reserved starts; still runs when PyYAML is absent."""
        bad_samples = (
            ('colon space', 'jobs:\n  u:\n    steps:\n      - run: python -c "f = lambda m: m"\n'),
            ('trailing colon', 'jobs:\n  u:\n    steps:\n      - name: broken:\n'),
            ('space hash', 'jobs:\n  u:\n    steps:\n      - id: parts # inline comment\n'),
            ('leading star', 'jobs:\n  u:\n    steps:\n      - name: *alias\n'),
            ('leading amp', 'jobs:\n  u:\n    steps:\n      - name: &anchor\n'),
            ('leading bang', 'jobs:\n  u:\n    steps:\n      - name: !tag\n'),
            ('leading at', 'jobs:\n  u:\n    steps:\n      - name: @reserved\n'),
            ('leading percent', 'jobs:\n  u:\n    steps:\n      - name: %directive\n'),
            ('leading brace', 'jobs:\n  u:\n    steps:\n      - name: {{ matrix.os }}\n'),
            ('unclosed bracket', 'jobs:\n  u:\n    steps:\n      - name: [unclosed\n'),
            ('unterminated quote', "jobs:\n  u:\n    steps:\n      - name: 'unterminated\n"),
            ('leading dash space', 'jobs:\n  u:\n    steps:\n      - name: - item\n'),
            ('leading question space', 'jobs:\n  u:\n    steps:\n      - name: ? key\n'),
            ('leading colon space', 'jobs:\n  u:\n    steps:\n      - name: : val\n'),
            ('bad block header', 'jobs:\n  u:\n    steps:\n      - run: |-bad\n'),
        )
        for label, sample in bad_samples:
            with self.subTest(bad=label):
                errs = _validate_workflow_yaml_plain_values(sample, f'{label}.yml')
                self.assertTrue(errs, f'expected plain-value error for {label!r}')

        good_sample = (
            'name: Demo\n'
            'on:\n'
            '  push:\n'
            "    tags: ['v*']\n"
            'jobs:\n'
            '  u:\n'
            '    runs-on: ${{ matrix.os }}\n'
            '    steps:\n'
            '      - name: Block run\n'
            '        run: |-\n'
            '          python -c "f = lambda m: m # safe inside block"\n'
            "      - name: 'Quoted: safe # too'\n"
            '        run: "echo *safe: ok # fine"\n'
        )
        self.assertEqual(_validate_workflow_yaml_plain_values(good_sample, 'good.yml'), [])

        buf = io.StringIO()
        with mock.patch(f'{__name__}._load_pyyaml', return_value=None), contextlib.redirect_stderr(buf):
            self._check_all_workflow_files_yaml()
        self.assertIn('PyYAML is not installed', buf.getvalue())

    def test_workflow_contract_rejects_extra_step_and_job_keys(self):
        """Adding if/continue-on-error/timeout-minutes/env/shell/working-directory to any step or job fails."""
        base = WORKFLOW.read_text(encoding='utf-8')
        # Planted faults from review + all required step-level keys on every step of both jobs.
        step_extras = (
            ("if: false", "        if: false\n"),
            ("continue-on-error: true", "        continue-on-error: true\n"),
            ("timeout-minutes: 5", "        timeout-minutes: 5\n"),
            ("env block", "        env:\n          EXTRA: '1'\n"),
            ("shell: bash", "        shell: bash\n"),
            ("working-directory: sub", "        working-directory: sub\n"),
        )
        jobs_blocks = _split_workflow_jobs(base)
        for job_name in ('unit-part', 'unit'):
            block = jobs_blocks[job_name]
            step_lines = [line for line in block.splitlines(keepends=True) if line.startswith('      - ')]
            self.assertTrue(step_lines, job_name)
            for idx, step_header in enumerate(step_lines):
                for extra_label, extra in step_extras:
                    # Insert right after the idx-th step header in this job block.
                    pos = -1
                    search_from = 0
                    for seen_idx, candidate in enumerate(step_lines):
                        found = block.index(candidate, search_from)
                        search_from = found + len(candidate)
                        if seen_idx == idx:
                            pos = found
                            break
                    mutated_block = block[:pos + len(step_header)] + extra + block[pos + len(step_header):]
                    mutated = base.replace(block, mutated_block, 1)
                    self.assertNotEqual(mutated, base)
                    with self.subTest(job=job_name, step_index=idx, extra=extra_label):
                        with self.assertRaises((AssertionError, ValueError)):
                            self._assert_unit_jobs_exact(mutated)

        # Job-level extra keys on both unit-part and unit.
        job_anchors = (
            ("unit-part job", "  unit-part:\n"),
            ("unit job", "  unit:\n"),
        )
        job_extras = (
            ("if: false", "    if: false\n"),
            ("continue-on-error: true", "    continue-on-error: true\n"),
            ("timeout-minutes: 5", "    timeout-minutes: 5\n"),
            ("env block", "    env:\n      EXTRA: '1'\n"),
            ("shell: bash", "    shell: bash\n"),
            ("working-directory: sub", "    working-directory: sub\n"),
            ("defaults block", "    defaults:\n      run:\n        shell: bash\n"),
        )
        for job_label, anchor in job_anchors:
            self.assertIn(anchor, base, job_label)
            for extra_label, extra in job_extras:
                mutated = base.replace(anchor, anchor + extra, 1)
                self.assertNotEqual(mutated, base)
                with self.subTest(target=job_label, extra=extra_label):
                    with self.assertRaises((AssertionError, ValueError)):
                        self._assert_unit_jobs_exact(mutated)

    def test_total_ci_job_count_stays_within_ci_jobs_max(self):
        """Point 11: 31 CI jobs (18 unit-part + 4 unit + 8 native + 1 clock-shift) + 1 release = 32 in all."""
        jobs = _split_workflow_jobs(WORKFLOW.read_text(encoding='utf-8'))
        self.assertEqual(set(jobs), {'unit-part', 'unit', 'clock-shift', 'release', 'native'})
        counts = {name: len(_expand_matrix_cells(_parse_job_block(block))) for name, block in jobs.items()}
        self.assertEqual(
            counts,
            {'unit-part': 18, 'unit': 4, 'native': 8, 'clock-shift': 1, 'release': 1},
        )
        ci_jobs = counts['unit-part'] + counts['unit'] + counts['native'] + counts['clock-shift']
        all_jobs_including_release = ci_jobs + counts['release']
        self.assertEqual(ci_jobs, 31, f'expected 31 CI jobs without release, got {ci_jobs}')
        self.assertEqual(
            all_jobs_including_release,
            32,
            f'expected 32 jobs in all including release (31 CI + 1 release), got {all_jobs_including_release}',
        )
        self.assertLessEqual(
            all_jobs_including_release,
            review_workflow.CI_JOBS_MAX,
            f'32 jobs including release must stay within CI_JOBS_MAX ({review_workflow.CI_JOBS_MAX})',
        )


if __name__ == '__main__':
    unittest.main()
