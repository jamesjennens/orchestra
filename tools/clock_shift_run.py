#!/usr/bin/env python3
"""Run Orchestra/kittrial unittest modules under a +N-day wall-clock shift (kittrial-5bb.681).

Executes each unittest module in a fresh child process with
tools/clock_shift/sitecustomize.py activated via PYTHONPATH and
KITTRIAL_CLOCK_SHIFT_DAYS, verifies a per-child activation proof marker
(failing closed as SHIM_NOT_ACTIVE if absent or invalid), enforces
per-module timeouts (killing the POSIX process group) and a total
monotonic budget, and classifies shift-only failures using the 3-step
S1 (shifted) -> U1 (unshifted) -> S2 (shifted confirmation) rule.

Also exposes the full-tree AST wall-clock reader scanner and manifest
drift-guard validator used by tests/test_clock_shift_guard.py.
"""
import sys
if sys.version_info < (3, 10):
    # Before every other import, and in syntax Python 3.6 reads: an older interpreter failed in
    # an import further down, with a traceback that hid the cause (kittrial-5bb.191).
    sys.stderr.write('clock_shift_run.py needs Python 3.10 or newer and was started with Python %d.%d.%d (%s). '
                     'Nothing was carried out. Run it with Python 3.10 or newer.\n'
                     % (sys.version_info[0], sys.version_info[1], sys.version_info[2], sys.executable))
    sys.exit(2)
import argparse
import ast
import importlib
import importlib.machinery
import json
import math
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import tempfile
import time
import unittest
import unittest.case

REPO_ROOT = Path(__file__).resolve().parents[1]
SHIM_DIR = REPO_ROOT / 'tools' / 'clock_shift'
DEFAULT_MANIFEST = SHIM_DIR / 'modules.json'
DEFAULT_ALLOWLIST = SHIM_DIR / 'allowlist.json'

ENV_DAYS = 'KITTRIAL_CLOCK_SHIFT_DAYS'
ENV_PROOF_DIR = 'KITTRIAL_CLOCK_SHIFT_PROOF_DIR'
PORTABLE_STRIP_ENV = ('ORCHESTRA_BD_BIN', 'ORCHESTRA_MEMBERSHIP_TEST_ROOT')

FAIL_HEADER_RE = re.compile(r'^(?:FAIL|ERROR): ([^\s]+) \(([^)]+)\)', re.MULTILINE)
RAN_COUNT_RE = re.compile(r'^Ran (\d+) tests? in ', re.MULTILINE)
SKIPPED_LINE_RE = re.compile(r'^([^\s]+) \(([^)]+)\)(?:\r?\n[^\n]*)? \.\.\. skipped\b', re.MULTILINE)
TEST_START_RE = re.compile(r'^([^\s]+) \(([^)]+)\)(?:\r?\n[^\n]*)? \.\.\.(?:\s|$)', re.MULTILINE)

EXIT_ONE_STATUSES = (
    'CLOCK_BOMB',
    'PREEXISTING_FAILURE',
    'SHIM_NOT_ACTIVE',
    'CONFIRMATION_FAILED',
    'TIMEOUT',
    'BUDGET_EXCEEDED',
    'STALE_ALLOWLIST',
)
WARNING_STATUSES = ('FLAKY', 'ALLOWLISTED_BOMB')


class ConfigError(Exception):
    """Invalid CLI option, manifest schema, or allowlist schema (exit code 2)."""


def _realpath_key(path_text):
    return os.path.normcase(os.path.realpath(path_text))


def _dedupe_paths(entries):
    seen = set()
    result = []
    for entry in entries:
        if not entry:
            continue
        key = _realpath_key(entry)
        if key not in seen:
            seen.add(key)
            result.append(entry)
    return result


def build_child_env(base_env, repo_root, shim_dir, shifted, days=None, proof_dir=None, portable=False):
    """Build the environment dict for a shifted or unshifted child test process."""
    env = dict(base_env)
    env['PYTHONDONTWRITEBYTECODE'] = '1'
    env.pop(ENV_DAYS, None)
    env.pop(ENV_PROOF_DIR, None)
    if portable:
        for key in PORTABLE_STRIP_ENV:
            env.pop(key, None)

    shim_key = _realpath_key(str(shim_dir))
    existing = [p for p in env.get('PYTHONPATH', '').split(os.pathsep) if p]
    filtered = [p for p in existing if _realpath_key(p) != shim_key]

    repo_entries = [str(repo_root), str(repo_root / 'tests')]
    if shifted:
        entries = _dedupe_paths([str(shim_dir)] + repo_entries + filtered)
        env[ENV_DAYS] = str(days)
        if proof_dir is not None:
            env[ENV_PROOF_DIR] = str(proof_dir)
    else:
        entries = _dedupe_paths(repo_entries + filtered)
    env['PYTHONPATH'] = os.pathsep.join(entries)
    return env


def _normalize_test_id(method, qual):
    if qual.endswith('.' + method):
        return qual
    return '%s.%s' % (qual, method)


def parse_unittest_failures(output):
    """Return sorted list of failing/erroring unittest method IDs from unittest output."""
    found = set()
    for match in FAIL_HEADER_RE.finditer(output or ''):
        found.add(_normalize_test_id(match.group(1), match.group(2)))
    return sorted(found)


def parse_unittest_skipped(output):
    """Return sorted list of skipped unittest method IDs from unittest -v output."""
    found = set()
    for match in SKIPPED_LINE_RE.finditer(output or ''):
        found.add(_normalize_test_id(match.group(1), match.group(2)))
    return sorted(found)


def parse_unittest_ran_count(output):
    match = RAN_COUNT_RE.search(output or '')
    return int(match.group(1)) if match else 0


def parse_unittest_has_summary(output):
    return bool(RAN_COUNT_RE.search(output or ''))


def parse_unittest_started(output):
    """Return sorted list of test method IDs observed starting in unittest -v output."""
    found = set()
    for match in TEST_START_RE.finditer(output or ''):
        found.add(_normalize_test_id(match.group(1), match.group(2)))
    return sorted(found)


def _verify_proof_dir_markers(proof_dir, child_pid, requested_days):
    """Verify per-child activation proof markers in proof_dir.

    Returns (ok, activated_pids, error_reason, valid_markers_by_name).
    """
    expected_delta = float(requested_days) * 86400.0
    if not os.path.isdir(proof_dir):
        return False, [], 'proof directory missing', {}
    markers = []
    valid_markers = {}
    for name in sorted(os.listdir(proof_dir)):
        if name.startswith('.tmp-') or not name.endswith('.json'):
            continue
        path = os.path.join(proof_dir, name)
        try:
            with open(path, 'r', encoding='utf-8') as handle:
                data = json.load(handle)
        except Exception as exc:
            return False, [], 'malformed proof marker %s: %s' % (name, exc), {}
        if not isinstance(data, dict):
            return False, [], 'non-object proof marker %s' % name, {}
        try:
            pid = int(data['pid'])
            days = float(data['days'])
            unshifted = float(data['unshifted_epoch'])
            shifted = float(data['shifted_epoch'])
            delta = float(data['delta_seconds'])
        except (KeyError, TypeError, ValueError) as exc:
            return False, [], 'incomplete proof marker %s: %s' % (name, exc), {}
        if not (math.isfinite(days) and math.isfinite(unshifted)
                and math.isfinite(shifted) and math.isfinite(delta)):
            return False, [], 'non-finite values in proof marker %s' % name, {}
        if abs(days - float(requested_days)) > 1e-9:
            return False, [], 'proof marker %s days=%r != requested %r' % (name, days, requested_days), {}
        if abs(delta - expected_delta) > 5.0:
            return False, [], 'proof marker %s delta_seconds=%r != expected %r' % (name, delta, expected_delta), {}
        if abs((shifted - unshifted) - expected_delta) > 5.0:
            return False, [], 'proof marker %s epoch diff=%r != expected %r' % (name, shifted - unshifted, expected_delta), {}
        markers.append(pid)
        valid_markers[name] = pid
    activated_pids = sorted(set(markers))
    if child_pid not in activated_pids:
        return False, activated_pids, 'missing activation proof marker for child pid %d' % child_pid, valid_markers
    return True, activated_pids, '', valid_markers


def verify_proof_dir(proof_dir, child_pid, requested_days):
    """Verify per-child activation proof markers in proof_dir.

    Returns (ok, activated_pids, error_reason).
    """
    ok, activated_pids, err, _ = _verify_proof_dir_markers(proof_dir, child_pid, requested_days)
    return ok, activated_pids, err


def _terminate_process_tree(proc, grace_seconds=5.0):
    if os.name == 'posix':
        pgid = proc.pid
        try:
            os.killpg(pgid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            pass
        grace_deadline = time.monotonic() + float(grace_seconds)
        group_alive = True
        while time.monotonic() < grace_deadline:
            step = min(0.05, max(0.01, grace_deadline - time.monotonic()))
            if proc.poll() is None:
                try:
                    proc.wait(timeout=step)
                except subprocess.TimeoutExpired:
                    pass
            else:
                time.sleep(step)
            try:
                os.killpg(pgid, 0)
            except (ProcessLookupError, PermissionError):
                group_alive = False
                break
        if not group_alive and proc.poll() is not None:
            return
        try:
            os.killpg(pgid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
        try:
            proc.wait(timeout=5.0)
        except subprocess.TimeoutExpired:
            pass
        reap_deadline = time.monotonic() + 1.0
        while time.monotonic() < reap_deadline:
            try:
                os.killpg(pgid, 0)
            except (ProcessLookupError, PermissionError):
                break
            time.sleep(0.05)
    else:
        try:
            proc.terminate()
        except OSError:
            pass
        try:
            proc.wait(timeout=float(grace_seconds))
            return
        except subprocess.TimeoutExpired:
            pass
        try:
            proc.kill()
        except OSError:
            pass
        try:
            proc.wait(timeout=5.0)
        except subprocess.TimeoutExpired:
            pass


def _own_result_test_id(test):
    if hasattr(test, 'id'):
        return test.id()
    return str(test)


def _is_unittest_subtest(test):
    subtest_cls = getattr(unittest.case, '_SubTest', None)
    return subtest_cls is not None and isinstance(test, subtest_cls)


class _StructuredTestResult(unittest.TextTestResult):
    """Direct unittest result collector tracking terminal per-test & subTest outcomes."""

    def __init__(self, stream, descriptions, verbosity):
        super(_StructuredTestResult, self).__init__(stream, descriptions, verbosity)
        self.started_ids = set()
        self.succeeded_ids = set()
        self.succeeded_modules = {}
        self.succeeded_classes = {}
        self.failed_ids = set()
        self.skipped_ids = set()
        self.subtest_skipped_ids = set()
        self.expected_failure_ids = set()

    def startTest(self, test):
        super(_StructuredTestResult, self).startTest(test)
        self.started_ids.add(_own_result_test_id(test))

    def addSuccess(self, test):
        super(_StructuredTestResult, self).addSuccess(test)
        tid = _own_result_test_id(test)
        self.succeeded_ids.add(tid)
        cls = getattr(test, '__class__', None)
        mod_name = getattr(cls, '__module__', None)
        if isinstance(mod_name, str) and mod_name:
            self.succeeded_modules[tid] = mod_name
        qual_name = getattr(cls, '__qualname__', None)
        if isinstance(mod_name, str) and mod_name and isinstance(qual_name, str) and qual_name:
            self.succeeded_classes[tid] = '%s.%s' % (mod_name, qual_name)

    def addError(self, test, err):
        super(_StructuredTestResult, self).addError(test, err)
        self.failed_ids.add(_own_result_test_id(test))

    def addFailure(self, test, err):
        super(_StructuredTestResult, self).addFailure(test, err)
        self.failed_ids.add(_own_result_test_id(test))

    def addUnexpectedSuccess(self, test):
        super(_StructuredTestResult, self).addUnexpectedSuccess(test)
        self.failed_ids.add(_own_result_test_id(test))

    def addSkip(self, test, reason):
        super(_StructuredTestResult, self).addSkip(test, reason)
        if _is_unittest_subtest(test):
            self.subtest_skipped_ids.add(_own_result_test_id(test.test_case))
        else:
            self.skipped_ids.add(_own_result_test_id(test))

    def addExpectedFailure(self, test, err):
        super(_StructuredTestResult, self).addExpectedFailure(test, err)
        self.expected_failure_ids.add(_own_result_test_id(test))

    def addSubTest(self, test, subtest, err):
        super(_StructuredTestResult, self).addSubTest(test, subtest, err)
        owner = test.test_case if _is_unittest_subtest(test) else test
        owner_id = _own_result_test_id(owner)
        if err is not None:
            exc_type = err[0] if isinstance(err, tuple) and err else None
            if isinstance(exc_type, type) and issubclass(exc_type, unittest.SkipTest):
                self.subtest_skipped_ids.add(owner_id)
            else:
                self.failed_ids.add(owner_id)


def _iter_suite_tests(suite):
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            for sub in _iter_suite_tests(item):
                yield sub
        else:
            yield item


class _ModuleTrackingTestLoader(unittest.TestLoader):
    """TestLoader tracking _FailedTest IDs produced by a failed direct load of requested_module."""

    def __init__(self, requested_module):
        super(_ModuleTrackingTestLoader, self).__init__()
        self._requested_module = requested_module
        self._load_depth = 0
        self._entered_requested_module = False
        self.direct_load_failed_ids = set()

    def loadTestsFromModule(self, module, *args, **kws):
        if self._load_depth == 1:
            self._entered_requested_module = True
        return super(_ModuleTrackingTestLoader, self).loadTestsFromModule(
            module, *args, **kws
        )

    def loadTestsFromName(self, name, module=None):
        is_direct = (
            self._load_depth == 0
            and module is None
            and name == self._requested_module
        )
        self._load_depth += 1
        try:
            suite = super(_ModuleTrackingTestLoader, self).loadTestsFromName(
                name, module=module
            )
        finally:
            self._load_depth -= 1
        if is_direct and not self._entered_requested_module:
            for test in _iter_suite_tests(suite):
                tid = _own_result_test_id(test)
                if tid.startswith('unittest.loader._FailedTest.'):
                    self.direct_load_failed_ids.add(tid)
        return suite


def _run_module_child(result_path, module):
    """Run one unittest module directly and atomically emit its structured result JSON."""
    script_dir_key = _realpath_key(str(Path(__file__).resolve().parent))
    if sys.path and _realpath_key(sys.path[0]) == script_dir_key:
        if getattr(sys.flags, 'isolated', 0):
            sys.path.pop(0)
        else:
            sys.path[0] = ''
    sys.argv = ['unittest', '-v', module]
    loader = _ModuleTrackingTestLoader(module)
    runner = unittest.TextTestRunner(verbosity=2, resultclass=_StructuredTestResult)
    program = unittest.TestProgram(
        module=None,
        argv=['unittest', '-v', module],
        testRunner=runner,
        testLoader=loader,
        exit=False,
    )
    res = program.result
    terminal_success = sorted(
        res.succeeded_ids
        - res.failed_ids
        - res.skipped_ids
        - res.subtest_skipped_ids
        - res.expected_failure_ids
    )
    terminal_success_set = set(terminal_success)
    succeeded_modules = sorted({
        res.succeeded_modules[tid]
        for tid in terminal_success_set
        if tid in res.succeeded_modules
    })
    succeeded_classes = sorted({
        res.succeeded_classes[tid]
        for tid in terminal_success_set
        if tid in res.succeeded_classes
    })
    writer_pid = os.getpid()
    raw_shift_days = getattr(sys, '_kittrial_clock_shift_days', None)
    shift_days = (
        float(raw_shift_days)
        if isinstance(raw_shift_days, (int, float))
        and not isinstance(raw_shift_days, bool)
        and math.isfinite(float(raw_shift_days))
        else None
    )
    raw_proof_file = getattr(sys, '_kittrial_clock_shift_proof_file', None)
    activation_proof = raw_proof_file if isinstance(raw_proof_file, str) and raw_proof_file else None
    payload = {
        'writer_pid': writer_pid,
        'shift_days': shift_days,
        'activation_proof': activation_proof,
        'suite_completed': True,
        'was_successful': bool(res.wasSuccessful()),
        'tests_run': int(res.testsRun),
        'started': sorted(res.started_ids),
        'succeeded': terminal_success,
        'succeeded_modules': succeeded_modules,
        'succeeded_classes': succeeded_classes,
        'direct_load_failed': sorted(loader.direct_load_failed_ids),
        'failures': sorted(res.failed_ids),
        'skipped': sorted(res.skipped_ids),
        'subtest_skipped': sorted(res.subtest_skipped_ids),
        'expected_failures': sorted(res.expected_failure_ids),
    }
    tmp_path = '%s.%d.tmp' % (result_path, writer_pid)
    with open(tmp_path, 'w', encoding='utf-8') as handle:
        json.dump(payload, handle, sort_keys=True)
        handle.flush()
    os.replace(tmp_path, result_path)
    return 0 if res.wasSuccessful() else 1


def run_module_once(module, env, timeout_seconds, python_flags=None, cwd=None):
    """Run one unittest module in a fresh child process with process-group timeout."""
    result_dir = tempfile.mkdtemp(prefix='clock-shift-result-')
    if os.name == 'posix':
        os.chmod(result_dir, 0o700)
    result_path = os.path.join(result_dir, 'result.json')
    cmd = [sys.executable]
    if python_flags:
        cmd.extend(python_flags)
    cmd.extend(['-X', 'utf8', str(Path(__file__).resolve()), '--_run-module', result_path, module])
    popen_kwargs = {
        'stdout': subprocess.PIPE,
        'stderr': subprocess.PIPE,
        'env': env,
        'cwd': str(cwd or REPO_ROOT),
    }
    if os.name == 'posix':
        popen_kwargs['start_new_session'] = True

    started = time.monotonic()
    timed_out = False
    structured = None
    writer_pid = None
    writer_pid_mismatch = False
    try:
        proc = subprocess.Popen(cmd, **popen_kwargs)
        try:
            out_bytes, err_bytes = proc.communicate(timeout=max(0.05, float(timeout_seconds)))
        except subprocess.TimeoutExpired:
            timed_out = True
            _terminate_process_tree(proc)
            try:
                out_bytes, err_bytes = proc.communicate(timeout=2.0)
            except subprocess.TimeoutExpired:
                out_bytes, err_bytes = b'', b''
        if not timed_out and os.path.isfile(result_path):
            try:
                with open(result_path, 'r', encoding='utf-8') as handle:
                    data = json.load(handle)
                if isinstance(data, dict) and data.get('suite_completed') is True:
                    raw_pid = data.get('writer_pid')
                    if isinstance(raw_pid, int) and not isinstance(raw_pid, bool):
                        writer_pid = raw_pid
                        if raw_pid == proc.pid:
                            structured = data
                        else:
                            writer_pid_mismatch = True
                    else:
                        writer_pid_mismatch = True
            except Exception:
                structured = None
    finally:
        shutil.rmtree(result_dir, ignore_errors=True)

    elapsed = time.monotonic() - started
    stdout_text = out_bytes.decode('utf-8', errors='replace') if out_bytes else ''
    stderr_text = err_bytes.decode('utf-8', errors='replace') if err_bytes else ''
    combined = (stdout_text + '\n' + stderr_text) if stdout_text else stderr_text
    if structured is not None:
        raw_was_successful = structured.get('was_successful')
        was_successful = raw_was_successful if isinstance(raw_was_successful, bool) else None
        suite_completed = True
        ran_tests = int(structured.get('tests_run', 0))
        ran_summary = True
        failures = list(structured.get('failures', []))
        skipped = list(structured.get('skipped', []))
        subtest_skipped = list(structured.get('subtest_skipped', []))
        started_tests = list(structured.get('started', []))
        succeeded = list(structured.get('succeeded', []))
        succeeded_modules = list(structured.get('succeeded_modules', []))
        succeeded_classes = list(structured.get('succeeded_classes', []))
        direct_load_failed = list(structured.get('direct_load_failed', []))
        raw_shift_days = structured.get('shift_days')
        shift_days = (
            float(raw_shift_days)
            if isinstance(raw_shift_days, (int, float))
            and not isinstance(raw_shift_days, bool)
            and math.isfinite(float(raw_shift_days))
            else None
        )
        raw_proof = structured.get('activation_proof')
        activation_proof = raw_proof if isinstance(raw_proof, str) and raw_proof else None
        if was_successful is None:
            exit_contradicts_result = True
        else:
            expected_rc = 0 if was_successful else 1
            exit_contradicts_result = (
                proc.returncode != expected_rc
                or (was_successful and bool(failures))
            )
    else:
        was_successful = None
        suite_completed = False
        ran_tests = 0
        ran_summary = False
        failures = []
        skipped = []
        subtest_skipped = []
        started_tests = []
        succeeded = []
        succeeded_modules = []
        succeeded_classes = []
        direct_load_failed = []
        shift_days = None
        activation_proof = None
        exit_contradicts_result = False
    return {
        'pid': proc.pid,
        'writer_pid': writer_pid,
        'writer_pid_mismatch': writer_pid_mismatch,
        'shift_days': shift_days,
        'activation_proof': activation_proof,
        'publisher_not_activated': False,
        'returncode': proc.returncode,
        'timed_out': timed_out,
        'elapsed_seconds': round(elapsed, 3),
        'stdout': stdout_text,
        'stderr': stderr_text,
        'combined': combined,
        'suite_completed': suite_completed,
        'was_successful': was_successful,
        'exit_contradicts_result': exit_contradicts_result,
        'ran_tests': ran_tests,
        'ran_summary': ran_summary,
        'failures': failures,
        'skipped': skipped,
        'subtest_skipped': subtest_skipped,
        'started_tests': started_tests,
        'succeeded': succeeded,
        'succeeded_modules': succeeded_modules,
        'succeeded_classes': succeeded_classes,
        'direct_load_failed': direct_load_failed,
    }


def discover_module_test_ids(module, env, timeout_seconds=30.0, cwd=None):
    """Return (set_of_test_ids_or_None, timed_out) defined in module (in a clean child)."""
    script = (
        'import json, sys, unittest\n'
        'loader = unittest.TestLoader()\n'
        'suite = loader.loadTestsFromName(sys.argv[1])\n'
        'ids = []\n'
        'def walk(s):\n'
        '    for item in s:\n'
        '        if isinstance(item, unittest.TestSuite):\n'
        '            walk(item)\n'
        '        else:\n'
        '            ids.append(item.id())\n'
        'walk(suite)\n'
        'print(json.dumps(ids))\n'
    )
    popen_kwargs = {
        'stdout': subprocess.PIPE,
        'stderr': subprocess.PIPE,
        'env': env,
        'cwd': str(cwd or REPO_ROOT),
    }
    if os.name == 'posix':
        popen_kwargs['start_new_session'] = True
    proc = subprocess.Popen(
        [sys.executable, '-X', 'utf8', '-c', script, module],
        **popen_kwargs
    )
    try:
        out_bytes, _ = proc.communicate(timeout=max(0.05, float(timeout_seconds)))
    except subprocess.TimeoutExpired:
        _terminate_process_tree(proc)
        try:
            proc.communicate(timeout=2.0)
        except subprocess.TimeoutExpired:
            pass
        return None, True
    if proc.returncode != 0:
        return None, False
    try:
        return set(json.loads(out_bytes.decode('utf-8'))), False
    except Exception:
        return None, False


def load_allowlist(path):
    """Load and schema-validate allowlist.json. Raises ConfigError on error."""
    try:
        raw = Path(path).read_text(encoding='utf-8')
        data = json.loads(raw)
    except Exception as exc:
        raise ConfigError('cannot read allowlist %s: %s' % (path, exc))
    if not isinstance(data, dict):
        raise ConfigError('allowlist %s must be a JSON object' % path)
    validated = {}
    for test_id, entry in data.items():
        if not isinstance(test_id, str) or not test_id.strip():
            raise ConfigError('allowlist key must be a non-empty test ID string')
        parts = test_id.split('.')
        if len(parts) < 3 or any(not p for p in parts):
            raise ConfigError(
                'allowlist key %r must be a full test method ID (module.Class.test_method), '
                'never a whole module' % test_id
            )
        if not isinstance(entry, dict):
            raise ConfigError('allowlist entry for %r must be a JSON object' % test_id)
        reason = entry.get('reason')
        added_in = entry.get('added_in')
        if not isinstance(reason, str) or not reason.strip():
            raise ConfigError('allowlist entry for %r requires a non-empty string "reason"' % test_id)
        if not isinstance(added_in, str) or not added_in.strip():
            raise ConfigError('allowlist entry for %r requires a non-empty string "added_in"' % test_id)
        validated[test_id] = {'reason': reason.strip(), 'added_in': added_in.strip()}
    return validated


def _is_valid_module_name(module_name):
    if not isinstance(module_name, str) or not module_name:
        return False
    parts = module_name.split('.')
    return all(part.isidentifier() for part in parts)


def load_manifest(path):
    """Load and validate schema of modules.json. Raises ConfigError on error."""
    try:
        raw = Path(path).read_text(encoding='utf-8')
        data = json.loads(raw)
    except Exception as exc:
        raise ConfigError('cannot read manifest %s: %s' % (path, exc))
    if not isinstance(data, dict):
        raise ConfigError('manifest %s must be a JSON object' % path)
    for key in ('fast', 'extended'):
        if key not in data or not isinstance(data[key], list):
            raise ConfigError('manifest %s missing list field %r' % (path, key))
        for idx, entry in enumerate(data[key]):
            if not isinstance(entry, dict):
                raise ConfigError('manifest %s %s[%d] must be a JSON object' % (path, key, idx))
            mod = entry.get('module')
            if not _is_valid_module_name(mod):
                raise ConfigError(
                    'manifest %s %s[%d] missing valid module name %r' % (path, key, idx, mod)
                )
            if 'covers' in entry:
                covers = entry['covers']
                if not isinstance(covers, list) or any(not isinstance(c, str) or not c.strip() for c in covers):
                    raise ConfigError(
                        'manifest %s %s[%d] (%s) "covers" must be a list of non-empty strings'
                        % (path, key, idx, mod)
                    )
            if 'timeout_seconds' in entry:
                timeout_val = entry['timeout_seconds']
                if isinstance(timeout_val, bool) or not isinstance(timeout_val, (int, float)):
                    raise ConfigError(
                        'manifest %s %s[%d] (%s) "timeout_seconds" must be a finite number > 0'
                        % (path, key, idx, mod)
                    )
                try:
                    timeout_float = float(timeout_val)
                except (OverflowError, TypeError, ValueError):
                    raise ConfigError(
                        'manifest %s %s[%d] (%s) "timeout_seconds" is out of finite float range'
                        % (path, key, idx, mod)
                    )
                if not math.isfinite(timeout_float) or timeout_float <= 0:
                    raise ConfigError(
                        'manifest %s %s[%d] (%s) "timeout_seconds" must be a finite number > 0'
                        % (path, key, idx, mod)
                    )
    for key in ('stamp_only_wall_clock', 'manual_probes', 'excluded_flag_paths'):
        if key not in data or not isinstance(data[key], dict):
            raise ConfigError('manifest %s missing object field %r' % (path, key))
        for item_key, item_val in data[key].items():
            if not isinstance(item_key, str) or not item_key.strip():
                raise ConfigError('manifest %s %s keys must be non-empty strings' % (path, key))
            if not isinstance(item_val, str) or not item_val.strip():
                raise ConfigError('manifest %s %s[%r] value must be a non-empty string' % (path, key, item_key))
    for opt_key in ('indirect_service_clock_compares', 'unshifted_nested_paths'):
        if opt_key in data:
            if not isinstance(data[opt_key], dict):
                raise ConfigError('manifest %s optional field %r must be a JSON object' % (path, opt_key))
            for item_key, item_val in data[opt_key].items():
                if not isinstance(item_key, str) or not item_key.strip():
                    raise ConfigError('manifest %s %s keys must be non-empty strings' % (path, opt_key))
                if not isinstance(item_val, str) or not item_val.strip():
                    raise ConfigError(
                        'manifest %s %s[%r] value must be a non-empty string' % (path, opt_key, item_key)
                    )
    return data


def _build_child_search_paths(base_env, repo_root, shim_dir, portable=False):
    """Build sys.path entries matching the unshifted child's import context."""
    child_pypath = build_child_env(
        base_env, repo_root, shim_dir, shifted=False, portable=portable
    )['PYTHONPATH'].split(os.pathsep)
    script_dir_key = _realpath_key(str(Path(__file__).resolve().parent))
    shim_key = _realpath_key(str(shim_dir))
    sys_tail = []
    for entry in sys.path:
        if not entry:
            continue
        key = _realpath_key(entry)
        if key in (script_dir_key, shim_key):
            continue
        sys_tail.append(entry)
    return _dedupe_paths([str(repo_root)] + child_pypath + sys_tail)


def _validate_target_module(module_name, search_paths):
    """Verify module_name resolves in the child's import context and is readable UTF-8."""
    if not _is_valid_module_name(module_name):
        raise ConfigError('invalid unittest module name %r' % module_name)
    importlib.invalidate_caches()
    parts = module_name.split('.')
    current_paths = [p for p in search_paths if p]
    spec = None
    for idx, part in enumerate(parts):
        spec = importlib.machinery.PathFinder.find_spec(part, current_paths)
        if spec is None:
            raise ConfigError('test module not found: %s' % module_name)
        origin_part = getattr(spec, 'origin', None)
        if origin_part and origin_part != 'namespace':
            part_path = Path(origin_part)
            if part_path.is_file() and part_path.suffix.lower() == '.py':
                try:
                    part_path.read_text(encoding='utf-8')
                except (OSError, UnicodeDecodeError) as exc:
                    raise ConfigError(
                        'unreadable test module %s (%s): %s' % (module_name, part_path, exc)
                    )
        if idx < len(parts) - 1:
            if spec.submodule_search_locations is None:
                raise ConfigError('test module not found: %s' % module_name)
            current_paths = list(spec.submodule_search_locations)
    origin = getattr(spec, 'origin', None)
    if not origin or origin == 'namespace':
        raise ConfigError('test module not found: %s' % module_name)
    resolved = Path(origin)
    if not resolved.is_file():
        raise ConfigError('test module not found: %s' % module_name)


def _find_orphan_allowlist_entries(allowlist, manifest):
    """Return list of diagnostic strings for allowlist entries whose module is not in fast or extended."""
    known_modules = set()
    for bucket in ('fast', 'extended'):
        for entry in manifest[bucket]:
            known_modules.add(entry['module'])
    orphans = []
    for test_id in sorted(allowlist):
        matched = False
        for mod in known_modules:
            prefix = mod + '.'
            if test_id.startswith(prefix) and '.' in test_id[len(prefix):]:
                matched = True
                break
        if not matched:
            orphans.append('%s (owner module not in manifest fast/extended tiers)' % test_id)
    return orphans


def _allowlist_for_module(allowlist, module):
    prefix = module + '.'
    matched = {}
    for test_id, entry in allowlist.items():
        if test_id.startswith(prefix) and '.' in test_id[len(prefix):]:
            matched[test_id] = entry
    return matched


def _effective_failures(run_result, module):
    if run_result['failures']:
        return set(run_result['failures'])
    if run_result['returncode'] != 0 or not run_result.get('suite_completed'):
        return {'%s.<process_error>' % module}
    return set()


def _has_affirmative_success(run_result, tid, module, direct_load_failed=None):
    """Return True only when the direct runner completed and recorded terminal SUCCESS for tid."""
    if not run_result.get('suite_completed') or run_result.get('exit_contradicts_result'):
        return False
    process_error_id = '%s.<process_error>' % module
    succeeded = set(run_result.get('succeeded', ()))
    succeeded_modules = set(run_result.get('succeeded_modules', ()))
    succeeded_classes = set(run_result.get('succeeded_classes', ()))
    failures = set(run_result.get('failures', ()))
    if tid == process_error_id:
        return False
    if tid.startswith('setUpClass (') or tid.startswith('tearDownClass ('):
        if tid in failures:
            return False
        qual = tid.split('(', 1)[1].rstrip(')')
        return qual in succeeded_classes
    if tid.startswith('setUpModule (') or tid.startswith('tearDownModule ('):
        if tid in failures or failures or run_result['returncode'] != 0:
            return False
        qual = tid.split('(', 1)[1].rstrip(')')
        return qual in succeeded_modules
    if tid.startswith('unittest.loader._FailedTest.'):
        if tid in failures or failures or run_result['returncode'] != 0:
            return False
        if direct_load_failed and tid in direct_load_failed:
            return bool(module) and module in succeeded_modules
        target = tid[len('unittest.loader._FailedTest.'):]
        return bool(target) and target in succeeded_modules
    return tid in succeeded and tid not in failures


def _stage_integrity_error(stage_name, run_res):
    """Return diagnostic string if a stage's writer PID, publisher activation, or exit code is invalid."""
    if run_res.get('writer_pid_mismatch'):
        return '%s result writer pid %s != launched child pid %s' % (
            stage_name, run_res.get('writer_pid'), run_res.get('pid')
        )
    if run_res.get('publisher_not_activated'):
        return '%s publishing interpreter did not establish shim activation (pid=%s, activation_proof=%r, shift_days=%r)' % (
            stage_name, run_res.get('pid'), run_res.get('activation_proof'), run_res.get('shift_days')
        )
    if run_res.get('exit_contradicts_result'):
        expected_rc = 0 if run_res.get('was_successful') is True else 1
        return '%s exit code %s contradicts structured unittest outcome (was_successful=%s, expected_rc=%s, failures=%d)' % (
            stage_name,
            run_res.get('returncode'),
            run_res.get('was_successful'),
            expected_rc,
            len(run_res.get('failures', ())),
        )
    return ''


def run_guarded_module(module, days, module_timeout, deadline, allowlist, repo_root, shim_dir,
                       confirm_runs=1, portable=False, verify_unshifted=False,
                       python_flags=None, base_env=None, unshifted_nested_note=''):
    """Execute one module under the shift guard and return its structured result dict."""
    if base_env is None:
        base_env = os.environ
    module_allowlist = _allowlist_for_module(allowlist, module)
    record = {
        'module': module,
        'tests': 0,
        'shifted_seconds': 0.0,
        'activated_pids': [],
        'status': 'OK',
        'runs': {},
        'confirmed_bombs': [],
        'flaky_tests': [],
        'preexisting_failures': [],
        'allowlisted': {},
        'stale_allowlist': [],
        'unshifted_nested_coverage': unshifted_nested_note or '',
        'detail': '',
    }

    remaining = deadline - time.monotonic()
    if remaining <= 0:
        record['status'] = 'BUDGET_EXCEEDED'
        record['detail'] = 'total budget exhausted before starting module'
        return record

    def _run_shifted_stage(stage_name):
        rem = deadline - time.monotonic()
        if rem <= 0:
            return None, False, [], 'total budget exhausted before %s' % stage_name
        eff_timeout = min(float(module_timeout), rem)
        proof_dir = tempfile.mkdtemp(prefix='clock-shift-proof-')
        if os.name == 'posix':
            os.chmod(proof_dir, 0o700)
        try:
            env = build_child_env(
                base_env, repo_root, shim_dir, shifted=True,
                days=days, proof_dir=proof_dir, portable=portable,
            )
            res = run_module_once(module, env, eff_timeout, python_flags=python_flags, cwd=repo_root)
            record['runs'][stage_name] = {
                'returncode': res['returncode'],
                'elapsed_seconds': res['elapsed_seconds'],
                'timed_out': res['timed_out'],
                'suite_completed': res['suite_completed'],
                'was_successful': res['was_successful'],
                'ran_tests': res['ran_tests'],
                'ran_summary': res['ran_summary'],
                'failures': res['failures'],
            }
            if res['timed_out']:
                return res, False, [], 'timed out after %.1fs' % eff_timeout
            ok, pids, err, valid_markers = _verify_proof_dir_markers(proof_dir, res['pid'], days)
            if ok and res['suite_completed']:
                proof_name = res.get('activation_proof')
                pub_days = res.get('shift_days')
                if (not isinstance(proof_name, str)
                        or valid_markers.get(proof_name) != res['pid']
                        or pub_days is None
                        or abs(pub_days - float(days)) > 1e-9):
                    res['publisher_not_activated'] = True
            return res, ok, pids, err
        finally:
            shutil.rmtree(proof_dir, ignore_errors=True)

    def _run_unshifted_stage(stage_name):
        rem = deadline - time.monotonic()
        if rem <= 0:
            return None, 'total budget exhausted before %s' % stage_name
        eff_timeout = min(float(module_timeout), rem)
        env = build_child_env(
            base_env, repo_root, shim_dir, shifted=False, portable=portable,
        )
        res = run_module_once(module, env, eff_timeout, python_flags=python_flags, cwd=repo_root)
        record['runs'][stage_name] = {
            'returncode': res['returncode'],
            'elapsed_seconds': res['elapsed_seconds'],
            'timed_out': res['timed_out'],
            'suite_completed': res['suite_completed'],
            'was_successful': res['was_successful'],
            'ran_tests': res['ran_tests'],
            'ran_summary': res['ran_summary'],
            'failures': res['failures'],
        }
        if res['timed_out']:
            return res, 'timed out after %.1fs' % eff_timeout
        return res, ''

    # Step 1: S1 (shifted)
    s1, proof_ok, pids, err = _run_shifted_stage('S1')
    if s1 is None:
        record['status'] = 'BUDGET_EXCEEDED'
        record['detail'] = err
        return record
    record['tests'] = s1['ran_tests']
    record['shifted_seconds'] = s1['elapsed_seconds']
    record['activated_pids'] = pids
    if s1['timed_out']:
        record['status'] = 'TIMEOUT'
        record['detail'] = 'S1 ' + err
        return record
    if not proof_ok:
        record['status'] = 'SHIM_NOT_ACTIVE'
        record['detail'] = err
        return record
    s1_integrity_err = _stage_integrity_error('S1', s1)
    if s1_integrity_err:
        record['status'] = 'CONFIRMATION_FAILED'
        record['detail'] = s1_integrity_err
        return record

    def _check_allowlist_staleness(confirmed_set, skipped_set):
        if not module_allowlist:
            return [], None, ''
        rem = deadline - time.monotonic()
        if rem <= 0:
            return [], 'BUDGET_EXCEEDED', 'total budget exhausted before allowlist discovery'
        discovery_cap = min(30.0, float(module_timeout))
        eff_timeout = min(discovery_cap, rem)
        unshifted_env = build_child_env(
            base_env, repo_root, shim_dir, shifted=False, portable=portable,
        )
        discovered, disc_timed_out = discover_module_test_ids(
            module, unshifted_env, timeout_seconds=eff_timeout, cwd=repo_root
        )
        if disc_timed_out:
            if (deadline - time.monotonic()) <= 0 or rem <= discovery_cap:
                return [], 'BUDGET_EXCEEDED', 'total budget exhausted during allowlist discovery'
            return [], 'TIMEOUT', 'allowlist discovery timed out after %.1fs' % eff_timeout
        stale = []
        for tid in sorted(module_allowlist):
            if discovered is not None and tid not in discovered:
                stale.append('%s (not found in module)' % tid)
            elif tid not in confirmed_set and tid not in skipped_set:
                stale.append('%s (passed when shifted)' % tid)
        return stale, None, ''

    # S1 succeeded
    if s1['returncode'] == 0 and s1['suite_completed'] and s1['was_successful'] is True:
        stale, stale_status, stale_detail = _check_allowlist_staleness(set(), set(s1['skipped']))
        if stale_status:
            record['status'] = stale_status
            record['detail'] = stale_detail
            return record
        if stale:
            record['status'] = 'STALE_ALLOWLIST'
            record['stale_allowlist'] = stale
            record['detail'] = '; '.join(stale)
            return record
        if verify_unshifted:
            u1, u_err = _run_unshifted_stage('U1')
            if u1 is None:
                record['status'] = 'BUDGET_EXCEEDED'
                record['detail'] = u_err
                return record
            if u1['timed_out']:
                record['status'] = 'TIMEOUT'
                record['detail'] = 'U1 ' + u_err
                return record
            u1_integrity_err = _stage_integrity_error('U1', u1)
            if u1_integrity_err:
                record['status'] = 'CONFIRMATION_FAILED'
                record['detail'] = u1_integrity_err
                return record
            if u1['returncode'] != 0 or not u1['suite_completed'] or u1['was_successful'] is not True:
                record['status'] = 'PREEXISTING_FAILURE'
                record['preexisting_failures'] = sorted(_effective_failures(u1, module))
                record['detail'] = 'failed unshifted under --verify-unshifted'
                return record
        record['status'] = 'OK'
        return record

    # Step 2: U1 (unshifted verification)
    f_s1 = _effective_failures(s1, module)
    u1, u_err = _run_unshifted_stage('U1')
    if u1 is None:
        record['status'] = 'BUDGET_EXCEEDED'
        record['detail'] = u_err
        return record
    if u1['timed_out']:
        record['status'] = 'TIMEOUT'
        record['detail'] = 'U1 ' + u_err
        return record
    u1_integrity_err = _stage_integrity_error('U1', u1)
    if u1_integrity_err:
        record['status'] = 'CONFIRMATION_FAILED'
        record['detail'] = u1_integrity_err
        return record

    f_u1 = _effective_failures(u1, module)
    both = f_s1 & f_u1
    remaining_s1 = f_s1 - both
    record['preexisting_failures'] = sorted(both)

    if not remaining_s1:
        record['status'] = 'PREEXISTING_FAILURE'
        record['detail'] = ', '.join(sorted(both))
        return record

    s1_direct_load_failed = set(s1.get('direct_load_failed', ()))
    u1_unverified = [
        tid for tid in sorted(remaining_s1)
        if not _has_affirmative_success(
            u1, tid, module, direct_load_failed=s1_direct_load_failed
        )
    ]
    if u1_unverified:
        record['status'] = 'CONFIRMATION_FAILED'
        if not u1['suite_completed']:
            record['detail'] = 'U1 incomplete (returncode=%s, ran_tests=%d); unverified=%s' % (
                u1['returncode'], u1['ran_tests'], ', '.join(u1_unverified)
            )
        else:
            record['detail'] = 'U1 did not affirmatively pass: %s' % ', '.join(u1_unverified)
        return record

    shift_only = remaining_s1

    # Step 3: S2..S(1+confirm_runs) shifted confirmation
    confirmed = set(shift_only)
    all_pids = set(pids)
    skipped_in_shifted = set(s1['skipped'])
    for idx in range(int(confirm_runs)):
        stage_name = 'S%d' % (idx + 2)
        si, si_ok, si_pids, si_err = _run_shifted_stage(stage_name)
        if si is None:
            record['status'] = 'BUDGET_EXCEEDED'
            record['detail'] = si_err
            return record
        if si['timed_out']:
            record['status'] = 'TIMEOUT'
            record['detail'] = '%s %s' % (stage_name, si_err)
            return record
        if not si_ok:
            record['status'] = 'SHIM_NOT_ACTIVE'
            record['detail'] = '%s: %s' % (stage_name, si_err)
            return record
        all_pids.update(si_pids)
        skipped_in_shifted.update(si['skipped'])
        si_integrity_err = _stage_integrity_error(stage_name, si)
        if si_integrity_err:
            record['activated_pids'] = sorted(all_pids)
            record['status'] = 'CONFIRMATION_FAILED'
            record['detail'] = si_integrity_err
            return record
        f_si = _effective_failures(si, module)

        if not si['suite_completed']:
            record['activated_pids'] = sorted(all_pids)
            record['status'] = 'CONFIRMATION_FAILED'
            record['detail'] = '%s incomplete (returncode=%s, ran_tests=%d); unconfirmed=%s' % (
                stage_name, si['returncode'], si['ran_tests'], ', '.join(sorted(shift_only))
            )
            return record

        if si['returncode'] != 0 and not si['failures']:
            record['activated_pids'] = sorted(all_pids)
            record['status'] = 'CONFIRMATION_FAILED'
            record['detail'] = '%s exited %s without parsed failures; unconfirmed=%s' % (
                stage_name, si['returncode'], ', '.join(sorted(shift_only))
            )
            return record

        missing_completion = []
        for tid in sorted(shift_only):
            if tid in f_si:
                continue
            if not _has_affirmative_success(
                si, tid, module, direct_load_failed=s1_direct_load_failed
            ):
                missing_completion.append(tid)
        if missing_completion:
            record['activated_pids'] = sorted(all_pids)
            record['status'] = 'CONFIRMATION_FAILED'
            record['detail'] = '%s did not affirmatively pass: %s' % (
                stage_name, ', '.join(missing_completion)
            )
            return record

        confirmed &= f_si

    record['activated_pids'] = sorted(all_pids)
    transient = shift_only - confirmed
    record['confirmed_bombs'] = sorted(confirmed)
    record['flaky_tests'] = sorted(transient)

    stale, stale_status, stale_detail = _check_allowlist_staleness(confirmed, skipped_in_shifted)
    if stale_status:
        record['status'] = stale_status
        record['detail'] = stale_detail
        return record
    record['stale_allowlist'] = stale

    if confirmed:
        exempted = {}
        unexempted = []
        for tid in sorted(confirmed):
            if tid in module_allowlist:
                exempted[tid] = module_allowlist[tid]['reason']
            else:
                unexempted.append(tid)
        record['allowlisted'] = exempted
        if both:
            record['status'] = 'PREEXISTING_FAILURE'
            record['detail'] = 'preexisting=%s; confirmed_bombs=%s' % (
                ', '.join(sorted(both)), ', '.join(sorted(confirmed))
            )
            return record
        if unexempted:
            record['status'] = 'CLOCK_BOMB'
            record['detail'] = ', '.join(unexempted)
            if stale:
                record['detail'] += '; stale_allowlist: ' + '; '.join(stale)
            return record
        if stale:
            record['status'] = 'STALE_ALLOWLIST'
            record['detail'] = '; '.join(stale)
            return record
        record['status'] = 'ALLOWLISTED_BOMB'
        record['detail'] = '; '.join('%s (%s)' % (k, v) for k, v in sorted(exempted.items()))
        if transient:
            record['detail'] += '; flaky=%s' % ', '.join(sorted(transient))
        return record

    # No confirmed bombs, only transient failures
    if both:
        record['status'] = 'PREEXISTING_FAILURE'
        record['detail'] = 'preexisting=%s; flaky=%s' % (
            ', '.join(sorted(both)), ', '.join(sorted(transient))
        )
        return record
    if stale:
        record['status'] = 'STALE_ALLOWLIST'
        record['detail'] = '; '.join(stale)
        return record
    record['status'] = 'FLAKY'
    record['detail'] = ', '.join(sorted(transient))
    return record


# ---------------------------------------------------------------------------
# Full-tree AST wall-clock reader scanner and manifest drift guard
# ---------------------------------------------------------------------------

def _is_none_constant(node):
    return isinstance(node, ast.Constant) and node.value is None


def _call_has_explicit_time_arg(call_node, zero_arg_func):
    """Return True if a call to gmtime/localtime/ctime/strftime supplies an explicit timestamp."""
    if zero_arg_func in ('gmtime', 'localtime', 'ctime'):
        if call_node.args:
            return not _is_none_constant(call_node.args[0])
        for kw in call_node.keywords:
            if kw.arg in ('secs', 'seconds') and not _is_none_constant(kw.value):
                return True
        return False
    if zero_arg_func == 'strftime':
        if len(call_node.args) >= 2 and not _is_none_constant(call_node.args[1]):
            return True
        for kw in call_node.keywords:
            if kw.arg == 't' and not _is_none_constant(kw.value):
                return True
        return False
    return False


def scan_file_wall_clock_reads(path):
    """Parse one Python file and return list of (lineno, kind) wall-clock reads."""
    source = Path(path).read_text(encoding='utf-8')
    tree = ast.parse(source, filename=str(path))

    time_modules = set()
    datetime_modules = set()
    time_funcs = {}
    datetime_classes = {}

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                local = alias.asname or alias.name.split('.')[0]
                if alias.name == 'time':
                    time_modules.add(local)
                elif alias.name == 'datetime':
                    datetime_modules.add(local)
        elif isinstance(node, ast.ImportFrom) and node.level == 0:
            if node.module == 'time':
                for alias in node.names:
                    if alias.name in ('time', 'time_ns', 'gmtime', 'localtime', 'ctime', 'strftime'):
                        time_funcs[alias.asname or alias.name] = alias.name
            elif node.module == 'datetime':
                for alias in node.names:
                    if alias.name in ('datetime', 'date'):
                        datetime_classes[alias.asname or alias.name] = alias.name

    if not (time_modules or datetime_modules or time_funcs or datetime_classes):
        return []

    call_func_ids = set()
    hits = []

    def _classify_target(node):
        if isinstance(node, ast.Name) and node.id in time_funcs:
            return ('time', time_funcs[node.id])
        if isinstance(node, ast.Attribute):
            if isinstance(node.value, ast.Name):
                base = node.value.id
                if base in time_modules and node.attr in ('time', 'time_ns', 'gmtime', 'localtime', 'ctime', 'strftime'):
                    return ('time', node.attr)
                if datetime_classes.get(base) == 'datetime' and node.attr in ('now', 'utcnow', 'today'):
                    return ('datetime', node.attr)
                if datetime_classes.get(base) == 'date' and node.attr == 'today':
                    return ('date', 'today')
            elif isinstance(node.value, ast.Attribute) and isinstance(node.value.value, ast.Name):
                mod = node.value.value.id
                cls_name = node.value.attr
                if mod in datetime_modules:
                    if cls_name == 'datetime' and node.attr in ('now', 'utcnow', 'today'):
                        return ('datetime', node.attr)
                    if cls_name == 'date' and node.attr == 'today':
                        return ('date', 'today')
        return None

    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            call_func_ids.add(id(node.func))
            kind = _classify_target(node.func)
            if kind is None:
                continue
            family, attr = kind
            if family == 'time' and attr in ('gmtime', 'localtime', 'ctime', 'strftime'):
                if _call_has_explicit_time_arg(node, attr):
                    continue
            hits.append((getattr(node, 'lineno', 0), '%s.%s()' % (family, attr)))

    # Uncalled callable references (e.g. default arg clock=time.time)
    for node in ast.walk(tree):
        if id(node) in call_func_ids:
            continue
        if not isinstance(node, (ast.Attribute, ast.Name)):
            continue
        kind = _classify_target(node)
        if kind is None:
            continue
        family, attr = kind
        if family == 'time' and attr in ('time', 'time_ns'):
            hits.append((getattr(node, 'lineno', 0), '%s.%s' % (family, attr)))
        elif family in ('datetime', 'date'):
            hits.append((getattr(node, 'lineno', 0), '%s.%s' % (family, attr)))

    return sorted(set(hits))


def iter_scanned_source_files(repo_root):
    """Yield sorted POSIX relative paths for root *.py, tools/**/*.py (excl tools/clock_shift/), reports/**/*.py."""
    root = Path(repo_root)
    paths = []
    for path in sorted(root.glob('*.py')):
        paths.append(path.relative_to(root).as_posix())
    tools_dir = root / 'tools'
    if tools_dir.is_dir():
        for path in sorted(tools_dir.rglob('*.py')):
            rel = path.relative_to(root).as_posix()
            if rel.startswith('tools/clock_shift/'):
                continue
            paths.append(rel)
    reports_dir = root / 'reports'
    if reports_dir.is_dir():
        for path in sorted(reports_dir.rglob('*.py')):
            paths.append(path.relative_to(root).as_posix())
    return sorted(set(paths))


def scan_wall_clock_readers(repo_root):
    """Return dict mapping POSIX relpath -> list of (lineno, kind) for all AST wall-clock readers."""
    root = Path(repo_root)
    readers = {}
    for rel in iter_scanned_source_files(root):
        hits = scan_file_wall_clock_reads(root / rel)
        if hits:
            readers[rel] = hits
    return readers


def _module_to_path(repo_root, module_name):
    parts = module_name.split('.')
    return Path(repo_root).joinpath(*parts).with_suffix('.py')


def validate_manifest(repo_root, manifest_path=None, allowlist_path=None):
    """Validate modules.json against disk and the full-tree AST wall-clock scan.

    Returns (errors, summary_dict).
    """
    root = Path(repo_root)
    mpath = Path(manifest_path) if manifest_path is not None else (root / 'tools' / 'clock_shift' / 'modules.json')
    manifest = load_manifest(mpath)
    errors = []

    fast_entries = manifest['fast']
    extended_entries = manifest['extended']
    stamp_only = manifest['stamp_only_wall_clock']
    manual_probes = manifest['manual_probes']
    excluded_flags = manifest['excluded_flag_paths']
    indirect_compares = manifest.get('indirect_service_clock_compares', {})
    unshifted_nested = manifest.get('unshifted_nested_paths', {})

    fast_mods = []
    extended_mods = []
    covered_files = set()

    for bucket_name, entries, target_list in (
        ('fast', fast_entries, fast_mods),
        ('extended', extended_entries, extended_mods),
    ):
        for entry in entries:
            mod = entry['module']
            target_list.append(mod)
            if not _module_to_path(root, mod).is_file():
                errors.append('%s module does not exist on disk: %s' % (bucket_name, mod))
            covers = entry.get('covers', [])
            for rel in covers:
                covered_files.add(rel)
                if not (root / rel).is_file():
                    errors.append('%s module %s covers missing file: %s' % (bucket_name, mod, rel))

    if len(fast_mods) != len(set(fast_mods)):
        errors.append('duplicate modules in fast tier')
    if len(extended_mods) != len(set(extended_mods)):
        errors.append('duplicate modules in extended tier')
    overlap = sorted(set(fast_mods) & set(extended_mods))
    if overlap:
        errors.append('modules present in both fast and extended: %s' % ', '.join(overlap))

    for mod, reason in excluded_flags.items():
        if not _module_to_path(root, mod).is_file():
            errors.append('excluded_flag_paths module missing on disk: %s' % mod)
        if mod in fast_mods or mod in extended_mods:
            errors.append('excluded_flag_paths module also in active tier: %s' % mod)
        if not isinstance(reason, str) or not reason.strip():
            errors.append('excluded_flag_paths module %s missing reason' % mod)

    active_mods = set(fast_mods) | set(extended_mods)
    for mod in sorted(unshifted_nested):
        if not _module_to_path(root, mod).is_file():
            errors.append('unshifted_nested_paths module missing on disk: %s' % mod)
        if mod not in active_mods:
            errors.append('unshifted_nested_paths module not in fast/extended tier: %s' % mod)

    detected = scan_wall_clock_readers(root)
    detected_set = set(detected)
    stamp_set = set(stamp_only)
    probe_set = set(manual_probes)
    indirect_set = set(indirect_compares)

    for rel in sorted(stamp_set):
        if not (root / rel).is_file():
            errors.append('stamp_only_wall_clock file missing on disk: %s' % rel)
        elif rel not in detected_set:
            errors.append('stale stamp_only_wall_clock entry (no AST wall-clock read): %s' % rel)
    for rel in sorted(probe_set):
        if not (root / rel).is_file():
            errors.append('manual_probes file missing on disk: %s' % rel)
        elif rel not in detected_set:
            errors.append('stale manual_probes entry (no AST wall-clock read): %s' % rel)
    for rel in sorted(indirect_set):
        if not (root / rel).is_file():
            errors.append('indirect_service_clock_compares file missing on disk: %s' % rel)
        elif rel not in covered_files:
            errors.append('indirect_service_clock_compares file not covered by any tier module: %s' % rel)

    if stamp_set & probe_set:
        errors.append('overlap between stamp_only_wall_clock and manual_probes: %s' % sorted(stamp_set & probe_set))
    if covered_files & stamp_set:
        errors.append('overlap between covered files and stamp_only_wall_clock: %s' % sorted(covered_files & stamp_set))
    if covered_files & probe_set:
        errors.append('overlap between covered files and manual_probes: %s' % sorted(covered_files & probe_set))
    if indirect_set & stamp_set:
        errors.append('overlap between indirect_service_clock_compares and stamp_only_wall_clock: %s' % sorted(indirect_set & stamp_set))
    if indirect_set & probe_set:
        errors.append('overlap between indirect_service_clock_compares and manual_probes: %s' % sorted(indirect_set & probe_set))

    classified = covered_files | stamp_set | probe_set
    unlisted = sorted(detected_set - classified)
    for rel in unlisted:
        errors.append('unlisted wall-clock reader: %s (lines %s)' % (
            rel, ', '.join(str(ln) for ln, _ in detected[rel])
        ))

    apath = Path(allowlist_path) if allowlist_path is not None else (mpath.parent / 'allowlist.json')
    if allowlist_path is not None or apath.is_file():
        allowlist = load_allowlist(apath)
        errors.extend(_find_orphan_allowlist_entries(allowlist, manifest))

    direct_stamp_with_indirect = sorted(covered_files & detected_set & indirect_set)
    direct_covered = sorted((covered_files & detected_set) - indirect_set)
    indirect_covered = sorted((covered_files - detected_set) | (covered_files & indirect_set))

    summary = {
        'ast_wall_clock_readers': len(detected_set),
        'direct_compare_covered': len(direct_covered),
        'direct_stamp_with_indirect_compare': len(direct_stamp_with_indirect),
        'indirect_compare_covered': len(indirect_covered),
        'stamp_only_wall_clock': len(stamp_set),
        'manual_probes': len(probe_set),
        'excluded_flag_paths': len(excluded_flags),
        'unshifted_nested_paths': len(unshifted_nested),
        'fast_modules': len(fast_mods),
        'extended_modules': len(extended_mods),
        'detected_files': sorted(detected_set),
        'direct_covered_files': direct_covered,
        'direct_stamp_with_indirect_files': direct_stamp_with_indirect,
        'indirect_covered_files': indirect_covered,
    }
    return errors, summary


# ---------------------------------------------------------------------------
# Output formatting & CLI entrypoint
# ---------------------------------------------------------------------------

def _gh_escape(text):
    return text.replace('%', '%25').replace('\r', '%0D').replace('\n', '%0A')


def _emit_github_annotations(results, fail_on_flaky):
    if os.environ.get('GITHUB_ACTIONS') != 'true':
        return
    for rec in results:
        status = rec['status']
        msg = '%s: %s%s' % (
            rec['module'],
            status,
            (' - ' + rec['detail']) if rec['detail'] else '',
        )
        is_flaky_fail = fail_on_flaky and (status == 'FLAKY' or bool(rec.get('flaky_tests')))
        if status in EXIT_ONE_STATUSES or is_flaky_fail:
            print('::error::' + _gh_escape(msg), flush=True)
        elif status in WARNING_STATUSES:
            print('::warning::' + _gh_escape(msg), flush=True)


def _format_human_table(results, days, tier, total_seconds, budget_seconds):
    lines = []
    header = '%-44s | %5s | %9s | %-14s | %-19s | %s' % (
        'module', 'tests', 'shifted_s', 'activated_pids', 'status', 'details'
    )
    lines.append('Clock-shift guard (+%g days, tier=%s, elapsed=%.2fs / budget=%.0fs)' % (
        days, tier, total_seconds, budget_seconds
    ))
    lines.append(header)
    lines.append('-' * len(header))
    for rec in results:
        pids_text = ','.join(str(p) for p in rec['activated_pids']) or '-'
        if len(pids_text) > 14:
            pids_text = '%d pids' % len(rec['activated_pids'])
        detail_text = rec['detail']
        if not detail_text and rec.get('unshifted_nested_coverage'):
            detail_text = '[UNSHIFTED nested path] %s' % rec['unshifted_nested_coverage']
        lines.append('%-44s | %5d | %8.2fs | %-14s | %-19s | %s' % (
            rec['module'],
            rec['tests'],
            rec['shifted_seconds'],
            pids_text,
            rec['status'],
            detail_text or '-',
        ))
    counts = {}
    for rec in results:
        counts[rec['status']] = counts.get(rec['status'], 0) + 1
    summary_parts = ['%s=%d' % (k, counts[k]) for k in sorted(counts)]
    lines.append('-' * len(header))
    lines.append('Summary (%d modules): %s' % (len(results), ', '.join(summary_parts)))
    return '\n'.join(lines)


def _select_targets(manifest, tier, explicit_modules, cli_timeout):
    tier_default = 240.0 if tier == 'fast' else 600.0
    manifest_timeouts = {}
    for bucket in ('fast', 'extended'):
        for entry in manifest[bucket]:
            if 'timeout_seconds' in entry:
                manifest_timeouts[entry['module']] = float(entry['timeout_seconds'])

    if explicit_modules:
        targets = []
        for mod in explicit_modules:
            if cli_timeout is not None:
                eff = cli_timeout
            elif mod in manifest_timeouts:
                eff = manifest_timeouts[mod]
            else:
                eff = tier_default
            targets.append((mod, eff))
        return targets

    if tier == 'fast':
        entries = list(manifest['fast'])
    elif tier == 'extended':
        entries = list(manifest['extended'])
    else:
        entries = list(manifest['fast']) + list(manifest['extended'])

    targets = []
    for entry in entries:
        mod = entry['module']
        if cli_timeout is not None:
            eff = cli_timeout
        elif 'timeout_seconds' in entry:
            eff = float(entry['timeout_seconds'])
        else:
            eff = tier_default
        targets.append((mod, eff))
    return targets


def parse_args(argv):
    parser = argparse.ArgumentParser(
        description='Run unittest modules under a +N-day pure-Python wall-clock shift guard.'
    )
    parser.add_argument('--days', type=float, default=30.0,
                        help='Finite non-zero number of days to shift the wall clock (default: 30).')
    parser.add_argument('--tier', choices=('fast', 'extended', 'full'), default='fast',
                        help='Manifest tier to run when no explicit modules are given (default: fast).')
    parser.add_argument('--portable', action='store_true',
                        help='Unset ORCHESTRA_BD_BIN and ORCHESTRA_MEMBERSHIP_TEST_ROOT in children.')
    parser.add_argument('--module-timeout', type=float, default=None,
                        help='Per-module timeout in seconds (default: 240 fast / 600 full).')
    parser.add_argument('--total-budget', type=float, default=None,
                        help='Total monotonic budget in seconds (default: 600 fast / 9000 full).')
    parser.add_argument('--confirm-runs', type=int, default=1,
                        help='Shifted confirmation runs after U1 passes (default: 1).')
    parser.add_argument('--fail-on-flaky', action='store_true',
                        help='Exit 1 if any module is classified FLAKY.')
    parser.add_argument('--verify-unshifted', action='store_true',
                        help='Also run U1 unshifted even when S1 passes.')
    parser.add_argument('--allowlist', default=str(DEFAULT_ALLOWLIST),
                        help='Path to allowlist JSON (default: tools/clock_shift/allowlist.json).')
    parser.add_argument('--manifest', default=str(DEFAULT_MANIFEST),
                        help='Path to manifest JSON (default: tools/clock_shift/modules.json).')
    parser.add_argument('--json', action='store_true',
                        help='Emit machine-readable JSON report to stdout.')
    parser.add_argument('--python-flag', action='append', default=[],
                        help='Extra interpreter flag passed to child python (repeatable, e.g. -S).')
    parser.add_argument('modules', nargs='*',
                        help='Optional explicit unittest module names to run instead of a manifest tier.')
    return parser.parse_args(argv)


def main(argv=None):
    args = parse_args(sys.argv[1:] if argv is None else argv)

    if not math.isfinite(args.days) or args.days == 0.0:
        sys.stderr.write('clock_shift_run.py: --days must be a finite non-zero number\n')
        return 2
    if args.module_timeout is not None and (not math.isfinite(args.module_timeout) or args.module_timeout <= 0):
        sys.stderr.write('clock_shift_run.py: --module-timeout must be > 0\n')
        return 2
    if args.total_budget is not None and (not math.isfinite(args.total_budget) or args.total_budget <= 0):
        sys.stderr.write('clock_shift_run.py: --total-budget must be > 0\n')
        return 2
    if args.confirm_runs < 0:
        sys.stderr.write('clock_shift_run.py: --confirm-runs must be >= 0\n')
        return 2

    try:
        allowlist = load_allowlist(args.allowlist)
        manifest = load_manifest(args.manifest)
    except ConfigError as exc:
        sys.stderr.write('clock_shift_run.py: %s\n' % exc)
        return 2

    tier_label = 'explicit' if args.modules else args.tier
    budget_seconds = args.total_budget
    if budget_seconds is None:
        budget_seconds = 600.0 if (args.modules or args.tier == 'fast') else 9000.0

    targets = _select_targets(manifest, args.tier, args.modules, args.module_timeout)
    search_paths = _build_child_search_paths(
        os.environ, REPO_ROOT, SHIM_DIR, portable=args.portable
    )
    try:
        for mod, _ in targets:
            _validate_target_module(mod, search_paths)
    except ConfigError as exc:
        sys.stderr.write('clock_shift_run.py: %s\n' % exc)
        return 2

    unshifted_nested_map = manifest.get('unshifted_nested_paths', {})
    started = time.monotonic()
    deadline = started + budget_seconds

    results = []
    for mod, mod_timeout in targets:
        rec = run_guarded_module(
            module=mod,
            days=args.days,
            module_timeout=mod_timeout,
            deadline=deadline,
            allowlist=allowlist,
            repo_root=REPO_ROOT,
            shim_dir=SHIM_DIR,
            confirm_runs=args.confirm_runs,
            portable=args.portable,
            verify_unshifted=args.verify_unshifted,
            python_flags=args.python_flag,
            unshifted_nested_note=unshifted_nested_map.get(mod, ''),
        )
        results.append(rec)

    if not args.modules and args.tier == 'full':
        orphans = _find_orphan_allowlist_entries(allowlist, manifest)
        if orphans:
            results.append({
                'module': '<allowlist>',
                'tests': 0,
                'shifted_seconds': 0.0,
                'activated_pids': [],
                'status': 'STALE_ALLOWLIST',
                'runs': {},
                'confirmed_bombs': [],
                'flaky_tests': [],
                'preexisting_failures': [],
                'allowlisted': {},
                'stale_allowlist': orphans,
                'unshifted_nested_coverage': '',
                'detail': '; '.join(orphans),
            })

    total_seconds = round(time.monotonic() - started, 3)
    summary_counts = {}
    for rec in results:
        summary_counts[rec['status']] = summary_counts.get(rec['status'], 0) + 1

    if args.json:
        payload = {
            'base_days': args.days,
            'tier': tier_label,
            'total_seconds': total_seconds,
            'budget_seconds': budget_seconds,
            'summary_counts': summary_counts,
            'modules': results,
        }
        print(json.dumps(payload, indent=2, sort_keys=True), flush=True)
    else:
        print(_format_human_table(results, args.days, tier_label, total_seconds, budget_seconds), flush=True)
        _emit_github_annotations(results, args.fail_on_flaky)

    failed = False
    for rec in results:
        if rec['status'] in EXIT_ONE_STATUSES:
            failed = True
        elif args.fail_on_flaky and (rec['status'] == 'FLAKY' or bool(rec.get('flaky_tests'))):
            failed = True
    return 1 if failed else 0


if __name__ == '__main__':
    if len(sys.argv) == 4 and sys.argv[1] == '--_run-module':
        raise SystemExit(_run_module_child(sys.argv[2], sys.argv[3]))
    raise SystemExit(main())
