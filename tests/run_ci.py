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


def _emit_ci_error(message):
    if os.environ.get('GITHUB_ACTIONS') == 'true':
        escaped = message.replace('%', '%25').replace('\r', '%0D').replace('\n', '%0A')
        print('::error::' + escaped, flush=True)


def _fail_prerequisite(message):
    line = 'NATIVE PREREQUISITE FAILED: ' + message
    print(line, file=sys.stderr, flush=True)
    _emit_ci_error(line)
    raise NativePrerequisiteError(line)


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
    try:
        raw = json.loads(table_path.read_text(encoding='utf-8'))
    except (OSError, json.JSONDecodeError) as exc:
        _fail_prerequisite(f'shard weight table unreadable ({table_path}): {exc}')
    if not isinstance(raw, dict) or not isinstance(raw.get('weights'), dict) or not raw['weights']:
        _fail_prerequisite(f'invalid shard weight table ({table_path}): missing non-empty "weights" object')
    cleaned = {}
    for mod_name, value in raw['weights'].items():
        if not isinstance(mod_name, str) or not mod_name:
            _fail_prerequisite(f'invalid shard weight table ({table_path}): invalid module key {mod_name!r}')
        if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
            _fail_prerequisite(
                f'invalid shard weight table ({table_path}): non-positive weight for {mod_name!r}: {value!r}'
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


def run_recorded(suite, *, result_file, started_at, tested_sha, tree_clean):
    """Run ``suite`` and write the result file, for an interrupted run too: ``(result, whether it was written)``."""
    recorders = []

    def recorder(*arguments, **options):
        recorders.append(Recorder(*arguments, **options).listed(suite))
        return recorders[-1]

    written = False
    try:
        result = unittest.TextTestRunner(verbosity=2, resultclass=recorder).run(suite)
    finally:
        if recorders:
            run = os.environ.get('GITHUB_RUN_ID', '')
            try:
                junit_results.write(result_file, junit_results.document(
                    recorders[-1].document(), run_id='ci:' + run if junit_results.is_ci_run('ci:' + run) else None,
                    tested_sha=tested_sha, tree_clean=tree_clean, platform=platform.platform(),
                    python=platform.python_version(), started_at=started_at, finished_at=now()))
                written = True
            except OSError as error:
                # main() then does not end with 0: a passing run without its file must be noticed.
                print('The result file was not written: %s' % error, file=sys.stderr)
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
    parser.add_argument('--shards', type=int, help='Total number of shards (requires --shard).')
    parser.add_argument('--start-dir', metavar='DIR', help='Test discovery directory (default: tests/).')
    parser.add_argument('--result-file', metavar='PATH', help='Write the per-test result file here (default: dist/test-results.json).')
    parser.add_argument('--list-shards', action='store_true', help='Print deterministic shard assignments and exit.')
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
    if not (args.provision_only or args.list_shards or args.start_dir or args.shards):
        warn_outside_slot(os.environ, sys.stderr)
    # Absolute now: a test may change the working directory.
    result_file = Path(os.path.abspath(args.result_file)) if args.result_file else RESULT
    if not (args.provision_only or args.list_shards) and not discard_result(result_file):
        return 1

    if not args.list_shards and (args.shard is None) != (args.shards is None):
        parser.error('--shard and --shards must be given together')

    try:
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
        # Both read before anything of the suite is imported or run: a test may change the tree (R1).
        started_at = now()
        tested_sha, tree_clean = junit_results.checkout_state(ROOT)
        if args.native or args.shards is not None or args.list_shards:
            groups, full_suite = discover_module_groups(start_dir, fail_on_load_error=args.native)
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

        result, written = run_recorded(suite, result_file=result_file, started_at=started_at,
                                       tested_sha=tested_sha, tree_clean=tree_clean)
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

        return 0 if result.wasSuccessful() and written else 1
    except NativePrerequisiteError:
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
