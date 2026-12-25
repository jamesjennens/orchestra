"""Generate checked-in per-module native CI shard weights from GitHub Actions shard logs.

Reads raw timestamped native shard logs (e.g. ``run48708811012-native1..8.log`` and
``run48721739872-native1..8.log``) and writes ``tests/native_shard_weights.json``.

Timing derivation:
  In GitHub Actions logs, ``unittest.TextTestRunner(verbosity=2)`` writes
  ``test_name (module.Class) ... `` before running a test and ``ok\\n`` (or
  ``skipped '...'\\n``) when it finishes, so each single-line test record carries the
  test's completion timestamp. To capture ``setUpClass`` and single-test module cost
  without counting test-discovery time or double-counting intervening modules when an
  imported class splits a module across two blocks:
  - Each shard's suite start is anchored at ``final_test_end_ts - ran_seconds`` using
    ``Ran N tests in X.XXXs`` (falling back to the first test line timestamp if absent).
  - Consecutive test events for the same module form a contiguous block whose duration
    is ``block_last_end_ts - prev_block_end_ts``, summed per module within a run.
  - Across multiple CI runs, each module's weight is the maximum observed duration
    across runs, rounded to the nearest integer second with a floor of 1 second
    (``max(1, round(max_seconds))``) so fast modules remain positively weighted and
    distribute evenly across shards.

Usage:
  python3 tests/generate_shard_weights.py /path/to/ci-logs --write
"""
import argparse
import collections
import datetime
import json
import re
import sys
from pathlib import Path

DEFAULT_OUTPUT = Path(__file__).resolve().with_name('native_shard_weights.json')

_TS_LINE_RE = re.compile(
    r'^\ufeff?(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.(\d+))?(?:Z|\+00:00) (.*)$'
)
_TEST_START_RE = re.compile(
    r'^([A-Za-z_][A-Za-z0-9_]*) \((test_[A-Za-z0-9_]+(?:\.[A-Za-z0-9_]+)+)\)(.*)$'
)
_TEST_DONE_RE = re.compile(
    r'(?:^|\s)(?:ok|skipped .*|FAIL|ERROR|expected failure|unexpected success)$'
)
_RAN_LINE_RE = re.compile(r'^Ran \d+ tests? in ([0-9]+(?:\.[0-9]+)?)s$')
_RUN_ID_RE = re.compile(r'run(\d+)')


def parse_timestamp(date_part, frac_part):
    """Parse an ISO-8601 UTC timestamp with arbitrary fractional digits to POSIX seconds."""
    frac = ((frac_part or '') + '000000')[:6]
    dt = datetime.datetime.fromisoformat(f'{date_part}.{frac}+00:00')
    return dt.timestamp()


def extract_run_id(path):
    """Extract a CI run identifier from ``path``'s filename, or return 'unknown'."""
    match = _RUN_ID_RE.search(Path(path).name)
    return match.group(1) if match else 'unknown'


def parse_shard_log(log_path):
    """Return ``{module_name: elapsed_seconds}`` for one timestamped native shard log."""
    lines = Path(log_path).read_text(encoding='utf-8', errors='replace').splitlines()
    parsed = []
    ran_seconds = None
    for raw in lines:
        match = _TS_LINE_RE.match(raw)
        if not match:
            parsed.append((None, raw))
            continue
        ts = parse_timestamp(match.group(1), match.group(2))
        body = match.group(3)
        parsed.append((ts, body))
        ran_match = _RAN_LINE_RE.match(body)
        if ran_match:
            ran_seconds = float(ran_match.group(1))

    starts = []
    for idx, (ts, body) in enumerate(parsed):
        if ts is None:
            continue
        test_match = _TEST_START_RE.match(body)
        if test_match:
            mod_name = test_match.group(2).split('.')[0]
            starts.append((idx, ts, mod_name, test_match.group(3)))

    if not starts:
        return {}

    events = []
    for pos, (idx, start_ts, mod_name, rest) in enumerate(starts):
        end_ts = start_ts
        if not rest or not _TEST_DONE_RE.search(rest):
            limit = starts[pos + 1][0] if pos + 1 < len(starts) else len(parsed)
            for j in range(idx + 1, limit):
                j_ts, j_body = parsed[j]
                if j_ts is None:
                    continue
                if j_body.startswith('----------------------------------------------------------------------') or _RAN_LINE_RE.match(j_body):
                    break
                if j_body.strip() == 'ok' or _TEST_DONE_RE.search(j_body):
                    end_ts = j_ts
        events.append((mod_name, start_ts, end_ts))

    blocks = []
    for mod_name, start_ts, end_ts in events:
        if not blocks or blocks[-1][0] != mod_name:
            blocks.append([mod_name, start_ts, end_ts])
        else:
            blocks[-1][2] = max(blocks[-1][2], end_ts)

    if ran_seconds is not None:
        suite_start = min(blocks[0][1], blocks[-1][2] - ran_seconds)
    else:
        suite_start = blocks[0][1]

    totals = collections.defaultdict(float)
    prev_end = suite_start
    for mod_name, _first_ts, last_ts in blocks:
        elapsed = max(0.0, last_ts - prev_end)
        totals[mod_name] += elapsed
        prev_end = max(prev_end, last_ts)
    return dict(totals)


def collect_log_paths(inputs):
    """Expand file and directory paths into a sorted list of ``.log`` files."""
    paths = []
    for raw in inputs:
        path = Path(raw)
        if path.is_dir():
            paths.extend(sorted(p for p in path.iterdir() if p.is_file() and p.suffix == '.log'))
        elif path.is_file():
            paths.append(path)
        else:
            raise FileNotFoundError(f'log path not found: {path}')
    return sorted(dict.fromkeys(p.resolve() for p in paths))


def measure_runs(log_paths):
    """Group logs by CI run ID and return ``{run_id: {module_name: seconds}}``."""
    by_run = collections.defaultdict(lambda: collections.defaultdict(float))
    for path in log_paths:
        run_id = extract_run_id(path)
        for mod_name, seconds in parse_shard_log(path).items():
            by_run[run_id][mod_name] += seconds
    return {run_id: dict(mods) for run_id, mods in sorted(by_run.items())}


def build_weight_table(log_paths, *, source_runs=None):
    """Build the serializable weight table payload from raw CI shard logs."""
    runs = measure_runs(log_paths)
    if not runs:
        raise ValueError('no test timings found in supplied log files')
    all_modules = sorted({mod for per_run in runs.values() for mod in per_run})
    weights = {}
    for mod_name in all_modules:
        peak_seconds = max(per_run.get(mod_name, 0.0) for per_run in runs.values())
        weights[mod_name] = max(1, int(round(peak_seconds)))
    run_ids = list(source_runs) if source_runs is not None else sorted(runs)
    return {
        'source_runs': run_ids,
        'unit': 'seconds',
        'timing_method': 'contiguous_module_elapsed_from_suite_start',
        'aggregation': 'max_across_runs_rounded_min_1',
        'generator': 'tests/generate_shard_weights.py',
        'weights': weights,
    }


def format_weight_table(payload):
    """Serialize ``payload`` deterministically with trailing newline."""
    return json.dumps(payload, indent=2) + '\n'


def main(argv=None):
    parser = argparse.ArgumentParser(
        description='Generate tests/native_shard_weights.json from raw native CI shard logs.'
    )
    parser.add_argument(
        'inputs',
        nargs='+',
        help='Paths to native CI .log files or directories containing .log files.',
    )
    parser.add_argument(
        '-o', '--output',
        metavar='PATH',
        help='Write the weight table JSON to PATH (default: stdout unless --write is set).',
    )
    parser.add_argument(
        '--write',
        action='store_true',
        help=f'Write directly to {DEFAULT_OUTPUT}.',
    )
    args = parser.parse_args(argv)

    log_paths = collect_log_paths(args.inputs)
    payload = build_weight_table(log_paths)
    rendered = format_weight_table(payload)

    dest = Path(args.output) if args.output else (DEFAULT_OUTPUT if args.write else None)
    if dest is not None:
        dest.write_text(rendered, encoding='utf-8')
        print(
            f'Wrote {len(payload["weights"])} module weights '
            f'(runs={",".join(payload["source_runs"])}) to {dest}',
            file=sys.stderr,
        )
    else:
        sys.stdout.write(rendered)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
