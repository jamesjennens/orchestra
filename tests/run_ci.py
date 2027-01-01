"""Run the portable or sharded native CI suite and surface failures as CI annotations.

Native sharding co-locates module groups that share any test ID onto the same shard
(preserving discovery multiplicity while keeping shard test-ID sets pairwise disjoint)
and assigns weights from the checked-in measured per-module seconds table in
``tests/native_shard_weights.json`` (falling back to the table median for any module
absent from the table, never from per-module test counts or discovered test methods),
so the shard assignment is identical across runs and changes only when the module set
or weight table changes. In ``--native`` mode, any skip classified as real-bd or not
matched by an active anchored rule on the explicit platform/optional-fixture allow-list
fails loudly.

Every run also writes ``dist/test-results.json``, the per-test result file an approval can name
(kittrial-2lqz): how each test ended, on which commit, and whether the checkout was clean. The rules
that file follows are in ``tools/junit_results.py``. A native shard writes the same file for the tests
of that shard alone. An older file is removed before anything else happens, so a run that is refused,
crashes or is killed leaves none, and a run that cannot write its file does not end with 0.
``--result-file`` names another place for it: a test that starts this program must not write here.
"""
import argparse
import collections
import datetime
import errno
import hashlib
import json
import os
import platform
import re
import shutil
import socket
import stat
import statistics
import subprocess
import sys
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from tools import junit_results  # noqa: E402

RESULT = ROOT / 'dist' / 'test-results.json'

#: Modules prioritized first within their assigned native shard so regressions surface early.
PRIORITY_MODULES = ('test_coordinator_rules_endpoint',)

#: Checked-in per-module measured native CI runtime table (rounded seconds).
SHARD_WEIGHTS_PATH = Path(__file__).resolve().with_name('native_shard_weights.json')

#: Checked-in per-module portable unit CI runtime tables (rounded seconds).
UNIT_SHARD_WEIGHTS_PATH = Path(__file__).resolve().with_name('unit_shard_weights.json')
UNIT_WINDOWS_SHARD_WEIGHTS_PATH = Path(__file__).resolve().with_name('unit_windows_shard_weights.json')

#: Closed schema key sets for ``test-results-v1`` validation (matches ``run_evidence.py``).
_RESULT_REQUIRED_KEYS = ('schema_version', 'kind', 'run_id', 'tested_sha', 'tree_clean', 'tests', 'modules')
_RESULT_OPTIONAL_KEYS = ('platform', 'python', 'started_at', 'finished_at')

_OS_ALIAS_MAP = {
    'ubuntu-latest': 'linux',
    'linux': 'linux',
    'windows-latest': 'windows',
    'windows': 'windows',
    'win32': 'windows',
    'macos-latest': 'darwin',
    'darwin': 'darwin',
    'macos': 'darwin',
}
_PYTHON_VERSION_RE = re.compile(r'^(\d+)\.(\d+)(?:\.\d+(?:(?:a|b|rc)\d+)?)?$')
_PART_PREFIX_TARGET_RE = re.compile(r'^test-results-unit-([a-z0-9-]+)-(\d+\.\d+)-part-$')
_UTC_STAMP_RE = re.compile(r'^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$')
_UNIT_WEIGHT_FILES_HINT = 'tests/unit_shard_weights.json and tests/unit_windows_shard_weights.json'

#: Cross-platform errno values representing "address not available" on bind().
_ADDR_NOT_AVAIL_ERRNOS = frozenset(
    code
    for code in (getattr(errno, 'EADDRNOTAVAIL', None), getattr(errno, 'WSAEADDRNOTAVAIL', None))
    if code is not None
)

#: Skip reasons that require an additional optional fixture beyond ORCHESTRA_BD_BIN.
_OPTIONAL_EXTRA_FIXTURE_MARKERS = (
    'ORCHESTRA_MEMBERSHIP_TEST_ROOT',
    'ORCHESTRA_LANES_RELEASED_KIT',
    'ORCHESTRA_ATTENTION_SCALE',
    'ORCHESTRA_ATTENTION_R4_SCALE',
    'ORCHESTRA_ATTENTION_COMPARE_KIT',
    'ORCHESTRA_BASELINE_PREVIOUS_KIT',
)

#: Explicit named allow-list of intentional platform skips permitted in native Linux CI.
#: Each entry is ``(rule_name, exact_reason_or_compiled_regex)``. Any skip not matched here
#: or in ``NATIVE_OPTIONAL_FIXTURE_SKIP_ALLOWLIST`` fails the native CI run loudly.
NATIVE_PLATFORM_SKIP_ALLOWLIST = (
    ('windows-cmd-wrapper', 'Windows CMD wrapper'),
    ('windows-real-interpreter-wrapper', 'Windows real-interpreter wrapper'),
    ('windows-case-insensitive-fs', 'Windows case-insensitive filesystem'),
    ('windows-short-path', 'Windows short-path test'),
    ('windows-replace-sharing-violation', 'a sharing violation on os.replace happens on Windows only'),
    ('windows-port-refusal', 'the Windows refusal of a port held for one program alone'),
    (
        'windows-directory-junctions',
        'directory junctions are Windows-only (POSIX is covered by the symlink case)',
    ),
    (
        'windows-strict-web-records-counterpart',
        'POSIX runs NativeWebRecordsTests against real endpoint.py and real bd',
    ),
    ('windows-powershell-watch', 'PowerShell watch executes on Windows CI'),
    ('windows-powershell-rewrite', 'PowerShell rewrite executes on Windows CI'),
    ('windows-powershell-real-command', 'the PowerShell command is run where PowerShell is the real one'),
    ('windows-powershell-with-node', 'runs where node and Windows PowerShell are installed'),
    ('windows-powershell-installed', 'runs where Windows PowerShell is installed'),
    (
        'windows-powershell-wake',
        'wake.ps1 is the Windows waker; this host has no Windows/PowerShell '
        '(the coordinator ran it by hand on Windows 11 PowerShell 5.1)',
    ),
    (
        'windows-powershell-parse',
        'PowerShell is not installed on this host, so tools/wake/wake.ps1 was not parsed',
    ),
    ('linux-ipv6-loopback-unavailable', 'no IPv6 loopback here'),
    ('linux-ipv6-loopback-vscode', 'IPv6 loopback is not available here'),
    ('linux-second-loopback-unavailable', 'a second loopback address (127.0.0.2) cannot be bound here'),
    ('linux-systemd-analyze-unavailable', 'systemd-analyze cannot verify here'),
    ('linux-tmux-not-installed', 'tmux is not installed'),
    (
        'linux-kernel-timer-unavailable',
        re.compile(r'^SKIP: (?:timer_create was refused \(errno \d+\)|no kernel timer here \([^()\r\n]+\))$'),
    ),
    (
        'linux-kernel-timer-stress-unexercised',
        re.compile(
            r"^the guard was not exercised on both sides here: "
            r"\{'trials': \d+, 'raised': \d+, 'previous': \d+, 'ignored': \d+\}$"
        ),
    ),
)

#: Explicit named allow-list of optional-fixture / opt-in skips permitted in native Linux CI.
#: Each entry is ``(rule_name, exact_reason_or_compiled_regex)``.
NATIVE_OPTIONAL_FIXTURE_SKIP_ALLOWLIST = (
    (
        'opt-in-membership-test-root',
        'disposable real bd runtime not configured (ORCHESTRA_MEMBERSHIP_TEST_ROOT)',
    ),
    (
        'opt-in-lanes-released-kit',
        'released checkout not configured (ORCHESTRA_LANES_RELEASED_KIT)',
    ),
    (
        'opt-in-attention-compare-kit',
        'set ORCHESTRA_ATTENTION_COMPARE_KIT to an isolated prior source checkout',
    ),
    (
        'opt-in-attention-scale',
        'set ORCHESTRA_ATTENTION_SCALE=1 for the large native fixture',
    ),
    (
        'opt-in-attention-scale-282',
        'set ORCHESTRA_ATTENTION_SCALE=1 for the282-task native activity fixture',
    ),
    (
        'opt-in-attention-r4-scale',
        'set ORCHESTRA_ATTENTION_R4_SCALE for review-heavy native paging',
    ),
    (
        'opt-in-baseline-previous-kit',
        'ORCHESTRA_BASELINE_PREVIOUS_KIT is required for both actual backup compatibility directions',
    ),
    (
        'opt-in-pointer-previous-kit-writer',
        'ORCHESTRA_POINTER_PREVIOUS_KIT not supplied; old writer compatibility not exercised',
    ),
    (
        'opt-in-pointer-previous-kit-release',
        'ORCHESTRA_POINTER_PREVIOUS_KIT not supplied; the previous release is not exercised',
    ),
    (
        'opt-in-previous-kit-owner',
        'ORCHESTRA_PREVIOUS_KIT is not supplied; previous-reader/writer/restore compatibility was not exercised',
    ),
    (
        'opt-in-credential-previous-kit',
        'set ORCHESTRA_CREDENTIAL_PREVIOUS_KIT to the owned actual released reader',
    ),
    (
        'opt-in-credential-previous-kit-native',
        'No explicit actual released kit; native old-reader proof not run',
    ),
    (
        'opt-in-beca-previous-kit',
        'Released beca kit not configured; old-reader/restore proof is unverified',
    ),
    (
        'opt-in-mark-reader-previous-checkout',
        'no explicit previous checkout for mark-reader boundary',
    ),
    (
        'opt-in-guidance-previous-kit',
        'no explicit released previous kit for guidance backup/restore boundary',
    ),
    (
        'opt-in-headless-chromium',
        'no headless chromium found (set ORCHESTRA_WEB_TEST_BROWSER)',
    ),
    (
        'opt-in-platform-credential-store-smoke',
        'platform credential-store smoke not requested; set ORCHESTRA_CREDENTIAL_SMOKE=1 '
        'to store, retrieve and delete a clearly-labelled TEST credential in the real linux store',
    ),
    (
        'opt-in-private-refdata-snapshot',
        'the private refdata rc7 file is read only from its snapshot path',
    ),
    (
        'dedup-bd-label-aliases-covered',
        'covered by tests/test_bd_label_aliases.py',
    ),
)

#: Combined explicit allow-list checked for every skip in ``--native`` mode.
NATIVE_SKIP_ALLOWLIST = NATIVE_PLATFORM_SKIP_ALLOWLIST + NATIVE_OPTIONAL_FIXTURE_SKIP_ALLOWLIST

#: Skips allowed for one test each: its exact id and the exact reason it gives. They need an outside
#: checkout, a bundle or an old git, none of which CI has. The same reason from another test is not allowed.
NATIVE_TEST_SKIP_ALLOWLIST = {
    'test_interview_links_step4.OlderKitInterviewTests.test_older_kit_preserves_interview_links_and_ignores_interviews_folder':
        'set ORCHESTRA_INTERVIEWS_PREVIOUS_KIT to an isolated pre-interviews checkout',
    'test_jjbp_interface_drafts.JJBPInterfaceDrafts.test_prior_restore_requires_removing_only_staging_entries_from_a_backup_copy':
        'set ORCHESTRA_670_BASE_KIT to the exact 986aa976 checkout',
    'test_jjbp_interface_drafts.JJBPInterfaceDrafts.test_unchanged_v1_draft_reads_on_the_prior_kit':
        'set ORCHESTRA_670_BASE_KIT to the exact 986aa976 checkout',
    'test_office_orc_sh.DrillBoundQ2yk.test_term_between_the_start_and_a_pid_that_the_kernel_gave_again':
        'no pid namespace of its own can be made here',
    'test_stack_trial.FixtureTrials.test_c2_acceptance_replays_the_1207_stack':
        'set STACK1207_BUNDLE to stack1207-evidence.bundle (the coordinator runs this on git >= 2.38)',
    'test_stack_trial.VersionGate.test_real_old_git_is_refused':
        'needs an installed git older than 2.38 (goomba and koopa have 2.34.1)',
}

#: Case-insensitive patterns matching skips caused by missing/broken real bd or dolt.
_REAL_BD_SKIP_PATTERNS = (
    re.compile(r'\borchestra_bd_bin\b', re.IGNORECASE),
    re.compile(r'\bno\s+real\s+bd\b', re.IGNORECASE),
    re.compile(r'\bno\s+pinned\s+native\s+bd\b', re.IGNORECASE),
    re.compile(r'\bmissing\s+(?:real\s+)?bd\b', re.IGNORECASE),
    re.compile(r'\bbd\s+is\s+not\s+installed\b', re.IGNORECASE),
    re.compile(r'\bno\s+dolt\s+binary\s+beside\s+bd\b', re.IGNORECASE),
    re.compile(r'\bscratch\s+dolt\s+server\s+(?:did\s+not\s+become\s+ready|has\s+no\s+root\s+account)\b', re.IGNORECASE),
    re.compile(r'\bbd\s+(?:server-mode\s+)?init\s+(?:of\s+a\s+second\s+project\s+)?failed\b', re.IGNORECASE),
)

_DOWNLOAD_ERROR_MARKERS = (
    'URLError',
    'HTTPError',
    'urlopen',
    'HTTP Error',
    'ConnectionRefusedError',
    'ConnectionResetError',
    'RemoteDisconnected',
    'TimeoutError',
    'gaierror',
    'timed out',
    'Name or service not known',
    'Temporary failure in name resolution',
)


class NativePrerequisiteError(RuntimeError):
    """Raised when a native CI prerequisite, shard, or coverage check fails."""


class CompletenessError(RuntimeError):
    """Raised when merging split unit part results fails a completeness check."""


def _emit_ci_error(message):
    if os.environ.get('GITHUB_ACTIONS') == 'true':
        escaped = message.replace('%', '%25').replace('\r', '%0D').replace('\n', '%0A')
        print('::error::' + escaped, flush=True)


def _fail_prerequisite(message):
    line = 'NATIVE PREREQUISITE FAILED: ' + message
    print(line, file=sys.stderr, flush=True)
    _emit_ci_error(line)
    raise NativePrerequisiteError(line)


def _fail_completeness(message):
    line = 'COMPLETENESS FAILED: ' + message
    print(line, file=sys.stderr, flush=True)
    _emit_ci_error(line)
    raise CompletenessError(line)


def detect_node_version():
    """Return 'node=<version>' from ``node --version``, or 'node absent' when node is unavailable."""
    node = shutil.which('node')
    if not node:
        return 'node absent'
    try:
        proc = subprocess.run(
            [node, '--version'],
            capture_output=True,
            text=True,
            encoding='utf-8',
            errors='replace',
            timeout=10,
        )
    except FileNotFoundError:
        return 'node absent'
    except (OSError, subprocess.SubprocessError):
        return 'node=error'
    if proc.returncode != 0:
        return f'node=error(exit={proc.returncode})'
    lines = [line.strip() for line in (proc.stdout or '').splitlines() if line.strip()]
    if not lines:
        return 'node=unknown'
    return f'node={lines[0]}'


def is_real_bd_skip(reason):
    """Return True if a unittest skip reason indicates missing or unusable real bd/dolt."""
    text = str(reason or '')
    if any(marker in text for marker in _OPTIONAL_EXTRA_FIXTURE_MARKERS):
        return False
    return any(pattern.search(text) for pattern in _REAL_BD_SKIP_PATTERNS)


def classify_native_skip(reason, *, test=None, allow_second_loopback=True, allow_missing_browser=True):
    """Return the allow-list rule name if ``reason`` matches an active native CI rule, else None.

    ``test`` is the id of the test that skipped; without it only the rules for every test count."""
    text = str(reason or '')
    if not text or '\n' in text or '\r' in text:
        return None
    for rule_name, matcher in NATIVE_SKIP_ALLOWLIST:
        if rule_name == 'linux-second-loopback-unavailable' and not allow_second_loopback:
            continue
        if rule_name == 'opt-in-headless-chromium' and not allow_missing_browser:
            continue
        if isinstance(matcher, str):
            if text == matcher:
                return rule_name
        elif matcher.fullmatch(text):
            return rule_name
    if NATIVE_TEST_SKIP_ALLOWLIST.get(test) == text:
        return 'exact-test-id'
    return None


def is_allowed_native_skip(reason, *, test=None, allow_second_loopback=True, allow_missing_browser=True):
    """Return True only when ``reason`` is not a real-bd skip and matches an active allow-list rule."""
    if is_real_bd_skip(reason):
        return False
    return (
        classify_native_skip(
            reason,
            test=test,
            allow_second_loopback=allow_second_loopback,
            allow_missing_browser=allow_missing_browser,
        )
        is not None
    )


def verify_native_browser_env(env=None):
    """In native mode, a set ORCHESTRA_WEB_TEST_BROWSER must name an executable file."""
    environ = os.environ if env is None else env
    if 'ORCHESTRA_WEB_TEST_BROWSER' not in environ:
        return None
    browser = environ['ORCHESTRA_WEB_TEST_BROWSER']
    if not browser or not os.path.isfile(browser):
        _fail_prerequisite(
            f'invalid ORCHESTRA_WEB_TEST_BROWSER (must name an existing executable file, got {browser!r})'
        )
    if os.name == 'posix' and not os.access(browser, os.X_OK):
        _fail_prerequisite(
            f'invalid ORCHESTRA_WEB_TEST_BROWSER (not executable: {browser!r})'
        )
    return Path(browser).resolve()


def verify_native_second_loopback(socket_factory=None):
    """Preflight socket creation and bind on 127.0.0.2 for native CI.

    Returns True if 127.0.0.2 can be bound, or False if bind raises address-not-available
    (EADDRNOTAVAIL / WSAEADDRNOTAVAIL), which alone keeps ``linux-second-loopback-unavailable``
    enabled. Any socket creation failure or permission/other bind fault fails the run loudly.
    """
    factory = socket.socket if socket_factory is None else socket_factory
    try:
        sock = factory(socket.AF_INET, socket.SOCK_STREAM)
    except OSError as exc:
        _fail_prerequisite(
            f'second-loopback preflight socket creation failed ({exc.__class__.__name__}: {exc})'
        )
    try:
        sock.bind(('127.0.0.2', 0))
        return True
    except OSError as exc:
        if exc.errno in _ADDR_NOT_AVAIL_ERRNOS:
            return False
        _fail_prerequisite(
            f'second-loopback preflight bind on 127.0.0.2 failed ({exc.__class__.__name__}: {exc})'
        )
    finally:
        sock.close()


def verify_native_binaries(bd_path, *, require_receipts=False):
    """Verify both bd and its sibling dolt exist and (on POSIX) are executable.

    Returns ``(resolved_bd_path, resolved_dolt_path)`` or raises ``NativePrerequisiteError``.
    """
    if not bd_path:
        _fail_prerequisite('missing ORCHESTRA_BD_BIN (no pinned bd executable configured)')
    bd = Path(bd_path).expanduser().resolve()
    dolt = bd.with_name('dolt')
    for name, path in (('bd', bd), ('dolt', dolt)):
        if not path.is_file():
            _fail_prerequisite(f'missing executable {name} ({path})')
        if os.name == 'posix' and not os.access(path, os.X_OK):
            _fail_prerequisite(f'non-executable {name} ({path})')
        if require_receipts:
            receipt = path.with_name(name + '.receipt.json')
            if not receipt.is_file():
                _fail_prerequisite(f'missing verification receipt for {name} ({receipt})')
    return bd, dolt


def _classify_bootstrap_failure(bootstrap_root, combined_output):
    lower = combined_output.lower()
    if 'bd: archive checksum mismatch' in lower:
        return 'bd', 'checksum mismatch'
    if 'dolt: archive checksum mismatch' in lower:
        return 'dolt', 'checksum mismatch'
    if 'checksum mismatch' in lower:
        target = 'bd' if not (bootstrap_root / 'bin' / 'bd').is_file() else 'dolt'
        return target, 'checksum mismatch'
    if not (bootstrap_root / 'bin' / 'bd').is_file():
        target = 'bd'
    elif not (bootstrap_root / 'bin' / 'dolt').is_file():
        target = 'dolt'
    else:
        target = 'bd/dolt'
    if any(marker in combined_output for marker in _DOWNLOAD_ERROR_MARKERS):
        return target, 'download unavailable'
    return target, 'bootstrap failed'


def provision_native_binaries(bootstrap_root, *, bootstrap_script=None, github_env=None):
    """Run ``bootstrap.py --root`` into a fresh directory and verify bd and sibling dolt."""
    root_dir = Path(bootstrap_root).expanduser().resolve()
    if (root_dir / 'bin').exists():
        _fail_prerequisite(f'non-fresh bootstrap root ({root_dir} already contains bin/; no cache is allowed)')
    script = Path(bootstrap_script).expanduser().resolve() if bootstrap_script else (ROOT / 'bootstrap.py')
    if not script.is_file():
        _fail_prerequisite(f'missing bootstrap script ({script})')
    cmd = [sys.executable, '-X', 'utf8', str(script), '--root', str(root_dir)]
    env = dict(os.environ, PYTHONUTF8='1')
    proc = subprocess.run(cmd, capture_output=True, text=True, encoding='utf-8', errors='replace', env=env)
    if proc.stdout:
        print(proc.stdout, end='', flush=True)
    if proc.stderr:
        print(proc.stderr, end='', file=sys.stderr, flush=True)
    if proc.returncode != 0:
        combined = (proc.stdout or '') + '\n' + (proc.stderr or '')
        target, kind = _classify_bootstrap_failure(root_dir, combined)
        shutil.rmtree(root_dir / 'bin', ignore_errors=True)
        detail = (proc.stderr or proc.stdout or f'exit status {proc.returncode}').strip().splitlines()[-1]
        _fail_prerequisite(f'{target} {kind}: {detail}')
    try:
        bd, dolt = verify_native_binaries(root_dir / 'bin' / 'bd', require_receipts=True)
    except NativePrerequisiteError:
        shutil.rmtree(root_dir / 'bin', ignore_errors=True)
        raise
    if github_env:
        env_path = Path(github_env)
        with env_path.open('a', encoding='utf-8') as handle:
            handle.write(f'ORCHESTRA_BD_BIN={bd}\n')
    print(f'Verified native binaries: bd={bd} dolt={dolt}', flush=True)
    return bd, dolt


def test_id(case):
    """The id of ``case`` as its class gives it: a test may keep something else in ``self.id``."""
    if isinstance(case, unittest.case._SubTest):
        return '%s %s' % (test_id(case.test_case), case._subDescription())
    given = type(case).id
    return given(case) if callable(given) else unittest.TestCase.id(case)


def iter_cases(suite):
    """Yield every leaf TestCase occurrence in ``suite`` in discovery order."""
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            yield from iter_cases(item)
        else:
            yield item


def load_shard_weights_data(path=None):
    """Load and validate the checked-in per-module shard weight table JSON."""
    table_path = SHARD_WEIGHTS_PATH if path is None else Path(path)
    is_unit_table = table_path.name in (UNIT_SHARD_WEIGHTS_PATH.name, UNIT_WINDOWS_SHARD_WEIGHTS_PATH.name)
    hint = f' Update both {_UNIT_WEIGHT_FILES_HINT}.' if is_unit_table else ''
    try:
        raw = json.loads(table_path.read_text(encoding='utf-8'))
    except (OSError, json.JSONDecodeError) as exc:
        _fail_prerequisite(f'shard weight table unreadable ({table_path}): {exc}.{hint}')
    if not isinstance(raw, dict) or not isinstance(raw.get('weights'), dict) or not raw['weights']:
        _fail_prerequisite(f'invalid shard weight table ({table_path}): missing non-empty "weights" object.{hint}')
    cleaned = {}
    for mod_name, value in raw['weights'].items():
        if not isinstance(mod_name, str) or not mod_name:
            _fail_prerequisite(
                f'invalid shard weight table ({table_path}): invalid module key {mod_name!r} '
                f'(remove or rename this key).{hint}'
            )
        if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
            _fail_prerequisite(
                f'invalid shard weight table ({table_path}): non-positive weight for key {mod_name!r}: {value!r} '
                f'(set a positive number or remove the key).{hint}'
            )
        cleaned[mod_name] = value
    payload = dict(raw)
    payload['weights'] = cleaned
    return payload


def load_shard_weights(path=None):
    """Return ``{module_name: measured_seconds}`` from the checked-in shard weight table."""
    return dict(load_shard_weights_data(path)['weights'])


def shard_weight_median(weights):
    """Return the exact median weight of ``weights`` (as ``int`` when integral)."""
    if not weights:
        _fail_prerequisite('shard weight table is empty')
    med = statistics.median(weights.values())
    return int(med) if med == int(med) else med


def weight_for_module(module_name, weights, *, default_weight=None):
    """Return the measured weight for ``module_name``, or the table median if absent."""
    if module_name in weights:
        return weights[module_name]
    return shard_weight_median(weights) if default_weight is None else default_weight


def find_stale_weight_entries(weights, tests_dir=None):
    """Return sorted module names in ``weights`` whose test module no longer exists."""
    base = (ROOT / 'tests').resolve() if tests_dir is None else Path(tests_dir).expanduser().resolve()
    stale = []
    for mod_name in sorted(weights):
        parts = mod_name.split('.')
        py_file = base.joinpath(*parts).with_suffix('.py')
        pkg_init = base.joinpath(*parts, '__init__.py')
        if not py_file.is_file() and not pkg_init.is_file():
            stale.append(mod_name)
    return stale


def discover_module_groups(start_dir, *, fail_on_load_error=False, shard_weights=None):
    """Discover top-level module suites and return deterministic module group descriptors.

    Preserves all discoverable occurrences (including duplicate test IDs imported into
    another test module) and keeps each module's complete discovered group together.
    Module weights come solely from the checked-in measured seconds table (falling back
    to the table median for any module missing from the table), never from per-module
    test counts or discovered test methods.
    """
    start_path = Path(start_dir).expanduser().resolve()
    loader = unittest.TestLoader()
    suite = loader.discover(str(start_path))
    load_errors = list(loader.errors)
    failed_tests = []
    raw_groups = []
    for top in suite:
        cases = list(iter_cases(top))
        if not cases:
            continue
        for case in cases:
            if isinstance(case, unittest.loader._FailedTest):
                failed_tests.append(test_id(case))
        unloaded_names = [unloaded(case) for case in cases]
        if all(name is not None for name in unloaded_names):
            mods = list(dict.fromkeys(unloaded_names))
        else:
            mods = list(dict.fromkeys(case.__class__.__module__ for case in cases))
        raw_groups.append((mods, cases, top))

    if fail_on_load_error and (load_errors or failed_tests):
        details = []
        for err in load_errors:
            first_line = err.strip().splitlines()[0] if err.strip() else 'unknown load error'
            details.append(first_line)
        if not details and failed_tests:
            details.extend(failed_tests)
        _fail_prerequisite('discovery/load error: ' + '; '.join(details))

    weights = load_shard_weights() if shard_weights is None else shard_weights
    default_weight = shard_weight_median(weights)
    single_mods = {mods[0] for mods, _, _ in raw_groups if len(mods) == 1}
    groups = []
    for mods, cases, top in raw_groups:
        if len(mods) == 1:
            name = mods[0]
        else:
            own = [mod for mod in mods if mod not in single_mods]
            name = own[0] if len(own) == 1 else '+'.join(sorted(mods))
        # Derive weight solely from the checked-in measured seconds table (or its median
        # when a module is absent from the table), never from discovered case counts or
        # test methods, so adding/removing test methods moves no group.
        weight = weight_for_module(name, weights, default_weight=default_weight)
        case_ids = tuple(test_id(case) for case in cases)
        groups.append({
            'name': name,
            'modules': tuple(mods),
            'weight': weight,
            'weighted': name in weights,
            'case_count': len(cases),
            'case_ids': case_ids,
            'suite': top,
        })

    # Canonical deterministic ordering independent of filesystem order and test method counts.
    groups.sort(key=lambda group: (group['name'], group['modules']))
    return groups, suite


def _cluster_shared_id_groups(groups):
    """Group module groups that share any discovered test ID into indivisible co-located clusters.

    Preserves all groups and their full discovered test occurrences (no duplicates dropped)
    while guaranteeing that no test ID appears on more than one shard.
    """
    parent = list(range(len(groups)))

    def find(idx):
        while parent[idx] != idx:
            parent[idx] = parent[parent[idx]]
            idx = parent[idx]
        return idx

    def union(left, right):
        root_l, root_r = find(left), find(right)
        if root_l != root_r:
            parent[root_r] = root_l

    first_owner = {}
    for idx, group in enumerate(groups):
        for case_id in group['case_ids']:
            prev = first_owner.get(case_id)
            if prev is None:
                first_owner[case_id] = idx
            else:
                union(prev, idx)

    by_root = collections.defaultdict(list)
    for idx, group in enumerate(groups):
        by_root[find(idx)].append(group)

    clusters = []
    for members in by_root.values():
        members.sort(key=lambda group: (group['name'], group['modules']))
        names = tuple(group['name'] for group in members)
        digest = hashlib.sha256('\0'.join(names).encode('utf-8')).hexdigest()
        clusters.append({
            'names': names,
            'digest': digest,
            'weight': sum(group['weight'] for group in members),
            'members': members,
        })
    return clusters


def assign_shards(groups, shard_count):
    """Deterministically partition module groups into ``shard_count`` disjoint shards.

    Co-locates any module groups that share a discovered test ID onto the same shard so
    the shards' test-ID sets are pairwise disjoint while preserving discovery multiplicity.
    Uses LPT over co-located clusters with module-level measured seconds from
    ``tests/native_shard_weights.json`` (falling back to the table median for modules
    absent from the table, never per-module test counts, discovered test methods, or
    case IDs) and deterministic SHA-256 tie-breaking on canonical module names. The
    assignment is therefore identical across runs and changes only when the module set
    (or weight table / cross-module shared-ID clustering) changes;
    adding a test method inside an existing module moves no group. Priority modules run
    first within their assigned shard.
    """
    if shard_count < 1:
        _fail_prerequisite(f'invalid shard count {shard_count} (must be >= 1)')
    clusters = _cluster_shared_id_groups(groups)
    if shard_count > len(clusters):
        _fail_prerequisite(
            f'empty shard: requested {shard_count} shards for only {len(clusters)} co-located module cluster(s) '
            f'({len(groups)} discovered module group(s))'
        )
    shards = [[] for _ in range(shard_count)]
    loads = [0] * shard_count
    ordered = sorted(clusters, key=lambda cluster: (-cluster['weight'], cluster['digest'], cluster['names']))
    for cluster in ordered:
        target = min(range(shard_count), key=lambda idx: (loads[idx], idx))
        shards[target].extend(cluster['members'])
        loads[target] += cluster['weight']

    priority_rank = {name: idx for idx, name in enumerate(PRIORITY_MODULES)}
    default_rank = len(PRIORITY_MODULES)
    for shard in shards:
        shard.sort(
            key=lambda group: (
                1 if group['name'] == 'test_zz_stream_guard' else 0,
                priority_rank.get(group['name'], default_rank),
                -group['weight'],
                group['name'],
                group['modules'],
            )
        )
    return shards


def select_shard(groups, shard_index, shard_count):
    """Return the 1-based ``shard_index`` of ``shard_count`` shards or fail loudly."""
    if shard_count < 1 or shard_index < 1 or shard_index > shard_count:
        _fail_prerequisite(f'invalid shard selection {shard_index}/{shard_count}')
    shards = assign_shards(groups, shard_count)
    selected = shards[shard_index - 1]
    if not selected or sum(group['case_count'] for group in selected) == 0:
        _fail_prerequisite(f'empty shard: shard {shard_index}/{shard_count} received 0 test cases')
    return selected


def unweighted_modules(groups):
    """Return sorted names of discovered module groups absent from the shard weight table."""
    return sorted(group['name'] for group in groups if not group.get('weighted', True))


def report_unweighted_modules(groups, weights, *, stream=None):
    """Name every discovered module that fell back to the weight-table median."""
    missing = unweighted_modules(groups)
    if missing:
        med = shard_weight_median(weights)
        out = sys.stdout if stream is None else stream
        print(
            f'Unweighted module(s) using median weight ({med}s): ' + ', '.join(missing)
            + f' (new test files stay green; optionally add key(s) to {_UNIT_WEIGHT_FILES_HINT} if slow)',
            file=out,
            flush=True,
        )
    return missing


def _normalize_expected_os(value):
    if not isinstance(value, str) or not value.strip():
        _fail_completeness(f'unknown or empty expected OS {value!r}')
    canonical = _OS_ALIAS_MAP.get(value.strip().lower())
    if canonical is None:
        _fail_completeness(f'unknown expected OS {value!r}')
    return canonical


def _os_family_from_platform(platform_value):
    if not isinstance(platform_value, str) or not platform_value:
        return None
    if platform_value == 'Linux' or platform_value.startswith('Linux-'):
        return 'linux'
    if platform_value == 'Windows' or platform_value.startswith('Windows-'):
        return 'windows'
    if platform_value in ('macOS', 'Darwin') or platform_value.startswith(('macOS-', 'Darwin-')):
        return 'darwin'
    return None


def _python_major_minor(version_value):
    if not isinstance(version_value, str):
        return None
    match = _PYTHON_VERSION_RE.fullmatch(version_value.strip())
    if match is None:
        return None
    return f'{match.group(1)}.{match.group(2)}'


def _parse_utc_stamp(stamp):
    if not isinstance(stamp, str) or not _UTC_STAMP_RE.fullmatch(stamp):
        return None
    try:
        return datetime.datetime.strptime(stamp, '%Y-%m-%dT%H:%M:%SZ')
    except ValueError:
        return None


def _require_not_symlink(path, label):
    try:
        st = path.lstat()
    except FileNotFoundError:
        return None
    except OSError as exc:
        _fail_completeness(f'cannot inspect {label} ({path}): {exc}')
    if stat.S_ISLNK(st.st_mode):
        _fail_completeness(f'{label} must not be a symlink ({path})')
    return st


def _load_run_evidence():
    _ensure_sys_path()
    try:
        import run_evidence
    except Exception as exc:
        _fail_completeness(f'cannot import kit result reader run_evidence: {exc}')
    return run_evidence


def _read_part_result(path, part_label, *, base_root=None, evidence_mod=None):
    """Read and strictly validate one part's ``test-results-v1`` JSON file via ``run_evidence.read_results``."""
    path = Path(path)
    if evidence_mod is None:
        evidence_mod = _load_run_evidence()
    try:
        lstat = path.lstat()
    except FileNotFoundError:
        _fail_completeness(f'missing result file for {part_label} ({path})')
    except OSError as exc:
        _fail_completeness(f'unreadable result file for {part_label} ({path}): {exc}')
    if stat.S_ISLNK(lstat.st_mode):
        _fail_completeness(f'result file for {part_label} is a symlink, not an ordinary file ({path})')
    if not stat.S_ISREG(lstat.st_mode):
        _fail_completeness(f'result file for {part_label} is not an ordinary file ({path})')
    if base_root is not None:
        resolved = path.resolve()
        try:
            common = os.path.commonpath([str(base_root), str(resolved)])
        except ValueError:
            common = ''
        if common != str(base_root) or resolved == base_root:
            _fail_completeness(f'result file for {part_label} escapes parts directory ({path})')

    max_bytes = evidence_mod.RESULT_MAX_BYTES
    flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_BINARY', 0)
    try:
        fd = os.open(str(path), flags)
    except OSError as exc:
        if exc.errno == getattr(errno, 'ELOOP', None):
            _fail_completeness(f'result file for {part_label} is a symlink, not an ordinary file ({path})')
        _fail_completeness(f'unreadable result file for {part_label} ({path}): {exc}')
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            _fail_completeness(f'result file for {part_label} is not an ordinary file ({path})')
        # Read link count from the opened file (fstat), not by path. On a system or filesystem
        # that gives no useful count (st_nlink == 0 or always 1), hard links cannot be detected
        # and this check does not reject the file; on Linux and Windows NTFS, st_nlink is exact.
        if st.st_nlink > 1:
            _fail_completeness(
                f'result file for {part_label} is a hard link ({st.st_nlink} links), not an ordinary file ({path})'
            )
        if st.st_size > max_bytes:
            _fail_completeness(
                f'result file for {part_label} exceeds {max_bytes >> 20} MiB reader limit ({st.st_size} bytes)'
            )
        with os.fdopen(fd, 'rb') as handle:
            fd = None
            raw = handle.read(max_bytes + 1)
    except OSError as exc:
        _fail_completeness(f'unreadable result file for {part_label} ({path}): {exc}')
    finally:
        if fd is not None:
            os.close(fd)

    if not raw:
        _fail_completeness(f'empty result file for {part_label} ({path})')
    if len(raw) > max_bytes:
        _fail_completeness(f'result file for {part_label} exceeds {max_bytes >> 20} MiB reader limit')

    digest = hashlib.sha256(raw).hexdigest()
    try:
        doc = evidence_mod.read_results(raw, digest)
    except evidence_mod.RunEvidenceRefusal as exc:
        _fail_completeness(f'invalid result file for {part_label} ({path}): {exc}')

    for stamp in ('started_at', 'finished_at'):
        if not doc.get(stamp):
            _fail_completeness(f'{part_label} ended early or is incomplete (missing {stamp})')
    started_dt = _parse_utc_stamp(doc['started_at'])
    finished_dt = _parse_utc_stamp(doc['finished_at'])
    if started_dt is None:
        _fail_completeness(f'result file for {part_label} has invalid UTC started_at {doc["started_at"]!r}')
    if finished_dt is None:
        _fail_completeness(f'result file for {part_label} has invalid UTC finished_at {doc["finished_at"]!r}')
    if started_dt > finished_dt:
        _fail_completeness(
            f'result file for {part_label} has started_at ({doc["started_at"]}) after finished_at ({doc["finished_at"]})'
        )
    return doc


def _collect_part_paths(parts_dir, shard_count, *, part_prefix='', part_files=None):
    """Resolve ``({1: path, ..., shard_count: path}, base_root_or_None)`` for ``merge_part_results``.

    Requires ordinary files/directories inside a real directory; refuses any symlink or
    unexpected entry.
    """
    if part_files is not None:
        if len(part_files) != shard_count:
            _fail_completeness(f'expected {shard_count} part file(s), got {len(part_files)}')
        mapping = {}
        for idx, raw_path in enumerate(part_files, 1):
            p = Path(raw_path)
            st = _require_not_symlink(p, f'part {idx}/{shard_count} file')
            if st is None:
                _fail_completeness(f'missing result file for part {idx}/{shard_count} ({p})')
            if not stat.S_ISREG(st.st_mode):
                _fail_completeness(f'result file for part {idx}/{shard_count} is not an ordinary file ({p})')
            mapping[idx] = p
        return mapping, None

    base = Path(parts_dir)
    base_st = _require_not_symlink(base, 'parts directory')
    if base_st is None or not stat.S_ISDIR(base_st.st_mode):
        _fail_completeness(f'parts directory does not exist or is not a directory: {base}')
    base_resolved = base.resolve()

    if part_prefix:
        expected_names = {f'{part_prefix}{idx}' for idx in range(1, shard_count + 1)}
        extras_matching_prefix = []
        unexpected_other = []
        for entry in sorted(base.iterdir()):
            if entry.name not in expected_names:
                if entry.name.startswith(part_prefix):
                    extras_matching_prefix.append(entry.name)
                else:
                    unexpected_other.append(entry.name)
        if extras_matching_prefix:
            _fail_completeness(
                f'unexpected extra part artifact(s) in {base}: {", ".join(extras_matching_prefix)}'
            )
        if unexpected_other:
            _fail_completeness(
                f'unexpected entry in parts directory {base}: {", ".join(unexpected_other)}'
            )
        mapping = {}
        for idx in range(1, shard_count + 1):
            part_dir = base / f'{part_prefix}{idx}'
            part_file = part_dir / 'test-results.json'
            dir_st = _require_not_symlink(part_dir, f'part {idx}/{shard_count} directory')
            if dir_st is None:
                _fail_completeness(f'missing result file for part {idx}/{shard_count} ({part_file})')
            if not stat.S_ISDIR(dir_st.st_mode):
                _fail_completeness(f'part {idx}/{shard_count} entry is not a directory ({part_dir})')
            if part_dir.resolve().parent != base_resolved:
                _fail_completeness(f'part {idx}/{shard_count} directory escapes parts directory ({part_dir})')
            inner_unexpected = [item.name for item in sorted(part_dir.iterdir()) if item.name != 'test-results.json']
            if inner_unexpected:
                _fail_completeness(
                    f'unexpected entry in part {idx}/{shard_count} directory ({part_dir}): '
                    + ', '.join(inner_unexpected)
                )
            mapping[idx] = part_file
        return mapping, base_resolved

    expected_dir_names = {f'part-{idx}' for idx in range(1, shard_count + 1)}
    expected_file_names = {f'part-{idx}.json' for idx in range(1, shard_count + 1)}
    unexpected = [
        entry.name
        for entry in sorted(base.iterdir())
        if entry.name not in expected_dir_names and entry.name not in expected_file_names
    ]
    if unexpected:
        _fail_completeness(f'unexpected entry in parts directory {base}: {", ".join(unexpected)}')
    mapping = {}
    for idx in range(1, shard_count + 1):
        nested_dir = base / f'part-{idx}'
        nested = nested_dir / 'test-results.json'
        flat = base / f'part-{idx}.json'
        dir_st = _require_not_symlink(nested_dir, f'part {idx}/{shard_count} directory')
        flat_st = _require_not_symlink(flat, f'part {idx}/{shard_count} file')
        if dir_st is not None and flat_st is not None:
            _fail_completeness(f'unexpected duplicate entries for part {idx}/{shard_count} in {base}')
        if dir_st is not None:
            if not stat.S_ISDIR(dir_st.st_mode):
                _fail_completeness(f'part {idx}/{shard_count} entry is not a directory ({nested_dir})')
            if nested_dir.resolve().parent != base_resolved:
                _fail_completeness(f'part {idx}/{shard_count} directory escapes parts directory ({nested_dir})')
            inner_unexpected = [item.name for item in sorted(nested_dir.iterdir()) if item.name != 'test-results.json']
            if inner_unexpected:
                _fail_completeness(
                    f'unexpected entry in part {idx}/{shard_count} directory ({nested_dir}): '
                    + ', '.join(inner_unexpected)
                )
            mapping[idx] = nested
        elif flat_st is not None:
            if not stat.S_ISREG(flat_st.st_mode):
                _fail_completeness(f'result file for part {idx}/{shard_count} is not an ordinary file ({flat})')
            mapping[idx] = flat
        else:
            mapping[idx] = nested
    return mapping, base_resolved


def _write_github_output(output_path, key, value):
    if not output_path:
        return
    with Path(output_path).open('a', encoding='utf-8') as handle:
        handle.write(f'{key}={value}\n')


def merge_part_results(
    *,
    parts_dir=None,
    part_files=None,
    part_prefix='',
    shard_count,
    start_dir,
    weights_path=None,
    result_file=RESULT,
    expected_sha=None,
    expected_run_id=None,
    expected_os=None,
    expected_python=None,
    github_output=None,
):
    """Verify completeness across all split unit parts and write ONE merged ``test-results-v1`` file.

    Fails loudly (leaving no merged result file) when any part file is missing, corrupt,
    a symlink or hard link, accompanied by unexpected entries, from another commit/run/OS/Python,
    ended early (``not-run`` or missing/invalid timestamp), contains a duplicate test ID,
    omits/adds any test relative to deterministic discovery & sharding, or fails the
    ``run_evidence.read_results`` reader contract.
    When completeness holds, writes the merged file atomically, validates the finished
    bytes with ``run_evidence.read_results``, signals ``wrote_result=true`` to
    ``GITHUB_OUTPUT`` if configured, and returns ``(merged_doc, ok)`` where ``ok`` is
    True iff every part had a clean working tree and no test or module failed.
    """
    result_path = Path(result_file)
    _require_not_symlink(result_path.parent, 'result parent directory')
    _require_not_symlink(result_path, 'result file')
    _require_not_symlink(result_path.with_name(result_path.name + '.part'), 'result staging file')
    if not discard_result(result_path):
        _fail_completeness(f'cannot remove older result file ({result_path})')
    if shard_count < 1:
        _fail_completeness(f'invalid shard count {shard_count} (must be >= 1)')

    evidence_mod = _load_run_evidence()

    # 0a. Always check the merge checkout's own HEAD, including when --expected-sha is given.
    checkout_head, _ = junit_results.checkout_state(ROOT)
    if expected_sha is None:
        if not checkout_head:
            _fail_completeness('cannot determine checkout HEAD for commit check (pass --expected-sha)')
        expected_sha = checkout_head
    expected_sha = expected_sha.lower()
    if not junit_results.COMMIT.fullmatch(expected_sha):
        _fail_completeness(f'invalid --expected-sha {expected_sha!r}')
    if not checkout_head:
        _fail_completeness(f'cannot determine merge checkout HEAD to compare with --expected-sha {expected_sha}')
    if checkout_head.lower() != expected_sha:
        _fail_completeness(
            f'merge checkout HEAD mismatch: checkout HEAD={checkout_head}, expected={expected_sha}'
        )

    # 0b. Determine expected OS family and major.minor Python, and require this merge runner to match.
    host_platform = platform.platform()
    host_os = _os_family_from_platform(host_platform)
    if host_os is None:
        _fail_completeness(f'unknown merge host platform {host_platform!r}')
    host_python_full = platform.python_version()
    host_python = _python_major_minor(host_python_full)
    if host_python is None:
        _fail_completeness(f'unknown merge host python version {host_python_full!r}')

    prefix_os = None
    prefix_py = None
    prefix_match = _PART_PREFIX_TARGET_RE.fullmatch(part_prefix or '')
    if prefix_match is not None:
        prefix_os = _normalize_expected_os(prefix_match.group(1))
        prefix_py = _python_major_minor(prefix_match.group(2))
        if prefix_py is None:
            _fail_completeness(f'invalid python version in --part-prefix {part_prefix!r}')

    if expected_os is not None:
        target_os = _normalize_expected_os(expected_os)
        if prefix_os is not None and target_os != prefix_os:
            _fail_completeness(
                f'--expected-os {expected_os!r} ({target_os}) disagrees with --part-prefix {part_prefix!r} ({prefix_os})'
            )
    else:
        target_os = prefix_os if prefix_os is not None else host_os

    if expected_python is not None:
        target_py = _python_major_minor(expected_python)
        if target_py is None:
            _fail_completeness(f'invalid --expected-python {expected_python!r}')
        if prefix_py is not None and target_py != prefix_py:
            _fail_completeness(
                f'--expected-python {expected_python!r} ({target_py}) disagrees with --part-prefix {part_prefix!r} ({prefix_py})'
            )
    else:
        target_py = prefix_py if prefix_py is not None else host_python

    if host_os != target_os:
        _fail_completeness(
            f'merge host OS mismatch: running on {host_platform!r} ({host_os}), expected {target_os}'
        )
    if host_python != target_py:
        _fail_completeness(
            f'merge host python mismatch: running on Python {host_python_full!r} ({host_python}), expected {target_py}'
        )

    if expected_run_id is not None:
        if expected_run_id == '':
            expected_run_id = None
        elif not junit_results.is_ci_run(expected_run_id):
            _fail_completeness(f'invalid --expected-run-id {expected_run_id!r}')

    weights = load_shard_weights(weights_path)
    groups, _ = discover_module_groups(start_dir, fail_on_load_error=False, shard_weights=weights)
    report_unweighted_modules(groups, weights)
    shards = assign_shards(groups, shard_count)

    expected_tests_by_part = {}
    expected_modules_by_part = {}
    for idx, shard in enumerate(shards, 1):
        exp_t = set()
        exp_m = set()
        for group in shard:
            for case in iter_cases(group['suite']):
                mod = unloaded(case)
                if mod is None:
                    exp_t.add(test_id(case))
                else:
                    exp_m.add(mod)
        expected_tests_by_part[idx] = exp_t
        expected_modules_by_part[idx] = exp_m

    part_paths, base_root = _collect_part_paths(
        parts_dir, shard_count, part_prefix=part_prefix, part_files=part_files,
    )
    part_docs = {}
    for idx in range(1, shard_count + 1):
        part_docs[idx] = _read_part_result(
            part_paths[idx], f'part {idx}/{shard_count}', base_root=base_root, evidence_mod=evidence_mod,
        )

    # 1. Commit, run_id, OS family, and Python major.minor verification for every part.
    first_doc = part_docs[1]
    agreed_run_id = first_doc['run_id']
    python_versions = set()
    for idx in range(1, shard_count + 1):
        doc = part_docs[idx]
        if doc['tested_sha'].lower() != expected_sha:
            _fail_completeness(
                f'commit mismatch in part {idx}/{shard_count}: tested_sha={doc["tested_sha"]}, expected={expected_sha}'
            )
        if expected_run_id is not None and doc['run_id'] != expected_run_id:
            _fail_completeness(
                f'run_id mismatch in part {idx}/{shard_count}: got {doc["run_id"]!r}, expected {expected_run_id!r}'
            )
        if doc['run_id'] != agreed_run_id:
            _fail_completeness(
                f'run_id mismatch across parts: part 1 has {agreed_run_id!r}, part {idx} has {doc["run_id"]!r}'
            )
        part_platform = doc.get('platform')
        part_os = _os_family_from_platform(part_platform)
        if part_os is None:
            _fail_completeness(
                f'platform missing or unknown in part {idx}/{shard_count}: got {part_platform!r}, expected {target_os}'
            )
        if part_os != target_os:
            _fail_completeness(
                f'platform mismatch in part {idx}/{shard_count}: got {part_platform!r} ({part_os}), expected {target_os}'
            )
        part_python_raw = doc.get('python')
        part_py = _python_major_minor(part_python_raw)
        if part_py is None:
            _fail_completeness(
                f'python version missing or unknown in part {idx}/{shard_count}: '
                f'got {part_python_raw!r}, expected {target_py}'
            )
        if part_py != target_py:
            _fail_completeness(
                f'python version mismatch in part {idx}/{shard_count}: '
                f'got {part_python_raw!r} ({part_py}), expected {target_py}'
            )
        python_versions.add(part_python_raw.strip())

    # 2. Ended-early / killed-in-the-middle check: zero not-run outcomes allowed.
    for idx in range(1, shard_count + 1):
        doc = part_docs[idx]
        not_run_t = sorted(name for name, entry in doc['tests'].items() if entry['outcome'] == 'not-run')
        not_run_m = sorted(name for name, entry in doc['modules'].items() if entry['outcome'] == 'not-run')
        if not_run_t or not_run_m:
            sample = ', '.join((not_run_t + not_run_m)[:5])
            _fail_completeness(
                f'part {idx}/{shard_count} ended early ({len(not_run_t)} not-run test(s), '
                f'{len(not_run_m)} not-run module(s)): {sample}'
            )

    # 3. Duplicate test / module check across parts.
    seen_tests = {}
    seen_modules = {}
    dup_tests = []
    dup_modules = []
    for idx in range(1, shard_count + 1):
        doc = part_docs[idx]
        for name in sorted(doc['tests']):
            if name in seen_tests:
                dup_tests.append((name, seen_tests[name], idx))
            else:
                seen_tests[name] = idx
        for name in sorted(doc['modules']):
            if name in seen_modules:
                dup_modules.append((name, seen_modules[name], idx))
            else:
                seen_modules[name] = idx
    if dup_tests:
        sample = '; '.join(f'{name} (parts {p1} and {p2})' for name, p1, p2 in dup_tests[:5])
        _fail_completeness(f'duplicate test(s) across parts ({len(dup_tests)}): {sample}')
    if dup_modules:
        sample = '; '.join(f'{name} (parts {p1} and {p2})' for name, p1, p2 in dup_modules[:5])
        _fail_completeness(f'duplicate module(s) across parts ({len(dup_modules)}): {sample}')

    # 4. Exact per-part completeness against deterministic shard plan (catches missing tests & exit-0 partial runs).
    for idx in range(1, shard_count + 1):
        doc = part_docs[idx]
        got_tests = set(doc['tests'])
        got_mods = set(doc['modules'])
        exp_tests = expected_tests_by_part[idx]
        exp_mods = expected_modules_by_part[idx]
        missing_t = sorted(exp_tests - got_tests)
        extra_t = sorted(got_tests - exp_tests)
        missing_m = sorted(exp_mods - got_mods)
        extra_m = sorted(got_mods - exp_mods)
        if missing_t:
            sample = ', '.join(missing_t[:5])
            _fail_completeness(
                f'part {idx}/{shard_count} is missing {len(missing_t)} expected test(s) '
                f'(incomplete or ended without running everything): {sample}'
            )
        if extra_t:
            sample = ', '.join(extra_t[:5])
            _fail_completeness(
                f'part {idx}/{shard_count} contains {len(extra_t)} unexpected test(s): {sample}'
            )
        if missing_m:
            sample = ', '.join(missing_m[:5])
            _fail_completeness(
                f'part {idx}/{shard_count} is missing {len(missing_m)} expected unloaded module(s): {sample}'
            )
        if extra_m:
            sample = ', '.join(extra_m[:5])
            _fail_completeness(
                f'part {idx}/{shard_count} contains {len(extra_m)} unexpected unloaded module(s): {sample}'
            )

    # 5. Merge into ONE closed-schema test-results-v1 document and validate finished bytes with run_evidence.
    merged_tests = {}
    merged_modules = {}
    for idx in range(1, shard_count + 1):
        merged_tests.update(part_docs[idx]['tests'])
        merged_modules.update(part_docs[idx]['modules'])
    merged_python = next(iter(python_versions)) if len(python_versions) == 1 else target_py
    started_at = min(
        (part_docs[idx]['started_at'] for idx in range(1, shard_count + 1)),
        key=_parse_utc_stamp,
    )
    finished_at = max(
        (part_docs[idx]['finished_at'] for idx in range(1, shard_count + 1)),
        key=_parse_utc_stamp,
    )
    merged_doc = {
        'schema_version': 1,
        'kind': junit_results.KIND,
        'run_id': agreed_run_id,
        'tested_sha': expected_sha,
        'tree_clean': all(part_docs[idx]['tree_clean'] is True for idx in range(1, shard_count + 1)),
        'platform': first_doc.get('platform'),
        'python': merged_python,
        'started_at': started_at,
        'finished_at': finished_at,
        'tests': merged_tests,
        'modules': merged_modules,
    }
    try:
        junit_results.write(result_path, merged_doc)
    except OSError as exc:
        _fail_completeness(f'could not write merged result file ({result_path}): {exc}')

    try:
        finished_bytes = result_path.read_bytes()
        evidence_mod.read_results(finished_bytes, hashlib.sha256(finished_bytes).hexdigest())
    except (OSError, evidence_mod.RunEvidenceRefusal) as exc:
        discard_result(result_path)
        _fail_completeness(f'merged result file refused by run_evidence.read_results: {exc}')

    output_file = os.environ.get('GITHUB_OUTPUT', '') if github_output is None else github_output
    try:
        _write_github_output(output_file, 'wrote_result', 'true')
    except OSError as exc:
        _fail_completeness(f'could not write merge output marker ({output_file}): {exc}')

    counts = collections.Counter(entry['outcome'] for entry in merged_tests.values())
    failed_tests = sorted(name for name, entry in merged_tests.items() if entry['outcome'] == 'failed')
    failed_mods = sorted(name for name, entry in merged_modules.items() if entry['outcome'] == 'failed')
    dirty_parts = [idx for idx in range(1, shard_count + 1) if part_docs[idx]['tree_clean'] is not True]
    print(
        f'Merge summary: parts={shard_count}/{shard_count} tests={len(merged_tests)} '
        f'passed={counts["passed"]} skipped={counts["skipped"]} '
        f'expected_failure={counts["expected-failure"]} failed={len(failed_tests)} '
        f'modules_failed={len(failed_mods)} sha={expected_sha[:12]} '
        f'tree_clean={str(merged_doc["tree_clean"]).lower()}',
        flush=True,
    )
    ok = True
    if dirty_parts:
        parts_list = ', '.join(f'{idx}/{shard_count}' for idx in dirty_parts)
        msg = (
            f'Merged unit results refused: dirty working tree before tests in part(s) {parts_list} '
            f'(tree_clean=false; merged result file kept for diagnosis)'
        )
        print(msg, file=sys.stderr, flush=True)
        _emit_ci_error(msg)
        ok = False
    if failed_tests or failed_mods:
        sample = ', '.join((failed_tests + failed_mods)[:5])
        msg = (
            f'Merged unit results complete but failed: {len(failed_tests)} failed test(s), '
            f'{len(failed_mods)} failed module(s): {sample}'
        )
        print(msg, file=sys.stderr, flush=True)
        _emit_ci_error(msg)
        ok = False
    return merged_doc, ok


def now():
    return time.strftime('%Y-%m-%dT%H:%M:%SZ',time.gmtime())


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
            self.planned.append((test_id(test),groups))
            for group in groups:self.groups.setdefault(group,set()).add(test_id(test))
        self.waiting=dict.fromkeys(range(len(self.planned)))
        return self

    def stopTest(self,test):
        super().stopTest(test)
        # unittest calls this while an interrupt passes through as well; that test did not end.
        if sys.exc_info()[0] is None:
            self.waiting.pop(next((n for n in self.waiting if self.planned[n][0]==test_id(test)),None),None)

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
        name=test_id(test.test_case if isinstance(test,unittest.case._SubTest) else test)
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


def warn_outside_slot(environment,stream):
    """One line when a whole suite starts outside helper/heavy-run.sh (kittrial-5bb.687.2). It only warns.

    A CI runner has its own machine and no slots, so CI hears nothing."""
    if any(environment.get(name) for name in ('HEAVY_RUN_SLOT','CI','GITHUB_ACTIONS')):return
    print('WARN: whole suite running outside a heavy-run slot (on a shared host, start it through helper/heavy-run.sh)',
          file=stream,flush=True)


def discard_result(path):
    """Remove the result file of an older run; whether there is none left.

    A file that cannot be removed is emptied if possible: it must not go on saying that tests passed."""
    try:
        try:
            path.unlink()
        except PermissionError:
            # Windows does not remove a read-only file.
            if not stat.S_ISREG(path.lstat().st_mode):
                raise
            try:
                path.chmod(stat.S_IRUSR | stat.S_IWUSR)
                path.unlink()
            except PermissionError:
                path.write_bytes(b'')
                raise
    except FileNotFoundError:
        return True
    except OSError as error:
        line = 'The result file of an older run cannot be removed, so nothing was run: %s' % error
        print(line, file=sys.stderr, flush=True)
        _emit_ci_error(line)
        return False
    return True


def run_recorded(suite, *, result_file, started_at, tested_sha, tree_clean, initial_stdout=None, initial_stderr=None):
    """Run ``suite`` and write the result file, for an interrupted run too: ``(result, whether it was written)``."""
    recorders = []
    stdout_before = sys.stdout if initial_stdout is None else initial_stdout
    stderr_before = sys.stderr if initial_stderr is None else initial_stderr

    def recorder(*arguments, **options):
        recorders.append(Recorder(*arguments, **options).listed(suite))
        return recorders[-1]

    written = False
    not_run_count = 0
    stream_leaks = []
    try:
        result = unittest.TextTestRunner(verbosity=2, resultclass=recorder).run(suite)
    finally:
        # Checks Python stream object identity only; redirecting the underlying file descriptor
        # while keeping the same sys.stdout/sys.stderr object is not detected.
        if sys.stdout is not stdout_before:
            stream_leaks.append(('sys.stdout', repr(sys.stdout)))
            sys.stdout = stdout_before
        if sys.stderr is not stderr_before:
            stream_leaks.append(('sys.stderr', repr(sys.stderr)))
            sys.stderr = stderr_before
        if recorders:
            outcomes = recorders[-1].document()
            not_run_count = (
                sum(1 for entry in outcomes.tests.values() if entry['outcome'] == 'not-run')
                + sum(1 for entry in outcomes.modules.values() if entry['outcome'] == 'not-run')
            )
            run = os.environ.get('GITHUB_RUN_ID', '')
            try:
                junit_results.write(result_file, junit_results.document(
                    outcomes, run_id='ci:' + run if junit_results.is_ci_run('ci:' + run) else None,
                    tested_sha=tested_sha, tree_clean=tree_clean, platform=platform.platform(),
                    python=platform.python_version(), started_at=started_at, finished_at=now()))
                written = True
            except OSError as error:
                # main() then does not end with 0: a passing run without its file must be noticed.
                print('The result file was not written: %s' % error, file=sys.stderr)
    result.not_run_count = not_run_count
    result.stream_leaks = stream_leaks
    return result, written


def _build_parser():
    parser = argparse.ArgumentParser(description='Run portable or sharded native Orchestra CI tests.')
    parser.add_argument(
        '--native',
        action='store_true',
        help='Require real bd + sibling dolt and fail on any skip not on the native allow-list.',
    )
    parser.add_argument('--provision', metavar='DIR', help='Provision pinned bd/dolt into fresh DIR using bootstrap.py.')
    parser.add_argument('--provision-only', action='store_true', help='Exit after provisioning and verifying bd/dolt.')
    parser.add_argument('--bootstrap-script', metavar='PATH', help='Path to bootstrap.py (default: repo root bootstrap.py).')
    parser.add_argument('--github-env', metavar='PATH', help='Append ORCHESTRA_BD_BIN=<abs path> to this file after provisioning.')
    parser.add_argument('--shard', type=int, help='1-based shard index (requires --shards).')
    parser.add_argument('--shards', type=int, help='Total number of shards (requires --shard, unless --list-shards or --merge-parts).')
    parser.add_argument('--weights', metavar='PATH', help='Path to per-module shard weights JSON (default: tests/native_shard_weights.json).')
    parser.add_argument('--start-dir', metavar='DIR', help='Test discovery directory (default: tests/).')
    parser.add_argument('--result-file', metavar='PATH', help='Write the per-test result file here (default: dist/test-results.json).')
    parser.add_argument('--list-shards', action='store_true', help='Print deterministic shard assignments and exit.')
    parser.add_argument('--merge-parts', metavar='DIR', help='Verify completeness and merge all part result files from DIR into --result-file.')
    parser.add_argument('--part-prefix', default='', metavar='PREFIX', help='Artifact subfolder prefix inside --merge-parts DIR (expects <PREFIX><N>/test-results.json).')
    parser.add_argument('--part-file', action='append', metavar='PATH', help='Explicit part result file (repeatable, in part order 1..N; alternative to --merge-parts DIR).')
    parser.add_argument('--expected-sha', metavar='SHA', help='Expected tested_sha for --merge-parts (default: checkout HEAD).')
    parser.add_argument('--expected-run-id', metavar='RUN_ID', help='Expected run_id (ci:NUMBER) for --merge-parts.')
    parser.add_argument('--expected-os', metavar='OS', help='Expected OS runner/family (e.g. ubuntu-latest, windows-latest) for --merge-parts.')
    parser.add_argument('--expected-python', metavar='VER', help='Expected major.minor Python version (e.g. 3.10, 3.13) for --merge-parts.')
    parser.add_argument('--github-output', metavar='PATH', help='Append wrote_result=true to this file once --merge-parts writes a valid merged result.')
    return parser


def _ensure_sys_path():
    root_str = str(ROOT)
    if root_str not in sys.path:
        sys.path.insert(0, root_str)


def main(argv=None):
    parser = _build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as stop:
        if stop.code:
            discard_result(RESULT)
        raise
    merging = bool(args.merge_parts or args.part_file)
    if not (args.provision_only or args.list_shards or args.start_dir or args.shards or merging):
        warn_outside_slot(os.environ, sys.stderr)
    # Absolute now: a test may change the working directory.
    result_file = Path(os.path.abspath(args.result_file)) if args.result_file else RESULT
    if not (args.provision_only or args.list_shards or merging) and not discard_result(result_file):
        return 1

    if merging:
        if args.shards is None:
            parser.error('--merge-parts / --part-file requires --shards')
        if args.shard is not None:
            parser.error('--shard cannot be combined with --merge-parts / --part-file')
    elif not args.list_shards and (args.shard is None) != (args.shards is None):
        parser.error('--shard and --shards must be given together')

    try:
        if merging:
            start_dir = Path(args.start_dir).expanduser().resolve() if args.start_dir else (ROOT / 'tests')
            _ensure_sys_path()
            _, ok = merge_part_results(
                parts_dir=args.merge_parts,
                part_files=args.part_file,
                part_prefix=args.part_prefix,
                shard_count=args.shards,
                start_dir=start_dir,
                weights_path=args.weights,
                result_file=result_file,
                expected_sha=args.expected_sha,
                expected_run_id=args.expected_run_id,
                expected_os=args.expected_os,
                expected_python=args.expected_python,
                github_output=args.github_output,
            )
            return 0 if ok else 1

        if args.provision:
            bd, _ = provision_native_binaries(
                args.provision,
                bootstrap_script=args.bootstrap_script,
                github_env=args.github_env,
            )
            os.environ['ORCHESTRA_BD_BIN'] = str(bd)
            if args.provision_only:
                return 0
        elif args.provision_only:
            parser.error('--provision-only requires --provision DIR')

        if args.native:
            bd, dolt = verify_native_binaries(os.environ.get('ORCHESTRA_BD_BIN'))
            os.environ['ORCHESTRA_BD_BIN'] = str(bd)
            explicit_browser = verify_native_browser_env()
            second_loopback_available = verify_native_second_loopback()
            allow_second_loopback_skip = not second_loopback_available
            allow_missing_browser_skip = explicit_browser is None
            print(f'Native prerequisites verified: bd={bd} dolt={dolt}', flush=True)
        else:
            allow_second_loopback_skip = True
            allow_missing_browser_skip = True

        start_dir = Path(args.start_dir).expanduser().resolve() if args.start_dir else (ROOT / 'tests')
        _ensure_sys_path()

        started = time.monotonic()
        initial_stdout, initial_stderr = sys.stdout, sys.stderr
        # Both read before anything of the suite is imported or run: a test may change the tree (R1).
        started_at = now()
        tested_sha, tree_clean = junit_results.checkout_state(ROOT)
        if args.native or args.shards is not None or args.list_shards:
            shard_weights = load_shard_weights(args.weights)
            groups, full_suite = discover_module_groups(
                start_dir, fail_on_load_error=args.native, shard_weights=shard_weights,
            )
            if args.shards is not None or args.list_shards:
                report_unweighted_modules(groups, shard_weights)
            if args.list_shards:
                count = args.shards or 1
                shards = assign_shards(groups, count)
                for idx, shard in enumerate(shards, 1):
                    names = [group['name'] for group in shard]
                    cases = sum(group['case_count'] for group in shard)
                    weight = sum(group['weight'] for group in shard)
                    print(f'shard {idx}/{count}: modules={len(shard)} cases={cases} weight={weight} first={names[0]}', flush=True)
                return 0
            if args.shards is not None:
                selected = select_shard(groups, args.shard, args.shards)
                suite = unittest.TestSuite([group['suite'] for group in selected])
                shard_label = f'{args.shard}/{args.shards}'
                module_count = len(selected)
            else:
                if not groups:
                    _fail_prerequisite(f'empty shard: discovered 0 test modules in {start_dir}')
                suite = full_suite
                shard_label = '1/1'
                module_count = len(groups)
        else:
            suite = unittest.defaultTestLoader.discover(str(start_dir))
            shard_label = None
            module_count = None

        result, written = run_recorded(
            suite,
            result_file=result_file,
            started_at=started_at,
            tested_sha=tested_sha,
            tree_clean=tree_clean,
            initial_stdout=initial_stdout,
            initial_stderr=initial_stderr,
        )
        elapsed = time.monotonic() - started
        real_bd_skips = [(case, reason) for case, reason in result.skipped if is_real_bd_skip(reason)]
        allowed_skip_counts = collections.Counter()
        disallowed_skips = []
        for case, reason in result.skipped:
            if is_real_bd_skip(reason) or not is_allowed_native_skip(
                reason,
                test=test_id(case),
                allow_second_loopback=allow_second_loopback_skip,
                allow_missing_browser=allow_missing_browser_skip,
            ):
                disallowed_skips.append((case, reason))
            else:
                rule = classify_native_skip(
                    reason,
                    test=test_id(case),
                    allow_second_loopback=allow_second_loopback_skip,
                    allow_missing_browser=allow_missing_browser_skip,
                )
                if rule:
                    allowed_skip_counts[rule] += 1

        for case, trace in result.failures + result.errors:
            _emit_ci_error(str(case) + '\n' + trace)

        mode = 'native' if args.native else 'portable'
        parts = [f'mode={mode}']
        if shard_label is not None:
            parts.append(f'shard={shard_label}')
        if module_count is not None:
            parts.append(f'modules={module_count}')
        parts.extend([
            f'tests={result.testsRun}',
            f'failures={len(result.failures)}',
            f'errors={len(result.errors)}',
            f'skipped={len(result.skipped)}',
            f'bd_skips={len(real_bd_skips)}',
            f'elapsed={elapsed:.2f}s',
        ])
        if args.native:
            parts.append(f'unlisted_skips={len(disallowed_skips)}')
            parts.append(detect_node_version())
            if allowed_skip_counts:
                rules_summary = ','.join(
                    f'{rule}:{count}' for rule, count in sorted(allowed_skip_counts.items())
                )
                parts.append(f'skip_rules={rules_summary}')
        # Always start the summary on a fresh line so test output without a trailing
        # newline cannot glue onto 'CI summary:' and hide it from ^CI summary: collectors.
        sys.stdout.flush()
        sys.stderr.flush()
        # A run with no options keeps its stdout the suite's own (kittrial-2lqz): there it goes to stderr.
        plain = not (sys.argv[1:] if argv is None else argv)
        print('\nCI summary: ' + ' '.join(parts), file=sys.stderr if plain else sys.stdout, flush=True)

        if args.native and (real_bd_skips or disallowed_skips):
            other_unlisted = [(case, reason) for case, reason in disallowed_skips if not is_real_bd_skip(reason)]
            if real_bd_skips and not other_unlisted:
                sample = '; '.join(f'{test_id(case)}: {reason}' for case, reason in real_bd_skips[:5])
                _fail_prerequisite(f'real-bd skips detected ({len(real_bd_skips)} skipped): {sample}')
            elif other_unlisted and not real_bd_skips:
                sample = '; '.join(f'{test_id(case)}: {reason}' for case, reason in other_unlisted[:5])
                _fail_prerequisite(f'unlisted native skips detected ({len(other_unlisted)} skipped): {sample}')
            else:
                sample = '; '.join(f'{test_id(case)}: {reason}' for case, reason in disallowed_skips[:5])
                _fail_prerequisite(
                    f'real-bd skips ({len(real_bd_skips)}) and unlisted native skips '
                    f'({len(other_unlisted)}) detected: {sample}'
                )

        not_run_count = getattr(result, 'not_run_count', 0)
        if not_run_count:
            line = f'Incomplete run: {not_run_count} planned test(s)/module(s) ended as not-run'
            print(line, file=sys.stderr, flush=True)
            _emit_ci_error(line)

        stream_leaks = getattr(result, 'stream_leaks', ())
        if stream_leaks:
            details = '; '.join(f'{name} replaced with {found}' for name, found in stream_leaks)
            line = (
                f'STREAM GUARD FAILED: a test in this run left output stream(s) replaced ({details}); '
                f'a redirect_stdout/redirect_stderr leak swaps the process-wide stream for the rest of the part'
            )
            print(line, file=sys.stderr, flush=True)
            _emit_ci_error(line)

        return 0 if result.wasSuccessful() and written and not not_run_count and not stream_leaks else 1
    except (NativePrerequisiteError, CompletenessError):
        return 1


def trial_fault():
    """TRIAL BRANCH ONLY, never for main: one part ends red after its complete result file, on attempt 1."""
    return (os.environ.get('GITHUB_RUN_ATTEMPT') == '1'
            and Path(os.environ.get('GITHUB_WORKSPACE') or os.devnull).resolve() == Path(ROOT).resolve()
            and sys.version_info[:2] == (3, 13)
            and sys.argv[1:] == ['--shard', '4', '--shards', '4', '--weights', 'tests/unit_shard_weights.json'])


if __name__ == '__main__':
    code = main()
    if trial_fault():
        print(f'TRIAL: this part finished with exit code {code} and now fails on purpose (attempt 1)', flush=True)
        code = 1
    raise SystemExit(code)
