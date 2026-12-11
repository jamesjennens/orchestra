"""Run the portable or sharded native CI suite and surface failures as CI annotations.

Native sharding co-locates module groups that share any test ID onto the same shard
(preserving discovery multiplicity while keeping shard test-ID sets pairwise disjoint)
and assigns weights from the checked-in ``REAL_BD_MODULES`` mapping for the repository
suite (never from per-module test counts or discovered test methods), so the shard
assignment is identical across runs and changes only when the module set changes. In
``--native`` mode, any skip classified as real-bd or not matched by an active anchored
rule on the explicit platform/optional-fixture allow-list fails loudly.
"""
import argparse
import ast
import collections
import errno
import hashlib
import os
import re
import shutil
import socket
import subprocess
import sys
import time
import tokenize
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

#: Modules prioritized first within their assigned native shard so regressions surface early.
PRIORITY_MODULES = ('test_coordinator_rules_endpoint',)

#: Deterministic module-level weights for balancing shards without depending on discovered
#: cases or test methods. Weight depends on the checked-in ``REAL_BD_MODULES`` mapping
#: (and whole-file real-bd source checks for external ``--start-dir`` suites), preserving
#: case-7 stability across 0-to-1 method transitions.
REAL_BD_MODULE_WEIGHT = 100
UNIT_MODULE_WEIGHT = 1

#: Real-bd fixture class names recognized by whole-file coverage audits and external suites.
REAL_BD_FIXTURE_CLASSES = frozenset((
    'RealBdLabelAliasTests',
    'RealBdCoordinatorAcceptanceTests',
    'RulesHelpers',
    'RealStackTests',
    'NativeInterfaceTests',
    'AgentApprovalIntegration',
    'FollowonCase',
    'TaskFilesOpsRealBdTests',
))

#: Checked-in mapping of repository ``tests/*.py`` modules that exercise real ``bd`` or a
#: scratch Dolt server. Kept in sync with every ``tests/*.py`` source by the whole-file
#: coverage pin in ``tests/test_native_ci.py``.
REAL_BD_MODULES = frozenset((
    'test_accept_pending_native',
    'test_agent_approval_credentials',
    'test_agent_approval_integration_560',
    'test_agent_attention_followups',
    'test_agent_lifetime_real_bd',
    'test_agent_md_assign_550',
    'test_agent_page_direct_contract_592',
    'test_agent_page_direct_parity_592',
    'test_agent_page_direct_service_592',
    'test_approval_basis_540_real_bd',
    'test_approval_basis_writers',
    'test_assignee_names_endpoint',
    'test_authority_block_followups',
    'test_bd_env_real_bd',
    'test_bd_label_aliases',
    'test_bd_refusals',
    'test_bd_write_flags',
    'test_capability_validate_real_bd',
    'test_checkpoint_carry_refusal',
    'test_checkpoint_real_bd',
    'test_checkpoint_wait_real_bd',
    'test_claim_held',
    'test_claim_limit',
    'test_claiming_real_bd',
    'test_closed_work_queue',
    'test_comment_attention_real_bd',
    'test_context_find_native',
    'test_context_pointers_real_bd',
    'test_coordinator_acceptance_real_bd',
    'test_coordinator_grant_real',
    'test_coordinator_http_wait',
    'test_coordinator_rules_endpoint',
    'test_credential_actor',
    'test_decision_attest',
    'test_delegation_recovery_native',
    'test_delegations_native',
    'test_description_bound',
    'test_export_line_separators_real_bd',
    'test_field_history_real_bd',
    'test_finding_work',
    'test_fixture_dolt_survival',
    'test_followon_admin',
    'test_followon_real_bd',
    'test_guidance_ack_move_real_bd',
    'test_host_reads',
    'test_http_delivery',
    'test_http_review_standards',
    'test_http_session_limits_real_bd',
    'test_http_state_restore_truth',
    'test_integrated_move_real_bd',
    'test_interface_duplicates_native',
    'test_interface_verification_native',
    'test_interfaces_native',
    'test_lanes_real_bd',
    'test_lifecycle_d2_native',
    'test_lifecycle_scope_real_bd',
    'test_lifecycle_voids_native',
    'test_merge_slot_real_bd',
    'test_open_items_gaps',
    'test_program_decisions',
    'test_program_lanes',
    'test_program_links',
    'test_program_view',
    'test_qualified_pointers',
    'test_raw_lifecycle_native',
    'test_read_cache_real_bd',
    'test_release_fresh_read',
    'test_requirement_baseline_real_bd',
    'test_requirement_owner_real_bd',
    'test_requirement_terminal_timeout_native',
    'test_retired_holder_lanes',
    'test_review_rounds_real_bd',
    'test_rooms_items_real_bd',
    'test_task_files_ops_real_bd',
    'test_task_files_real_bd',
    'test_task_files_ssh',
    'test_waits_real_bd',
    'test_web_coordinator_gaps',
    'test_web_guidance_http',
    'test_web_lifecycle_backup_native',
    'test_web_lifecycle_client_native',
    'test_web_lifecycle_cuts_native',
    'test_web_lifecycle_holds_native',
    'test_web_lifecycle_native',
    'test_web_lifecycle_strict_native',
    'test_web_merge_slot',
    'test_web_merge_slot_held',
    'test_web_records',
    'test_web_release_native',
    'test_web_task_assignment',
    'test_work_summary_native',
))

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


def classify_native_skip(reason, *, allow_second_loopback=True, allow_missing_browser=True):
    """Return the allow-list rule name if ``reason`` matches an active native CI rule, else None."""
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
    return None


def is_allowed_native_skip(reason, *, allow_second_loopback=True, allow_missing_browser=True):
    """Return True only when ``reason`` is not a real-bd skip and matches an active allow-list rule."""
    if is_real_bd_skip(reason):
        return False
    return (
        classify_native_skip(
            reason,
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


def iter_cases(suite):
    """Yield every leaf TestCase occurrence in ``suite`` in discovery order."""
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            yield from iter_cases(item)
        else:
            yield item


def read_python_source(source_path):
    """Read a Python source file with Python's PEP 263 encoding detection.

    Converts encoding/decoding failures into a named ``NativePrerequisiteError``
    rather than letting an uncaught ``UnicodeDecodeError`` or encoding ``SyntaxError``
    crash discovery.
    """
    path = Path(source_path)
    try:
        with tokenize.open(path) as handle:
            return handle.read()
    except (UnicodeDecodeError, LookupError, SyntaxError, OSError) as exc:
        _fail_prerequisite(
            f'source encoding/decode error in {path}: {exc.__class__.__name__}: {exc}'
        )


def _is_env_expr(node):
    if isinstance(node, ast.Name) and node.id == 'environ':
        return True
    if isinstance(node, ast.Attribute) and node.attr == 'environ':
        return True
    return False


def _is_const_str(node, value):
    return isinstance(node, ast.Constant) and node.value == value


def _reads_orchestra_bd_bin(node):
    if isinstance(node, ast.Call):
        func = node.func
        args = node.args
        if args and _is_const_str(args[0], 'ORCHESTRA_BD_BIN'):
            if isinstance(func, ast.Attribute) and func.attr == 'get' and _is_env_expr(func.value):
                return True
            if (isinstance(func, ast.Attribute) and func.attr == 'getenv') or (
                isinstance(func, ast.Name) and func.id == 'getenv'
            ):
                return True
    if isinstance(node, ast.Subscript) and isinstance(node.ctx, ast.Load):
        if _is_env_expr(node.value) and _is_const_str(node.slice, 'ORCHESTRA_BD_BIN'):
            return True
    if isinstance(node, ast.Compare) and _is_const_str(node.left, 'ORCHESTRA_BD_BIN'):
        if any(isinstance(op, (ast.In, ast.NotIn)) for op in node.ops):
            if any(_is_env_expr(comp) for comp in node.comparators):
                return True
    return False


def _starts_scratch_dolt(node):
    if isinstance(node, (ast.List, ast.Tuple)):
        if any(_is_const_str(elt, 'sql-server') for elt in node.elts):
            for elt in node.elts:
                if _is_const_str(elt, 'sql-server'):
                    continue
                if 'dolt' in ast.dump(elt).lower():
                    return True
    return False


def _subprocess_call_name(node):
    func = node.func
    if isinstance(func, ast.Attribute):
        return func.attr
    if isinstance(func, ast.Name):
        return func.id
    return ''


def _scan_ast_real_bd(tree, *, _depth=0):
    """Return sorted reasons why a parsed module AST uses real-bd fixtures or a scratch Dolt."""
    reasons = set()
    str_bindings = {}
    written_scripts = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    str_bindings[target.id] = node.value.value
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == 'write_text':
            if isinstance(node.func.value, ast.Name) and node.args:
                arg0 = node.args[0]
                if isinstance(arg0, ast.Constant) and isinstance(arg0.value, str):
                    written_scripts[node.func.value.id] = arg0.value
                elif isinstance(arg0, ast.Name) and arg0.id in str_bindings:
                    written_scripts[node.func.value.id] = str_bindings[arg0.id]

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            if any(alias.name == 'test_bd_label_aliases' for alias in node.names):
                reasons.add('import:test_bd_label_aliases')
        elif isinstance(node, ast.ImportFrom):
            if node.module == 'test_bd_label_aliases':
                reasons.add('from:test_bd_label_aliases')
            for alias in node.names:
                if alias.name in REAL_BD_FIXTURE_CLASSES:
                    reasons.add(f'fixture:{alias.name}')
        elif isinstance(node, ast.ClassDef):
            if node.name in REAL_BD_FIXTURE_CLASSES:
                reasons.add(f'fixture:{node.name}')
        elif isinstance(node, ast.Name) and node.id in REAL_BD_FIXTURE_CLASSES:
            reasons.add(f'fixture:{node.id}')
        elif isinstance(node, ast.Attribute) and node.attr in REAL_BD_FIXTURE_CLASSES:
            reasons.add(f'fixture:{node.attr}')
        elif _reads_orchestra_bd_bin(node):
            reasons.add('env:ORCHESTRA_BD_BIN')
        elif _starts_scratch_dolt(node):
            reasons.add('dolt:sql-server')
        elif _depth == 0 and isinstance(node, ast.Call):
            if _subprocess_call_name(node) in ('Popen', 'run', 'call', 'check_call', 'check_output') and node.args:
                cmd_arg = node.args[0]
                if isinstance(cmd_arg, (ast.List, ast.Tuple)):
                    elts = cmd_arg.elts
                    child_codes = []
                    for idx, elt in enumerate(elts[:-1]):
                        if _is_const_str(elt, '-c'):
                            nxt = elts[idx + 1]
                            if isinstance(nxt, ast.Constant) and isinstance(nxt.value, str):
                                child_codes.append(nxt.value)
                            elif isinstance(nxt, ast.Name) and nxt.id in str_bindings:
                                child_codes.append(str_bindings[nxt.id])
                    for elt in elts:
                        var_name = None
                        if isinstance(elt, ast.Name):
                            var_name = elt.id
                        elif (
                            isinstance(elt, ast.Call)
                            and isinstance(elt.func, ast.Name)
                            and elt.func.id == 'str'
                            and len(elt.args) == 1
                            and isinstance(elt.args[0], ast.Name)
                        ):
                            var_name = elt.args[0].id
                        if var_name and var_name in written_scripts:
                            child_codes.append(written_scripts[var_name])
                    for code in child_codes:
                        try:
                            sub_tree = ast.parse(code)
                        except SyntaxError:
                            continue
                        for sub_reason in _scan_ast_real_bd(sub_tree, _depth=_depth + 1):
                            reasons.add(f'child:{sub_reason}')
    return tuple(sorted(reasons))


def scan_real_bd_source(source_path):
    """Scan a whole Python source file for real-bd fixture use, returning matched reasons.

    Reads the file using PEP 263 encoding detection (``read_python_source``) and inspects
    the entire AST (not just module level) for fixture class names, ``test_bd_label_aliases``
    imports, ``ORCHESTRA_BD_BIN`` environment reads, or starting a scratch Dolt server
    (including child scripts). Never triggers on method names like ``_await_server``.
    """
    if source_path is None:
        return ()
    source_text = read_python_source(source_path)
    try:
        tree = ast.parse(source_text, filename=str(source_path))
    except SyntaxError:
        return ()
    return _scan_ast_real_bd(tree)


def source_uses_real_bd(source_path):
    """Return True if ``source_path`` uses a real-bd fixture or starts a scratch Dolt."""
    return bool(scan_real_bd_source(source_path))


def _resolve_group_source_paths(start_path, group_name, modules):
    paths = []
    seen = set()

    def add(candidate):
        if candidate is None:
            return
        path = Path(candidate)
        if not path.is_file():
            return
        resolved = path.resolve()
        if resolved not in seen:
            seen.add(resolved)
            paths.append(resolved)

    if '+' not in group_name:
        add(start_path.joinpath(*group_name.split('.')).with_suffix('.py'))
    for mod_name in (group_name, *modules):
        if '+' not in mod_name:
            add(start_path.joinpath(*mod_name.split('.')).with_suffix('.py'))
        mod_obj = sys.modules.get(mod_name)
        mod_file = getattr(mod_obj, '__file__', None)
        if mod_file:
            add(mod_file)
    return tuple(paths)


def _is_real_bd_class(cls):
    mro_names = {base.__name__ for base in getattr(cls, '__mro__', ())}
    return bool(mro_names & REAL_BD_FIXTURE_CLASSES)


def discover_module_groups(start_dir, *, fail_on_load_error=False):
    """Discover top-level module suites and return deterministic module group descriptors.

    Preserves all discoverable occurrences (including duplicate test IDs imported into
    another test module) and keeps each module's complete discovered group together.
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
                failed_tests.append(case.id())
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

    repo_tests_dir = (ROOT / 'tests').resolve()
    single_mods = {mods[0] for mods, _, _ in raw_groups if len(mods) == 1}
    groups = []
    for mods, cases, top in raw_groups:
        if len(mods) == 1:
            name = mods[0]
        else:
            own = [mod for mod in mods if mod not in single_mods]
            name = own[0] if len(own) == 1 else '+'.join(sorted(mods))
        classes = list(dict.fromkeys(case.__class__ for case in cases))
        bd_classes = sum(1 for cls in classes if _is_real_bd_class(cls))
        bd_cases = sum(1 for case in cases if _is_real_bd_class(case.__class__))
        # Derive real-bd weight from the checked-in REAL_BD_MODULES mapping for the
        # repository tests/ suite (and whole-file PEP 263 source scanning for external
        # --start-dir suites), never from discovered case counts or test methods, so
        # adding/removing test methods—including 0-to-1 transitions—moves no group.
        if start_path == repo_tests_dir:
            has_real_bd = any(mod in REAL_BD_MODULES for mod in (name, *mods))
        else:
            source_paths = _resolve_group_source_paths(start_path, name, mods)
            has_real_bd = any(
                (path.parent == repo_tests_dir and path.stem in REAL_BD_MODULES)
                or (path.parent != repo_tests_dir and source_uses_real_bd(path))
                for path in source_paths
            )
        weight = REAL_BD_MODULE_WEIGHT if has_real_bd else UNIT_MODULE_WEIGHT
        case_ids = tuple(case.id() for case in cases)
        groups.append({
            'name': name,
            'modules': tuple(mods),
            'has_real_bd': has_real_bd,
            'weight': weight,
            'bd_classes': bd_classes,
            'bd_cases': bd_cases,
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
    Uses LPT over co-located clusters with module-level weights derived from the
    checked-in ``REAL_BD_MODULES`` mapping (never per-module test counts, discovered
    test methods, or case IDs) and deterministic SHA-256 tie-breaking on canonical
    module names. The assignment is therefore identical across runs and changes only
    when the module set (or cross-module shared-ID clustering) changes;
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
    parser.add_argument('--list-shards', action='store_true', help='Print deterministic shard assignments and exit.')
    return parser


def _ensure_sys_path():
    root_str = str(ROOT)
    if root_str not in sys.path:
        sys.path.insert(0, root_str)


def main(argv=None):
    parser = _build_parser()
    args = parser.parse_args(argv)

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

        result = unittest.TextTestRunner(verbosity=2).run(suite)
        elapsed = time.monotonic() - started
        real_bd_skips = [(case, reason) for case, reason in result.skipped if is_real_bd_skip(reason)]
        allowed_skip_counts = collections.Counter()
        disallowed_skips = []
        for case, reason in result.skipped:
            if is_real_bd_skip(reason) or not is_allowed_native_skip(
                reason,
                allow_second_loopback=allow_second_loopback_skip,
                allow_missing_browser=allow_missing_browser_skip,
            ):
                disallowed_skips.append((case, reason))
            else:
                rule = classify_native_skip(
                    reason,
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
        print('\nCI summary: ' + ' '.join(parts), flush=True)

        if args.native and (real_bd_skips or disallowed_skips):
            other_unlisted = [(case, reason) for case, reason in disallowed_skips if not is_real_bd_skip(reason)]
            if real_bd_skips and not other_unlisted:
                sample = '; '.join(f'{case.id()}: {reason}' for case, reason in real_bd_skips[:5])
                _fail_prerequisite(f'real-bd skips detected ({len(real_bd_skips)} skipped): {sample}')
            elif other_unlisted and not real_bd_skips:
                sample = '; '.join(f'{case.id()}: {reason}' for case, reason in other_unlisted[:5])
                _fail_prerequisite(f'unlisted native skips detected ({len(other_unlisted)} skipped): {sample}')
            else:
                sample = '; '.join(f'{case.id()}: {reason}' for case, reason in disallowed_skips[:5])
                _fail_prerequisite(
                    f'real-bd skips ({len(real_bd_skips)}) and unlisted native skips '
                    f'({len(other_unlisted)}) detected: {sample}'
                )

        return 0 if result.wasSuccessful() else 1
    except NativePrerequisiteError:
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
