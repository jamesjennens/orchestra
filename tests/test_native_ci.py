"""Pins for native real-bd CI provisioning, sharding, and skip gates (kittrial-5bb.675)."""
import collections
import contextlib
import errno
import hashlib
import http.server
import io
import json
import os
import platform
import re
import shutil
import socket
import subprocess
import sys
import tarfile
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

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

# Exact byte-for-byte unit job block from released main 5f8c1714 (.github/workflows/tests.yml:14-32, C1).
_EXPECTED_UNIT_JOB_BYTES = (
    b"  unit:\n"
    b"    strategy:\n"
    b"      fail-fast: false\n"
    b"      matrix:\n"
    b"        os: [ubuntu-latest, windows-latest]\n"
    b"        python: ['3.10', '3.13']\n"
    b"    runs-on: ${{ matrix.os }}\n"
    b"    steps:\n"
    b"      - uses: actions/checkout@v7\n"
    b"        with:\n"
    b"          persist-credentials: false\n"
    b"          # Full history so the two pre-VOID compatibility tests can export the\n"
    b"          # kit from the repository's own history (tests/test_lifecycle_voids_native.py)\n"
    b"          # instead of skipping for want of ORCHESTRA_F0_REVIEW_BASE.\n"
    b"          fetch-depth: 0\n"
    b"      - uses: actions/setup-python@v7\n"
    b"        with:\n"
    b"          python-version: ${{ matrix.python }}\n"
    b"      - run: python -X utf8 tests/run_ci.py\n"
)


def _extract_workflow_job_blocks(raw_bytes):
    """Split the ``jobs:`` section of a GitHub Actions workflow into exact raw byte blocks."""
    lines = raw_bytes.splitlines(keepends=True)
    in_jobs = False
    current_name = None
    blocks = {}
    for line in lines:
        if not in_jobs:
            if line.strip() == b'jobs:':
                in_jobs = True
            continue
        if line and not line.startswith((b' ', b'\t', b'#', b'\n', b'\r')):
            break
        match = re.match(rb'^  ([A-Za-z0-9_-]+):\s*\r?\n?$', line)
        if match:
            current_name = match.group(1).decode('ascii')
            blocks[current_name] = [line]
        elif current_name is not None:
            blocks[current_name].append(line)
    return {name: b''.join(parts) for name, parts in blocks.items()}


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
                '    def test_optional_membership_root(self): pass\n',
                encoding='utf-8',
            )
            native_ok = _run_ci_subprocess(
                '--native', '--shard', '1', '--shards', '1', '--start-dir', str(non_bd_dir),
                env_overrides={'ORCHESTRA_BD_BIN': str(bd)},
                clear_env=('ORCHESTRA_WEB_TEST_BROWSER',),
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
            shard_id_sets = [set(cid for g in s for cid in g['case_ids']) for s in run1['shards']]
            for left in range(len(shard_id_sets)):
                for right in range(left + 1, len(shard_id_sets)):
                    self.assertTrue(
                        shard_id_sets[left].isdisjoint(shard_id_sets[right]),
                        f'shards {left + 1} and {right + 1} share test IDs: '
                        f'{sorted(shard_id_sets[left] & shard_id_sets[right])}',
                    )
            source_shard = next(idx for idx, s in enumerate(run1['shards']) if any(g['name'] == 'test_source' for g in s))
            importer_shard = next(idx for idx, s in enumerate(run1['shards']) if any(g['name'] == 'test_importer' for g in s))
            self.assertEqual(source_shard, importer_shard, 'groups sharing test IDs must be co-located on one shard')

            shard_case_ids = [cid for s in run1['shards'] for g in s for cid in g['case_ids']]
            self.assertEqual(
                collections.Counter(shard_case_ids),
                collections.Counter(run1['full_ids']),
                'union of shards must equal full discovery including duplicate occurrences',
            )
            self.assertEqual(
                sum(len(id_set) for id_set in shard_id_sets),
                len(set(run1['full_ids'])),
                'pairwise-disjoint shard ID sets must sum to distinct discovered IDs',
            )
            self.assertGreater(len(run1['full_ids']), len(set(run1['full_ids'])), 'fixture must exercise duplicates')

            # Adding a test method inside an existing module moves NO group (build case 7 / 675-R3).
            before_layout = [[g['name'] for g in s] for s in run1['shards']]
            mod0 = tests_dir / 'test_mod_0.py'
            mod0_orig = mod0.read_text(encoding='utf-8')
            mod0.write_text(
                mod0_orig + '    def test_added_method_in_existing_module(self): pass\n',
                encoding='utf-8',
            )
            run_added_method = measure()
            after_layout = [[g['name'] for g in s] for s in run_added_method['shards']]
            self.assertEqual(
                after_layout,
                before_layout,
                'adding a test method inside an existing module must not move any group between shards',
            )
            self.assertEqual(len(run_added_method['full_ids']), len(run1['full_ids']) + 1)
            mod0.write_text(mod0_orig, encoding='utf-8')

            # Changing the module set changes the assignment; reverting restores it identically.
            extra = tests_dir / 'test_mod_extra.py'
            extra.write_text(
                'import unittest\nclass Extra(unittest.TestCase):\n'
                '    def test_e1(self): pass\n    def test_e2(self): pass\n',
                encoding='utf-8',
            )
            run_changed = measure()
            self.assertNotEqual([[g['name'] for g in s] for s in run_changed['shards']], before_layout)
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
        self.assertEqual(
            sum(sharded_occurrences.values()),
            sum(full_occurrences.values()),
            'full occurrence count across shards must match discovery',
        )

        # 675-R2: shard test-ID sets must be pairwise disjoint while keeping duplicate occurrences.
        repo_shard_id_sets = [set(cid for g in s for cid in g['case_ids']) for s in shards_a]
        for left in range(len(repo_shard_id_sets)):
            for right in range(left + 1, len(repo_shard_id_sets)):
                overlap = repo_shard_id_sets[left] & repo_shard_id_sets[right]
                self.assertFalse(
                    overlap,
                    f'repository shards {left + 1} and {right + 1} must have disjoint test-ID sets, '
                    f'shared: {sorted(overlap)[:5]}',
                )
        self.assertEqual(
            sum(len(id_set) for id_set in repo_shard_id_sets),
            len(full_occurrences),
            'sum of pairwise-disjoint shard distinct ID counts must equal discovered distinct IDs',
        )
        self.assertGreater(
            sum(full_occurrences.values()),
            len(full_occurrences),
            'repository discovery must retain duplicate imported test occurrences',
        )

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

    def test_native_job_pins_exact_node_22_and_unit_job_is_byte_identical(self):
        raw = WORKFLOW.read_bytes()
        jobs = _extract_workflow_job_blocks(raw)
        self.assertIn('unit', jobs)
        self.assertIn('native', jobs)
        self.assertIn('release', jobs)

        # C1: unit job must remain unchanged byte for byte from 5f8c1714.
        self.assertEqual(
            jobs['unit'],
            _EXPECTED_UNIT_JOB_BYTES,
            'C1 violated: unit job in .github/workflows/tests.yml must be unchanged byte for byte',
        )
        self.assertNotIn(b'setup-node', jobs['unit'])

        native_text = jobs['native'].decode('utf-8')
        checkout_match = re.search(r'^\s*-\s+uses:\s+actions/checkout@(v\d+)\s*$', native_text, re.MULTILINE)
        python_match = re.search(r'^\s*-\s+uses:\s+actions/setup-python@(v\d+)\s*$', native_text, re.MULTILINE)
        node_step_match = re.search(
            r'^\s*-\s+uses:\s+actions/setup-node@(v\d+)\s*\n((?:\s{8,}.*\n)*)',
            native_text,
            re.MULTILINE,
        )
        self.assertIsNotNone(checkout_match, 'native job must pin actions/checkout')
        self.assertIsNotNone(python_match, 'native job must pin actions/setup-python')
        self.assertIsNotNone(node_step_match, 'native job must configure actions/setup-node')

        # Pinned major tag of actions/setup-node must match the other actions in the workflow.
        self.assertEqual(node_step_match.group(1), checkout_match.group(1))
        self.assertEqual(node_step_match.group(1), python_match.group(1))

        # Exact Node 22 LTS version (major.minor.patch, no floating range) and no automatic cache.
        node_with_block = node_step_match.group(2)
        version_match = re.search(r"^\s*node-version:\s*['\"]?([^'\"\s#]+)['\"]?\s*$", node_with_block, re.MULTILINE)
        self.assertIsNotNone(version_match, 'actions/setup-node step must specify node-version')
        pinned_node = version_match.group(1)
        self.assertRegex(
            pinned_node,
            r'^22\.\d+\.\d+$',
            f'native job must pin an exact Node 22.x.y LTS release, got {pinned_node!r}',
        )
        self.assertEqual(pinned_node, '22.22.1')
        self.assertRegex(
            node_with_block,
            re.compile(r'^\s*package-manager-cache:\s*false\s*$', re.MULTILINE),
        )

        # Node must be set up before running the native shard.
        run_shard_pos = native_text.find('--native --shard')
        self.assertGreater(run_shard_pos, node_step_match.start())

    def test_native_ci_summary_records_node_version_or_absent(self):
        with tempfile.TemporaryDirectory(prefix='native-ci-node-ver-') as tmp:
            tmp_path = Path(tmp)
            bd = _write_executable(tmp_path / 'bin' / 'bd')
            _write_executable(tmp_path / 'bin' / 'dolt')
            tests_dir = tmp_path / 'suite'
            tests_dir.mkdir()
            (tests_dir / 'test_one.py').write_text(
                'import unittest\nclass T(unittest.TestCase):\n    def test_ok(self): pass\n',
                encoding='utf-8',
            )

            # Case 1: stub node on PATH -> native CI summary records node --version.
            fake_bin = tmp_path / 'fake_node_bin'
            fake_bin.mkdir()
            if os.name == 'nt':
                (fake_bin / 'node.cmd').write_text('@echo off\r\necho v22.22.1\r\n', encoding='utf-8')
                sys_dir = os.path.join(os.environ.get('SystemRoot', r'C:\Windows'), 'System32')
                present_path = os.pathsep.join([str(fake_bin), sys_dir])
            else:
                _write_executable(fake_bin / 'node', b'#!/bin/sh\nif [ "$1" = "--version" ]; then echo v22.22.1; exit 0; fi\nexit 1\n')
                present_path = str(fake_bin)

            done_present = _run_ci_subprocess(
                '--native', '--shard=1', '--shards=1', f'--start-dir={tests_dir}',
                env_overrides={'ORCHESTRA_BD_BIN': str(bd), 'PATH': present_path},
            )
            self.assertEqual(done_present.returncode, 0, done_present.stdout + '\n' + done_present.stderr)
            summary_present = [line for line in done_present.stdout.splitlines() if line.startswith('CI summary: ')]
            self.assertEqual(len(summary_present), 1, done_present.stdout)
            self.assertIn('node=v22.22.1', summary_present[0])

            # Case 2: node absent from PATH -> native CI summary records "node absent".
            empty_bin = tmp_path / 'empty_bin'
            empty_bin.mkdir()
            if os.name == 'nt':
                sys_dir = os.path.join(os.environ.get('SystemRoot', r'C:\Windows'), 'System32')
                absent_path = os.pathsep.join([str(empty_bin), sys_dir])
            else:
                absent_path = str(empty_bin)
            self.assertIsNone(shutil.which('node', path=absent_path), 'test setup requires node absent from PATH')

            done_absent = _run_ci_subprocess(
                '--native', '--shard=1', '--shards=1', f'--start-dir={tests_dir}',
                env_overrides={'ORCHESTRA_BD_BIN': str(bd), 'PATH': absent_path},
            )
            self.assertEqual(done_absent.returncode, 0, done_absent.stdout + '\n' + done_absent.stderr)
            summary_absent = [line for line in done_absent.stdout.splitlines() if line.startswith('CI summary: ')]
            self.assertEqual(len(summary_absent), 1, done_absent.stdout)
            self.assertIn('node absent', summary_absent[0])

        # Direct unit checks for detect_node_version() edge cases.
        with mock.patch.object(run_ci.shutil, 'which', return_value=None):
            self.assertEqual(run_ci.detect_node_version(), 'node absent')
        with mock.patch.object(run_ci.shutil, 'which', return_value='/fake/node'):
            with mock.patch.object(run_ci.subprocess, 'run', side_effect=FileNotFoundError):
                self.assertEqual(run_ci.detect_node_version(), 'node absent')
            with mock.patch.object(run_ci.subprocess, 'run', side_effect=OSError('exec failed')):
                self.assertEqual(run_ci.detect_node_version(), 'node=error')
            failed = subprocess.CompletedProcess(['/fake/node', '--version'], 9, '', 'bad option')
            with mock.patch.object(run_ci.subprocess, 'run', return_value=failed):
                self.assertEqual(run_ci.detect_node_version(), 'node=error(exit=9)')
            empty_ok = subprocess.CompletedProcess(['/fake/node', '--version'], 0, '', '')
            with mock.patch.object(run_ci.subprocess, 'run', return_value=empty_ok):
                self.assertEqual(run_ci.detect_node_version(), 'node=unknown')

        real_node = shutil.which('node')
        if real_node:
            actual = subprocess.run([real_node, '--version'], capture_output=True, text=True, check=True).stdout.strip()
            self.assertEqual(run_ci.detect_node_version(), f'node={actual}')

    def test_native_unlisted_skip_fails_with_actions_error_and_allowlisted_skips_pass(self):
        """675-R1 & R1a: anchored allow-list rules, fatal real-bd precedence, and overlap pin."""
        self.assertTrue(run_ci.NATIVE_PLATFORM_SKIP_ALLOWLIST)
        self.assertTrue(run_ci.NATIVE_OPTIONAL_FIXTURE_SKIP_ALLOWLIST)
        rule_names = [name for name, _ in run_ci.NATIVE_SKIP_ALLOWLIST]
        self.assertEqual(len(rule_names), len(set(rule_names)), 'allow-list rule names must be unique')

        # Canonical valid examples for every regex entry on the allow-list.
        regex_valid_examples = {
            'linux-kernel-timer-unavailable': (
                'SKIP: timer_create was refused (errno 1)',
                'SKIP: no kernel timer here (undefined symbol: timer_create)',
            ),
            'linux-kernel-timer-stress-unexercised': (
                "the guard was not exercised on both sides here: {'trials': 12, 'raised': 0, 'previous': 12, 'ignored': 0}",
            ),
        }
        canonical_real_bd_skips = (
            'no real bd binary (set ORCHESTRA_BD_BIN or put bd on PATH)',
            'no pinned native bd installed',
            'missing bd',
            'missing real bd',
            'bd is not installed on this host',
            'no dolt binary beside bd: a server-mode tracker needs one',
            'scratch dolt server did not become ready',
            'bd init failed',
            'dolt executable unavailable',
        )

        # Overlap & anchoring pin across BOTH string and regex entries.
        for rule_name, matcher in run_ci.NATIVE_SKIP_ALLOWLIST:
            self.assertTrue(rule_name and isinstance(rule_name, str))
            if isinstance(matcher, str):
                self.assertFalse(
                    run_ci.is_real_bd_skip(matcher),
                    f'allow-list rule {rule_name!r} must not match is_real_bd_skip',
                )
            else:
                self.assertIsInstance(matcher, re.Pattern)
                self.assertTrue(
                    matcher.pattern.startswith(('^', r'\A')) and matcher.pattern.endswith(('$', r'\Z')),
                    f'regex allow-list rule {rule_name!r} must be anchored at both ends: {matcher.pattern!r}',
                )
                self.assertIn(
                    rule_name,
                    regex_valid_examples,
                    f'regex allow-list rule {rule_name!r} must have canonical valid examples pinned',
                )
                for sample in regex_valid_examples[rule_name]:
                    self.assertEqual(
                        run_ci.classify_native_skip(sample),
                        rule_name,
                        f'regex rule {rule_name!r} must match canonical example {sample!r}',
                    )
                    self.assertFalse(
                        run_ci.is_real_bd_skip(sample),
                        f'canonical example for {rule_name!r} must not match is_real_bd_skip',
                    )
                    self.assertTrue(run_ci.is_allowed_native_skip(sample))
                    # Anchoring: trailing free text and newline-appended real-bd text must be rejected.
                    self.assertIsNone(
                        run_ci.classify_native_skip(sample + ' dolt executable unavailable'),
                        f'regex rule {rule_name!r} must reject trailing free text',
                    )
                    self.assertIsNone(
                        run_ci.classify_native_skip(sample + '\nmissing bd'),
                        f'regex rule {rule_name!r} must reject newline-appended text',
                    )
                for bd_msg in canonical_real_bd_skips:
                    self.assertIsNone(
                        matcher.fullmatch(bd_msg),
                        f'regex rule {rule_name!r} must not match real-bd skip {bd_msg!r}',
                    )

        self.assertIsNone(run_ci.classify_native_skip('dolt executable unavailable'))
        self.assertIsNone(run_ci.classify_native_skip(''))
        self.assertIsNotNone(run_ci.classify_native_skip('Windows CMD wrapper'))
        self.assertIsNotNone(
            run_ci.classify_native_skip('disposable real bd runtime not configured (ORCHESTRA_MEMBERSHIP_TEST_ROOT)')
        )

        # Codexrev's three R1a strings plus the credential-smoke message with a suffix must all be rejected.
        credential_smoke_exact = (
            'platform credential-store smoke not requested; set ORCHESTRA_CREDENTIAL_SMOKE=1 '
            'to store, retrieve and delete a clearly-labelled TEST credential in the real linux store'
        )
        self.assertEqual(
            run_ci.classify_native_skip(credential_smoke_exact),
            'opt-in-platform-credential-store-smoke',
        )
        self.assertTrue(run_ci.is_allowed_native_skip(credential_smoke_exact))
        self.assertIsNone(run_ci.classify_native_skip(credential_smoke_exact + ' extra'))
        self.assertIsNone(run_ci.classify_native_skip(credential_smoke_exact + '\nmissing bd'))

        codexrev_r1a_strings = (
            'SKIP: timer_create was refused (errno 1)\nmissing bd',
            'the guard was not exercised on both sides here: dolt executable unavailable',
            'platform credential-store smoke not requested; set ORCHESTRA_TEST_PLATFORM_STORE=1 missing required fixture',
            credential_smoke_exact + ' extra suffix',
        )
        for bad_reason in codexrev_r1a_strings:
            self.assertIsNone(run_ci.classify_native_skip(bad_reason), f'must reject {bad_reason!r}')
            self.assertFalse(run_ci.is_allowed_native_skip(bad_reason), f'must reject {bad_reason!r}')

        # Both-classifiers-match case: even when an allow-list rule matches, is_real_bd_skip wins (fatal).
        both_match_reason = 'SKIP: no kernel timer here (missing bd)'
        self.assertEqual(run_ci.classify_native_skip(both_match_reason), 'linux-kernel-timer-unavailable')
        self.assertTrue(run_ci.is_real_bd_skip(both_match_reason))
        self.assertFalse(run_ci.is_allowed_native_skip(both_match_reason))
        with mock.patch.object(
            run_ci,
            'NATIVE_SKIP_ALLOWLIST',
            run_ci.NATIVE_SKIP_ALLOWLIST + (('synthetic-overlap', 'no real bd binary'),),
        ):
            self.assertEqual(run_ci.classify_native_skip('no real bd binary'), 'synthetic-overlap')
            self.assertTrue(run_ci.is_real_bd_skip('no real bd binary'))
            self.assertFalse(run_ci.is_allowed_native_skip('no real bd binary'))

        with tempfile.TemporaryDirectory(prefix='native-ci-r1-skip-') as tmp:
            tmp_path = Path(tmp)
            bd = _write_executable(tmp_path / 'bin' / 'bd')
            _write_executable(tmp_path / 'bin' / 'dolt')

            # Unlisted skip (codexrev r1 reproducer: 'dolt executable unavailable') -> exits 1 in native, 0 in portable.
            unlisted_dir = tmp_path / 'unlisted'
            unlisted_dir.mkdir()
            (unlisted_dir / 'test_unlisted_skip.py').write_text(
                'import unittest\n'
                'class UnlistedSkipProbe(unittest.TestCase):\n'
                '    def test_dolt_missing(self):\n'
                '        self.skipTest("dolt executable unavailable")\n',
                encoding='utf-8',
            )
            native_fail = _run_ci_subprocess(
                '--native', '--shard=1', '--shards=1', f'--start-dir={unlisted_dir}',
                env_overrides={'ORCHESTRA_BD_BIN': str(bd), 'GITHUB_ACTIONS': 'true'},
                clear_env=('ORCHESTRA_WEB_TEST_BROWSER',),
            )
            self.assertEqual(native_fail.returncode, 1, native_fail.stdout + '\n' + native_fail.stderr)
            self.assertIn(
                'NATIVE PREREQUISITE FAILED: unlisted native skips detected (1 skipped)',
                native_fail.stderr,
            )
            self.assertIn('dolt executable unavailable', native_fail.stderr)
            self.assertIn(
                '::error::NATIVE PREREQUISITE FAILED: unlisted native skips detected (1 skipped)',
                native_fail.stdout,
            )
            self.assertIn('unlisted_skips=1', native_fail.stdout)

            # Portable (no-flag) run stays unchanged (exits 0).
            portable_ok = _run_ci_subprocess(f'--start-dir={unlisted_dir}')
            self.assertEqual(portable_ok.returncode, 0, portable_ok.stdout + '\n' + portable_ok.stderr)
            self.assertIn('CI summary: mode=portable tests=1 failures=0 errors=0 skipped=1 bd_skips=0', portable_ok.stdout)

            # R1a: pin each of codexrev's three strings individually AND combined (all exit 1 with ::error::).
            for idx, bad_reason in enumerate(codexrev_r1a_strings):
                single_dir = tmp_path / f'r1a_single_{idx}'
                single_dir.mkdir()
                (single_dir / 'test_bad_regex.py').write_text(
                    'import unittest\n'
                    'class BadRegexProbe(unittest.TestCase):\n'
                    f'    def test_case(self): self.skipTest({bad_reason!r})\n',
                    encoding='utf-8',
                )
                done_bad = _run_ci_subprocess(
                    '--native', '--shard=1', '--shards=1', f'--start-dir={single_dir}',
                    env_overrides={'ORCHESTRA_BD_BIN': str(bd), 'GITHUB_ACTIONS': 'true'},
                    clear_env=('ORCHESTRA_WEB_TEST_BROWSER',),
                )
                self.assertEqual(done_bad.returncode, 1, f'string {bad_reason!r} must fail: {done_bad.stdout}\n{done_bad.stderr}')
                self.assertIn('::error::NATIVE PREREQUISITE FAILED:', done_bad.stdout)
                self.assertIn('unlisted_skips=1', done_bad.stdout)

            combined_dir = tmp_path / 'r1a_combined'
            combined_dir.mkdir()
            (combined_dir / 'test_reasons.py').write_text(
                'import unittest\nclass NativeChecks(unittest.TestCase):\n'
                + ''.join(f'    def test_{i}(self): self.skipTest({r!r})\n' for i, r in enumerate(codexrev_r1a_strings)),
                encoding='utf-8',
            )
            done_combined = _run_ci_subprocess(
                '--native', '--shard=1', '--shards=1', f'--start-dir={combined_dir}',
                env_overrides={'ORCHESTRA_BD_BIN': str(bd), 'GITHUB_ACTIONS': 'true'},
                clear_env=('ORCHESTRA_WEB_TEST_BROWSER',),
            )
            self.assertEqual(done_combined.returncode, 1, done_combined.stdout + '\n' + done_combined.stderr)
            self.assertIn('bd_skips=1', done_combined.stdout)
            self.assertIn('unlisted_skips=4', done_combined.stdout)
            self.assertIn(
                '::error::NATIVE PREREQUISITE FAILED: real-bd skips (1) and unlisted native skips (3) detected:',
                done_combined.stdout,
            )

            # R1a: both-classifiers-match case in real subprocess -> fatal exit 1 with real-bd skip error.
            both_dir = tmp_path / 'r1a_both_match'
            both_dir.mkdir()
            (both_dir / 'test_both_match.py').write_text(
                'import unittest\n'
                'class BothMatchProbe(unittest.TestCase):\n'
                f'    def test_overlap(self): self.skipTest({both_match_reason!r})\n',
                encoding='utf-8',
            )
            done_both = _run_ci_subprocess(
                '--native', '--shard=1', '--shards=1', f'--start-dir={both_dir}',
                env_overrides={'ORCHESTRA_BD_BIN': str(bd), 'GITHUB_ACTIONS': 'true'},
                clear_env=('ORCHESTRA_WEB_TEST_BROWSER',),
            )
            self.assertEqual(done_both.returncode, 1, done_both.stdout + '\n' + done_both.stderr)
            self.assertIn('bd_skips=1', done_both.stdout)
            self.assertIn('unlisted_skips=1', done_both.stdout)
            self.assertIn('::error::NATIVE PREREQUISITE FAILED: real-bd skips detected (1 skipped):', done_both.stdout)

            # Allow-listed platform AND optional-fixture skips (including anchored regex messages) exit 0 in native mode.
            allowed_dir = tmp_path / 'allowed'
            allowed_dir.mkdir()
            (allowed_dir / 'test_allowed_skips.py').write_text(
                'import unittest\n'
                'class AllowedSkipsProbe(unittest.TestCase):\n'
                '    def test_passes(self): pass\n'
                '    @unittest.skip("Windows CMD wrapper")\n'
                '    def test_platform_windows(self): pass\n'
                '    @unittest.skip("PowerShell watch executes on Windows CI")\n'
                '    def test_platform_powershell(self): pass\n'
                '    @unittest.skip("no IPv6 loopback here")\n'
                '    def test_platform_ipv6(self): pass\n'
                '    @unittest.skip("SKIP: timer_create was refused (errno 1)")\n'
                '    def test_platform_timer(self): pass\n'
                '    @unittest.skip("the guard was not exercised on both sides here: {\'trials\': 12, \'raised\': 0, \'previous\': 12, \'ignored\': 0}")\n'
                '    def test_platform_stress_counts(self): pass\n'
                '    @unittest.skip("ORCHESTRA_PREVIOUS_KIT is not supplied; previous-reader/writer/restore compatibility was not exercised")\n'
                '    def test_optional_previous_kit(self): pass\n'
                '    @unittest.skip("platform credential-store smoke not requested; set ORCHESTRA_CREDENTIAL_SMOKE=1 to store, retrieve and delete a clearly-labelled TEST credential in the real linux store")\n'
                '    def test_optional_platform_store_smoke(self): pass\n'
                '    @unittest.skip("covered by tests/test_bd_label_aliases.py")\n'
                '    def test_dedup_alias_skip(self): pass\n',
                encoding='utf-8',
            )
            native_pass = _run_ci_subprocess(
                '--native', '--shard=1', '--shards=1', f'--start-dir={allowed_dir}',
                env_overrides={'ORCHESTRA_BD_BIN': str(bd), 'GITHUB_ACTIONS': 'true'},
                clear_env=('ORCHESTRA_WEB_TEST_BROWSER', 'ORCHESTRA_CREDENTIAL_SMOKE'),
            )
            self.assertEqual(native_pass.returncode, 0, native_pass.stdout + '\n' + native_pass.stderr)
            self.assertIn('skipped=8 bd_skips=0', native_pass.stdout)
            self.assertIn('unlisted_skips=0', native_pass.stdout)
            self.assertIn('skip_rules=', native_pass.stdout)
            self.assertIn('linux-kernel-timer-unavailable:1', native_pass.stdout)
            self.assertIn('linux-kernel-timer-stress-unexercised:1', native_pass.stdout)
            self.assertIn('opt-in-platform-credential-store-smoke:1', native_pass.stdout)
            self.assertNotIn('::error::', native_pass.stdout)

            # Addendum 2 (675-r2-CI-optin-credential-skip): real PlatformSmokeTests skips cleanly on Linux
            # without ORCHESTRA_CREDENTIAL_SMOKE set, and workflow must NOT set ORCHESTRA_CREDENTIAL_SMOKE.
            self.assertNotIn('ORCHESTRA_CREDENTIAL_SMOKE', WORKFLOW.read_text(encoding='utf-8'))
            if sys.platform == 'linux':
                real_smoke_dir = tmp_path / 'real_credential_smoke'
                real_smoke_dir.mkdir()
                (real_smoke_dir / 'test_selected_smoke.py').write_text(
                    'from test_setup_assistant import PlatformSmokeTests\n',
                    encoding='utf-8',
                )
                smoke_ok = _run_ci_subprocess(
                    '--native', '--shard=1', '--shards=1', f'--start-dir={real_smoke_dir}',
                    env_overrides={
                        'ORCHESTRA_BD_BIN': str(bd),
                        'GITHUB_ACTIONS': 'true',
                        'PYTHONPATH': os.pathsep.join([str(ROOT), str(TESTS_DIR)]),
                    },
                    clear_env=('ORCHESTRA_WEB_TEST_BROWSER', 'ORCHESTRA_CREDENTIAL_SMOKE'),
                )
                self.assertEqual(smoke_ok.returncode, 0, smoke_ok.stdout + '\n' + smoke_ok.stderr)
                self.assertIn('skipped=1 bd_skips=0', smoke_ok.stdout)
                self.assertIn('unlisted_skips=0', smoke_ok.stdout)
                self.assertIn('opt-in-platform-credential-store-smoke:1', smoke_ok.stdout)
                self.assertNotIn('::error::', smoke_ok.stdout)

    def test_r1b_native_job_supplies_rollback_checkout_and_allowlist_has_no_rollback_exemption(self):
        """675-R1b: native job supplies cd980cd rollback checkout via ORCHESTRA_CHECKPOINT_ROLLBACK_KIT; allow-list drops it."""
        raw = WORKFLOW.read_bytes()
        jobs = _extract_workflow_job_blocks(raw)
        self.assertEqual(jobs['unit'], _EXPECTED_UNIT_JOB_BYTES)
        native_text = jobs['native'].decode('utf-8')

        # Native job exports pinned commit cd980cd57670d9c24f26b6b1b9e715c9ebc6fe3e and sets ORCHESTRA_CHECKPOINT_ROLLBACK_KIT.
        rollback_commit = 'cd980cd57670d9c24f26b6b1b9e715c9ebc6fe3e'
        self.assertIn(rollback_commit, native_text)
        self.assertIn('ORCHESTRA_CHECKPOINT_ROLLBACK_KIT=', native_text)
        self.assertIn('>> "$GITHUB_ENV"', native_text)
        self.assertLess(
            native_text.find('ORCHESTRA_CHECKPOINT_ROLLBACK_KIT='),
            native_text.find('--native --shard'),
            'rollback checkout must be exported before running the native shard',
        )

        # Allow-list must have NO rollback entry at all.
        for rule_name, matcher in run_ci.NATIVE_SKIP_ALLOWLIST:
            self.assertNotIn('rollback', rule_name.lower())
            matcher_text = matcher if isinstance(matcher, str) else matcher.pattern
            self.assertNotIn('rollback', matcher_text.lower())
            self.assertNotIn('ORCHESTRA_CHECKPOINT_ROLLBACK_KIT', matcher_text)

        rollback_reason = (
            'real bd/rollback checkout not configured '
            '(ORCHESTRA_BD_BIN and ORCHESTRA_CHECKPOINT_ROLLBACK_KIT)'
        )
        self.assertIsNone(run_ci.classify_native_skip(rollback_reason))
        self.assertTrue(run_ci.is_real_bd_skip(rollback_reason))
        self.assertFalse(run_ci.is_allowed_native_skip(rollback_reason))

        with tempfile.TemporaryDirectory(prefix='native-ci-r1b-rollback-') as tmp:
            tmp_path = Path(tmp)
            bd = _write_executable(tmp_path / 'bin' / 'bd')
            _write_executable(tmp_path / 'bin' / 'dolt')
            suite_dir = tmp_path / 'suite'
            suite_dir.mkdir()
            (suite_dir / 'test_rollback_skip.py').write_text(
                'import unittest\n'
                'class RollbackSkipProbe(unittest.TestCase):\n'
                f'    @unittest.skip({rollback_reason!r})\n'
                '    def test_owner_boundary(self): pass\n',
                encoding='utf-8',
            )
            done = _run_ci_subprocess(
                '--native', '--shard=1', '--shards=1', f'--start-dir={suite_dir}',
                env_overrides={'ORCHESTRA_BD_BIN': str(bd), 'GITHUB_ACTIONS': 'true'},
                clear_env=('ORCHESTRA_CHECKPOINT_ROLLBACK_KIT', 'ORCHESTRA_WEB_TEST_BROWSER'),
            )
            self.assertEqual(done.returncode, 1, done.stdout + '\n' + done.stderr)
            self.assertIn('bd_skips=1', done.stdout)
            self.assertIn('unlisted_skips=1', done.stdout)
            self.assertIn('::error::NATIVE PREREQUISITE FAILED: real-bd skips detected (1 skipped):', done.stdout)

    def test_r1c_explicit_browser_validation_and_second_loopback_preflight(self):
        """675-R1c: explicit ORCHESTRA_WEB_TEST_BROWSER must be executable; 127.0.0.2 preflight fails on EPERM, allows EADDRNOTAVAIL only."""
        with tempfile.TemporaryDirectory(prefix='native-ci-r1c-') as tmp:
            tmp_path = Path(tmp)
            bd = _write_executable(tmp_path / 'bin' / 'bd')
            _write_executable(tmp_path / 'bin' / 'dolt')
            pass_dir = tmp_path / 'pass_suite'
            pass_dir.mkdir()
            (pass_dir / 'test_ok.py').write_text(
                'import unittest\nclass Ok(unittest.TestCase):\n    def test_ok(self): pass\n',
                encoding='utf-8',
            )
            browser_skip_dir = tmp_path / 'browser_skip_suite'
            browser_skip_dir.mkdir()
            (browser_skip_dir / 'test_browser_skip.py').write_text(
                'import unittest\n'
                'class BrowserSkip(unittest.TestCase):\n'
                '    @unittest.skip("no headless chromium found (set ORCHESTRA_WEB_TEST_BROWSER)")\n'
                '    def test_skip(self): pass\n',
                encoding='utf-8',
            )
            loopback_skip_dir = tmp_path / 'loopback_skip_suite'
            loopback_skip_dir.mkdir()
            (loopback_skip_dir / 'test_loopback_skip.py').write_text(
                'import unittest\n'
                'class LoopbackSkip(unittest.TestCase):\n'
                '    @unittest.skip("a second loopback address (127.0.0.2) cannot be bound here")\n'
                '    def test_skip(self): pass\n',
                encoding='utf-8',
            )

            # Part (a): ORCHESTRA_WEB_TEST_BROWSER validation.
            # Unset -> optional headless-chromium skip stays allowed.
            unset_ok = _run_ci_subprocess(
                '--native', '--shard=1', '--shards=1', f'--start-dir={browser_skip_dir}',
                env_overrides={'ORCHESTRA_BD_BIN': str(bd), 'GITHUB_ACTIONS': 'true'},
                clear_env=('ORCHESTRA_WEB_TEST_BROWSER',),
            )
            self.assertEqual(unset_ok.returncode, 0, unset_ok.stdout + '\n' + unset_ok.stderr)
            self.assertIn('unlisted_skips=0', unset_ok.stdout)
            self.assertIn('opt-in-headless-chromium:1', unset_ok.stdout)

            # Nonexistent explicit path -> fails with named prerequisite error + Actions error.
            missing_browser = tmp_path / 'no_such_chromium'
            bad_missing = _run_ci_subprocess(
                '--native', '--shard=1', '--shards=1', f'--start-dir={browser_skip_dir}',
                env_overrides={
                    'ORCHESTRA_BD_BIN': str(bd),
                    'ORCHESTRA_WEB_TEST_BROWSER': str(missing_browser),
                    'GITHUB_ACTIONS': 'true',
                },
            )
            self.assertEqual(bad_missing.returncode, 1, bad_missing.stdout + '\n' + bad_missing.stderr)
            self.assertIn('NATIVE PREREQUISITE FAILED: invalid ORCHESTRA_WEB_TEST_BROWSER', bad_missing.stderr)
            self.assertIn('::error::NATIVE PREREQUISITE FAILED: invalid ORCHESTRA_WEB_TEST_BROWSER', bad_missing.stdout)

            # Empty explicit value -> fails with named prerequisite error.
            bad_empty = _run_ci_subprocess(
                '--native', '--shard=1', '--shards=1', f'--start-dir={pass_dir}',
                env_overrides={
                    'ORCHESTRA_BD_BIN': str(bd),
                    'ORCHESTRA_WEB_TEST_BROWSER': '',
                    'GITHUB_ACTIONS': 'true',
                },
            )
            self.assertEqual(bad_empty.returncode, 1, bad_empty.stdout + '\n' + bad_empty.stderr)
            self.assertIn('NATIVE PREREQUISITE FAILED: invalid ORCHESTRA_WEB_TEST_BROWSER', bad_empty.stderr)

            # Directory instead of file -> fails with named prerequisite error.
            bad_dir = _run_ci_subprocess(
                '--native', '--shard=1', '--shards=1', f'--start-dir={pass_dir}',
                env_overrides={
                    'ORCHESTRA_BD_BIN': str(bd),
                    'ORCHESTRA_WEB_TEST_BROWSER': str(tmp_path),
                    'GITHUB_ACTIONS': 'true',
                },
            )
            self.assertEqual(bad_dir.returncode, 1, bad_dir.stdout + '\n' + bad_dir.stderr)
            self.assertIn('NATIVE PREREQUISITE FAILED: invalid ORCHESTRA_WEB_TEST_BROWSER', bad_dir.stderr)

            # Non-executable file on POSIX -> fails with named prerequisite error.
            if os.name == 'posix':
                non_exec = tmp_path / 'not_exec_browser'
                non_exec.write_bytes(b'#!/bin/sh\nexit 0\n')
                non_exec.chmod(0o644)
                bad_nx = _run_ci_subprocess(
                    '--native', '--shard=1', '--shards=1', f'--start-dir={pass_dir}',
                    env_overrides={
                        'ORCHESTRA_BD_BIN': str(bd),
                        'ORCHESTRA_WEB_TEST_BROWSER': str(non_exec),
                        'GITHUB_ACTIONS': 'true',
                    },
                )
                self.assertEqual(bad_nx.returncode, 1, bad_nx.stdout + '\n' + bad_nx.stderr)
                self.assertIn('NATIVE PREREQUISITE FAILED: invalid ORCHESTRA_WEB_TEST_BROWSER (not executable:', bad_nx.stderr)
                self.assertIn('::error::NATIVE PREREQUISITE FAILED: invalid ORCHESTRA_WEB_TEST_BROWSER', bad_nx.stdout)

            # Valid executable browser -> preflight passes, AND missing-browser skip is no longer excused.
            good_browser = _write_executable(tmp_path / 'fake_chromium')
            good_run = _run_ci_subprocess(
                '--native', '--shard=1', '--shards=1', f'--start-dir={pass_dir}',
                env_overrides={
                    'ORCHESTRA_BD_BIN': str(bd),
                    'ORCHESTRA_WEB_TEST_BROWSER': str(good_browser),
                },
            )
            self.assertEqual(good_run.returncode, 0, good_run.stdout + '\n' + good_run.stderr)
            skip_with_good_browser = _run_ci_subprocess(
                '--native', '--shard=1', '--shards=1', f'--start-dir={browser_skip_dir}',
                env_overrides={
                    'ORCHESTRA_BD_BIN': str(bd),
                    'ORCHESTRA_WEB_TEST_BROWSER': str(good_browser),
                    'GITHUB_ACTIONS': 'true',
                },
            )
            self.assertEqual(skip_with_good_browser.returncode, 1, skip_with_good_browser.stdout + '\n' + skip_with_good_browser.stderr)
            self.assertIn('unlisted_skips=1', skip_with_good_browser.stdout)

            # Part (b): Second-loopback (127.0.0.2) preflight via socket creation + bind.
            def run_main_with_socket_factory(start_dir, factory):
                stdout_buf = io.StringIO()
                stderr_buf = io.StringIO()
                env = {'ORCHESTRA_BD_BIN': str(bd), 'GITHUB_ACTIONS': 'true'}
                with mock.patch.dict(os.environ, env, clear=False), \
                     mock.patch.object(run_ci.socket, 'socket', side_effect=factory), \
                     contextlib.redirect_stdout(stdout_buf), \
                     contextlib.redirect_stderr(stderr_buf):
                    os.environ.pop('ORCHESTRA_WEB_TEST_BROWSER', None)
                    rc = run_ci.main(['--native', '--shard=1', '--shards=1', f'--start-dir={start_dir}'])
                return rc, stdout_buf.getvalue(), stderr_buf.getvalue()

            # (b1) Socket creation EPERM -> fails loudly with named error + Actions annotation.
            def fail_create_eperm(*_args, **_kwargs):
                raise PermissionError(errno.EPERM, 'Operation not permitted')

            rc_create, out_create, err_create = run_main_with_socket_factory(loopback_skip_dir, fail_create_eperm)
            self.assertEqual(rc_create, 1, out_create + '\n' + err_create)
            self.assertIn('NATIVE PREREQUISITE FAILED: second-loopback preflight socket creation failed', err_create)
            self.assertIn('::error::NATIVE PREREQUISITE FAILED: second-loopback preflight socket creation failed', out_create)

            # (b2) Socket bind EPERM -> fails loudly with named error + Actions annotation.
            class FakeBindEpermSocket:
                def __init__(self):
                    self.closed = False

                def bind(self, _addr):
                    raise PermissionError(errno.EPERM, 'Operation not permitted')

                def close(self):
                    self.closed = True

            rc_bind_eperm, out_bind_eperm, err_bind_eperm = run_main_with_socket_factory(
                loopback_skip_dir, lambda *_a, **_k: FakeBindEpermSocket()
            )
            self.assertEqual(rc_bind_eperm, 1, out_bind_eperm + '\n' + err_bind_eperm)
            self.assertIn('NATIVE PREREQUISITE FAILED: second-loopback preflight bind on 127.0.0.2 failed', err_bind_eperm)
            self.assertIn('::error::NATIVE PREREQUISITE FAILED: second-loopback preflight bind on 127.0.0.2 failed', out_bind_eperm)

            # (b3) Socket bind EADDRNOTAVAIL -> preflight succeeds AND keeps the second-loopback allow-list rule active.
            addr_not_avail = getattr(errno, 'WSAEADDRNOTAVAIL', errno.EADDRNOTAVAIL)

            class FakeBindAddrNotAvailSocket:
                def bind(self, addr):
                    assert addr == ('127.0.0.2', 0)
                    raise OSError(addr_not_avail, 'Cannot assign requested address')

                def close(self):
                    return None

            rc_unavail, out_unavail, err_unavail = run_main_with_socket_factory(
                loopback_skip_dir, lambda *_a, **_k: FakeBindAddrNotAvailSocket()
            )
            self.assertEqual(rc_unavail, 0, out_unavail + '\n' + err_unavail)
            self.assertIn('unlisted_skips=0', out_unavail)
            self.assertIn('linux-second-loopback-unavailable:1', out_unavail)
            self.assertNotIn('::error::', out_unavail)

            # (b4) Socket bind succeeds -> 127.0.0.2 IS available, so the second-loopback skip is NOT allowed.
            class FakeBindOkSocket:
                def bind(self, addr):
                    assert addr == ('127.0.0.2', 0)

                def close(self):
                    return None

            rc_ok_bind, out_ok_bind, err_ok_bind = run_main_with_socket_factory(
                loopback_skip_dir, lambda *_a, **_k: FakeBindOkSocket()
            )
            self.assertEqual(rc_ok_bind, 1, out_ok_bind + '\n' + err_ok_bind)
            self.assertIn('unlisted_skips=1', out_ok_bind)
            self.assertIn('::error::NATIVE PREREQUISITE FAILED: unlisted native skips detected (1 skipped):', out_ok_bind)

    def test_r3ab_explicit_real_bd_modules_pin_and_codexrd_probes(self):
        """675-r3-R3ab: checked-in REAL_BD_MODULES set, whole-file coverage pin, no _await_server trigger, and codexrd probes."""
        # 1. Checked-in REAL_BD_MODULES set exists and includes the three previously missed real-bd modules.
        self.assertIsInstance(run_ci.REAL_BD_MODULES, frozenset)
        self.assertTrue(run_ci.REAL_BD_MODULES)
        for required in (
            'test_bd_label_aliases',
            'test_bd_write_flags',
            'test_fixture_dolt_survival',
            'test_http_review_standards',
        ):
            self.assertIn(required, run_ci.REAL_BD_MODULES)
        for must_not_be_listed in ('test_native_ci', 'test_waiting_lane_questions'):
            self.assertNotIn(must_not_be_listed, run_ci.REAL_BD_MODULES)

        # 2. Whole-file repository scan over every tests/*.py (excluding runner run_ci.py itself):
        #    FAILS if any matching module is missing from REAL_BD_MODULES or any listed module has no real-bd use.
        def audit_real_bd_mapping(mapping):
            scanned = {}
            for path in sorted(TESTS_DIR.glob('*.py')):
                if path.name == 'run_ci.py':
                    continue
                reasons = run_ci.scan_real_bd_source(path)
                if reasons:
                    scanned[path.stem] = reasons
            scanned_names = frozenset(scanned)
            missing = sorted(scanned_names - mapping)
            extra = sorted(mapping - scanned_names)
            return scanned, missing, extra

        scanned, missing, extra = audit_real_bd_mapping(run_ci.REAL_BD_MODULES)
        self.assertEqual(
            (missing, extra),
            ([], []),
            f'REAL_BD_MODULES disagrees with whole-file tests/*.py scan: missing={missing} extra={extra}',
        )

        # Pin both failure directions of the audit: missing a matching module AND listing a non-matching module.
        _, missing_when_dropped, extra_when_dropped = audit_real_bd_mapping(
            run_ci.REAL_BD_MODULES - {'test_fixture_dolt_survival'}
        )
        self.assertEqual(missing_when_dropped, ['test_fixture_dolt_survival'])
        self.assertEqual(extra_when_dropped, [])

        _, missing_when_extra, extra_when_extra = audit_real_bd_mapping(
            run_ci.REAL_BD_MODULES | {'test_waiting_lane_questions'}
        )
        self.assertEqual(missing_when_extra, [])
        self.assertEqual(extra_when_extra, ['test_waiting_lane_questions'])

        # 3. Repository discovery assigns weights directly from REAL_BD_MODULES.
        groups_repo, _ = run_ci.discover_module_groups(TESTS_DIR, fail_on_load_error=True)
        by_name = {group['name']: group for group in groups_repo}
        for mod_name in ('test_fixture_dolt_survival', 'test_http_review_standards', 'test_bd_write_flags'):
            self.assertTrue(by_name[mod_name]['has_real_bd'], f'{mod_name} must be real-bd')
            self.assertEqual(by_name[mod_name]['weight'], run_ci.REAL_BD_MODULE_WEIGHT)
        for mod_name in ('test_native_ci', 'test_waiting_lane_questions'):
            self.assertFalse(by_name[mod_name]['has_real_bd'], f'{mod_name} must be unit weight')
            self.assertEqual(by_name[mod_name]['weight'], run_ci.UNIT_MODULE_WEIGHT)
        for group in groups_repo:
            expected_real_bd = any(m in run_ci.REAL_BD_MODULES for m in (group['name'], *group['modules']))
            self.assertEqual(group['has_real_bd'], expected_real_bd, group['name'])
            self.assertEqual(
                group['weight'],
                run_ci.REAL_BD_MODULE_WEIGHT if expected_real_bd else run_ci.UNIT_MODULE_WEIGHT,
                group['name'],
            )

        # 4. _await_server method name alone must NEVER trigger real-bd classification.
        class PlainHttpWithAwaitServer(unittest.TestCase):
            def _await_server(self):
                return None

            def test_noop(self):
                pass

        self.assertFalse(run_ci._is_real_bd_class(PlainHttpWithAwaitServer))

        # 5. Pin codexrd's probes in isolated discovery directories:
        #    (a) child Dolt, (b) in-method fixture, (c) alias module -> weight 100;
        #    (d) plain HTTPServer test with _await_server -> weight 1.
        probe_script = (
            'import json, sys\n'
            f'sys.path.insert(0, {str(ROOT)!r})\n'
            f'sys.path.insert(0, {str(TESTS_DIR)!r})\n'
            'import run_ci\n'
            'groups, _ = run_ci.discover_module_groups(sys.argv[1], fail_on_load_error=True)\n'
            'print(json.dumps([{"name": g["name"], "has_real_bd": g["has_real_bd"], '
            '"weight": g["weight"], "bd_classes": g["bd_classes"]} for g in groups]))\n'
        )

        def run_marker_probe(target_dir):
            proc = subprocess.run(
                [sys.executable, '-B', '-X', 'utf8', '-c', probe_script, str(target_dir)],
                cwd=str(ROOT), capture_output=True, text=True, encoding='utf-8', check=True, timeout=60,
            )
            return json.loads(proc.stdout)

        with tempfile.TemporaryDirectory(prefix='native-ci-r3ab-probes-') as tmp:
            tmp_path = Path(tmp)

            # (a1) Child Dolt probe importing existing test_fixture_dolt_survival.
            child_existing_dir = tmp_path / 'audit_existing_dolt'
            child_existing_dir.mkdir()
            (child_existing_dir / 'test_existing_dolt.py').write_text(
                'from test_fixture_dolt_survival import FixtureDoltSurvivalTests\n',
                encoding='utf-8',
            )
            res_child_existing = run_marker_probe(child_existing_dir)
            self.assertEqual(len(res_child_existing), 1)
            self.assertTrue(res_child_existing[0]['has_real_bd'])
            self.assertEqual(res_child_existing[0]['weight'], run_ci.REAL_BD_MODULE_WEIGHT)

            # (a2) Standalone child Dolt probe without top-level test_bd_label_aliases import.
            child_script_dir = tmp_path / 'probe_child_dolt'
            child_script_dir.mkdir()
            (child_script_dir / 'test_child_dolt_probe.py').write_text(
                'import subprocess, sys, unittest\n'
                'RUNNER = """\n'
                'import subprocess\n'
                'subprocess.Popen(["dolt", "sql-server", "--port", "0"])\n'
                '"""\n'
                'class ChildDoltProbe(unittest.TestCase):\n'
                '    def test_child_placeholder(self):\n'
                '        if False:\n'
                '            subprocess.Popen([sys.executable, "-c", RUNNER])\n',
                encoding='utf-8',
            )
            res_child_script = run_marker_probe(child_script_dir)
            self.assertEqual(len(res_child_script), 1)
            self.assertTrue(res_child_script[0]['has_real_bd'])
            self.assertEqual(res_child_script[0]['weight'], run_ci.REAL_BD_MODULE_WEIGHT)

            # (b) In-method fixture probe (like test_http_review_standards.py:2895).
            in_method_dir = tmp_path / 'probe_in_method'
            in_method_dir.mkdir()
            (in_method_dir / 'test_in_method_fixture.py').write_text(
                'import unittest\n'
                'class InMethodRealBdProbe(unittest.TestCase):\n'
                '    def test_builds_fixture_inside_method(self):\n'
                '        if False:\n'
                '            import test_bd_label_aliases as rb\n'
                '            class _LocalReal(rb.RealBdLabelAliasTests):\n'
                '                def runTest(self): pass\n'
                '            _LocalReal.setUpClass()\n',
                encoding='utf-8',
            )
            res_in_method = run_marker_probe(in_method_dir)
            self.assertEqual(len(res_in_method), 1)
            self.assertTrue(res_in_method[0]['has_real_bd'])
            self.assertEqual(res_in_method[0]['weight'], run_ci.REAL_BD_MODULE_WEIGHT)

            # (c) Alias module probe (Fixture = labels.RealBdLabelAliasTests) — both direct subclass
            #     (deleting the alias name so only the probe module is in mods) and reference form.
            alias_dir = tmp_path / 'probe_alias'
            alias_dir.mkdir()
            (alias_dir / 'test_alias_real.py').write_text(
                'import unittest\n'
                'import test_bd_label_aliases as labels\n'
                'Fixture = labels.RealBdLabelAliasTests\n'
                'class AliasProbe(Fixture):\n'
                '    def test_alias_ref(self):\n'
                '        self.assertIsNotNone(self)\n'
                'del Fixture\n',
                encoding='utf-8',
            )
            res_alias = run_marker_probe(alias_dir)
            self.assertEqual(len(res_alias), 1)
            self.assertEqual(res_alias[0]['name'], 'test_alias_real')
            self.assertTrue(res_alias[0]['has_real_bd'])
            self.assertEqual(res_alias[0]['weight'], run_ci.REAL_BD_MODULE_WEIGHT)

            # (c2) Alias probe keeping Fixture at module level (exact codexrd shape).
            alias_keep_dir = tmp_path / 'probe_alias_keep'
            alias_keep_dir.mkdir()
            (alias_keep_dir / 'test_alias_keep.py').write_text(
                'import test_bd_label_aliases as labels\n'
                'Fixture = labels.RealBdLabelAliasTests\n'
                'class AliasKeepProbe(Fixture):\n'
                '    def test_alias_case(self):\n'
                '        pass\n',
                encoding='utf-8',
            )
            res_alias_keep = run_marker_probe(alias_keep_dir)
            self.assertEqual(len(res_alias_keep), 1)
            self.assertTrue(res_alias_keep[0]['has_real_bd'])
            self.assertEqual(res_alias_keep[0]['weight'], run_ci.REAL_BD_MODULE_WEIGHT)

            # (d) Plain HTTPServer test with _await_server -> MUST get unit weight (1).
            http_dir = tmp_path / 'probe_http_unit'
            http_dir.mkdir()
            (http_dir / 'test_http_unit.py').write_text(
                'import http.server, threading, unittest\n'
                'class PlainHttpTests(unittest.TestCase):\n'
                '    def _await_server(self, ready):\n'
                '        ready.wait(timeout=5)\n'
                '    def test_plain_http(self):\n'
                '        ready = threading.Event()\n'
                '        class H(http.server.BaseHTTPRequestHandler):\n'
                '            def log_message(self, *args): return\n'
                '        srv = http.server.HTTPServer(("127.0.0.1", 0), H)\n'
                '        ready.set()\n'
                '        self._await_server(ready)\n'
                '        srv.server_close()\n',
                encoding='utf-8',
            )
            res_http = run_marker_probe(http_dir)
            self.assertEqual(len(res_http), 1)
            self.assertFalse(res_http[0]['has_real_bd'])
            self.assertEqual(res_http[0]['weight'], run_ci.UNIT_MODULE_WEIGHT)
            self.assertEqual(res_http[0]['bd_classes'], 0)

    def test_r3c_source_encoding_latin1_and_decode_failure_prerequisite(self):
        """675-r3-R3c: PEP 263 latin-1 modules pass in native and portable modes; decode errors fail as named prerequisite."""
        with tempfile.TemporaryDirectory(prefix='native-ci-r3c-encoding-') as tmp:
            tmp_path = Path(tmp)
            bd = _write_executable(tmp_path / 'bin' / 'bd')
            _write_executable(tmp_path / 'bin' / 'dolt')

            # 1. Valid # coding: latin-1 module with literal byte 0xe9.
            enc_dir = tmp_path / 'encoding'
            enc_dir.mkdir()
            latin1_file = enc_dir / 'test_latin1.py'
            latin1_file.write_bytes(
                b'# coding: latin-1\n'
                b'import unittest\n'
                b'class Latin1Probe(unittest.TestCase):\n'
                b'    def test_latin1_literal(self):\n'
                b'        self.assertEqual("caf\xe9", "caf\\u00e9")\n'
            )

            # Native mode runs and passes cleanly (no UnicodeDecodeError crash).
            native_ok = _run_ci_subprocess(
                '--native', '--start-dir', str(enc_dir),
                env_overrides={'ORCHESTRA_BD_BIN': str(bd), 'GITHUB_ACTIONS': 'true'},
                clear_env=('ORCHESTRA_WEB_TEST_BROWSER',),
            )
            self.assertEqual(native_ok.returncode, 0, native_ok.stdout + '\n' + native_ok.stderr)
            self.assertIn('mode=native', native_ok.stdout)
            self.assertIn('tests=1 failures=0 errors=0 skipped=0 bd_skips=0', native_ok.stdout)
            self.assertIn('unlisted_skips=0', native_ok.stdout)
            self.assertNotIn('UnicodeDecodeError', native_ok.stderr)
            self.assertNotIn('::error::', native_ok.stdout)

            # Portable mode runs and passes cleanly.
            portable_ok = _run_ci_subprocess('--start-dir', str(enc_dir))
            self.assertEqual(portable_ok.returncode, 0, portable_ok.stdout + '\n' + portable_ok.stderr)
            self.assertIn('mode=portable tests=1 failures=0 errors=0 skipped=0 bd_skips=0', portable_ok.stdout)

            # --list-shards decodes cleanly and gives unit weight.
            shards_ok = _run_ci_subprocess('--list-shards', '--shards', '1', '--start-dir', str(enc_dir))
            self.assertEqual(shards_ok.returncode, 0, shards_ok.stdout + '\n' + shards_ok.stderr)
            self.assertIn('weight=1 first=test_latin1', shards_ok.stdout)

            # Latin-1 module that uses real-bd also decodes cleanly and gets real-bd weight.
            latin1_bd = tmp_path / 'test_latin1_bd.py'
            latin1_bd.write_bytes(
                b'# coding: latin-1\n'
                b'import os\n'
                b'LABEL = "caf\xe9"\n'
                b'BD = os.environ.get("ORCHESTRA_BD_BIN")\n'
            )
            self.assertTrue(run_ci.source_uses_real_bd(latin1_bd))

            # 2. Decode failures become named NativePrerequisiteError (never an uncaught UnicodeDecodeError crash).
            bad_cases = {
                'utf8_bad_byte': b'# coding: utf-8\nLABEL = "caf\xe9"\n',
                'missing_cookie_bad_byte': b'LABEL = "caf\xe9"\n',
                'unknown_codec': b'# coding: bogus-codec-xyz\nX = 1\n',
            }
            for label, payload in bad_cases.items():
                bad_path = tmp_path / f'bad_{label}.py'
                bad_path.write_bytes(payload)
                err_buf = io.StringIO()
                with contextlib.redirect_stderr(err_buf):
                    with self.assertRaises(run_ci.NativePrerequisiteError) as ctx:
                        run_ci.read_python_source(bad_path)
                self.assertIn('NATIVE PREREQUISITE FAILED: source encoding/decode error', str(ctx.exception))
                self.assertIn('NATIVE PREREQUISITE FAILED: source encoding/decode error', err_buf.getvalue())

            # Subprocess --native on an undecodable test module exits 1 with named prerequisite error (no crash).
            bad_dir = tmp_path / 'bad_enc_suite'
            bad_dir.mkdir()
            (bad_dir / 'test_corrupt.py').write_bytes(b'# coding: utf-8\nX = "caf\xe9"\n')
            bad_native = _run_ci_subprocess(
                '--native', '--shard=1', '--shards=1', '--start-dir', str(bad_dir),
                env_overrides={'ORCHESTRA_BD_BIN': str(bd), 'GITHUB_ACTIONS': 'true'},
                clear_env=('ORCHESTRA_WEB_TEST_BROWSER',),
            )
            self.assertEqual(bad_native.returncode, 1, bad_native.stdout + '\n' + bad_native.stderr)
            self.assertIn('NATIVE PREREQUISITE FAILED:', bad_native.stderr)
            self.assertIn('::error::NATIVE PREREQUISITE FAILED:', bad_native.stdout)
            self.assertNotIn('Traceback (most recent call last):', bad_native.stderr)

            # In-process native main() when a discovered module fails decoding -> exit 1 with named error (no crash).
            good_dir = tmp_path / 'good_for_decode_fault'
            good_dir.mkdir()
            (good_dir / 'test_ok_enc.py').write_text(
                'import unittest\nclass Ok(unittest.TestCase):\n    def test_ok(self): pass\n',
                encoding='utf-8',
            )
            stdout_buf = io.StringIO()
            stderr_buf = io.StringIO()
            with mock.patch.dict(os.environ, {'ORCHESTRA_BD_BIN': str(bd), 'GITHUB_ACTIONS': 'true'}, clear=False), \
                 mock.patch.object(
                     run_ci.tokenize, 'open',
                     side_effect=UnicodeDecodeError('utf-8', b'\xe9', 0, 1, 'invalid start byte'),
                 ), \
                 contextlib.redirect_stdout(stdout_buf), \
                 contextlib.redirect_stderr(stderr_buf):
                os.environ.pop('ORCHESTRA_WEB_TEST_BROWSER', None)
                rc = run_ci.main(['--native', '--shard=1', '--shards=1', f'--start-dir={good_dir}'])
            self.assertEqual(rc, 1, stdout_buf.getvalue() + '\n' + stderr_buf.getvalue())
            self.assertIn('NATIVE PREREQUISITE FAILED: source encoding/decode error', stderr_buf.getvalue())
            self.assertIn('::error::NATIVE PREREQUISITE FAILED: source encoding/decode error', stdout_buf.getvalue())

    def test_adding_method_in_existing_module_moves_no_group_and_colocated_empty_shard_fails(self):
        """675-R2 & 675-R3: checked-in REAL_BD_MODULES weights, 0-to-1 transition stability, co-located empty shard."""
        # Verify runner docstrings explicitly state the module-set-only guarantee.
        self.assertIn('only when the module set', run_ci.__doc__)
        self.assertIn('adding a test method inside an', run_ci.assign_shards.__doc__)

        # Repository-scale invariant: every group's weight depends solely on REAL_BD_MODULES
        # (never on discovered case counts or test methods).
        groups_before, _ = run_ci.discover_module_groups(TESTS_DIR, fail_on_load_error=True)
        for group in groups_before:
            expected_weight = run_ci.REAL_BD_MODULE_WEIGHT if group['has_real_bd'] else run_ci.UNIT_MODULE_WEIGHT
            self.assertEqual(
                group['weight'],
                expected_weight,
                f"group {group['name']} weight {group['weight']} must depend only on REAL_BD_MODULES",
            )

        # Codexrd's R3 zero-to-one transition pin:
        # Given an existing 0-method real-bd fixture class (even via alias) in a module, it already
        # gets real-bd weight (100), so adding its first test method (0->1) or removing it (1->0)
        # moves 0 groups. And a plain HTTP _await_server class stays unit weight (1) across 0->1.
        probe_weights = (
            'import json, sys\n'
            f'sys.path.insert(0, {str(ROOT)!r})\n'
            f'sys.path.insert(0, {str(TESTS_DIR)!r})\n'
            'import run_ci\n'
            'groups, _ = run_ci.discover_module_groups(sys.argv[1], fail_on_load_error=True)\n'
            'shards = run_ci.assign_shards(groups, int(sys.argv[2]))\n'
            'print(json.dumps([[[g["name"], g["weight"]] for g in s] for s in shards]))\n'
        )

        with tempfile.TemporaryDirectory(prefix='native-ci-r3-zero-to-one-') as tmp:
            suite_dir = Path(tmp) / 'stability'
            suite_dir.mkdir()
            for idx in range(8):
                (suite_dir / f'test_u{idx}.py').write_text(
                    f'import unittest\nclass U{idx}(unittest.TestCase):\n    def test_a(self): pass\n',
                    encoding='utf-8',
                )

            def layout_weights(target_dir, shard_count):
                proc = subprocess.run(
                    [sys.executable, '-B', '-X', 'utf8', '-c', probe_weights, str(target_dir), str(shard_count)],
                    cwd=str(ROOT), capture_output=True, text=True, encoding='utf-8', check=True, timeout=60,
                )
                return json.loads(proc.stdout)

            first = layout_weights(suite_dir, 3)
            target_name = first[-1][0][0]
            target_path = suite_dir / f'{target_name}.py'
            with target_path.open('a', encoding='utf-8') as handle:
                handle.write(
                    'class RulesHelpers(unittest.TestCase):\n'
                    '    pass\n'
                    'Fixture = RulesHelpers\n'
                    'class NativeFixture(Fixture):\n'
                    '    pass\n'
                )
            before = layout_weights(suite_dir, 3)
            before_flat = {name: (shard_i, w) for shard_i, sh in enumerate(before, 1) for name, w in sh}
            self.assertEqual(
                before_flat[target_name][1],
                run_ci.REAL_BD_MODULE_WEIGHT,
                'existing 0-method real-bd fixture class must already receive real-bd weight',
            )

            before_text = target_path.read_text(encoding='utf-8')
            with target_path.open('a', encoding='utf-8') as handle:
                handle.write('    def test_new(self): pass\n')
            after = layout_weights(suite_dir, 3)
            self.assertEqual(after, before, '0-to-1 method transition on real-bd fixture class must move 0 groups')

            # Removing that method (1->0 transition) also moves 0 groups.
            target_path.write_text(before_text, encoding='utf-8')
            self.assertEqual(
                layout_weights(suite_dir, 3),
                before,
                '1-to-0 method removal on real-bd fixture class must move 0 groups',
            )

            # Plain _await_server class stays UNIT weight (1) and moves 0 groups across 0->1.
            plain_name = next(name for name, w in before[2] if w == run_ci.UNIT_MODULE_WEIGHT)
            plain_path = suite_dir / f'{plain_name}.py'
            plain_orig = plain_path.read_text(encoding='utf-8')
            plain_path.write_text(
                plain_orig + 'class PlainHttp(unittest.TestCase):\n    def _await_server(self): pass\n',
                encoding='utf-8',
            )
            plain_before = layout_weights(suite_dir, 3)
            plain_flat = {name: (shard_i, w) for shard_i, sh in enumerate(plain_before, 1) for name, w in sh}
            self.assertEqual(plain_flat[plain_name][1], run_ci.UNIT_MODULE_WEIGHT)
            self.assertEqual(plain_before, before)
            plain_path.write_text(
                plain_path.read_text(encoding='utf-8') + '    def test_http_ping(self): pass\n',
                encoding='utf-8',
            )
            self.assertEqual(layout_weights(suite_dir, 3), before)
            plain_path.write_text(plain_orig, encoding='utf-8')

            # Adding test methods inside an existing unit module (shard 3) also moves 0 groups.
            unit_name = next(name for name, w in before[2] if w == run_ci.UNIT_MODULE_WEIGHT)
            unit_path = suite_dir / f'{unit_name}.py'
            unit_orig = unit_path.read_text(encoding='utf-8')
            unit_path.write_text(
                unit_orig + '    def test_added_one(self): pass\n    def test_added_two(self): pass\n',
                encoding='utf-8',
            )
            self.assertEqual(
                layout_weights(suite_dir, 3),
                before,
                'adding methods inside an existing unit module must move 0 groups',
            )
            unit_path.write_text(unit_orig, encoding='utf-8')

            # Subclassing a static real-bd base (e.g. RealStackTests) also keeps weight=100 across 0->1->2.
            subclass_dir = Path(tmp) / 'subclass_stability'
            subclass_dir.mkdir()
            for idx in range(6):
                (subclass_dir / f'test_u{idx}.py').write_text(
                    f'import unittest\nclass U{idx}(unittest.TestCase):\n    def test_a(self): pass\n',
                    encoding='utf-8',
                )
            for idx in range(4):
                (subclass_dir / f'test_bd{idx}.py').write_text(
                    f'import unittest\n'
                    f'class RealStackTests(unittest.TestCase): pass\n'
                    f'class Base{idx}(unittest.TestCase):\n'
                    f'    def test_unit(self): pass\n'
                    f'class Sub{idx}(RealStackTests):\n'
                    f'    pass\n',
                    encoding='utf-8',
                )
            sub_before = layout_weights(subclass_dir, 3)
            bd_target_name = next(name for name, w in sub_before[2] if w == run_ci.REAL_BD_MODULE_WEIGHT)
            bd_target = subclass_dir / f'{bd_target_name}.py'
            bd_orig = bd_target.read_text(encoding='utf-8')
            bd_target.write_text(bd_orig + '    def test_first_bd(self): pass\n', encoding='utf-8')
            self.assertEqual(
                layout_weights(subclass_dir, 3),
                sub_before,
                '0-to-1 method transition inside a real-bd subclass module must move 0 groups',
            )
            bd_target.write_text(
                bd_orig + '    def test_first_bd(self): pass\n    def test_second_bd(self): pass\n',
                encoding='utf-8',
            )
            self.assertEqual(
                layout_weights(subclass_dir, 3),
                sub_before,
                'adding methods inside an existing real-bd subclass module must move 0 groups',
            )
            bd_target.write_text(bd_orig, encoding='utf-8')

        # Cross-process hash-seed independence (PYTHONHASHSEED=13 vs 67).
        probe = (
            'import json, sys\n'
            f'sys.path.insert(0, {str(TESTS_DIR)!r})\n'
            'import run_ci\n'
            f'groups, _ = run_ci.discover_module_groups({str(TESTS_DIR)!r}, fail_on_load_error=True)\n'
            'shards = run_ci.assign_shards(groups, 8)\n'
            'print(json.dumps([[g["name"] for g in s] for s in shards]))\n'
        )
        layouts = []
        for seed in ('13', '67'):
            env = dict(os.environ, PYTHONUTF8='1', PYTHONHASHSEED=seed)
            proc = subprocess.run(
                [sys.executable, '-X', 'utf8', '-c', probe],
                cwd=str(ROOT), capture_output=True, text=True, encoding='utf-8', env=env, check=True, timeout=120,
            )
            layouts.append(json.loads(proc.stdout))
        self.assertEqual(layouts[0], layouts[1], 'shard assignment must be independent of PYTHONHASHSEED')

        # Co-located empty-shard edge case: 2 modules sharing a test ID form 1 cluster -> 2 shards must fail loudly.
        with tempfile.TemporaryDirectory(prefix='native-ci-coloc-empty-') as tmp:
            tmp_path = Path(tmp)
            bd = _write_executable(tmp_path / 'bin' / 'bd')
            _write_executable(tmp_path / 'bin' / 'dolt')
            tests_dir = tmp_path / 'suite'
            tests_dir.mkdir()
            (tests_dir / 'test_base.py').write_text(
                'import unittest\nclass Shared(unittest.TestCase):\n    def test_a(self): pass\n',
                encoding='utf-8',
            )
            (tests_dir / 'test_reexport.py').write_text(
                'from test_base import Shared\n',
                encoding='utf-8',
            )
            done = _run_ci_subprocess(
                '--native', '--shard=2', '--shards=2', f'--start-dir={tests_dir}',
                env_overrides={'ORCHESTRA_BD_BIN': str(bd), 'GITHUB_ACTIONS': 'true'},
            )
            self.assertNotEqual(done.returncode, 0, done.stdout + '\n' + done.stderr)
            self.assertIn('NATIVE PREREQUISITE FAILED: empty shard', done.stderr)
            self.assertIn('::error::NATIVE PREREQUISITE FAILED: empty shard', done.stdout)

    def test_ci_summary_always_starts_on_fresh_line_after_unterminated_output(self):
        """675-N1: a passing test writing '{}' with no trailing newline still yields '^CI summary:'."""
        with tempfile.TemporaryDirectory(prefix='native-ci-n1-newline-') as tmp:
            tmp_path = Path(tmp)
            bd = _write_executable(tmp_path / 'bin' / 'bd')
            _write_executable(tmp_path / 'bin' / 'dolt')
            tests_dir = tmp_path / 'suite'
            tests_dir.mkdir()
            (tests_dir / 'test_no_newline.py').write_text(
                'import sys, unittest\n'
                'class NoNewlineProbe(unittest.TestCase):\n'
                '    def test_writes_braces_without_newline(self):\n'
                '        sys.stdout.write("{}")\n'
                '        sys.stdout.flush()\n'
                '    def test_writes_second_braces_without_newline(self):\n'
                '        sys.stdout.write("{}")\n'
                '        sys.stdout.flush()\n',
                encoding='utf-8',
            )

            # Native mode with stub node on PATH.
            fake_bin = tmp_path / 'fake_node_bin'
            fake_bin.mkdir()
            if os.name == 'nt':
                (fake_bin / 'node.cmd').write_text('@echo off\r\necho v22.22.1\r\n', encoding='utf-8')
                sys_dir = os.path.join(os.environ.get('SystemRoot', r'C:\Windows'), 'System32')
                present_path = os.pathsep.join([str(fake_bin), sys_dir])
            else:
                _write_executable(
                    fake_bin / 'node',
                    b'#!/bin/sh\nif [ "$1" = "--version" ]; then echo v22.22.1; exit 0; fi\nexit 1\n',
                )
                present_path = str(fake_bin)

            native = _run_ci_subprocess(
                '--native', '--shard=1', '--shards=1', f'--start-dir={tests_dir}',
                env_overrides={'ORCHESTRA_BD_BIN': str(bd), 'PATH': present_path},
            )
            self.assertEqual(native.returncode, 0, native.stdout + '\n' + native.stderr)
            self.assertNotIn('{}CI summary:', native.stdout)
            self.assertRegex(native.stdout, re.compile(r'^CI summary: ', re.MULTILINE))
            native_lines = [line for line in native.stdout.splitlines() if line.startswith('CI summary: ')]
            self.assertEqual(len(native_lines), 1, native.stdout)
            self.assertIn('elapsed=', native_lines[0])
            self.assertIn('node=v22.22.1', native_lines[0])

            # Portable mode too.
            portable = _run_ci_subprocess(f'--start-dir={tests_dir}')
            self.assertEqual(portable.returncode, 0, portable.stdout + '\n' + portable.stderr)
            self.assertNotIn('{}CI summary:', portable.stdout)
            self.assertRegex(portable.stdout, re.compile(r'^CI summary: ', re.MULTILINE))
            portable_lines = [line for line in portable.stdout.splitlines() if line.startswith('CI summary: ')]
            self.assertEqual(len(portable_lines), 1, portable.stdout)


if __name__ == '__main__':
    unittest.main()
