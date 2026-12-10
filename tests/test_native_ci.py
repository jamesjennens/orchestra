"""Pins for native real-bd CI provisioning, sharding, and skip gates (kittrial-5bb.675)."""
import collections
import contextlib
import hashlib
import http.server
import io
import json
import os
import platform
import shutil
import socket
import subprocess
import sys
import tarfile
import tempfile
import threading
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TESTS_DIR = ROOT / 'tests'
RUN_CI = TESTS_DIR / 'run_ci.py'
BOOTSTRAP = ROOT / 'bootstrap.py'
WORKFLOW = ROOT / '.github' / 'workflows' / 'tests.yml'

if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

import run_ci  # noqa: E402

IS_LINUX_X86_64 = platform.system() == 'Linux' and platform.machine() in ('x86_64', 'amd64')


def _make_tar_gz(member_name, payload_bytes):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode='w:gz') as archive:
        info = tarfile.TarInfo(name=member_name)
        info.size = len(payload_bytes)
        info.mode = 0o755
        archive.addfile(info, io.BytesIO(payload_bytes))
    return buf.getvalue()


@contextlib.contextmanager
def _serve_archives(routes):
    """Serve ``{path: (status, body_bytes)}`` on loopback and guarantee full teardown."""

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802 - BaseHTTPRequestHandler contract
            status, body = routes.get(self.path, (404, b'not found'))
            self.send_response(status)
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format, *args):  # noqa: A002
            return

    server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        host, port = server.server_address
        yield f'http://{host}:{port}'
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _unused_local_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(('127.0.0.1', 0))
        return sock.getsockname()[1]


def _run_ci_subprocess(*args, env_overrides=None, clear_env=()):
    env = dict(os.environ, PYTHONUTF8='1')
    for key in clear_env:
        env.pop(key, None)
    if env_overrides:
        env.update(env_overrides)
    return subprocess.run(
        [sys.executable, '-X', 'utf8', str(RUN_CI), *args],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        encoding='utf-8',
        errors='replace',
        env=env,
        timeout=120,
    )


def _write_executable(path, content=b'#!/bin/sh\nexit 0\n'):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    if os.name == 'posix':
        path.chmod(0o755)
    return path


def _write_bootstrap_fixture(work_dir, bd_url, bd_sha, dolt_url, dolt_sha):
    work_dir.mkdir(parents=True, exist_ok=True)
    script = work_dir / 'bootstrap.py'
    shutil.copyfile(BOOTSTRAP, script)
    versions = {
        'platform': 'linux-amd64',
        'bd': {
            'version': '1.2.2-test',
            'url': bd_url,
            'sha256': bd_sha,
            'member': 'bd',
        },
        'dolt': {
            'version': '2.2.0-test',
            'url': dolt_url,
            'sha256': dolt_sha,
            'member': 'dolt-linux-amd64/bin/dolt',
        },
    }
    (work_dir / 'versions.json').write_text(json.dumps(versions, indent=2) + '\n', encoding='utf-8')
    return script


class NativeProvisioningAdversarialTests(unittest.TestCase):
    """Adversarial provisioning tests exercising the real bootstrap.py + run_ci.py path."""

    @unittest.skipUnless(IS_LINUX_X86_64, 'bootstrap.py lockfile supports Linux x86_64 only')
    def test_adversarial_download_unavailable_fails_printing_prerequisite(self):
        bd_tar = _make_tar_gz('bd', b'#!/bin/sh\necho bd\n')
        bd_sha = hashlib.sha256(bd_tar).hexdigest()
        dolt_tar = _make_tar_gz('dolt-linux-amd64/bin/dolt', b'#!/bin/sh\necho dolt\n')
        dolt_sha = hashlib.sha256(dolt_tar).hexdigest()

        # Case 1a: bd archive returns HTTP 503.
        with tempfile.TemporaryDirectory(prefix='native-ci-unavail-bd-') as tmp:
            tmp_path = Path(tmp)
            with _serve_archives({'/bd.tar.gz': (503, b'unavailable'), '/dolt.tar.gz': (200, dolt_tar)}) as base:
                script = _write_bootstrap_fixture(
                    tmp_path / 'src', f'{base}/bd.tar.gz', bd_sha, f'{base}/dolt.tar.gz', dolt_sha
                )
                dest = tmp_path / 'root'
                done = _run_ci_subprocess(
                    '--provision', str(dest), '--provision-only', '--bootstrap-script', str(script),
                    env_overrides={'GITHUB_ACTIONS': 'true'},
                )
            combined = done.stdout + '\n' + done.stderr
            self.assertNotEqual(done.returncode, 0, combined)
            self.assertIn('NATIVE PREREQUISITE FAILED: bd download unavailable', combined)
            self.assertIn('::error::NATIVE PREREQUISITE FAILED: bd download unavailable', done.stdout)
            self.assertFalse((dest / 'bin').exists(), 'failed provisioning must not leave partial bin/')

        # Case 1b: bd succeeds, dolt returns HTTP 503 -> names dolt and cleans up partial bd.
        with tempfile.TemporaryDirectory(prefix='native-ci-unavail-dolt-') as tmp:
            tmp_path = Path(tmp)
            with _serve_archives({'/bd.tar.gz': (200, bd_tar), '/dolt.tar.gz': (503, b'unavailable')}) as base:
                script = _write_bootstrap_fixture(
                    tmp_path / 'src', f'{base}/bd.tar.gz', bd_sha, f'{base}/dolt.tar.gz', dolt_sha
                )
                dest = tmp_path / 'root'
                done = _run_ci_subprocess(
                    '--provision', str(dest), '--provision-only', '--bootstrap-script', str(script),
                )
            combined = done.stdout + '\n' + done.stderr
            self.assertNotEqual(done.returncode, 0, combined)
            self.assertIn('NATIVE PREREQUISITE FAILED: dolt download unavailable', combined)
            self.assertFalse((dest / 'bin').exists(), 'failed dolt provisioning must clean up partial bin/')

        # Case 1c: unreachable port (connection refused).
        with tempfile.TemporaryDirectory(prefix='native-ci-refused-') as tmp:
            tmp_path = Path(tmp)
            dead_port = _unused_local_port()
            script = _write_bootstrap_fixture(
                tmp_path / 'src',
                f'http://127.0.0.1:{dead_port}/bd.tar.gz', bd_sha,
                f'http://127.0.0.1:{dead_port}/dolt.tar.gz', dolt_sha,
            )
            dest = tmp_path / 'root'
            done = _run_ci_subprocess(
                '--provision', str(dest), '--provision-only', '--bootstrap-script', str(script),
            )
            combined = done.stdout + '\n' + done.stderr
            self.assertNotEqual(done.returncode, 0, combined)
            self.assertIn('NATIVE PREREQUISITE FAILED: bd download unavailable', combined)
            self.assertFalse((dest / 'bin').exists())

    @unittest.skipUnless(IS_LINUX_X86_64, 'bootstrap.py lockfile supports Linux x86_64 only')
    def test_adversarial_checksum_mismatch_fails_printing_prerequisite(self):
        bd_tar = _make_tar_gz('bd', b'#!/bin/sh\necho bd\n')
        bd_sha = hashlib.sha256(bd_tar).hexdigest()
        bd_bad = bytearray(bd_tar)
        bd_bad[-1] ^= 0x01

        dolt_tar = _make_tar_gz('dolt-linux-amd64/bin/dolt', b'#!/bin/sh\necho dolt\n')
        dolt_sha = hashlib.sha256(dolt_tar).hexdigest()
        dolt_bad = bytearray(dolt_tar)
        dolt_bad[-1] ^= 0x01

        # Case 2a: one byte changed in bd archive.
        with tempfile.TemporaryDirectory(prefix='native-ci-sha-bd-') as tmp:
            tmp_path = Path(tmp)
            with _serve_archives({'/bd.tar.gz': (200, bytes(bd_bad)), '/dolt.tar.gz': (200, dolt_tar)}) as base:
                script = _write_bootstrap_fixture(
                    tmp_path / 'src', f'{base}/bd.tar.gz', bd_sha, f'{base}/dolt.tar.gz', dolt_sha
                )
                dest = tmp_path / 'root'
                done = _run_ci_subprocess(
                    '--provision', str(dest), '--provision-only', '--bootstrap-script', str(script),
                    env_overrides={'GITHUB_ACTIONS': 'true'},
                )
            combined = done.stdout + '\n' + done.stderr
            self.assertNotEqual(done.returncode, 0, combined)
            self.assertIn('NATIVE PREREQUISITE FAILED: bd checksum mismatch', combined)
            self.assertIn('::error::NATIVE PREREQUISITE FAILED: bd checksum mismatch', done.stdout)
            self.assertFalse((dest / 'bin').exists())

        # Case 2b: bd matches, one byte changed in dolt archive.
        with tempfile.TemporaryDirectory(prefix='native-ci-sha-dolt-') as tmp:
            tmp_path = Path(tmp)
            with _serve_archives({'/bd.tar.gz': (200, bd_tar), '/dolt.tar.gz': (200, bytes(dolt_bad))}) as base:
                script = _write_bootstrap_fixture(
                    tmp_path / 'src', f'{base}/bd.tar.gz', bd_sha, f'{base}/dolt.tar.gz', dolt_sha
                )
                dest = tmp_path / 'root'
                done = _run_ci_subprocess(
                    '--provision', str(dest), '--provision-only', '--bootstrap-script', str(script),
                )
            combined = done.stdout + '\n' + done.stderr
            self.assertNotEqual(done.returncode, 0, combined)
            self.assertIn('NATIVE PREREQUISITE FAILED: dolt checksum mismatch', combined)
            self.assertFalse((dest / 'bin').exists(), 'checksum mismatch on dolt must clean up partial bin/')

    @unittest.skipUnless(IS_LINUX_X86_64, 'bootstrap.py lockfile supports Linux x86_64 only')
    def test_provisioning_happy_path_verifies_receipts_writes_github_env_and_refuses_reuse(self):
        bd_tar = _make_tar_gz('bd', b'#!/bin/sh\necho bd\n')
        bd_sha = hashlib.sha256(bd_tar).hexdigest()
        dolt_tar = _make_tar_gz('dolt-linux-amd64/bin/dolt', b'#!/bin/sh\necho dolt\n')
        dolt_sha = hashlib.sha256(dolt_tar).hexdigest()

        with tempfile.TemporaryDirectory(prefix='native-ci-ok-') as tmp:
            tmp_path = Path(tmp)
            gh_env = tmp_path / 'github.env'
            gh_env.write_text('', encoding='utf-8')
            with _serve_archives({'/bd.tar.gz': (200, bd_tar), '/dolt.tar.gz': (200, dolt_tar)}) as base:
                script = _write_bootstrap_fixture(
                    tmp_path / 'src', f'{base}/bd.tar.gz', bd_sha, f'{base}/dolt.tar.gz', dolt_sha
                )
                dest = tmp_path / 'root'
                done = _run_ci_subprocess(
                    '--provision', str(dest), '--provision-only',
                    '--bootstrap-script', str(script), '--github-env', str(gh_env),
                )
                self.assertEqual(done.returncode, 0, done.stdout + '\n' + done.stderr)
                expected_bd = (dest / 'bin' / 'bd').resolve()
                self.assertTrue(expected_bd.is_file())
                self.assertTrue((dest / 'bin' / 'dolt').is_file())
                self.assertTrue((dest / 'bin' / 'bd.receipt.json').is_file())
                self.assertTrue((dest / 'bin' / 'dolt.receipt.json').is_file())
                self.assertEqual(gh_env.read_text(encoding='utf-8').strip(), f'ORCHESTRA_BD_BIN={expected_bd}')

                # Reusing the same bootstrap root must be refused (no cache in this round).
                reused = _run_ci_subprocess(
                    '--provision', str(dest), '--provision-only', '--bootstrap-script', str(script),
                )
                self.assertNotEqual(reused.returncode, 0, reused.stdout + '\n' + reused.stderr)
                self.assertIn('non-fresh bootstrap root', reused.stderr)


class NativeRunnerAdversarialTests(unittest.TestCase):
    """Cross-platform adversarial tests for executable checks, shards, load errors, and skips."""

    def test_adversarial_missing_executable_after_bootstrap_both_directions(self):
        with tempfile.TemporaryDirectory(prefix='native-ci-missing-exec-') as tmp:
            tmp_path = Path(tmp)
            tests_dir = tmp_path / 'suite'
            tests_dir.mkdir()
            (tests_dir / 'test_one.py').write_text(
                'import unittest\nclass One(unittest.TestCase):\n    def test_pass(self): pass\n',
                encoding='utf-8',
            )

            # Direction A (runtime): bd present, dolt absent.
            bin_a = tmp_path / 'bin_a'
            bd_a = _write_executable(bin_a / 'bd')
            done_a = _run_ci_subprocess(
                '--native', '--shard', '1', '--shards', '1', '--start-dir', str(tests_dir),
                env_overrides={'ORCHESTRA_BD_BIN': str(bd_a)},
            )
            self.assertNotEqual(done_a.returncode, 0, done_a.stdout + '\n' + done_a.stderr)
            self.assertIn('NATIVE PREREQUISITE FAILED: missing executable dolt', done_a.stderr)

            # Direction B (runtime): dolt present, bd absent.
            bin_b = tmp_path / 'bin_b'
            _write_executable(bin_b / 'dolt')
            done_b = _run_ci_subprocess(
                '--native', '--shard', '1', '--shards', '1', '--start-dir', str(tests_dir),
                env_overrides={'ORCHESTRA_BD_BIN': str(bin_b / 'bd')},
            )
            self.assertNotEqual(done_b.returncode, 0, done_b.stdout + '\n' + done_b.stderr)
            self.assertIn('NATIVE PREREQUISITE FAILED: missing executable bd', done_b.stderr)

            # Direction A (post-bootstrap): bootstrap exits 0 leaving bd present and dolt absent.
            stub_only_bd = tmp_path / 'stub_bd.py'
            stub_only_bd.write_text(
                'import argparse, os\nfrom pathlib import Path\n'
                'p = argparse.ArgumentParser(); p.add_argument("--root", required=True)\n'
                'b = Path(p.parse_args().root) / "bin"; b.mkdir(parents=True, exist_ok=True)\n'
                'f = b / "bd"; f.write_bytes(b"bd")\n'
                'if os.name == "posix": f.chmod(0o755)\n'
                '(b / "bd.receipt.json").write_text("{}")\n',
                encoding='utf-8',
            )
            root_only_bd = tmp_path / 'prov_only_bd'
            prov_a = _run_ci_subprocess(
                '--provision', str(root_only_bd), '--provision-only', '--bootstrap-script', str(stub_only_bd),
            )
            self.assertNotEqual(prov_a.returncode, 0, prov_a.stdout + '\n' + prov_a.stderr)
            self.assertIn('NATIVE PREREQUISITE FAILED: missing executable dolt', prov_a.stderr)
            self.assertFalse((root_only_bd / 'bin').exists())

            # Direction B (post-bootstrap): bootstrap exits 0 leaving dolt present and bd absent.
            stub_only_dolt = tmp_path / 'stub_dolt.py'
            stub_only_dolt.write_text(
                'import argparse, os\nfrom pathlib import Path\n'
                'p = argparse.ArgumentParser(); p.add_argument("--root", required=True)\n'
                'b = Path(p.parse_args().root) / "bin"; b.mkdir(parents=True, exist_ok=True)\n'
                'f = b / "dolt"; f.write_bytes(b"dolt")\n'
                'if os.name == "posix": f.chmod(0o755)\n'
                '(b / "dolt.receipt.json").write_text("{}")\n',
                encoding='utf-8',
            )
            root_only_dolt = tmp_path / 'prov_only_dolt'
            prov_b = _run_ci_subprocess(
                '--provision', str(root_only_dolt), '--provision-only', '--bootstrap-script', str(stub_only_dolt),
            )
            self.assertNotEqual(prov_b.returncode, 0, prov_b.stdout + '\n' + prov_b.stderr)
            self.assertIn('NATIVE PREREQUISITE FAILED: missing executable bd', prov_b.stderr)
            self.assertFalse((root_only_dolt / 'bin').exists())

            # Unset ORCHESTRA_BD_BIN fails loudly (never falls back to PATH).
            done_unset = _run_ci_subprocess(
                '--native', '--shard', '1', '--shards', '1', '--start-dir', str(tests_dir),
                clear_env=('ORCHESTRA_BD_BIN',),
            )
            self.assertNotEqual(done_unset.returncode, 0, done_unset.stdout + '\n' + done_unset.stderr)
            self.assertIn('NATIVE PREREQUISITE FAILED: missing ORCHESTRA_BD_BIN', done_unset.stderr)

            # POSIX-only: non-executable permission bits fail naming the binary.
            if os.name == 'posix':
                bin_nx = tmp_path / 'bin_nx'
                bd_nx = _write_executable(bin_nx / 'bd')
                dolt_nx = _write_executable(bin_nx / 'dolt')
                dolt_nx.chmod(0o644)
                done_nx = _run_ci_subprocess(
                    '--native', '--shard', '1', '--shards', '1', '--start-dir', str(tests_dir),
                    env_overrides={'ORCHESTRA_BD_BIN': str(bd_nx)},
                )
                self.assertNotEqual(done_nx.returncode, 0, done_nx.stdout + '\n' + done_nx.stderr)
                self.assertIn('NATIVE PREREQUISITE FAILED: non-executable dolt', done_nx.stderr)

    def test_adversarial_empty_shard_fails_printing_prerequisite(self):
        with tempfile.TemporaryDirectory(prefix='native-ci-empty-shard-') as tmp:
            tmp_path = Path(tmp)
            bd = _write_executable(tmp_path / 'bin' / 'bd')
            _write_executable(tmp_path / 'bin' / 'dolt')
            tests_dir = tmp_path / 'suite'
            tests_dir.mkdir()
            for name in ('test_alpha.py', 'test_beta.py'):
                (tests_dir / name).write_text(
                    'import unittest\nclass T(unittest.TestCase):\n    def test_ok(self): pass\n',
                    encoding='utf-8',
                )
            for shard in ('3', '1'):
                done = _run_ci_subprocess(
                    '--native', '--shard', shard, '--shards', '3', '--start-dir', str(tests_dir),
                    env_overrides={'ORCHESTRA_BD_BIN': str(bd), 'GITHUB_ACTIONS': 'true'},
                )
                self.assertNotEqual(done.returncode, 0, done.stdout + '\n' + done.stderr)
                self.assertIn('NATIVE PREREQUISITE FAILED: empty shard', done.stderr)
                self.assertIn('::error::NATIVE PREREQUISITE FAILED: empty shard', done.stdout)

    def test_adversarial_discovery_or_load_error_fails_printing_prerequisite(self):
        with tempfile.TemporaryDirectory(prefix='native-ci-load-err-') as tmp:
            tmp_path = Path(tmp)
            bd = _write_executable(tmp_path / 'bin' / 'bd')
            _write_executable(tmp_path / 'bin' / 'dolt')
            tests_dir = tmp_path / 'suite'
            tests_dir.mkdir()
            (tests_dir / 'test_good.py').write_text(
                'import unittest\nclass Good(unittest.TestCase):\n    def test_ok(self): pass\n',
                encoding='utf-8',
            )
            (tests_dir / 'test_broken_import.py').write_text(
                'raise RuntimeError("deliberate import failure for native CI pin")\n',
                encoding='utf-8',
            )
            done = _run_ci_subprocess(
                '--native', '--shard', '1', '--shards', '2', '--start-dir', str(tests_dir),
                env_overrides={'ORCHESTRA_BD_BIN': str(bd), 'GITHUB_ACTIONS': 'true'},
            )
            self.assertNotEqual(done.returncode, 0, done.stdout + '\n' + done.stderr)
            self.assertIn('NATIVE PREREQUISITE FAILED: discovery/load error', done.stderr)
            self.assertIn('test_broken_import', done.stderr)
            self.assertIn('::error::NATIVE PREREQUISITE FAILED: discovery/load error', done.stdout)

    def test_adversarial_real_bd_skip_fails_native_but_passes_portable(self):
        with tempfile.TemporaryDirectory(prefix='native-ci-bd-skip-') as tmp:
            tmp_path = Path(tmp)
            bd = _write_executable(tmp_path / 'bin' / 'bd')
            _write_executable(tmp_path / 'bin' / 'dolt')

            # Suite with real-bd skips (static + dynamic) and one non-bd skip.
            tests_dir = tmp_path / 'suite_with_bd_skips'
            tests_dir.mkdir()
            (tests_dir / 'test_skips.py').write_text(
                'import unittest\n'
                'class SkipProbe(unittest.TestCase):\n'
                '    def test_passes(self): pass\n'
                '    @unittest.skip("no real bd binary (set ORCHESTRA_BD_BIN or put bd on PATH)")\n'
                '    def test_static_missing_bd(self): pass\n'
                '    def test_dynamic_missing_dolt(self):\n'
                '        self.skipTest("no dolt binary beside bd: a server-mode tracker needs one")\n'
                '    def test_dynamic_bd_not_installed(self):\n'
                '        self.skipTest("bd is not installed on this host")\n'
                '    @unittest.skip("Windows CMD wrapper")\n'
                '    def test_unrelated_skip(self): pass\n',
                encoding='utf-8',
            )

            portable = _run_ci_subprocess('--start-dir', str(tests_dir))
            self.assertEqual(portable.returncode, 0, portable.stdout + '\n' + portable.stderr)
            self.assertIn('CI summary: mode=portable tests=5 failures=0 errors=0 skipped=4 bd_skips=3', portable.stdout)

            native = _run_ci_subprocess(
                '--native', '--shard', '1', '--shards', '1', '--start-dir', str(tests_dir),
                env_overrides={'ORCHESTRA_BD_BIN': str(bd), 'GITHUB_ACTIONS': 'true'},
            )
            self.assertNotEqual(native.returncode, 0, native.stdout + '\n' + native.stderr)
            self.assertIn('NATIVE PREREQUISITE FAILED: real-bd skips detected (3 skipped)', native.stderr)
            self.assertIn('::error::NATIVE PREREQUISITE FAILED: real-bd skips detected (3 skipped)', native.stdout)

            # Suite with ONLY non-bd / optional-extra-fixture skips stays green under --native.
            non_bd_dir = tmp_path / 'suite_non_bd_skips'
            non_bd_dir.mkdir()
            (non_bd_dir / 'test_non_bd_skips.py').write_text(
                'import unittest\n'
                'class NonBdSkips(unittest.TestCase):\n'
                '    def test_passes(self): pass\n'
                '    @unittest.skip("Windows CMD wrapper")\n'
                '    def test_windows_only(self): pass\n'
                '    @unittest.skip("POSIX runs NativeWebRecordsTests against real endpoint.py and real bd")\n'
                '    def test_posix_uses_native_class(self): pass\n'
                '    @unittest.skip("disposable real bd runtime not configured (ORCHESTRA_MEMBERSHIP_TEST_ROOT)")\n'
                '    def test_optional_membership_root(self): pass\n'
                '    @unittest.skip("real bd/rollback checkout not configured (ORCHESTRA_BD_BIN and ORCHESTRA_CHECKPOINT_ROLLBACK_KIT)")\n'
                '    def test_optional_rollback_kit(self): pass\n',
                encoding='utf-8',
            )
            native_ok = _run_ci_subprocess(
                '--native', '--shard', '1', '--shards', '1', '--start-dir', str(non_bd_dir),
                env_overrides={'ORCHESTRA_BD_BIN': str(bd)},
            )
            self.assertEqual(native_ok.returncode, 0, native_ok.stdout + '\n' + native_ok.stderr)
            self.assertIn('bd_skips=0', native_ok.stdout)

    def test_shard_union_disjointness_stability_and_change_sensitivity(self):
        # Part A: Synthetic test directory with a duplicate-class import across modules.
        with tempfile.TemporaryDirectory(prefix='native-ci-shards-') as tmp:
            tmp_path = Path(tmp)
            tests_dir = tmp_path / 'suite'
            tests_dir.mkdir()
            (tests_dir / 'test_source.py').write_text(
                'import unittest\n'
                'class Shared(unittest.TestCase):\n'
                '    def test_s1(self): pass\n'
                '    def test_s2(self): pass\n',
                encoding='utf-8',
            )
            (tests_dir / 'test_importer.py').write_text(
                'import unittest\n'
                'from test_source import Shared\n'
                'class Own(unittest.TestCase):\n'
                '    def test_i1(self): pass\n',
                encoding='utf-8',
            )
            for idx in range(4):
                methods = '\n'.join(f'    def test_m{j}(self): pass' for j in range(idx + 1))
                (tests_dir / f'test_mod_{idx}.py').write_text(
                    f'import unittest\nclass M{idx}(unittest.TestCase):\n{methods}\n',
                    encoding='utf-8',
                )

            probe_code = (
                'import json, sys\n'
                f'sys.path.insert(0, {str(TESTS_DIR)!r})\n'
                'import run_ci\n'
                'groups, full = run_ci.discover_module_groups(sys.argv[1], fail_on_load_error=True)\n'
                'shards = run_ci.assign_shards(groups, int(sys.argv[2]))\n'
                'print(json.dumps({\n'
                '    "full_ids": [c.id() for c in run_ci.iter_cases(full)],\n'
                '    "shards": [[{"name": g["name"], "case_ids": list(g["case_ids"])} for g in s] for s in shards],\n'
                '}))\n'
            )

            def measure():
                proc = subprocess.run(
                    [sys.executable, '-X', 'utf8', '-c', probe_code, str(tests_dir), '3'],
                    cwd=str(ROOT), capture_output=True, text=True, encoding='utf-8', check=True,
                )
                return json.loads(proc.stdout)

            run1 = measure()
            run2 = measure()
            self.assertEqual(run1['shards'], run2['shards'], 'shard assignment must be identical across runs')

            # Union equals full discovery (preserving duplicate Shared occurrences), shards disjoint.
            shard_names = [g['name'] for s in run1['shards'] for g in s]
            self.assertEqual(len(shard_names), len(set(shard_names)), 'shards must not overlap')
            shard_case_ids = [cid for s in run1['shards'] for g in s for cid in g['case_ids']]
            self.assertEqual(
                collections.Counter(shard_case_ids),
                collections.Counter(run1['full_ids']),
                'union of shards must equal full discovery including duplicate occurrences',
            )
            self.assertGreater(len(run1['full_ids']), len(set(run1['full_ids'])), 'fixture must exercise duplicates')

            # Changing the module set changes the assignment; reverting restores it identically.
            extra = tests_dir / 'test_mod_extra.py'
            extra.write_text(
                'import unittest\nclass Extra(unittest.TestCase):\n'
                '    def test_e1(self): pass\n    def test_e2(self): pass\n',
                encoding='utf-8',
            )
            run_changed = measure()
            self.assertNotEqual(run_changed['shards'], run1['shards'])
            extra.unlink()
            run_restored = measure()
            self.assertEqual(run_restored['shards'], run1['shards'])

        # Part B: Full repository tests/ discovery across 8 shards.
        groups_a, full_a = run_ci.discover_module_groups(TESTS_DIR, fail_on_load_error=True)
        groups_b, _ = run_ci.discover_module_groups(TESTS_DIR, fail_on_load_error=True)
        shards_a = run_ci.assign_shards(groups_a, 8)
        shards_b = run_ci.assign_shards(groups_b, 8)

        layout_a = [[g['name'] for g in s] for s in shards_a]
        layout_b = [[g['name'] for g in s] for s in shards_b]
        self.assertEqual(layout_a, layout_b, 'repository 8-shard layout must be deterministic')
        self.assertEqual(len(shards_a), 8)
        for idx, shard in enumerate(shards_a, 1):
            self.assertTrue(shard, f'repository shard {idx} must be non-empty')

        all_group_names = [g['name'] for s in shards_a for g in s]
        self.assertEqual(len(all_group_names), len(set(all_group_names)), 'repository shards must not overlap')

        full_occurrences = collections.Counter(c.id() for c in run_ci.iter_cases(full_a))
        sharded_occurrences = collections.Counter(cid for s in shards_a for g in s for cid in g['case_ids'])
        self.assertEqual(sharded_occurrences, full_occurrences, 'union of 8 shards must equal full discovery')

        coord_shards = [s for s in shards_a if any(g['name'] == 'test_coordinator_rules_endpoint' for g in s)]
        self.assertEqual(len(coord_shards), 1)
        self.assertEqual(
            coord_shards[0][0]['name'],
            'test_coordinator_rules_endpoint',
            'test_coordinator_rules_endpoint must run first in its assigned shard',
        )

    def test_workflow_tests_yml_contract_and_cli_spellings(self):
        text = WORKFLOW.read_text(encoding='utf-8')
        # Existing unit job matrix and command remain intact.
        self.assertIn('os: [ubuntu-latest, windows-latest]', text)
        self.assertIn("python: ['3.10', '3.13']", text)
        self.assertIn('- run: python -X utf8 tests/run_ci.py', text)
        # Native job runs 8 shards on ubuntu-latest Python 3.10 without cache.
        self.assertIn('  native:\n', text)
        self.assertIn('shard: [1, 2, 3, 4, 5, 6, 7, 8]', text)
        self.assertIn("python-version: '3.10'", text)
        self.assertIn('--provision "$BD_ROOT" --provision-only --github-env "$GITHUB_ENV"', text)
        self.assertIn('--native --shard "${{ matrix.shard }}" --shards 8', text)
        self.assertNotIn('actions/cache', text)
        # Release depends on both unit and native.
        self.assertIn('needs: [unit, native]', text)

        # CLI argument parser covers --opt=value spelling as well as --opt value.
        with tempfile.TemporaryDirectory(prefix='native-ci-cli-') as tmp:
            tmp_path = Path(tmp)
            bd = _write_executable(tmp_path / 'bin' / 'bd')
            _write_executable(tmp_path / 'bin' / 'dolt')
            tests_dir = tmp_path / 'suite'
            tests_dir.mkdir()
            for name in ('test_one.py', 'test_two.py'):
                (tests_dir / name).write_text(
                    'import unittest\nclass T(unittest.TestCase):\n    def test_ok(self): pass\n',
                    encoding='utf-8',
                )
            done = _run_ci_subprocess(
                '--native', '--shard=1', '--shards=2', f'--start-dir={tests_dir}',
                env_overrides={'ORCHESTRA_BD_BIN': str(bd)},
            )
            self.assertEqual(done.returncode, 0, done.stdout + '\n' + done.stderr)
            self.assertIn('CI summary: mode=native shard=1/2 modules=1 tests=1 failures=0 errors=0 skipped=0 bd_skips=0', done.stdout)

            # Mismatched --shard without --shards is rejected.
            bad = _run_ci_subprocess('--shard=1', f'--start-dir={tests_dir}')
            self.assertEqual(bad.returncode, 2, bad.stderr)


if __name__ == '__main__':
    unittest.main()
