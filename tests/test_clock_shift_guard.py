"""Tests for the +N-day wall-clock shift guard (kittrial-5bb.681).

Covers all 12 named guard tests and kills mutants M1-M9 (plus M4b):
- M1: datetime patching skipped
- M2: monotonic / perf_counter shifted
- M3: --days ignored or tools/clock_shift omitted from PYTHONPATH
- M4: U1 unshifted re-run skipped
- M4b: tools/clock_shift left on PYTHONPATH during U1 unshifted re-run
- M5: allowlist accepts empty reason or skips STALE_ALLOWLIST
- M6: AST drift guard misses unlisted root/tools/reports wall-clock readers
- M7: activation proof check skipped (-E/-I/-S children report OK)
- M8: per-module timeout / process-group kill or total budget omitted
- M9: S2 confirmation skipped (single shifted flake reported as CLOCK_BOMB)
"""
import datetime as dt_mod
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
import unittest

REPO_ROOT = Path(__file__).resolve().parents[1]
SHIM_DIR = REPO_ROOT / 'tools' / 'clock_shift'
RUNNER = REPO_ROOT / 'tools' / 'clock_shift_run.py'
ENDPOINT_PYTHON = REPO_ROOT / 'tests' / 'endpoint_python.py'

sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT / 'tools'))
import clock_shift_run as csr
import native
import ssh_forced_command


def _write_file(path, text):
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_text(text, encoding='utf-8')


def _run_runner(args, extra_pythonpath=None, extra_env=None, timeout=60):
    env = dict(os.environ)
    env['PYTHONDONTWRITEBYTECODE'] = '1'
    env.pop('KITTRIAL_CLOCK_SHIFT_DAYS', None)
    env.pop('KITTRIAL_CLOCK_SHIFT_PROOF_DIR', None)
    if extra_pythonpath:
        existing = [p for p in env.get('PYTHONPATH', '').split(os.pathsep) if p]
        env['PYTHONPATH'] = os.pathsep.join([str(extra_pythonpath)] + existing)
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        [sys.executable, '-X', 'utf8', str(RUNNER)] + list(args),
        cwd=str(REPO_ROOT),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        timeout=timeout,
    )


class ClockShiftGuardTests(unittest.TestCase):
    """Portable tests for tools/clock_shift/sitecustomize.py and tools/clock_shift_run.py."""

    def test_planted_clock_bomb_caught(self):
        """Test 1 (kills M1, M3): hardcoded date vs datetime.now() -> S1 fail, U1 pass, S2 fail = CLOCK_BOMB."""
        # Reproduces the .644 failure mode (hardcoded BASE_NOW at tests/test_waits.py:29 compared
        # against uninjected datetime.now(timezone.utc)).
        today_iso = dt_mod.datetime.now(dt_mod.timezone.utc).replace(microsecond=0).isoformat()
        with tempfile.TemporaryDirectory(prefix='cs-bomb-') as tmp:
            allow_path = Path(tmp) / 'allowlist.json'
            _write_file(allow_path, '{}')
            _write_file(
                Path(tmp) / 'disposable_clock_bomb.py',
                'from datetime import datetime, timedelta, timezone\n'
                'import unittest\n\n'
                'BASE_NOW = datetime.fromisoformat(%r)\n\n'
                'class PlantedBombTests(unittest.TestCase):\n'
                '    def test_hardcoded_window_expires_in_future(self):\n'
                '        age = datetime.now(timezone.utc) - BASE_NOW\n'
                '        self.assertLess(age, timedelta(days=14))\n' % today_iso,
            )
            proc = _run_runner(
                ['--days', '30', '--allowlist', str(allow_path), '--json', 'disposable_clock_bomb'],
                extra_pythonpath=tmp,
            )
            self.assertEqual(proc.returncode, 1, proc.stderr + proc.stdout)
            report = json.loads(proc.stdout)
            rec = report['modules'][0]
            self.assertEqual(rec['status'], 'CLOCK_BOMB', rec)
            self.assertIn('S1', rec['runs'])
            self.assertIn('U1', rec['runs'])
            self.assertIn('S2', rec['runs'])
            self.assertNotEqual(rec['runs']['S1']['returncode'], 0)
            self.assertEqual(rec['runs']['U1']['returncode'], 0)
            self.assertNotEqual(rec['runs']['S2']['returncode'], 0)
            self.assertEqual(
                rec['confirmed_bombs'],
                ['disposable_clock_bomb.PlantedBombTests.test_hardcoded_window_expires_in_future'],
            )

    def test_injected_clock_passes_shifted(self):
        """Test 2: explicit now= / patched time.gmtime passes S1 cleanly without U1/S2."""
        with tempfile.TemporaryDirectory(prefix='cs-ok-') as tmp:
            allow_path = Path(tmp) / 'allowlist.json'
            _write_file(allow_path, '{}')
            _write_file(
                Path(tmp) / 'disposable_injected_ok.py',
                'from datetime import datetime, timedelta, timezone\n'
                'import time\n'
                'import unittest\n'
                'from unittest import mock\n\n'
                'BASE_NOW = datetime(2026, 11, 23, 12, 0, 0, tzinfo=timezone.utc)\n\n'
                'class InjectedClockTests(unittest.TestCase):\n'
                '    def test_explicit_now(self):\n'
                '        now = BASE_NOW\n'
                '        self.assertLess(now - BASE_NOW, timedelta(days=14))\n'
                '    def test_patched_gmtime(self):\n'
                '        fixed = time.struct_time((2026, 11, 23, 12, 0, 0, 0, 327, 0))\n'
                '        with mock.patch("time.gmtime", return_value=fixed):\n'
                '            self.assertEqual(time.gmtime().tm_year, 2026)\n',
            )
            proc = _run_runner(
                ['--days', '30', '--allowlist', str(allow_path), '--json', 'disposable_injected_ok'],
                extra_pythonpath=tmp,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
            report = json.loads(proc.stdout)
            rec = report['modules'][0]
            self.assertEqual(rec['status'], 'OK', rec)
            self.assertEqual(list(rec['runs'].keys()), ['S1'])
            self.assertGreaterEqual(len(rec['activated_pids']), 1)

    def test_preexisting_failure_classified_distinctly(self):
        """Test 3 (kills M4): failing both S1 and U1 is PREEXISTING_FAILURE, never CLOCK_BOMB."""
        with tempfile.TemporaryDirectory(prefix='cs-pre-') as tmp:
            allow_path = Path(tmp) / 'allowlist.json'
            _write_file(allow_path, '{}')
            _write_file(
                Path(tmp) / 'disposable_preexisting.py',
                'import unittest\n\n'
                'class PreexistingTests(unittest.TestCase):\n'
                '    def test_always_fails(self):\n'
                '        self.assertEqual(1, 2)\n',
            )
            proc = _run_runner(
                ['--days', '30', '--allowlist', str(allow_path), '--json', 'disposable_preexisting'],
                extra_pythonpath=tmp,
            )
            self.assertEqual(proc.returncode, 1, proc.stderr + proc.stdout)
            report = json.loads(proc.stdout)
            rec = report['modules'][0]
            self.assertEqual(rec['status'], 'PREEXISTING_FAILURE', rec)
            self.assertNotEqual(rec['status'], 'CLOCK_BOMB')
            self.assertIn('S1', rec['runs'])
            self.assertIn('U1', rec['runs'])
            self.assertNotIn('S2', rec['runs'])
            self.assertEqual(
                rec['preexisting_failures'],
                ['disposable_preexisting.PreexistingTests.test_always_fails'],
            )

    def test_unshifted_rerun_omits_clock_shift_from_pythonpath(self):
        """Test 4 (kills M4b): U1 unshifted re-run has no tools/clock_shift on PYTHONPATH or sys.path."""
        with tempfile.TemporaryDirectory(prefix='cs-m4b-') as tmp:
            allow_path = Path(tmp) / 'allowlist.json'
            diag_path = Path(tmp) / 'u1_diag.json'
            _write_file(allow_path, '{}')
            _write_file(
                Path(tmp) / 'disposable_unshifted_env.py',
                'import json, os, sys, unittest\n'
                'from pathlib import Path\n\n'
                'SHIM_REAL = os.path.normcase(os.path.realpath(%r))\n'
                'DIAG = Path(%r)\n\n'
                'class UnshiftedEnvTests(unittest.TestCase):\n'
                '    def test_fails_shifted_checks_unshifted(self):\n'
                '        if hasattr(sys, "_kittrial_clock_shift_days"):\n'
                '            self.fail("intentional shifted-only failure to trigger U1")\n'
                '        pypath = [p for p in os.environ.get("PYTHONPATH", "").split(os.pathsep) if p]\n'
                '        pypath_real = [os.path.normcase(os.path.realpath(p)) for p in pypath]\n'
                '        syspath_real = [os.path.normcase(os.path.realpath(p)) for p in sys.path if p]\n'
                '        payload = {\n'
                '            "shim_in_pythonpath": SHIM_REAL in pypath_real,\n'
                '            "shim_in_sys_path": SHIM_REAL in syspath_real,\n'
                '            "days_env": os.environ.get("KITTRIAL_CLOCK_SHIFT_DAYS"),\n'
                '            "proof_env": os.environ.get("KITTRIAL_CLOCK_SHIFT_PROOF_DIR"),\n'
                '            "has_attr": hasattr(sys, "_kittrial_clock_shift_days"),\n'
                '        }\n'
                '        DIAG.write_text(json.dumps(payload), encoding="utf-8")\n'
                '        self.assertFalse(payload["shim_in_pythonpath"])\n'
                '        self.assertFalse(payload["shim_in_sys_path"])\n'
                '        self.assertIsNone(payload["days_env"])\n'
                '        self.assertIsNone(payload["proof_env"])\n'
                '        self.assertFalse(payload["has_attr"])\n' % (str(SHIM_DIR), str(diag_path)),
            )
            # Even if parent PYTHONPATH already had tools/clock_shift, U1 must strip it.
            poisoned = os.pathsep.join([str(SHIM_DIR), str(tmp)])
            proc = _run_runner(
                ['--days', '30', '--allowlist', str(allow_path), '--json', 'disposable_unshifted_env'],
                extra_pythonpath=poisoned,
            )
            self.assertEqual(proc.returncode, 1, proc.stderr + proc.stdout)
            report = json.loads(proc.stdout)
            rec = report['modules'][0]
            self.assertEqual(rec['status'], 'CLOCK_BOMB', rec)
            self.assertTrue(diag_path.is_file(), 'U1 did not execute')
            diag = json.loads(diag_path.read_text(encoding='utf-8'))
            self.assertEqual(diag, {
                'shim_in_pythonpath': False,
                'shim_in_sys_path': False,
                'days_env': None,
                'proof_env': None,
                'has_attr': False,
            })

    def test_monotonic_perf_counter_sleep_and_mtime_untouched(self):
        """Test 5 (kills M2): monotonic, perf_counter, sleep, st_mtime, and bd/dolt env untouched."""
        with tempfile.TemporaryDirectory(prefix='cs-mono-') as tmp:
            probe_file = Path(tmp) / 'touch.txt'
            script = (
                'import json, os, time\n'
                'from pathlib import Path\n'
                't0 = time.monotonic()\n'
                'time.sleep(0.01)\n'
                'sleep_dt = time.monotonic() - t0\n'
                'p = Path(%r)\n'
                'p.write_text("hi", encoding="utf-8")\n'
                'print(json.dumps({\n'
                '    "wall": time.time(),\n'
                '    "monotonic": time.monotonic(),\n'
                '    "perf_counter": time.perf_counter(),\n'
                '    "sleep_dt": sleep_dt,\n'
                '    "mtime": os.stat(str(p)).st_mtime,\n'
                '    "ld_preload": os.environ.get("LD_PRELOAD"),\n'
                '}))\n' % str(probe_file)
            )
            env = csr.build_child_env(os.environ, REPO_ROOT, SHIM_DIR, shifted=True, days=30)
            env.pop('LD_PRELOAD', None)
            parent_wall = time.time()
            parent_mono = time.monotonic()
            parent_perf = time.perf_counter()
            proc = subprocess.run(
                [sys.executable, '-X', 'utf8', '-c', script],
                env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=30,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            data = json.loads(proc.stdout)
            self.assertAlmostEqual(data['wall'] - parent_wall, 30 * 86400.0, delta=5.0)
            self.assertLess(abs(data['monotonic'] - parent_mono), 5.0)
            self.assertLess(abs(data['perf_counter'] - parent_perf), 5.0)
            self.assertLess(data['sleep_dt'], 0.5)
            self.assertLess(abs(data['mtime'] - parent_wall), 5.0)
            self.assertIsNone(data['ld_preload'])

            # Verify native.bd_env() never introduces LD_PRELOAD or patches Go binaries.
            bd_child_env = native.bd_env(env)
            self.assertNotIn('LD_PRELOAD', bd_child_env)

    def test_all_wall_clock_apis_shifted_coherently(self):
        """Test 6 (kills M1, M3): every wall-clock API + import-time/default-arg bindings reflect +30d."""
        script = (
            'import calendar, datetime, json, sys, time, warnings\n'
            'from datetime import date, datetime as dt_cls, timedelta, timezone\n'
            'def default_clock(clock=time.time):\n'
            '    return clock()\n'
            'with warnings.catch_warnings(record=True) as caught:\n'
            '    warnings.simplefilter("always")\n'
            '    t_now = time.time()\n'
            '    t_ns = time.time_ns()\n'
            '    gm = time.gmtime()\n'
            '    loc = time.localtime()\n'
            '    stf = time.strftime("%Y-%m-%d")\n'
            '    ct = time.ctime()\n'
            '    d_today = date.today()\n'
            '    dt_naive = datetime.datetime.now()\n'
            '    dt_utc = datetime.datetime.now(timezone.utc)\n'
            '    dt_utcnow = datetime.datetime.utcnow()\n'
            '    dt_today = datetime.datetime.today()\n'
            '    dt_imp = dt_cls.now(timezone.utc)\n'
            '    def_clk = default_clock()\n'
            '    # Explicit-arg calls must NOT be shifted\n'
            '    gm_zero = time.gmtime(0)\n'
            '    stf_zero = time.strftime("%Y-%m-%d", time.gmtime(0))\n'
            '    dep_warnings = [str(w.message) for w in caught if issubclass(w.category, DeprecationWarning)]\n'
            'print(json.dumps({\n'
            '    "shift_attr": getattr(sys, "_kittrial_clock_shift_days", None),\n'
            '    "time": t_now,\n'
            '    "time_ns_s": t_ns / 1e9,\n'
            '    "gm_epoch": calendar.timegm(gm),\n'
            '    "loc_ymd": "%04d-%02d-%02d" % (loc.tm_year, loc.tm_mon, loc.tm_mday),\n'
            '    "strftime_ymd": stf,\n'
            '    "ctime_year": int(ct.split()[-1]),\n'
            '    "date_today": d_today.isoformat(),\n'
            '    "dt_naive_ymd": dt_naive.date().isoformat(),\n'
            '    "dt_utc_epoch": dt_utc.timestamp(),\n'
            '    "dt_utcnow_epoch": dt_utcnow.replace(tzinfo=timezone.utc).timestamp(),\n'
            '    "dt_utcnow_tzinfo_is_none": dt_utcnow.tzinfo is None,\n'
            '    "dt_today_ymd": dt_today.date().isoformat(),\n'
            '    "dt_imp_epoch": dt_imp.timestamp(),\n'
            '    "default_clock": def_clk,\n'
            '    "isinstance_dt": isinstance(dt_utc, dt_cls),\n'
            '    "isinstance_dt_arith": isinstance(dt_utc + timedelta(days=1), dt_cls),\n'
            '    "isinstance_date": isinstance(dt_utc.date(), date),\n'
            '    "gm_zero_year": gm_zero.tm_year,\n'
            '    "stf_zero": stf_zero,\n'
            '    "dep_warnings": dep_warnings,\n'
            '}))\n'
        )
        env = csr.build_child_env(os.environ, REPO_ROOT, SHIM_DIR, shifted=True, days=30)
        expected_epoch = time.time() + 30 * 86400.0
        expected_loc = time.localtime(expected_epoch)
        expected_loc_ymd = '%04d-%02d-%02d' % (expected_loc.tm_year, expected_loc.tm_mon, expected_loc.tm_mday)
        proc = subprocess.run(
            [sys.executable, '-X', 'utf8', '-c', script],
            env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=30,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        data = json.loads(proc.stdout)
        self.assertEqual(data['shift_attr'], 30.0)
        for key in ('time', 'time_ns_s', 'gm_epoch', 'dt_utc_epoch', 'dt_utcnow_epoch',
                    'dt_imp_epoch', 'default_clock'):
            self.assertAlmostEqual(data[key], expected_epoch, delta=10.0, msg=key)
        self.assertEqual(data['loc_ymd'], expected_loc_ymd)
        self.assertEqual(data['strftime_ymd'], expected_loc_ymd)
        self.assertEqual(data['date_today'], expected_loc_ymd)
        self.assertEqual(data['dt_naive_ymd'], expected_loc_ymd)
        self.assertEqual(data['dt_today_ymd'], expected_loc_ymd)
        self.assertEqual(data['ctime_year'], expected_loc.tm_year)
        self.assertTrue(data['dt_utcnow_tzinfo_is_none'])
        self.assertTrue(data['isinstance_dt'])
        self.assertTrue(data['isinstance_dt_arith'])
        self.assertTrue(data['isinstance_date'])
        self.assertEqual(data['gm_zero_year'], 1970)
        self.assertEqual(data['stf_zero'], '1970-01-01')
        self.assertEqual(data['dep_warnings'], [])

    def test_bad_shift_days_fails_loud(self):
        """Test 7: non-numeric, nan, and inf values for KITTRIAL_CLOCK_SHIFT_DAYS fail closed at startup."""
        for bad in ('abc', 'nan', 'inf', '-inf'):
            with self.subTest(bad=bad):
                env = csr.build_child_env(os.environ, REPO_ROOT, SHIM_DIR, shifted=True, days=bad)
                proc = subprocess.run(
                    [sys.executable, '-X', 'utf8', '-c', 'print("should-not-run")'],
                    env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=15,
                )
                self.assertNotEqual(proc.returncode, 0, 'bad=%r exited 0' % bad)
                self.assertNotIn('should-not-run', proc.stdout)
                self.assertIn('KITTRIAL_CLOCK_SHIFT_DAYS', proc.stderr)

    def test_activation_proof_and_child_flag_matrix(self):
        """Test 8 (kills M3, M7): proof markers, nested children, forced-command strip, endpoint_python, -E/-I/-S."""
        with tempfile.TemporaryDirectory(prefix='cs-proof-') as tmp:
            proof_dir = Path(tmp) / 'proof'
            proof_dir.mkdir()
            # 1. Normal shifted child + nested normal child both emit valid proof markers.
            nested_script = (
                'import json, os, subprocess, sys\n'
                'child = subprocess.run([sys.executable, "-c", "import os; print(os.getpid())"], '
                'stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, check=True)\n'
                'print(json.dumps({"parent": os.getpid(), "child": int(child.stdout.strip())}))\n'
            )
            env = csr.build_child_env(
                os.environ, REPO_ROOT, SHIM_DIR, shifted=True, days=30, proof_dir=proof_dir,
            )
            proc = subprocess.run(
                [sys.executable, '-X', 'utf8', '-c', nested_script],
                env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=30,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            pids_info = json.loads(proc.stdout)
            ok, activated, err = csr.verify_proof_dir(str(proof_dir), pids_info['parent'], 30.0)
            self.assertTrue(ok, err)
            self.assertIn(pids_info['parent'], activated)
            self.assertIn(pids_info['child'], activated)

            # 2. ssh_forced_command.child_environment still strips shift variables & PYTHONPATH.
            stripped = ssh_forced_command.child_environment({
                'HOME': tmp,
                'PATH': os.environ.get('PATH', ''),
                'PYTHONPATH': str(SHIM_DIR),
                'KITTRIAL_CLOCK_SHIFT_DAYS': '30',
                'KITTRIAL_CLOCK_SHIFT_PROOF_DIR': str(proof_dir),
                'LD_PRELOAD': '/tmp/fake.so',
            })
            self.assertNotIn('PYTHONPATH', stripped)
            self.assertNotIn('KITTRIAL_CLOCK_SHIFT_DAYS', stripped)
            self.assertNotIn('KITTRIAL_CLOCK_SHIFT_PROOF_DIR', stripped)
            self.assertNotIn('LD_PRELOAD', stripped)

            # 3. tests/endpoint_python.py re-injects shift + proof_dir when HOME/clock_shift.json
            #    exists, and leaves env untouched when absent.
            probe_ep = (
                'import json, os, sys\n'
                'print(json.dumps({\n'
                '    "pid": os.getpid(),\n'
                '    "days_attr": getattr(sys, "_kittrial_clock_shift_days", None),\n'
                '    "days_env": os.environ.get("KITTRIAL_CLOCK_SHIFT_DAYS"),\n'
                '    "proof_env": os.environ.get("KITTRIAL_CLOCK_SHIFT_PROOF_DIR"),\n'
                '}))\n'
            )
            home_off = Path(tmp) / 'home_off'
            home_off.mkdir()
            clean_env = dict(os.environ)
            for key in ('PYTHONPATH', 'KITTRIAL_CLOCK_SHIFT_DAYS',
                        'KITTRIAL_CLOCK_SHIFT_PROOF_DIR', 'LD_PRELOAD'):
                clean_env.pop(key, None)
            clean_env['HOME'] = str(home_off)
            ep_off = subprocess.run(
                [sys.executable, str(ENDPOINT_PYTHON), '-c', probe_ep],
                env=clean_env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=30,
            )
            self.assertEqual(ep_off.returncode, 0, ep_off.stderr)
            ep_off_data = json.loads(ep_off.stdout)
            self.assertIsNone(ep_off_data['days_attr'])
            self.assertIsNone(ep_off_data['days_env'])

            home_on = Path(tmp) / 'home_on'
            home_on.mkdir()
            ep_proof = Path(tmp) / 'ep_proof'
            ep_proof.mkdir()
            _write_file(
                home_on / 'clock_shift.json',
                json.dumps({
                    'shim_dir': str(SHIM_DIR),
                    'days': '30',
                    'proof_dir': str(ep_proof),
                }),
            )
            on_env = dict(clean_env, HOME=str(home_on))
            ep_on = subprocess.run(
                [sys.executable, str(ENDPOINT_PYTHON), '-c', probe_ep],
                env=on_env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=30,
            )
            self.assertEqual(ep_on.returncode, 0, ep_on.stderr)
            ep_on_data = json.loads(ep_on.stdout)
            self.assertEqual(ep_on_data['days_attr'], 30.0)
            self.assertEqual(ep_on_data['days_env'], '30')
            ep_ok, ep_pids, ep_err = csr.verify_proof_dir(str(ep_proof), ep_on_data['pid'], 30.0)
            self.assertTrue(ep_ok, ep_err)
            self.assertIn(ep_on_data['pid'], ep_pids)

            # 4. -E, -I, and -S children NEVER load sitecustomize.py or write proof markers.
            for flag in ('-E', '-I', '-S'):
                with self.subTest(direct_flag=flag):
                    flag_proof = Path(tmp) / ('flag_' + flag.lstrip('-'))
                    flag_proof.mkdir()
                    flag_env = csr.build_child_env(
                        os.environ, REPO_ROOT, SHIM_DIR, shifted=True, days=30, proof_dir=flag_proof,
                    )
                    p = subprocess.run(
                        [sys.executable, flag, '-c', 'import sys; print(hasattr(sys, "_kittrial_clock_shift_days"))'],
                        env=flag_env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=30,
                    )
                    self.assertEqual(p.returncode, 0, p.stderr)
                    self.assertEqual(p.stdout.strip(), 'False')
                    self.assertEqual(list(flag_proof.iterdir()), [])

            # 5. Runner fails closed as SHIM_NOT_ACTIVE (exit 1) for -E, -I, and -S children.
            allow_path = Path(tmp) / 'allowlist.json'
            _write_file(allow_path, '{}')
            for flag in ('-E', '-I', '-S'):
                with self.subTest(runner_flag=flag):
                    res = _run_runner(
                        ['--days', '30', '--allowlist', str(allow_path), '--json',
                         '--python-flag=' + flag, 'tests.test_credential_store'],
                    )
                    self.assertEqual(res.returncode, 1, res.stderr + res.stdout)
                    rep = json.loads(res.stdout)
                    self.assertEqual(rep['modules'][0]['status'], 'SHIM_NOT_ACTIVE', rep)

    def test_per_module_timeout_and_total_budget(self):
        """Test 9 (kills M8): per-module timeout kills process group -> TIMEOUT; budget -> BUDGET_EXCEEDED."""
        with tempfile.TemporaryDirectory(prefix='cs-to-') as tmp:
            allow_path = Path(tmp) / 'allowlist.json'
            gc_pid_file = Path(tmp) / 'grandchild.pid'
            _write_file(allow_path, '{}')
            _write_file(
                Path(tmp) / 'disposable_hang.py',
                'import subprocess, sys, time, unittest\n'
                'from pathlib import Path\n\n'
                'GC_FILE = Path(%r)\n\n'
                'class HangTests(unittest.TestCase):\n'
                '    def test_hangs_with_grandchild(self):\n'
                '        p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])\n'
                '        GC_FILE.write_text(str(p.pid), encoding="utf-8")\n'
                '        time.sleep(30)\n' % str(gc_pid_file),
            )
            t0 = time.monotonic()
            proc = _run_runner(
                ['--days', '30', '--module-timeout', '2', '--total-budget', '30',
                 '--allowlist', str(allow_path), '--json', 'disposable_hang'],
                extra_pythonpath=tmp,
            )
            elapsed = time.monotonic() - t0
            self.assertEqual(proc.returncode, 1, proc.stderr + proc.stdout)
            self.assertLess(elapsed, 10.0)
            rep = json.loads(proc.stdout)
            self.assertEqual(rep['modules'][0]['status'], 'TIMEOUT', rep)
            if os.name == 'posix' and gc_pid_file.is_file():
                gc_pid = int(gc_pid_file.read_text(encoding='utf-8').strip())
                # Give kernel a brief moment to reap the killed process group member.
                dead = False
                for _ in range(20):
                    try:
                        os.kill(gc_pid, 0)
                    except ProcessLookupError:
                        dead = True
                        break
                    time.sleep(0.05)
                self.assertTrue(dead, 'grandchild pid %d survived process-group kill' % gc_pid)

            # Total budget exceeded leaves second module classified BUDGET_EXCEEDED.
            _write_file(
                Path(tmp) / 'disposable_slow_first.py',
                'import time, unittest\n'
                'class SlowFirst(unittest.TestCase):\n'
                '    def test_slow(self):\n'
                '        time.sleep(2.5)\n',
            )
            _write_file(
                Path(tmp) / 'disposable_second.py',
                'import unittest\n'
                'class Second(unittest.TestCase):\n'
                '    def test_ok(self):\n'
                '        self.assertTrue(True)\n',
            )
            proc2 = _run_runner(
                ['--days', '30', '--total-budget', '2', '--module-timeout', '30',
                 '--allowlist', str(allow_path), '--json',
                 'disposable_slow_first', 'disposable_second'],
                extra_pythonpath=tmp,
            )
            self.assertEqual(proc2.returncode, 1, proc2.stderr + proc2.stdout)
            rep2 = json.loads(proc2.stdout)
            self.assertEqual(len(rep2['modules']), 2)
            self.assertEqual(rep2['modules'][1]['status'], 'BUDGET_EXCEEDED', rep2)

    def test_flaky_shifted_failure_classified_flaky_not_clock_bomb(self):
        """Test 10 (kills M9): fails S1, passes U1, passes S2 -> FLAKY (exit 0 default, exit 1 --fail-on-flaky)."""
        with tempfile.TemporaryDirectory(prefix='cs-flaky-') as tmp:
            allow_path = Path(tmp) / 'allowlist.json'
            counter_path = Path(tmp) / 'counter.txt'
            _write_file(allow_path, '{}')
            _write_file(
                Path(tmp) / 'disposable_flaky.py',
                'import unittest\n'
                'from pathlib import Path\n\n'
                'COUNTER = Path(%r)\n\n'
                'class FlakyTests(unittest.TestCase):\n'
                '    def test_fails_only_first_time(self):\n'
                '        n = int(COUNTER.read_text(encoding="utf-8")) if COUNTER.is_file() else 0\n'
                '        n += 1\n'
                '        COUNTER.write_text(str(n), encoding="utf-8")\n'
                '        if n == 1:\n'
                '            self.fail("transient failure on invocation 1 (S1)")\n' % str(counter_path),
            )
            proc = _run_runner(
                ['--days', '30', '--allowlist', str(allow_path), '--json', 'disposable_flaky'],
                extra_pythonpath=tmp,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
            rep = json.loads(proc.stdout)
            rec = rep['modules'][0]
            self.assertEqual(rec['status'], 'FLAKY', rec)
            self.assertNotEqual(rec['status'], 'CLOCK_BOMB')
            self.assertEqual(rec['confirmed_bombs'], [])
            self.assertEqual(
                rec['flaky_tests'],
                ['disposable_flaky.FlakyTests.test_fails_only_first_time'],
            )

            # Reset counter and verify --fail-on-flaky turns FLAKY into exit 1.
            counter_path.unlink()
            proc_strict = _run_runner(
                ['--days', '30', '--fail-on-flaky', '--allowlist', str(allow_path), '--json', 'disposable_flaky'],
                extra_pythonpath=tmp,
            )
            self.assertEqual(proc_strict.returncode, 1, proc_strict.stderr + proc_strict.stdout)
            rep_strict = json.loads(proc_strict.stdout)
            self.assertEqual(rep_strict['modules'][0]['status'], 'FLAKY', rep_strict)

    def test_allowlist_enforcement_and_stale_guard(self):
        """Test 11 (kills M5): allowlisted bomb prints reason & exits 0; bad schema -> 2; stale -> STALE_ALLOWLIST (1)."""
        today_iso = dt_mod.datetime.now(dt_mod.timezone.utc).replace(microsecond=0).isoformat()
        with tempfile.TemporaryDirectory(prefix='cs-allow-') as tmp:
            _write_file(
                Path(tmp) / 'disposable_allow_mod.py',
                'from datetime import datetime, timedelta, timezone\n'
                'import unittest\n\n'
                'BASE_NOW = datetime.fromisoformat(%r)\n\n'
                'class AllowTests(unittest.TestCase):\n'
                '    def test_known_bomb(self):\n'
                '        self.assertLess(datetime.now(timezone.utc) - BASE_NOW, timedelta(days=14))\n'
                '    def test_passes_shifted(self):\n'
                '        self.assertTrue(True)\n' % today_iso,
            )

            # 1. Valid allowlist entry -> ALLOWLISTED_BOMB, exits 0, prints reason.
            valid_allow = Path(tmp) / 'allow_valid.json'
            _write_file(
                valid_allow,
                json.dumps({
                    'disposable_allow_mod.AllowTests.test_known_bomb': {
                        'reason': 'synthetic kernel st_mtime fixture',
                        'added_in': 'kittrial-5bb.681',
                    }
                }),
            )
            proc_ok = _run_runner(
                ['--days', '30', '--allowlist', str(valid_allow), 'disposable_allow_mod'],
                extra_pythonpath=tmp,
            )
            self.assertEqual(proc_ok.returncode, 0, proc_ok.stderr + proc_ok.stdout)
            self.assertIn('ALLOWLISTED_BOMB', proc_ok.stdout)
            self.assertIn('synthetic kernel st_mtime fixture', proc_ok.stdout)

            # 2. Empty reason -> exit 2.
            empty_reason = Path(tmp) / 'allow_empty_reason.json'
            _write_file(
                empty_reason,
                json.dumps({
                    'disposable_allow_mod.AllowTests.test_known_bomb': {
                        'reason': '   ',
                        'added_in': 'kittrial-5bb.681',
                    }
                }),
            )
            proc_bad1 = _run_runner(
                ['--days', '30', '--allowlist', str(empty_reason), 'disposable_allow_mod'],
                extra_pythonpath=tmp,
            )
            self.assertEqual(proc_bad1.returncode, 2)

            # 3. Whole-module exemption rejected -> exit 2.
            whole_mod = Path(tmp) / 'allow_whole_mod.json'
            _write_file(
                whole_mod,
                json.dumps({
                    'disposable_allow_mod': {
                        'reason': 'no whole-module exemptions',
                        'added_in': 'kittrial-5bb.681',
                    }
                }),
            )
            proc_bad2 = _run_runner(
                ['--days', '30', '--allowlist', str(whole_mod), 'disposable_allow_mod'],
                extra_pythonpath=tmp,
            )
            self.assertEqual(proc_bad2.returncode, 2)

            # 4. Nonexistent test ID in allowlist -> STALE_ALLOWLIST (exit 1).
            nonexistent = Path(tmp) / 'allow_nonexistent.json'
            _write_file(
                nonexistent,
                json.dumps({
                    'disposable_allow_mod.AllowTests.test_known_bomb': {
                        'reason': 'real bomb',
                        'added_in': 'kittrial-5bb.681',
                    },
                    'disposable_allow_mod.AllowTests.test_does_not_exist': {
                        'reason': 'typo',
                        'added_in': 'kittrial-5bb.681',
                    },
                }),
            )
            proc_stale1 = _run_runner(
                ['--days', '30', '--allowlist', str(nonexistent), '--json', 'disposable_allow_mod'],
                extra_pythonpath=tmp,
            )
            self.assertEqual(proc_stale1.returncode, 1, proc_stale1.stderr + proc_stale1.stdout)
            self.assertEqual(json.loads(proc_stale1.stdout)['modules'][0]['status'], 'STALE_ALLOWLIST')

            # 5. Passing allowlisted test -> STALE_ALLOWLIST (exit 1).
            passing_allow = Path(tmp) / 'allow_passing.json'
            _write_file(
                passing_allow,
                json.dumps({
                    'disposable_allow_mod.AllowTests.test_known_bomb': {
                        'reason': 'real bomb',
                        'added_in': 'kittrial-5bb.681',
                    },
                    'disposable_allow_mod.AllowTests.test_passes_shifted': {
                        'reason': 'already fixed',
                        'added_in': 'kittrial-5bb.681',
                    },
                }),
            )
            proc_stale2 = _run_runner(
                ['--days', '30', '--allowlist', str(passing_allow), '--json', 'disposable_allow_mod'],
                extra_pythonpath=tmp,
            )
            self.assertEqual(proc_stale2.returncode, 1, proc_stale2.stderr + proc_stale2.stdout)
            self.assertEqual(json.loads(proc_stale2.stdout)['modules'][0]['status'], 'STALE_ALLOWLIST')

    def test_manifest_and_ast_drift_guard(self):
        """Test 12 (kills M6, pins Condition 1 & 4 counts): full-tree AST drift guard over root/tools/reports."""
        errors, summary = csr.validate_manifest(REPO_ROOT)
        self.assertEqual(errors, [], 'manifest drift errors: %s' % errors)

        # Pin exact inventory counts derived from PLAN-681-r2 §3.1 table + R3/R9 updates (+1 agent_scores.py in .650.4, +1 wake_status.py in .637, +1 merge_gate.py in .750, +1 donewatch.py in .754, +1 task_writes.py in ebjl).
        self.assertEqual(summary['ast_wall_clock_readers'], 52)
        self.assertEqual(summary['direct_compare_covered'], 31)
        self.assertEqual(summary['direct_stamp_with_indirect_compare'], 1)
        self.assertEqual(summary['stamp_only_wall_clock'], 18)
        self.assertEqual(summary['manual_probes'], 2)
        self.assertEqual(summary['indirect_compare_covered'], 4)
        self.assertEqual(summary['excluded_flag_paths'], 3)
        self.assertEqual(summary['unshifted_nested_paths'], 2)
        self.assertEqual(summary['fast_modules'], 34)
        self.assertEqual(summary['extended_modules'], 58)
        self.assertIn('http_service.py', summary['direct_stamp_with_indirect_files'])
        self.assertIn('http_service.py', summary['indirect_covered_files'])
        self.assertNotIn('http_service.py', summary['direct_covered_files'])

        # Synthetic temp repo checks: unlisted root, tools/, and reports/ readers MUST fail.
        def _make_base_repo(root):
            _write_file(root / 'tests' / 'test_dummy.py', 'import unittest\n')
            _write_file(
                root / 'tools' / 'formatter_only.py',
                'import time\n'
                'def fmt(ts):\n'
                '    return time.strftime("%Y-%m-%d", time.gmtime(ts))\n',
            )
            _write_file(
                root / 'tools' / 'clock_shift' / 'sitecustomize.py',
                'import time\n_ = time.time()\n',
            )
            _write_file(
                root / 'tools' / 'clock_shift' / 'modules.json',
                json.dumps({
                    'schema_version': 1,
                    'fast': [{'module': 'tests.test_dummy', 'covers': [], 'timeout_seconds': 60}],
                    'extended': [],
                    'stamp_only_wall_clock': {},
                    'manual_probes': {},
                    'excluded_flag_paths': {},
                }),
            )

        with tempfile.TemporaryDirectory(prefix='cs-drift-') as tmp:
            base = Path(tmp) / 'clean'
            _make_base_repo(base)
            errs_clean, sum_clean = csr.validate_manifest(base)
            self.assertEqual(errs_clean, [])
            self.assertEqual(sum_clean['ast_wall_clock_readers'], 0)

            # (a) Unlisted root module calling datetime.now()
            root_case = Path(tmp) / 'root_unlisted'
            _make_base_repo(root_case)
            _write_file(
                root_case / 'new_root_reader.py',
                'from datetime import datetime, timezone\n'
                'def f():\n'
                '    return datetime.now(timezone.utc)\n',
            )
            errs_root, _ = csr.validate_manifest(root_case)
            self.assertTrue(
                any('unlisted wall-clock reader: new_root_reader.py' in e for e in errs_root),
                errs_root,
            )

            # (b) Unlisted tools/foo.py binding clock=time.time
            tools_case = Path(tmp) / 'tools_unlisted'
            _make_base_repo(tools_case)
            _write_file(
                tools_case / 'tools' / 'foo.py',
                'import time\n'
                'def worker(clock=time.time):\n'
                '    return clock\n',
            )
            errs_tools, _ = csr.validate_manifest(tools_case)
            self.assertTrue(
                any('unlisted wall-clock reader: tools/foo.py' in e for e in errs_tools),
                errs_tools,
            )

            # (c) Unlisted reports/bar.py calling time.time()
            reports_case = Path(tmp) / 'reports_unlisted'
            _make_base_repo(reports_case)
            _write_file(
                reports_case / 'reports' / 'bar.py',
                'import time\n'
                'def summarize():\n'
                '    return time.time()\n',
            )
            errs_reports, _ = csr.validate_manifest(reports_case)
            self.assertTrue(
                any('unlisted wall-clock reader: reports/bar.py' in e for e in errs_reports),
                errs_reports,
            )

    def test_r1_json_mode_pure_stdout_under_github_actions(self):
        """R1 pin: --json stdout must stay pure JSON when GITHUB_ACTIONS=true; human mode emits annotations."""
        with tempfile.TemporaryDirectory(prefix='cs-r1-') as tmp:
            allow_path = Path(tmp) / 'allowlist.json'
            _write_file(allow_path, '{}')
            _write_file(
                Path(tmp) / 'disposable_r1_bomb.py',
                'from datetime import datetime, timezone\nimport unittest\n'
                'class R1Bomb(unittest.TestCase):\n'
                '    def test_bomb(self):\n'
                '        self.assertLess(datetime.now(timezone.utc).year, 2027)\n' if dt_mod.datetime.now(dt_mod.timezone.utc).year == 2026 else
                'from datetime import datetime, timezone, timedelta\nimport unittest\n'
                'BASE = datetime.now(timezone.utc).replace(microsecond=0)\n'
                'class R1Bomb(unittest.TestCase):\n'
                '    def test_bomb(self):\n'
                '        self.assertLess(datetime.now(timezone.utc) - BASE, timedelta(days=14))\n',
            )
            gh_env = {'GITHUB_ACTIONS': 'true'}
            proc_json = _run_runner(
                ['--days', '30', '--allowlist', str(allow_path), '--json', 'disposable_r1_bomb'],
                extra_pythonpath=tmp,
                extra_env=gh_env,
            )
            self.assertEqual(proc_json.returncode, 1, proc_json.stderr + proc_json.stdout)
            self.assertNotIn('::error::', proc_json.stdout)
            self.assertNotIn('::warning::', proc_json.stdout)
            rep = json.loads(proc_json.stdout)
            self.assertEqual(rep['modules'][0]['status'], 'CLOCK_BOMB')

            proc_human = _run_runner(
                ['--days', '30', '--allowlist', str(allow_path), 'disposable_r1_bomb'],
                extra_pythonpath=tmp,
                extra_env=gh_env,
            )
            self.assertEqual(proc_human.returncode, 1, proc_human.stderr + proc_human.stdout)
            self.assertIn('::error::disposable_r1_bomb: CLOCK_BOMB', proc_human.stdout)

    def test_r2_crashed_confirmation_fails_closed(self):
        """R2 pin: S2 crash (exit 2 / missing completion) must fail as CONFIRMATION_FAILED, never FLAKY."""
        with tempfile.TemporaryDirectory(prefix='cs-r2-') as tmp:
            allow_path = Path(tmp) / 'allowlist.json'
            _write_file(allow_path, '{}')

            # Case A: fails S1, passes U1, crashes with sys.exit(2) during S2 before unittest finishes.
            counter_a = Path(tmp) / 'count_a.txt'
            _write_file(
                Path(tmp) / 'disposable_r2_crash.py',
                'import sys, unittest\nfrom pathlib import Path\n'
                'C = Path(%r)\n'
                'n = int(C.read_text()) if C.is_file() else 0\n'
                'n += 1\n'
                'C.write_text(str(n))\n'
                'if n == 3:\n'
                '    sys.exit(2)\n'
                'class R2CrashTests(unittest.TestCase):\n'
                '    def test_shifted_only(self):\n'
                '        if hasattr(sys, "_kittrial_clock_shift_days"):\n'
                '            self.fail("bomb in S1")\n' % str(counter_a),
            )
            proc_a = _run_runner(
                ['--days', '30', '--allowlist', str(allow_path), '--json', 'disposable_r2_crash'],
                extra_pythonpath=tmp,
            )
            self.assertEqual(proc_a.returncode, 1, proc_a.stderr + proc_a.stdout)
            rep_a = json.loads(proc_a.stdout)
            self.assertEqual(rep_a['modules'][0]['status'], 'CONFIRMATION_FAILED', rep_a)
            self.assertNotEqual(rep_a['modules'][0]['status'], 'FLAKY')

            # Case B: fails S1, passes U1, S2 exits 0 while omitting test_shifted_only completely.
            counter_b = Path(tmp) / 'count_b.txt'
            _write_file(
                Path(tmp) / 'disposable_r2_omit.py',
                'import sys, unittest\nfrom pathlib import Path\n'
                'C = Path(%r)\n'
                'n = int(C.read_text()) if C.is_file() else 0\n'
                'n += 1\n'
                'C.write_text(str(n))\n'
                'class R2OmitTests(unittest.TestCase):\n'
                '    def test_other_ok(self):\n'
                '        self.assertTrue(True)\n'
                '    if n != 3:\n'
                '        def test_shifted_only(self):\n'
                '            if hasattr(sys, "_kittrial_clock_shift_days"):\n'
                '                self.fail("bomb in S1")\n' % str(counter_b),
            )
            proc_b = _run_runner(
                ['--days', '30', '--allowlist', str(allow_path), '--json', 'disposable_r2_omit'],
                extra_pythonpath=tmp,
            )
            self.assertEqual(proc_b.returncode, 1, proc_b.stderr + proc_b.stdout)
            rep_b = json.loads(proc_b.stdout)
            self.assertEqual(rep_b['modules'][0]['status'], 'CONFIRMATION_FAILED', rep_b)

    def test_r3_unshifted_nested_paths_declared_and_documented(self):
        """R3 pin: standalone PYTHONPATH-stripped nested paths are declared in manifest and docs."""
        manifest = csr.load_manifest(REPO_ROOT / 'tools' / 'clock_shift' / 'modules.json')
        unshifted = manifest.get('unshifted_nested_paths', {})
        self.assertIn('tests.test_standalone_client_wait', unshifted)
        self.assertIn('tests.test_coordinator_http_wait', unshifted)

        doc = (REPO_ROOT / 'docs' / 'CLOCK_SHIFT_GUARD.md').read_text(encoding='utf-8')
        self.assertIn('direct', doc)
        self.assertIn('UNSHIFTED', doc)
        self.assertIn('tests.test_standalone_client_wait', doc)
        self.assertIn('tests.test_coordinator_http_wait', doc)

        with tempfile.TemporaryDirectory(prefix='cs-r3-') as tmp:
            allow_path = Path(tmp) / 'allowlist.json'
            _write_file(allow_path, '{}')
            _write_file(
                Path(tmp) / 'disposable_r3_mod.py',
                'import unittest\nclass T(unittest.TestCase):\n    def test_ok(self): pass\n',
            )
            man_path = Path(tmp) / 'modules.json'
            _write_file(
                man_path,
                json.dumps({
                    'schema_version': 1,
                    'fast': [{'module': 'disposable_r3_mod', 'covers': [], 'timeout_seconds': 30}],
                    'extended': [],
                    'stamp_only_wall_clock': {},
                    'manual_probes': {},
                    'excluded_flag_paths': {},
                    'unshifted_nested_paths': {
                        'disposable_r3_mod': 'UNSHIFTED nested test note',
                    },
                }),
            )
            proc = _run_runner(
                ['--days', '30', '--manifest', str(man_path), '--allowlist', str(allow_path),
                 '--json', 'disposable_r3_mod'],
                extra_pythonpath=tmp,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
            rep = json.loads(proc.stdout)
            self.assertEqual(rep['modules'][0].get('unshifted_nested_coverage'), 'UNSHIFTED nested test note')

    def test_r4_timeout_kills_sigterm_ignoring_grandchild(self):
        """R4 pin: POSIX timeout waits for group/grace and SIGKILLs a SIGTERM-ignoring grandchild."""
        if os.name != 'posix':
            self.skipTest('POSIX process-group SIGKILL check')
        with tempfile.TemporaryDirectory(prefix='cs-r4-') as tmp:
            allow_path = Path(tmp) / 'allowlist.json'
            gc_pid_file = Path(tmp) / 'gc_sigign.pid'
            _write_file(allow_path, '{}')
            _write_file(
                Path(tmp) / 'disposable_r4_sigign.py',
                'import signal, subprocess, sys, time, unittest\nfrom pathlib import Path\n'
                'GC_FILE = Path(%r)\n'
                'class R4Tests(unittest.TestCase):\n'
                '    def test_grandchild_ignores_sigterm(self):\n'
                '        gc_code = "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(30)"\n'
                '        p = subprocess.Popen([sys.executable, "-c", gc_code])\n'
                '        GC_FILE.write_text(str(p.pid), encoding="utf-8")\n'
                '        time.sleep(30)\n' % str(gc_pid_file),
            )
            proc = _run_runner(
                ['--days', '30', '--module-timeout', '2', '--total-budget', '30',
                 '--allowlist', str(allow_path), '--json', 'disposable_r4_sigign'],
                extra_pythonpath=tmp,
            )
            gc_pid = int(gc_pid_file.read_text(encoding='utf-8').strip()) if gc_pid_file.is_file() else None
            try:
                self.assertEqual(proc.returncode, 1, proc.stderr + proc.stdout)
                rep = json.loads(proc.stdout)
                self.assertEqual(rep['modules'][0]['status'], 'TIMEOUT', rep)
                self.assertIsNotNone(gc_pid, 'grandchild did not start')
                with self.assertRaises(ProcessLookupError):
                    os.kill(gc_pid, 0)
            finally:
                if gc_pid is not None:
                    try:
                        os.kill(gc_pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass

    def test_r5_allowlist_discovery_obeys_total_budget(self):
        """R5 pin: slow allowlist discovery cannot overrun total budget or escape uncaught."""
        with tempfile.TemporaryDirectory(prefix='cs-r5-') as tmp:
            allow_path = Path(tmp) / 'allowlist.json'
            _write_file(
                allow_path,
                json.dumps({
                    'disposable_r5_slow_disc.R5Tests.test_bomb': {
                        'reason': 'known st_mtime bomb',
                        'added_in': 'kittrial-5bb.681',
                    }
                }),
            )
            _write_file(
                Path(tmp) / 'disposable_r5_slow_disc.py',
                'import os, sys, time, unittest\n'
                'if sys.argv and sys.argv[0] == "-c" and "KITTRIAL_CLOCK_SHIFT_DAYS" not in os.environ:\n'
                '    time.sleep(2.5)\n'
                'class R5Tests(unittest.TestCase):\n'
                '    def test_bomb(self):\n'
                '        if hasattr(sys, "_kittrial_clock_shift_days"):\n'
                '            self.fail("allowlisted bomb")\n',
            )
            # Budget exhaustion during discovery must fail as BUDGET_EXCEEDED (exit 1), never ALLOWLISTED_BOMB (0).
            t0 = time.monotonic()
            proc = _run_runner(
                ['--days', '30', '--module-timeout', '10', '--total-budget', '1.2',
                 '--allowlist', str(allow_path), '--json', 'disposable_r5_slow_disc'],
                extra_pythonpath=tmp,
            )
            elapsed = time.monotonic() - t0
            self.assertEqual(proc.returncode, 1, proc.stderr + proc.stdout)
            self.assertNotIn('Traceback', proc.stderr)
            self.assertLess(elapsed, 6.0)
            rep = json.loads(proc.stdout)
            self.assertEqual(rep['modules'][0]['status'], 'BUDGET_EXCEEDED', rep)

    def test_r6_full_sweep_catches_orphan_exemption_for_removed_module(self):
        """R6 pin: --tier full flags exemptions whose owner module is absent from both tiers; explicit single runs stay cheap."""
        with tempfile.TemporaryDirectory(prefix='cs-r6-') as tmp:
            _write_file(
                Path(tmp) / 'disposable_r6_green.py',
                'import unittest\nclass G(unittest.TestCase):\n    def test_ok(self): pass\n',
            )
            man_path = Path(tmp) / 'modules.json'
            _write_file(
                man_path,
                json.dumps({
                    'schema_version': 1,
                    'fast': [{'module': 'disposable_r6_green', 'covers': [], 'timeout_seconds': 30}],
                    'extended': [],
                    'stamp_only_wall_clock': {},
                    'manual_probes': {},
                    'excluded_flag_paths': {},
                }),
            )
            allow_path = Path(tmp) / 'allowlist.json'
            _write_file(
                allow_path,
                json.dumps({
                    'tests.test_removed_or_renamed.GoneTests.test_old': {
                        'reason': 'stale removed module exemption',
                        'added_in': 'kittrial-5bb.681',
                    }
                }),
            )
            proc_full = _run_runner(
                ['--days', '30', '--tier', 'full', '--manifest', str(man_path),
                 '--allowlist', str(allow_path), '--json'],
                extra_pythonpath=tmp,
            )
            self.assertEqual(proc_full.returncode, 1, proc_full.stderr + proc_full.stdout)
            rep_full = json.loads(proc_full.stdout)
            self.assertTrue(
                any(m['status'] == 'STALE_ALLOWLIST' for m in rep_full['modules']),
                rep_full,
            )

            proc_single = _run_runner(
                ['--days', '30', '--manifest', str(man_path),
                 '--allowlist', str(allow_path), '--json', 'disposable_r6_green'],
                extra_pythonpath=tmp,
            )
            self.assertEqual(proc_single.returncode, 0, proc_single.stderr + proc_single.stdout)
            rep_single = json.loads(proc_single.stdout)
            self.assertEqual(rep_single['modules'][0]['status'], 'OK')

    def test_r7_fail_on_flaky_not_masked_by_allowlisted_bomb(self):
        """R7 pin: --fail-on-flaky exits 1 whenever flaky_tests is non-empty, even on ALLOWLISTED_BOMB."""
        with tempfile.TemporaryDirectory(prefix='cs-r7-') as tmp:
            counter_path = Path(tmp) / 'r7.count'
            allow_path = Path(tmp) / 'allowlist.json'
            _write_file(
                allow_path,
                json.dumps({
                    'disposable_r7_mix.MixTests.test_known_bomb': {
                        'reason': 'known allowlisted bomb',
                        'added_in': 'kittrial-5bb.681',
                    }
                }),
            )
            _write_file(
                Path(tmp) / 'disposable_r7_mix.py',
                'import sys, unittest\nfrom pathlib import Path\n'
                'C = Path(%r)\n'
                'class MixTests(unittest.TestCase):\n'
                '    def test_known_bomb(self):\n'
                '        if hasattr(sys, "_kittrial_clock_shift_days"):\n'
                '            self.fail("allowlisted shifted failure")\n'
                '    def test_transient_flake(self):\n'
                '        n = int(C.read_text()) if C.is_file() else 0\n'
                '        n += 1\n'
                '        C.write_text(str(n))\n'
                '        if n == 1:\n'
                '            self.fail("transient S1 flake")\n' % str(counter_path),
            )
            proc_default = _run_runner(
                ['--days', '30', '--allowlist', str(allow_path), '--json', 'disposable_r7_mix'],
                extra_pythonpath=tmp,
            )
            self.assertEqual(proc_default.returncode, 0, proc_default.stderr + proc_default.stdout)
            rep_def = json.loads(proc_default.stdout)
            self.assertEqual(rep_def['modules'][0]['status'], 'ALLOWLISTED_BOMB')
            self.assertEqual(
                rep_def['modules'][0]['flaky_tests'],
                ['disposable_r7_mix.MixTests.test_transient_flake'],
            )

            counter_path.unlink()
            proc_strict = _run_runner(
                ['--days', '30', '--fail-on-flaky', '--allowlist', str(allow_path),
                 '--json', 'disposable_r7_mix'],
                extra_pythonpath=tmp,
            )
            self.assertEqual(proc_strict.returncode, 1, proc_strict.stderr + proc_strict.stdout)

    def test_r8_release_docs_preserve_per_module_timeouts(self):
        """R8 pin: release commands omit --module-timeout 600 so tests.test_http_state_restore_truth gets 900s."""
        for rel_doc in ('docs/CLOCK_SHIFT_GUARD.md', 'docs/REAL_BD_TESTS.md'):
            text = (REPO_ROOT / rel_doc).read_text(encoding='utf-8')
            self.assertIn('--tier full', text, rel_doc)
            self.assertNotIn('--module-timeout 600', text, rel_doc)
            for line in text.splitlines():
                if '--tier full' in line:
                    self.assertNotIn('--module-timeout', line, rel_doc)
        manifest = csr.load_manifest(REPO_ROOT / 'tools' / 'clock_shift' / 'modules.json')
        targets = dict(csr._select_targets(manifest, 'full', [], None))
        self.assertEqual(targets.get('tests.test_http_state_restore_truth'), 900.0)

    def test_r9_inventory_separates_http_service_indirect_and_includes_named_tests(self):
        """R9 pin: http_service.py is in indirect_service_clock_compares & test_coordinator_notes; named test modules are in tiers."""
        manifest = csr.load_manifest(REPO_ROOT / 'tools' / 'clock_shift' / 'modules.json')
        self.assertNotIn('http_service.py', manifest['stamp_only_wall_clock'])
        self.assertIn('http_service.py', manifest['indirect_service_clock_compares'])
        ext_map = {e['module']: e for e in manifest['extended']}
        fast_map = {e['module']: e for e in manifest['fast']}
        self.assertIn('http_service.py', ext_map['tests.test_coordinator_notes']['covers'])
        self.assertIn('tests.test_588_r4', fast_map)
        self.assertIn('tests.test_agent_scope_followups', ext_map)

    def test_r10_shim_isinstance_preserves_user_subclasses(self):
        """R10 pin: plain datetime/date objects are NOT instances of user subclasses under the shim."""
        script = (
            'import datetime, json\n'
            'class SpecialDT(datetime.datetime):\n'
            '    pass\n'
            'class SpecialDate(datetime.date):\n'
            '    pass\n'
            'plain_dt = datetime.datetime(2025, 1, 1)\n'
            'now_dt = datetime.datetime.now()\n'
            'plain_d = datetime.date(2025, 1, 1)\n'
            'today_d = datetime.date.today()\n'
            'sub_dt = SpecialDT(2025, 1, 1)\n'
            'sub_d = SpecialDate(2025, 1, 1)\n'
            'print(json.dumps({\n'
            '    "plain_dt_is_special": isinstance(plain_dt, SpecialDT),\n'
            '    "now_dt_is_special": isinstance(now_dt, SpecialDT),\n'
            '    "sub_dt_is_special": isinstance(sub_dt, SpecialDT),\n'
            '    "sub_dt_is_datetime": isinstance(sub_dt, datetime.datetime),\n'
            '    "dt_subclass_of_special": issubclass(datetime.datetime, SpecialDT),\n'
            '    "plain_d_is_special": isinstance(plain_d, SpecialDate),\n'
            '    "today_d_is_special": isinstance(today_d, SpecialDate),\n'
            '    "sub_d_is_special": isinstance(sub_d, SpecialDate),\n'
            '    "sub_d_is_date": isinstance(sub_d, datetime.date),\n'
            '    "d_subclass_of_special": issubclass(datetime.date, SpecialDate),\n'
            '}))\n'
        )
        env = csr.build_child_env(os.environ, REPO_ROOT, SHIM_DIR, shifted=True, days=30)
        proc = subprocess.run(
            [sys.executable, '-X', 'utf8', '-c', script],
            env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=30,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        data = json.loads(proc.stdout)
        self.assertFalse(data['plain_dt_is_special'])
        self.assertFalse(data['now_dt_is_special'])
        self.assertTrue(data['sub_dt_is_special'])
        self.assertTrue(data['sub_dt_is_datetime'])
        self.assertFalse(data['dt_subclass_of_special'])
        self.assertFalse(data['plain_d_is_special'])
        self.assertFalse(data['today_d_is_special'])
        self.assertTrue(data['sub_d_is_special'])
        self.assertTrue(data['sub_d_is_date'])
        self.assertFalse(data['d_subclass_of_special'])

    def test_r11_invalid_manifest_and_unreadable_module_exit_2(self):
        """R11 pin: malformed manifest entries, missing modules, and unreadable files exit 2 before classification."""
        with tempfile.TemporaryDirectory(prefix='cs-r11-') as tmp:
            allow_path = Path(tmp) / 'allowlist.json'
            _write_file(allow_path, '{}')

            bad_man = Path(tmp) / 'bad_manifest.json'
            _write_file(
                bad_man,
                json.dumps({
                    'schema_version': 1,
                    'fast': [{}],
                    'extended': [],
                    'stamp_only_wall_clock': {},
                    'manual_probes': {},
                    'excluded_flag_paths': {},
                }),
            )
            proc_bad_man = _run_runner(
                ['--days', '30', '--manifest', str(bad_man), '--allowlist', str(allow_path), '--tier', 'fast']
            )
            self.assertEqual(proc_bad_man.returncode, 2, proc_bad_man.stderr + proc_bad_man.stdout)
            self.assertNotIn('Traceback', proc_bad_man.stderr)

            proc_missing = _run_runner(
                ['--days', '30', '--allowlist', str(allow_path), '--json', 'tests.nonexistent_clock_shift_mod_xyz']
            )
            self.assertEqual(proc_missing.returncode, 2, proc_missing.stderr + proc_missing.stdout)

            unreadable = Path(tmp) / 'disposable_r11_unreadable.py'
            unreadable.write_bytes(b'\xff\xfe\xfd invalid utf-8')
            proc_unreadable = _run_runner(
                ['--days', '30', '--allowlist', str(allow_path), '--json', 'disposable_r11_unreadable'],
                extra_pythonpath=tmp,
            )
            self.assertEqual(proc_unreadable.returncode, 2, proc_unreadable.stderr + proc_unreadable.stdout)

    def test_ci_clock_shift_job_fetches_full_history(self):
        """CI pin: clock-shift job uses fetch-depth: 0 and endpoint_python avoids os.execvpe on Windows."""
        yml_text = (REPO_ROOT / '.github' / 'workflows' / 'tests.yml').read_text(encoding='utf-8')
        cs_section = yml_text.split('\n  clock-shift:\n', 1)[1].split('\n  release:\n', 1)[0]
        self.assertIn('fetch-depth: 0', cs_section)
        ep_text = ENDPOINT_PYTHON.read_text(encoding='utf-8')
        self.assertIn("os.name == 'posix'", ep_text)
        self.assertIn('subprocess.run', ep_text)

    def test_f1_s2_requires_terminal_success_from_direct_runner(self):
        """F1 pin: S2 skip in setUp, skipped failing subTest, and nested unittest + os._exit(0) must all end CONFIRMATION_FAILED (exit 1)."""
        with tempfile.TemporaryDirectory(prefix='cs-f1-') as tmp:
            allow_path = Path(tmp) / 'allowlist.json'
            _write_file(allow_path, '{}')

            # (a) setUp skips during S2
            counter_a = Path(tmp) / 'f1_a.count'
            _write_file(
                Path(tmp) / 'disposable_f1_setup_skip.py',
                'import sys, unittest\nfrom pathlib import Path\n'
                'C = Path(%r)\n'
                'n = int(C.read_text()) if C.is_file() else 0\n'
                'n += 1\n'
                'C.write_text(str(n))\n'
                'class F1SetupSkipTests(unittest.TestCase):\n'
                '    def setUp(self):\n'
                '        if n == 3:\n'
                '            self.skipTest("skipped in S2 setUp")\n'
                '    def test_shifted_only(self):\n'
                '        if hasattr(sys, "_kittrial_clock_shift_days"):\n'
                '            self.fail("shifted failure in S1")\n' % str(counter_a),
            )
            with self.subTest(case='setup_skip'):
                proc_a = _run_runner(
                    ['--days', '30', '--allowlist', str(allow_path), '--json', 'disposable_f1_setup_skip'],
                    extra_pythonpath=tmp,
                )
                self.assertEqual(proc_a.returncode, 1, proc_a.stderr + proc_a.stdout)
                rep_a = json.loads(proc_a.stdout)
                self.assertEqual(rep_a['modules'][0]['status'], 'CONFIRMATION_FAILED', rep_a)
                self.assertEqual(rep_a['modules'][0]['flaky_tests'], [], rep_a)

            # (b) failing subTest skips during S2 while another subTest passes
            counter_b = Path(tmp) / 'f1_b.count'
            _write_file(
                Path(tmp) / 'disposable_f1_subtest_skip.py',
                'import sys, unittest\nfrom pathlib import Path\n'
                'C = Path(%r)\n'
                'n = int(C.read_text()) if C.is_file() else 0\n'
                'n += 1\n'
                'C.write_text(str(n))\n'
                'class F1SubTestSkipTests(unittest.TestCase):\n'
                '    def test_with_subtests(self):\n'
                '        with self.subTest("failing_arm"):\n'
                '            if n == 3:\n'
                '                self.skipTest("skipped failing subTest in S2")\n'
                '            if hasattr(sys, "_kittrial_clock_shift_days"):\n'
                '                self.fail("shifted subTest failure in S1")\n'
                '        with self.subTest("passing_arm"):\n'
                '            self.assertTrue(True)\n' % str(counter_b),
            )
            with self.subTest(case='subtest_skip'):
                proc_b = _run_runner(
                    ['--days', '30', '--allowlist', str(allow_path), '--json', 'disposable_f1_subtest_skip'],
                    extra_pythonpath=tmp,
                )
                self.assertEqual(proc_b.returncode, 1, proc_b.stderr + proc_b.stdout)
                rep_b = json.loads(proc_b.stdout)
                self.assertEqual(rep_b['modules'][0]['status'], 'CONFIRMATION_FAILED', rep_b)
                self.assertEqual(rep_b['modules'][0]['flaky_tests'], [], rep_b)

            # (c) nested unittest prints 'Ran 1 test ... OK' then outer test calls os._exit(0)
            counter_c = Path(tmp) / 'f1_c.count'
            _write_file(
                Path(tmp) / 'disposable_f1_nested_ok.py',
                'import unittest\n'
                'class NestedOk(unittest.TestCase):\n'
                '    def test_inner(self):\n'
                '        self.assertTrue(True)\n',
            )
            _write_file(
                Path(tmp) / 'disposable_f1_nested_exit.py',
                'import os, subprocess, sys, unittest\nfrom pathlib import Path\n'
                'C = Path(%r)\n'
                'n = int(C.read_text()) if C.is_file() else 0\n'
                'n += 1\n'
                'C.write_text(str(n))\n'
                'class F1NestedExitTests(unittest.TestCase):\n'
                '    def test_shifted_only(self):\n'
                '        if n == 3:\n'
                '            subprocess.run([sys.executable, "-m", "unittest", "-v", "disposable_f1_nested_ok"], check=True)\n'
                '            os._exit(0)\n'
                '        if hasattr(sys, "_kittrial_clock_shift_days"):\n'
                '            self.fail("shifted failure in S1")\n' % str(counter_c),
            )
            with self.subTest(case='nested_unittest_os_exit'):
                proc_c = _run_runner(
                    ['--days', '30', '--allowlist', str(allow_path), '--json', 'disposable_f1_nested_exit'],
                    extra_pythonpath=tmp,
                )
                self.assertEqual(proc_c.returncode, 1, proc_c.stderr + proc_c.stdout)
                rep_c = json.loads(proc_c.stdout)
                self.assertEqual(rep_c['modules'][0]['status'], 'CONFIRMATION_FAILED', rep_c)
                self.assertEqual(rep_c['modules'][0]['flaky_tests'], [], rep_c)

    def test_f2_u1_must_affirmatively_pass_affected_test(self):
        """F2 pin: crashed or incomplete U1 cannot validate an exemption or call a failure transient."""
        with tempfile.TemporaryDirectory(prefix='cs-f2-') as tmp:
            # (a) Exempted method fails in S1 (and S2), U1 exits 2 early -> failing status (exit 1).
            allow_a = Path(tmp) / 'allow_a.json'
            _write_file(
                allow_a,
                json.dumps({
                    'disposable_f2_u1_crash.F2CrashTests.test_exempt_bomb': {
                        'reason': 'synthetic allowlisted bomb',
                        'added_in': 'kittrial-5bb.681',
                    }
                }),
            )
            _write_file(
                Path(tmp) / 'disposable_f2_u1_crash.py',
                'import sys, unittest\n'
                'if not hasattr(sys, "_kittrial_clock_shift_days"):\n'
                '    sys.exit(2)\n'
                'class F2CrashTests(unittest.TestCase):\n'
                '    def test_exempt_bomb(self):\n'
                '        self.fail("shifted failure")\n',
            )
            with self.subTest(case='u1_exit_2_crash'):
                proc_a = _run_runner(
                    ['--days', '30', '--allowlist', str(allow_a), '--json', 'disposable_f2_u1_crash'],
                    extra_pythonpath=tmp,
                )
                self.assertEqual(proc_a.returncode, 1, proc_a.stderr + proc_a.stdout)
                rep_a = json.loads(proc_a.stdout)
                self.assertIn(rep_a['modules'][0]['status'], csr.EXIT_ONE_STATUSES, rep_a)
                self.assertNotEqual(rep_a['modules'][0]['status'], 'ALLOWLISTED_BOMB', rep_a)

            # (b) Method fails in S1, skips in U1, passes in S2 -> failing status (exit 1), never FLAKY.
            allow_b = Path(tmp) / 'allow_b.json'
            _write_file(allow_b, '{}')
            counter_b = Path(tmp) / 'f2_b.count'
            _write_file(
                Path(tmp) / 'disposable_f2_u1_skip.py',
                'import sys, unittest\nfrom pathlib import Path\n'
                'C = Path(%r)\n'
                'n = int(C.read_text()) if C.is_file() else 0\n'
                'n += 1\n'
                'C.write_text(str(n))\n'
                'class F2SkipTests(unittest.TestCase):\n'
                '    def test_transient_without_u1_pass(self):\n'
                '        if n == 1:\n'
                '            self.fail("S1 failure")\n'
                '        if n == 2:\n'
                '            self.skipTest("U1 skipped instead of passing")\n' % str(counter_b),
            )
            with self.subTest(case='u1_skip_transient'):
                proc_b = _run_runner(
                    ['--days', '30', '--allowlist', str(allow_b), '--json', 'disposable_f2_u1_skip'],
                    extra_pythonpath=tmp,
                )
                self.assertEqual(proc_b.returncode, 1, proc_b.stderr + proc_b.stdout)
                rep_b = json.loads(proc_b.stdout)
                self.assertIn(rep_b['modules'][0]['status'], csr.EXIT_ONE_STATUSES, rep_b)
                self.assertNotEqual(rep_b['modules'][0]['status'], 'FLAKY', rep_b)

    def test_f3_endpoint_python_preserves_signed_32bit_exit_codes(self):
        """F3 pin: tests/endpoint_python.py converts high-bit unsigned child status to signed 32-bit for SystemExit."""
        import importlib.util
        from unittest import mock

        spec = importlib.util.spec_from_file_location('endpoint_python_under_test', str(ENDPOINT_PYTHON))
        ep_mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(ep_mod)

        # Unit pin on non-POSIX branch for ordinary nonzero and high-bit Windows NTSTATUS codes.
        cases = [
            (0, 0),
            (37, 37),
            (0x80000000, -0x80000000),
            (0xC0000005, 0xC0000005 - 0x100000000),
            (0xFFFFFFFF, -1),
        ]
        for child_code, expected_sys_exit in cases:
            with self.subTest(child_code=hex(child_code)):
                fake_completed = mock.Mock(returncode=child_code)
                with mock.patch.object(ep_mod, 'build_environment', return_value=dict(os.environ)), \
                        mock.patch.object(ep_mod.os, 'name', 'nt'), \
                        mock.patch.object(ep_mod.subprocess, 'run', return_value=fake_completed):
                    with self.assertRaises(SystemExit) as ctx:
                        ep_mod.main()
                    self.assertEqual(ctx.exception.code, expected_sys_exit)
                    self.assertGreaterEqual(ctx.exception.code, -0x80000000)
                    self.assertLessEqual(ctx.exception.code, 0x7FFFFFFF)
                    self.assertEqual(ctx.exception.code & 0xFFFFFFFF, child_code)

        # Real subprocess pin: ordinary nonzero code on all platforms, plus high-bit NTSTATUS on Windows.
        with tempfile.TemporaryDirectory(prefix='cs-f3-') as tmp:
            clean_env = dict(os.environ)
            for key in ('PYTHONPATH', 'KITTRIAL_CLOCK_SHIFT_DAYS',
                        'KITTRIAL_CLOCK_SHIFT_PROOF_DIR', 'LD_PRELOAD'):
                clean_env.pop(key, None)
            clean_env['HOME'] = tmp

            proc_ordinary = subprocess.run(
                [sys.executable, str(ENDPOINT_PYTHON), '-c', 'import sys; sys.exit(37)'],
                env=clean_env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=30,
            )
            self.assertEqual(proc_ordinary.returncode, 37, proc_ordinary.stderr)

            if os.name == 'nt':
                high_bit = 0xC0000005
                signed_high = high_bit - 0x100000000
                proc_high = subprocess.run(
                    [sys.executable, str(ENDPOINT_PYTHON), '-c', 'import sys; sys.exit(%d)' % signed_high],
                    env=clean_env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=30,
                )
                self.assertEqual(proc_high.returncode, high_bit, proc_high.stderr)

    def test_r3_allowlist_and_f4_cache_retention_manifest(self):
        """B1-B4 & F4 pin: five ruled exact-method entries + tests.test_changes_since_checkpoint in extended."""
        allowlist = csr.load_allowlist(REPO_ROOT / 'tools' / 'clock_shift' / 'allowlist.json')
        ruled_five = [
            'tests.test_coordinator_http_wait.NativeCoordinatorWaitTests.test_comment_scope_ignores_own_writes_on_native_review_and_lane_triggers',
            'tests.test_coordinator_http_wait.NativeCoordinatorWaitTests.test_native_triggers_cli_parity_own_progress_and_revocation',
            'tests.test_waits_real_bd.RealBdWaitingTests.test_open_task_wait_ack_verdict_and_metrics_over_real_bd',
            'tests.test_lanes_real_bd.RealBdLaneStateTests.test_reposted_wait_shows_current_checkpoint_and_declared_deadline',
            'tests.test_review_standards.PortableReviewStandardsUnitTests.test_portable_m1c_dotted_and_boundary_signoff_filenames_and_nonregular_tolerance',
        ]
        for tid in ruled_five:
            self.assertIn(tid, allowlist)
            self.assertEqual(allowlist[tid]['added_in'], 'kittrial-5bb.681')
            self.assertTrue(allowlist[tid]['reason'].strip())
        self.assertNotEqual(allowlist[ruled_five[0]]['reason'], allowlist[ruled_five[1]]['reason'])

        manifest = csr.load_manifest(REPO_ROOT / 'tools' / 'clock_shift' / 'modules.json')
        ext_map = {e['module']: e for e in manifest['extended']}
        self.assertIn('tests.test_changes_since_checkpoint', ext_map)
        self.assertIn('read_cache.py', ext_map['tests.test_changes_since_checkpoint'].get('covers', []))
        f4_ids = [
            'tests.test_changes_since_checkpoint.TheHistoryReadIsBoundedCase.test_an_aged_history_file_is_pruned_even_when_few_files_exist',
            'tests.test_changes_since_checkpoint.TheHistoryReadIsBoundedCase.test_the_history_cache_is_pruned_by_age_and_count',
            'tests.test_changes_since_checkpoint.TheReadIsReadOnlyCase.test_the_cache_serves_one_generation_and_refuses_a_tampered_file',
        ]
        for f4_id in f4_ids:
            self.assertIn(f4_id, allowlist)
            self.assertEqual(allowlist[f4_id]['added_in'], 'kittrial-5bb.681')
            self.assertTrue(allowlist[f4_id]['reason'].strip())

    def test_f5_f6_preflight_shadowed_package_and_overflow_timeout_exit_2(self):
        """F5 & F6 pin: shadowed namespace package target and 10**310 manifest timeout both exit 2 cleanly."""
        with tempfile.TemporaryDirectory(prefix='cs-f5f6-') as tmp:
            allow_path = Path(tmp) / 'allowlist.json'
            _write_file(allow_path, '{}')

            # F5: a regular 'tests' package on extra PYTHONPATH shadows the repo's namespace 'tests' package.
            shadow_dir = Path(tmp) / 'shadow'
            _write_file(shadow_dir / 'tests' / '__init__.py', '# regular package shadowing namespace tests\n')
            with self.subTest(case='f5_shadowed_package'):
                proc_f5 = _run_runner(
                    ['--days', '30', '--allowlist', str(allow_path), '--json', 'tests.test_review_workflow'],
                    extra_pythonpath=shadow_dir,
                )
                self.assertEqual(proc_f5.returncode, 2, proc_f5.stderr + proc_f5.stdout)
                self.assertNotIn('PREEXISTING_FAILURE', proc_f5.stdout)

            # F6: out-of-range JSON integer timeout (10**310) -> ConfigError, exit 2, no Traceback.
            bad_timeout_man = Path(tmp) / 'overflow_manifest.json'
            _write_file(
                bad_timeout_man,
                '{"schema_version": 1, "fast": [{"module": "tests.test_credential_store", '
                '"covers": [], "timeout_seconds": %s}], "extended": [], '
                '"stamp_only_wall_clock": {}, "manual_probes": {}, "excluded_flag_paths": {}}\n' % (10 ** 310),
            )
            with self.subTest(case='f6_overflow_timeout'):
                proc_f6 = _run_runner(
                    ['--days', '30', '--manifest', str(bad_timeout_man),
                     '--allowlist', str(allow_path), '--tier', 'fast'],
                )
                self.assertEqual(proc_f6.returncode, 2, proc_f6.stderr + proc_f6.stdout)
                self.assertNotIn('Traceback', proc_f6.stderr)
                self.assertNotIn('OverflowError', proc_f6.stderr)

    def test_r3_6_preflight_resolves_nested_namespace_package(self):
        """R3-6 pin (next to F5): nested namespace package review_outer.inner.test_sample resolves cleanly."""
        with tempfile.TemporaryDirectory(prefix='cs-r3-6-') as tmp:
            allow_path = Path(tmp) / 'allowlist.json'
            _write_file(allow_path, '{}')
            _write_file(
                Path(tmp) / 'review_outer' / 'inner' / 'test_sample.py',
                'import unittest\n\n'
                'class SampleTests(unittest.TestCase):\n'
                '    def test_ok(self):\n'
                '        self.assertTrue(True)\n',
            )
            self.assertFalse((Path(tmp) / 'review_outer' / '__init__.py').exists())
            self.assertFalse((Path(tmp) / 'review_outer' / 'inner' / '__init__.py').exists())
            proc = _run_runner(
                ['--days', '30', '--allowlist', str(allow_path), '--json',
                 'review_outer.inner.test_sample'],
                extra_pythonpath=tmp,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
            self.assertNotIn('KeyError', proc.stderr)
            rep = json.loads(proc.stdout)
            rec = rep['modules'][0]
            self.assertEqual(rec['status'], 'OK', rec)
            self.assertEqual(rec['tests'], 1, rec)

    def test_r3_1_own_case_id_ignores_test_case_attr(self):
        """R3-1 pin (probe alt_case_attr): ordinary callbacks use the case's own id(), not self.test_case."""
        with tempfile.TemporaryDirectory(prefix='cs-r3-1-') as tmp:
            allow_path = Path(tmp) / 'allowlist.json'
            _write_file(
                allow_path,
                json.dumps({
                    'disposable_r3_1_alt_attr.Case.test_target': {
                        'reason': 'synthetic fixture',
                        'added_in': 'kittrial-5bb.681',
                    }
                }),
            )
            stage_path = Path(tmp) / 'stage'
            _write_file(
                Path(tmp) / 'disposable_r3_1_alt_attr.py',
                'import unittest\nfrom pathlib import Path\n'
                'COUNTER = Path(%r)\n'
                'stage = 1 + (int(COUNTER.read_text(encoding="utf-8")) if COUNTER.exists() else 0)\n'
                'COUNTER.write_text(str(stage), encoding="utf-8")\n\n'
                'class Case(unittest.TestCase):\n'
                '    def test_target(self):\n'
                '        self.fail("target fails")\n\n'
                'class Comparison(unittest.TestCase):\n'
                '    def setUp(self):\n'
                '        self.test_case = Case("test_target")\n'
                '    def test_independent(self):\n'
                '        pass\n\n'
                'def load_tests(loader, tests, pattern):\n'
                '    return loader.loadTestsFromTestCase(Comparison if stage == 2 else Case)\n' % str(stage_path),
            )
            proc = _run_runner(
                ['--days', '30', '--allowlist', str(allow_path), '--json', 'disposable_r3_1_alt_attr'],
                extra_pythonpath=tmp,
            )
            self.assertEqual(proc.returncode, 1, proc.stderr + proc.stdout)
            rep = json.loads(proc.stdout)
            self.assertEqual(rep['modules'][0]['status'], 'CONFIRMATION_FAILED', rep)
            self.assertNotEqual(rep['modules'][0]['status'], 'ALLOWLISTED_BOMB', rep)

    def test_r3_2_writer_pid_must_match_launched_child(self):
        """R3-2 pin (probe fork_result): result written by a different PID fails closed as CONFIRMATION_FAILED."""
        with tempfile.TemporaryDirectory(prefix='cs-r3-2-') as tmp:
            allow_path = Path(tmp) / 'allowlist.json'
            _write_file(allow_path, '{}')

            if hasattr(os, 'fork'):
                stage_fork = Path(tmp) / 'stage_fork'
                _write_file(
                    Path(tmp) / 'disposable_r3_2_fork.py',
                    'import os, unittest\nfrom pathlib import Path\n'
                    'COUNTER = Path(%r)\n'
                    'stage = 1 + (int(COUNTER.read_text(encoding="utf-8")) if COUNTER.exists() else 0)\n'
                    'COUNTER.write_text(str(stage), encoding="utf-8")\n\n'
                    'class Case(unittest.TestCase):\n'
                    '    def test_target(self):\n'
                    '        if stage == 1:\n'
                    '            self.fail("S1 failure")\n'
                    '        if stage == 3:\n'
                    '            pid = os.fork()\n'
                    '            if pid:\n'
                    '                os.waitpid(pid, 0)\n'
                    '                os._exit(0)\n' % str(stage_fork),
                )
                with self.subTest(case='fork_result'):
                    proc = _run_runner(
                        ['--days', '30', '--allowlist', str(allow_path), '--json', 'disposable_r3_2_fork'],
                        extra_pythonpath=tmp,
                    )
                    self.assertEqual(proc.returncode, 1, proc.stderr + proc.stdout)
                    rep = json.loads(proc.stdout)
                    self.assertEqual(rep['modules'][0]['status'], 'CONFIRMATION_FAILED', rep)
                    self.assertNotEqual(rep['modules'][0]['status'], 'FLAKY', rep)

            # Portable pin (runs on Windows and POSIX): writer_pid mismatch is rejected by the parent.
            stage_port = Path(tmp) / 'stage_port'
            _write_file(
                Path(tmp) / 'disposable_r3_2_pid_mismatch.py',
                'import os, unittest\nfrom pathlib import Path\n'
                'COUNTER = Path(%r)\n'
                'stage = 1 + (int(COUNTER.read_text(encoding="utf-8")) if COUNTER.exists() else 0)\n'
                'COUNTER.write_text(str(stage), encoding="utf-8")\n\n'
                'class Case(unittest.TestCase):\n'
                '    def test_target(self):\n'
                '        if stage == 1:\n'
                '            self.fail("S1 failure")\n'
                '        if stage == 3:\n'
                '            wrong_pid = os.getpid() + 1\n'
                '            os.getpid = lambda: wrong_pid\n' % str(stage_port),
            )
            with self.subTest(case='portable_writer_pid_mismatch'):
                proc_p = _run_runner(
                    ['--days', '30', '--allowlist', str(allow_path), '--json', 'disposable_r3_2_pid_mismatch'],
                    extra_pythonpath=tmp,
                )
                self.assertEqual(proc_p.returncode, 1, proc_p.stderr + proc_p.stdout)
                rep_p = json.loads(proc_p.stdout)
                self.assertEqual(rep_p['modules'][0]['status'], 'CONFIRMATION_FAILED', rep_p)
                self.assertNotEqual(rep_p['modules'][0]['status'], 'FLAKY', rep_p)

    def test_r3_3_exit_code_contradicting_structured_result_fails_closed(self):
        """R3-3 pin (probes late_u1, late_s2_exempt, zeroed_exit): contradictory exit codes fail as CONFIRMATION_FAILED."""
        with tempfile.TemporaryDirectory(prefix='cs-r3-3-') as tmp:
            # (a) late_u1: passing U1 exits 23 via atexit -> cannot validate exemption
            allow_u1 = Path(tmp) / 'allow_u1.json'
            _write_file(
                allow_u1,
                json.dumps({
                    'disposable_r3_3_late_u1.Case.test_target': {
                        'reason': 'synthetic fixture',
                        'added_in': 'kittrial-5bb.681',
                    }
                }),
            )
            stage_u1 = Path(tmp) / 'stage_u1'
            _write_file(
                Path(tmp) / 'disposable_r3_3_late_u1.py',
                'import atexit, os, unittest\nfrom pathlib import Path\n'
                'COUNTER = Path(%r)\n'
                'stage = 1 + (int(COUNTER.read_text(encoding="utf-8")) if COUNTER.exists() else 0)\n'
                'COUNTER.write_text(str(stage), encoding="utf-8")\n\n'
                'class Case(unittest.TestCase):\n'
                '    def test_target(self):\n'
                '        if stage == 2:\n'
                '            atexit.register(os._exit, 23)\n'
                '        else:\n'
                '            self.fail("shifted failure")\n' % str(stage_u1),
            )
            with self.subTest(case='late_u1'):
                proc_u1 = _run_runner(
                    ['--days', '30', '--allowlist', str(allow_u1), '--json', 'disposable_r3_3_late_u1'],
                    extra_pythonpath=tmp,
                )
                self.assertEqual(proc_u1.returncode, 1, proc_u1.stderr + proc_u1.stdout)
                rep_u1 = json.loads(proc_u1.stdout)
                self.assertEqual(rep_u1['modules'][0]['status'], 'CONFIRMATION_FAILED', rep_u1)
                self.assertNotEqual(rep_u1['modules'][0]['status'], 'ALLOWLISTED_BOMB', rep_u1)

            # (b) late_s2_exempt: allowlisted failing S2 exits 23 via atexit -> cannot authorize ALLOWLISTED_BOMB
            allow_s2 = Path(tmp) / 'allow_s2.json'
            _write_file(
                allow_s2,
                json.dumps({
                    'disposable_r3_3_late_s2_exempt.Case.test_target': {
                        'reason': 'synthetic fixture',
                        'added_in': 'kittrial-5bb.681',
                    }
                }),
            )
            stage_s2 = Path(tmp) / 'stage_s2'
            _write_file(
                Path(tmp) / 'disposable_r3_3_late_s2_exempt.py',
                'import atexit, os, unittest\nfrom pathlib import Path\n'
                'COUNTER = Path(%r)\n'
                'stage = 1 + (int(COUNTER.read_text(encoding="utf-8")) if COUNTER.exists() else 0)\n'
                'COUNTER.write_text(str(stage), encoding="utf-8")\n\n'
                'class Case(unittest.TestCase):\n'
                '    def test_target(self):\n'
                '        if stage == 3:\n'
                '            atexit.register(os._exit, 23)\n'
                '        if stage != 2:\n'
                '            self.fail("shifted failure")\n' % str(stage_s2),
            )
            with self.subTest(case='late_s2_exempt'):
                proc_s2 = _run_runner(
                    ['--days', '30', '--allowlist', str(allow_s2), '--json', 'disposable_r3_3_late_s2_exempt'],
                    extra_pythonpath=tmp,
                )
                self.assertEqual(proc_s2.returncode, 1, proc_s2.stderr + proc_s2.stdout)
                rep_s2 = json.loads(proc_s2.stdout)
                self.assertEqual(rep_s2['modules'][0]['status'], 'CONFIRMATION_FAILED', rep_s2)
                self.assertNotEqual(rep_s2['modules'][0]['status'], 'ALLOWLISTED_BOMB', rep_s2)

            # (c) zeroed_exit: failing S1 exits 0 via atexit -> cannot return OK
            allow_zero = Path(tmp) / 'allow_zero.json'
            _write_file(allow_zero, '{}')
            _write_file(
                Path(tmp) / 'disposable_r3_3_zeroed_exit.py',
                'import atexit, os, unittest\n\n'
                'class Case(unittest.TestCase):\n'
                '    def test_target(self):\n'
                '        atexit.register(os._exit, 0)\n'
                '        self.fail("S1 failed before zeroed exit")\n',
            )
            with self.subTest(case='zeroed_exit'):
                proc_z = _run_runner(
                    ['--days', '30', '--allowlist', str(allow_zero), '--json', 'disposable_r3_3_zeroed_exit'],
                    extra_pythonpath=tmp,
                )
                self.assertEqual(proc_z.returncode, 1, proc_z.stderr + proc_z.stdout)
                rep_z = json.loads(proc_z.stdout)
                self.assertEqual(rep_z['modules'][0]['status'], 'CONFIRMATION_FAILED', rep_z)
                self.assertNotEqual(rep_z['modules'][0]['status'], 'OK', rep_z)

    def test_r3_4_all_skipped_reruns_do_not_clear_synthetic_errors(self):
        """R3-4 pin (probes all_skip_process, module_all_skip): all-skipped reruns cannot turn synthetic errors into FLAKY."""
        with tempfile.TemporaryDirectory(prefix='cs-r3-4-') as tmp:
            allow_path = Path(tmp) / 'allowlist.json'
            _write_file(allow_path, '{}')

            # (a) all_skip_process: S1 exits 2 inside method, U1 and S2 skip it
            stage_proc = Path(tmp) / 'stage_proc'
            _write_file(
                Path(tmp) / 'disposable_r3_4_all_skip_process.py',
                'import os, unittest\nfrom pathlib import Path\n'
                'COUNTER = Path(%r)\n'
                'stage = 1 + (int(COUNTER.read_text(encoding="utf-8")) if COUNTER.exists() else 0)\n'
                'COUNTER.write_text(str(stage), encoding="utf-8")\n\n'
                'class Case(unittest.TestCase):\n'
                '    def test_target(self):\n'
                '        if stage == 1:\n'
                '            os._exit(2)\n'
                '        self.skipTest("fixture")\n' % str(stage_proc),
            )
            with self.subTest(case='all_skip_process'):
                proc_a = _run_runner(
                    ['--days', '30', '--allowlist', str(allow_path), '--json',
                     'disposable_r3_4_all_skip_process'],
                    extra_pythonpath=tmp,
                )
                self.assertEqual(proc_a.returncode, 1, proc_a.stderr + proc_a.stdout)
                rep_a = json.loads(proc_a.stdout)
                self.assertEqual(rep_a['modules'][0]['status'], 'CONFIRMATION_FAILED', rep_a)
                self.assertNotEqual(rep_a['modules'][0]['status'], 'FLAKY', rep_a)

            # (b) module_all_skip: S1 raises in setUpModule, only test is skipped in reruns
            stage_mod = Path(tmp) / 'stage_mod'
            _write_file(
                Path(tmp) / 'disposable_r3_4_module_all_skip.py',
                'import unittest\nfrom pathlib import Path\n'
                'COUNTER = Path(%r)\n'
                'stage = 1 + (int(COUNTER.read_text(encoding="utf-8")) if COUNTER.exists() else 0)\n'
                'COUNTER.write_text(str(stage), encoding="utf-8")\n\n'
                'def setUpModule():\n'
                '    if stage == 1:\n'
                '        raise RuntimeError("module setup")\n\n'
                'class Case(unittest.TestCase):\n'
                '    @unittest.skip("fixture")\n'
                '    def test_target(self):\n'
                '        pass\n' % str(stage_mod),
            )
            with self.subTest(case='module_all_skip'):
                proc_b = _run_runner(
                    ['--days', '30', '--allowlist', str(allow_path), '--json',
                     'disposable_r3_4_module_all_skip'],
                    extra_pythonpath=tmp,
                )
                self.assertEqual(proc_b.returncode, 1, proc_b.stderr + proc_b.stdout)
                rep_b = json.loads(proc_b.stdout)
                self.assertEqual(rep_b['modules'][0]['status'], 'CONFIRMATION_FAILED', rep_b)
                self.assertNotEqual(rep_b['modules'][0]['status'], 'FLAKY', rep_b)

    def test_r3_5_every_confirmation_checks_all_affected_ids(self):
        """R3-5 pin (probe later_skip): with --confirm-runs 2, S3 skipping an S2-passing ID fails as CONFIRMATION_FAILED."""
        with tempfile.TemporaryDirectory(prefix='cs-r3-5-') as tmp:
            allow_path = Path(tmp) / 'allowlist.json'
            _write_file(allow_path, '{}')
            stage_path = Path(tmp) / 'stage'
            _write_file(
                Path(tmp) / 'disposable_r3_5_later_skip.py',
                'import unittest\nfrom pathlib import Path\n'
                'COUNTER = Path(%r)\n'
                'stage = 1 + (int(COUNTER.read_text(encoding="utf-8")) if COUNTER.exists() else 0)\n'
                'COUNTER.write_text(str(stage), encoding="utf-8")\n\n'
                'class Case(unittest.TestCase):\n'
                '    def test_target(self):\n'
                '        if stage == 1:\n'
                '            self.fail("S1 failure")\n'
                '        if stage == 4:\n'
                '            self.skipTest("S3 skip")\n' % str(stage_path),
            )
            proc = _run_runner(
                ['--days', '30', '--allowlist', str(allow_path), '--confirm-runs', '2',
                 '--json', 'disposable_r3_5_later_skip'],
                extra_pythonpath=tmp,
            )
            self.assertEqual(proc.returncode, 1, proc.stderr + proc.stdout)
            rep = json.loads(proc.stdout)
            self.assertEqual(rep['modules'][0]['status'], 'CONFIRMATION_FAILED', rep)
            self.assertNotEqual(rep['modules'][0]['status'], 'FLAKY', rep)

    def test_r4_1_reexec_without_shim_activation_fails_closed(self):
        """R4-1 pin (probe exec_clock): shifted result publisher must establish its own shim activation."""
        with tempfile.TemporaryDirectory(prefix='cs-r4-1-') as tmp:
            allow_path = Path(tmp) / 'allowlist.json'
            _write_file(allow_path, '{}')

            if os.name == 'posix':
                events_path = Path(tmp) / 'events'
                mode_path = Path(tmp) / 'mode'
                _write_file(
                    Path(tmp) / 'disposable_r4_1_exec_clock.py',
                    'import os, sys, time, unittest\n'
                    'from pathlib import Path\n'
                    'EVENTS = Path(%r)\n'
                    'MODE = Path(%r)\n\n'
                    'class Case(unittest.TestCase):\n'
                    '    def test_fresh(self):\n'
                    '        delta = time.time() - Path(__file__).stat().st_mtime\n'
                    '        with EVENTS.open("a", encoding="utf-8") as handle:\n'
                    '            print(os.getpid(), sys.flags.no_site, round(delta), file=handle)\n'
                    '        mode = MODE.read_text(encoding="utf-8")\n'
                    '        if mode == "reexec_no_site" and len(EVENTS.read_text(encoding="utf-8").splitlines()) == 3:\n'
                    '            os.execv(sys.executable, [sys.executable, "-S", *sys.orig_argv[1:]])\n'
                    '        self.assertLess(delta, 86400)\n' % (str(events_path), str(mode_path)),
                )

                # Control: shifted failure without exec is CLOCK_BOMB (exit 1).
                _write_file(mode_path, 'baseline')
                with self.subTest(case='exec_clock_baseline'):
                    proc_base = _run_runner(
                        ['--days', '30', '--portable', '--allowlist', str(allow_path),
                         '--json', 'disposable_r4_1_exec_clock'],
                        extra_pythonpath=tmp,
                    )
                    self.assertEqual(proc_base.returncode, 1, proc_base.stderr + proc_base.stdout)
                    rep_base = json.loads(proc_base.stdout)
                    self.assertEqual(rep_base['modules'][0]['status'], 'CLOCK_BOMB', rep_base)

                # Probe exec_clock: S2 re-execs with -S (loses shim) and passes -> CONFIRMATION_FAILED (exit 1).
                events_path.unlink(missing_ok=True)
                _write_file(mode_path, 'reexec_no_site')
                with self.subTest(case='exec_clock_reexec_no_site'):
                    proc_reexec = _run_runner(
                        ['--days', '30', '--portable', '--allowlist', str(allow_path),
                         '--json', 'disposable_r4_1_exec_clock'],
                        extra_pythonpath=tmp,
                    )
                    self.assertEqual(proc_reexec.returncode, 1, proc_reexec.stderr + proc_reexec.stdout)
                    rep_reexec = json.loads(proc_reexec.stdout)
                    self.assertEqual(rep_reexec['modules'][0]['status'], 'CONFIRMATION_FAILED', rep_reexec)
                    self.assertNotEqual(rep_reexec['modules'][0]['status'], 'FLAKY', rep_reexec)

                # Positive control: S2 re-execs preserving shim activation -> accepted (FLAKY, exit 0).
                stage_same = Path(tmp) / 'stage_same'
                _write_file(
                    Path(tmp) / 'disposable_r4_1_exec_reactivated.py',
                    'import os, sys, unittest\n'
                    'from pathlib import Path\n'
                    'STAGE = Path(%r)\n'
                    'stage = 1 + (int(STAGE.read_text(encoding="utf-8")) if STAGE.exists() else 0)\n'
                    'STAGE.write_text(str(stage), encoding="utf-8")\n\n'
                    'class Case(unittest.TestCase):\n'
                    '    def test_target(self):\n'
                    '        if stage == 1:\n'
                    '            self.fail("S1 transient failure")\n'
                    '        if stage == 3:\n'
                    '            os.execv(sys.executable, sys.orig_argv)\n' % str(stage_same),
                )
                with self.subTest(case='exec_same_process_reactivated'):
                    proc_same = _run_runner(
                        ['--days', '30', '--portable', '--allowlist', str(allow_path),
                         '--json', 'disposable_r4_1_exec_reactivated'],
                        extra_pythonpath=tmp,
                    )
                    self.assertEqual(proc_same.returncode, 0, proc_same.stderr + proc_same.stdout)
                    rep_same = json.loads(proc_same.stdout)
                    self.assertEqual(rep_same['modules'][0]['status'], 'FLAKY', rep_same)

            # Portable pin (runs on Windows and POSIX): publisher without established shim activation fails closed.
            stage_port = Path(tmp) / 'stage_port'
            _write_file(
                Path(tmp) / 'disposable_r4_1_unactivated_publisher.py',
                'import sys, unittest\n'
                'from pathlib import Path\n'
                'STAGE = Path(%r)\n'
                'stage = 1 + (int(STAGE.read_text(encoding="utf-8")) if STAGE.exists() else 0)\n'
                'STAGE.write_text(str(stage), encoding="utf-8")\n\n'
                'class Case(unittest.TestCase):\n'
                '    def test_target(self):\n'
                '        if stage == 1:\n'
                '            self.fail("S1 failure")\n'
                '        if stage == 3:\n'
                '            for attr in ("_kittrial_clock_shift_days", "_kittrial_clock_shift_proof_file"):\n'
                '                if hasattr(sys, attr):\n'
                '                    delattr(sys, attr)\n' % str(stage_port),
            )
            with self.subTest(case='portable_unactivated_publisher'):
                proc_port = _run_runner(
                    ['--days', '30', '--portable', '--allowlist', str(allow_path),
                     '--json', 'disposable_r4_1_unactivated_publisher'],
                    extra_pythonpath=tmp,
                )
                self.assertEqual(proc_port.returncode, 1, proc_port.stderr + proc_port.stdout)
                rep_port = json.loads(proc_port.stdout)
                self.assertEqual(rep_port['modules'][0]['status'], 'CONFIRMATION_FAILED', rep_port)
                self.assertNotEqual(rep_port['modules'][0]['status'], 'FLAKY', rep_port)

    def test_r4_2_loader_failure_requires_target_module_success(self):
        """R4-2 pin (probe controls/load_failure_partial): sibling pass cannot clear a _FailedTest for affected."""
        with tempfile.TemporaryDirectory(prefix='cs-r4-2-') as tmp:
            allow_path = Path(tmp) / 'allowlist.json'
            _write_file(allow_path, '{}')

            # (a) affected fails import in S1 and skips in U1/S2 while sibling passes -> CONFIRMATION_FAILED (exit 1).
            d_skip = Path(tmp) / 'load_skip'
            stage_skip = d_skip / 'stage'
            _write_file(
                d_skip / 'disposable_r4_2_loader.py',
                'from pathlib import Path\n'
                'STAGE = Path(%r)\n'
                'stage = 1 + (int(STAGE.read_text(encoding="utf-8")) if STAGE.exists() else 0)\n'
                'STAGE.write_text(str(stage), encoding="utf-8")\n\n'
                'def load_tests(loader, tests, pattern):\n'
                '    return loader.loadTestsFromNames(["r4_2_affected", "r4_2_sibling"])\n' % str(stage_skip),
            )
            _write_file(
                d_skip / 'r4_2_affected.py',
                'from pathlib import Path\n'
                'import unittest\n'
                'stage = Path(%r).read_text(encoding="utf-8")\n'
                'if stage == "1":\n'
                '    raise ImportError("test dependency unavailable")\n\n'
                'class A(unittest.TestCase):\n'
                '    def test_target(self):\n'
                '        self.skipTest("optional")\n' % str(stage_skip),
            )
            _write_file(
                d_skip / 'r4_2_sibling.py',
                'import unittest\n\n'
                'class B(unittest.TestCase):\n'
                '    def test_sibling(self):\n'
                '        self.assertTrue(True)\n',
            )
            with self.subTest(case='load_failure_partial_sibling_only'):
                proc_skip = _run_runner(
                    ['--days', '30', '--allowlist', str(allow_path), '--json', 'disposable_r4_2_loader'],
                    extra_pythonpath=d_skip,
                )
                self.assertEqual(proc_skip.returncode, 1, proc_skip.stderr + proc_skip.stdout)
                rep_skip = json.loads(proc_skip.stdout)
                self.assertEqual(rep_skip['modules'][0]['status'], 'CONFIRMATION_FAILED', rep_skip)
                self.assertNotEqual(rep_skip['modules'][0]['status'], 'FLAKY', rep_skip)

            # (b) Positive control: affected actually passes in U1/S2 -> attributable to target -> FLAKY (exit 0).
            d_pass = Path(tmp) / 'load_pass'
            stage_pass = d_pass / 'stage'
            _write_file(
                d_pass / 'disposable_r4_2_loader_ok.py',
                'from pathlib import Path\n'
                'STAGE = Path(%r)\n'
                'stage = 1 + (int(STAGE.read_text(encoding="utf-8")) if STAGE.exists() else 0)\n'
                'STAGE.write_text(str(stage), encoding="utf-8")\n\n'
                'def load_tests(loader, tests, pattern):\n'
                '    return loader.loadTestsFromNames(["r4_2_affected_ok", "r4_2_sibling_ok"])\n' % str(stage_pass),
            )
            _write_file(
                d_pass / 'r4_2_affected_ok.py',
                'from pathlib import Path\n'
                'import unittest\n'
                'stage = Path(%r).read_text(encoding="utf-8")\n'
                'if stage == "1":\n'
                '    raise ImportError("transient import error")\n\n'
                'class A(unittest.TestCase):\n'
                '    def test_target(self):\n'
                '        self.assertTrue(True)\n' % str(stage_pass),
            )
            _write_file(
                d_pass / 'r4_2_sibling_ok.py',
                'import unittest\n\n'
                'class B(unittest.TestCase):\n'
                '    def test_sibling(self):\n'
                '        self.assertTrue(True)\n',
            )
            with self.subTest(case='load_failure_target_passes'):
                proc_pass = _run_runner(
                    ['--days', '30', '--allowlist', str(allow_path), '--json', 'disposable_r4_2_loader_ok'],
                    extra_pythonpath=d_pass,
                )
                self.assertEqual(proc_pass.returncode, 0, proc_pass.stderr + proc_pass.stdout)
                rep_pass = json.loads(proc_pass.stdout)
                self.assertEqual(rep_pass['modules'][0]['status'], 'FLAKY', rep_pass)

    def test_r4_3_module_fixture_matches_exact_module_not_child(self):
        """R4-3 pin (probe controls/package_fixture_partial): child module pass cannot clear parent package setUpModule error."""
        with tempfile.TemporaryDirectory(prefix='cs-r4-3-') as tmp:
            allow_path = Path(tmp) / 'allowlist.json'
            _write_file(allow_path, '{}')
            stage_path = Path(tmp) / 'stage'
            _write_file(
                Path(tmp) / 'review_pkg_r4_3' / '__init__.py',
                'from pathlib import Path\n'
                'import unittest\n'
                'STAGE = Path(%r)\n'
                'stage = 1 + (int(STAGE.read_text(encoding="utf-8")) if STAGE.exists() else 0)\n'
                'STAGE.write_text(str(stage), encoding="utf-8")\n\n'
                'def setUpModule():\n'
                '    if stage == 1:\n'
                '        raise RuntimeError("setup")\n'
                '    raise unittest.SkipTest("optional")\n\n'
                'class Case(unittest.TestCase):\n'
                '    def test_target(self):\n'
                '        self.assertTrue(True)\n\n'
                'def load_tests(loader, tests, pattern):\n'
                '    return unittest.TestSuite([tests, loader.loadTestsFromName(__name__ + ".child")])\n' % str(stage_path),
            )
            _write_file(
                Path(tmp) / 'review_pkg_r4_3' / 'child.py',
                'import unittest\n\n'
                'class B(unittest.TestCase):\n'
                '    def test_sibling(self):\n'
                '        self.assertTrue(True)\n',
            )
            proc = _run_runner(
                ['--days', '30', '--allowlist', str(allow_path), '--json', 'review_pkg_r4_3'],
                extra_pythonpath=tmp,
            )
            self.assertEqual(proc.returncode, 1, proc.stderr + proc.stdout)
            rep = json.loads(proc.stdout)
            self.assertEqual(rep['modules'][0]['status'], 'CONFIRMATION_FAILED', rep)
            self.assertNotEqual(rep['modules'][0]['status'], 'FLAKY', rep)

    def test_r5_1_dotted_module_direct_import_recovery(self):
        """R5-1 pin (probe manifest_cli): direct import recovery of a dotted module gives FLAKY while sibling/nested targets fail closed."""
        with tempfile.TemporaryDirectory(prefix='cs-r5-1-') as tmp:
            allow_path = Path(tmp) / 'allowlist.json'
            _write_file(allow_path, '{}')

            # (a) Direct load of a dotted module fails with ImportError in S1 and passes in U1/S2 -> FLAKY (exit 0).
            d_ok = Path(tmp) / 'dotted_ok'
            stage_ok = d_ok / 'stage'
            _write_file(d_ok / 'r5_1_pkg' / '__init__.py', '')
            _write_file(
                d_ok / 'r5_1_dep.py',
                'from pathlib import Path\n'
                'STAGE = Path(%r)\n'
                'stage = 1 + (int(STAGE.read_text(encoding="utf-8")) if STAGE.exists() else 0)\n'
                'STAGE.write_text(str(stage), encoding="utf-8")\n'
                'if stage == 1:\n'
                '    raise ImportError("dependency unavailable on first import")\n'
                'VALUE = 42\n' % str(stage_ok),
            )
            _write_file(
                d_ok / 'r5_1_pkg' / 'test_wait_backoff.py',
                'import unittest\n'
                'import r5_1_dep\n\n'
                'class DottedRecoveryTests(unittest.TestCase):\n'
                '    def test_dep_loaded(self):\n'
                '        self.assertEqual(r5_1_dep.VALUE, 42)\n',
            )
            with self.subTest(case='dotted_manifest_import_recovery'):
                proc_ok = _run_runner(
                    ['--days', '30', '--portable', '--allowlist', str(allow_path),
                     '--json', 'r5_1_pkg.test_wait_backoff'],
                    extra_pythonpath=d_ok,
                )
                self.assertEqual(proc_ok.returncode, 0, proc_ok.stderr + proc_ok.stdout)
                rep_ok = json.loads(proc_ok.stdout)
                rec_ok = rep_ok['modules'][0]
                self.assertEqual(rec_ok['status'], 'FLAKY', rec_ok)
                self.assertIn('S1', rec_ok['runs'])
                self.assertIn('U1', rec_ok['runs'])
                self.assertIn('S2', rec_ok['runs'])
                self.assertEqual(rec_ok['runs']['U1']['returncode'], 0, rec_ok)
                self.assertEqual(rec_ok['runs']['S2']['returncode'], 0, rec_ok)
                self.assertEqual(rec_ok['runs']['U1']['ran_tests'], 1, rec_ok)
                self.assertEqual(rec_ok['runs']['S2']['ran_tests'], 1, rec_ok)
                self.assertEqual(
                    rec_ok['flaky_tests'],
                    ['unittest.loader._FailedTest.test_wait_backoff'],
                    rec_ok,
                )

            # (b) Negative control: direct dotted import fails in S1; in U1/S2 requested module skips while sibling passes -> CONFIRMATION_FAILED (exit 1).
            d_sib = Path(tmp) / 'dotted_sib'
            stage_sib = d_sib / 'stage'
            _write_file(d_sib / 'r5_1_sib_pkg' / '__init__.py', '')
            _write_file(
                d_sib / 'r5_1_sib_pkg' / 'target.py',
                'from pathlib import Path\n'
                'import unittest\n'
                'STAGE = Path(%r)\n'
                'stage = 1 + (int(STAGE.read_text(encoding="utf-8")) if STAGE.exists() else 0)\n'
                'STAGE.write_text(str(stage), encoding="utf-8")\n'
                'if stage == 1:\n'
                '    raise ImportError("transient import failure")\n\n'
                'class TargetCase(unittest.TestCase):\n'
                '    def test_target(self):\n'
                '        self.skipTest("skipped on rerun")\n\n'
                'def load_tests(loader, tests, pattern):\n'
                '    return unittest.TestSuite([tests, loader.loadTestsFromName("r5_1_sib_pkg.sibling")])\n'
                % str(stage_sib),
            )
            _write_file(
                d_sib / 'r5_1_sib_pkg' / 'sibling.py',
                'import unittest\n\n'
                'class SiblingCase(unittest.TestCase):\n'
                '    def test_sibling(self):\n'
                '        self.assertTrue(True)\n',
            )
            with self.subTest(case='dotted_direct_import_sibling_only_fails_closed'):
                proc_sib = _run_runner(
                    ['--days', '30', '--portable', '--allowlist', str(allow_path),
                     '--json', 'r5_1_sib_pkg.target'],
                    extra_pythonpath=d_sib,
                )
                self.assertEqual(proc_sib.returncode, 1, proc_sib.stderr + proc_sib.stdout)
                rep_sib = json.loads(proc_sib.stdout)
                self.assertEqual(rep_sib['modules'][0]['status'], 'CONFIRMATION_FAILED', rep_sib)
                self.assertNotEqual(rep_sib['modules'][0]['status'], 'FLAKY', rep_sib)

            # (c) Negative control: requested dotted module loads cleanly and passes its own test,
            # while a nested dotted module with the SAME basename fails import in S1 and skips in U1/S2 -> CONFIRMATION_FAILED (exit 1).
            d_nested = Path(tmp) / 'dotted_nested'
            stage_nested = d_nested / 'stage'
            _write_file(d_nested / 'r5_1_outer' / '__init__.py', '')
            _write_file(d_nested / 'r5_1_other' / '__init__.py', '')
            _write_file(
                d_nested / 'r5_1_outer' / 'target.py',
                'from pathlib import Path\n'
                'import unittest\n'
                'STAGE = Path(%r)\n'
                'stage = 1 + (int(STAGE.read_text(encoding="utf-8")) if STAGE.exists() else 0)\n'
                'STAGE.write_text(str(stage), encoding="utf-8")\n\n'
                'class OwnCase(unittest.TestCase):\n'
                '    def test_own(self):\n'
                '        self.assertTrue(True)\n\n'
                'def load_tests(loader, tests, pattern):\n'
                '    return unittest.TestSuite([tests, loader.loadTestsFromName("r5_1_other.target")])\n'
                % str(stage_nested),
            )
            _write_file(
                d_nested / 'r5_1_other' / 'target.py',
                'from pathlib import Path\n'
                'import unittest\n'
                'stage = Path(%r).read_text(encoding="utf-8")\n'
                'if stage == "1":\n'
                '    raise ImportError("nested target unavailable")\n\n'
                'class OtherCase(unittest.TestCase):\n'
                '    def test_other(self):\n'
                '        self.skipTest("skipped on rerun")\n' % str(stage_nested),
            )
            with self.subTest(case='nested_same_basename_fails_closed'):
                proc_nested = _run_runner(
                    ['--days', '30', '--portable', '--allowlist', str(allow_path),
                     '--json', 'r5_1_outer.target'],
                    extra_pythonpath=d_nested,
                )
                self.assertEqual(proc_nested.returncode, 1, proc_nested.stderr + proc_nested.stdout)
                rep_nested = json.loads(proc_nested.stdout)
                self.assertEqual(rep_nested['modules'][0]['status'], 'CONFIRMATION_FAILED', rep_nested)
                self.assertNotEqual(rep_nested['modules'][0]['status'], 'FLAKY', rep_nested)

            # (d) Negative control: nested dotted module with ambiguous bare _FailedTest target fails closed even if nested module passes.
            d_amb = Path(tmp) / 'dotted_amb'
            stage_amb = d_amb / 'stage'
            _write_file(d_amb / 'r5_1_amb' / '__init__.py', '')
            _write_file(
                d_amb / 'r5_1_amb' / 'loader_mod.py',
                'from pathlib import Path\n'
                'STAGE = Path(%r)\n'
                'stage = 1 + (int(STAGE.read_text(encoding="utf-8")) if STAGE.exists() else 0)\n'
                'STAGE.write_text(str(stage), encoding="utf-8")\n\n'
                'def load_tests(loader, tests, pattern):\n'
                '    return loader.loadTestsFromNames(["r5_1_amb.affected", "r5_1_amb.sibling"])\n'
                % str(stage_amb),
            )
            _write_file(
                d_amb / 'r5_1_amb' / 'affected.py',
                'from pathlib import Path\n'
                'import unittest\n'
                'stage = Path(%r).read_text(encoding="utf-8")\n'
                'if stage == "1":\n'
                '    raise ImportError("nested dotted import error")\n\n'
                'class AffectedCase(unittest.TestCase):\n'
                '    def test_affected(self):\n'
                '        self.assertTrue(True)\n' % str(stage_amb),
            )
            _write_file(
                d_amb / 'r5_1_amb' / 'sibling.py',
                'import unittest\n\n'
                'class SiblingCase(unittest.TestCase):\n'
                '    def test_sibling(self):\n'
                '        self.assertTrue(True)\n',
            )
            with self.subTest(case='nested_dotted_ambiguous_target_fails_closed'):
                proc_amb = _run_runner(
                    ['--days', '30', '--portable', '--allowlist', str(allow_path),
                     '--json', 'r5_1_amb.loader_mod'],
                    extra_pythonpath=d_amb,
                )
                self.assertEqual(proc_amb.returncode, 1, proc_amb.stderr + proc_amb.stdout)
                rep_amb = json.loads(proc_amb.stdout)
                self.assertEqual(rep_amb['modules'][0]['status'], 'CONFIRMATION_FAILED', rep_amb)
                self.assertNotEqual(rep_amb['modules'][0]['status'], 'FLAKY', rep_amb)


if __name__ == '__main__':
    unittest.main()
