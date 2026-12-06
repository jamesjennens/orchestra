"""The rollback rehearsal of kittrial-5bb.607, automated against b1f2356c itself.

The new kit issues a rooms-only credential and saves. Then b1f2356c's own code, run in a subprocess on
the same state file, is asked for it: its one credential lookup finds nothing (401), and a GET of the
project's tasks through its own HTTP server is 401 too. b1f2356c then saves (a session sign-in), and keeps
the fenced collections it does not know. The new kit loads that file again: the credential is there, but
suspended, because another kit wrote the file (condition 2). After the operator confirms it, it works
again for rooms only.

b1f2356c is the last kit without the fence. The test is skipped where that commit is not in the
repository (a shallow clone); the CI that gates .607 fetches it.
"""
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path

KIT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(KIT))
sys.path.insert(0, str(KIT / 'tests'))

import admin
import http_auth
from http_auth import Service, Store
import test_fenced_credentials_607 as fenced

OLDER = 'b1f2356cdc53a0283b083577ed3113b56e64d568'

PROBE = r'''
import json, sys, threading, http.client
sys.path.insert(0, sys.argv[1])
from http_auth import Store, Service, HttpError
import http_service
state, token, project, user, password = sys.argv[2:7]
store = Store(state)
service = Service(store, public_url='https://office.example.invalid')
answer = {}
try:
    service.authenticate(token)
    answer['authenticate'] = 200
except HttpError as error:
    answer['authenticate'] = error.status
backend = http_service.InProcessBackend(service)
httpd = http_service.create_server(service, backend, host='127.0.0.1', port=0)
thread = threading.Thread(target=httpd.serve_forever, daemon=True)
thread.start()
try:
    client = http.client.HTTPConnection('127.0.0.1', httpd.server_address[1], timeout=15)
    client.request('GET', '/v1/projects/%s/tasks' % project, headers={'Authorization': 'Bearer ' + token})
    answer['tasks'] = client.getresponse().status
    client.close()
finally:
    httpd.shutdown()
    httpd.server_close()
service.login(user, password)               # the older kit writes the file
answer['kept'] = sorted(key for key in json.load(open(state)) if key.startswith('fenced_'))
print(json.dumps(answer))
'''


def older_kit_present():
    try:
        return subprocess.run(['git', '-C', str(KIT), 'cat-file', '-e', OLDER + '^{commit}'],
                              capture_output=True, timeout=60).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


@unittest.skipUnless(older_kit_present(), 'b1f2356c is not in this repository (a shallow clone)')
class RollbackRehearsal(fenced.FencedCase):
    def setUp(self):
        super().setUp()
        self.older = Path(tempfile.mkdtemp(prefix='older-kit-'))
        self.addCleanup(shutil.rmtree, self.older, ignore_errors=True)
        archive = self.older / 'kit.tar'
        with open(archive, 'wb') as handle:
            subprocess.run(['git', '-C', str(KIT), 'archive', '--format=tar', OLDER], stdout=handle, check=True,
                           timeout=300)
        with tarfile.open(archive) as bundle:
            bundle.extractall(self.older / 'kit', filter='data') if hasattr(tarfile, 'data_filter') \
                else bundle.extractall(self.older / 'kit')
        archive.unlink()

    def run_older(self):
        self.service.store.save()
        environment = dict(os.environ, HOME=str(self.older), TMPDIR=str(self.older))
        done = subprocess.run([sys.executable, '-I', '-c', PROBE, str(self.older / 'kit'), str(self.service.store.path),
                               self.rooms, self.project, fenced.ADMIN_NAME, fenced.ADMIN_PASSWORD],
                              capture_output=True, text=True, timeout=600, env=environment, cwd=str(self.older))
        self.assertEqual(0, done.returncode, done.stderr[-3000:])
        return json.loads(done.stdout.strip().splitlines()[-1])

    def test_the_older_kit_answers_401_keeps_the_fence_and_the_new_kit_suspends_it_until_confirmed(self):
        answer = self.run_older()
        self.assertEqual(401, answer['authenticate'])
        self.assertEqual(401, answer['tasks'])
        self.assertEqual(['fenced_credential_tokens', 'fenced_credentials'], answer['kept'])
        store = Store(self.service.store.path)
        self.assertTrue(store.state['credentials'][self.rooms_id].get('suspended'))
        admin.fenced_credentials(self.service.store.path, 'confirm')
        store = Store(self.service.store.path)
        service = Service(store, public_url='https://office.example.invalid')
        principal = service.authenticate(self.rooms)
        self.assertEqual(['rooms'], list(principal.scopes))



class RehearsalScript(unittest.TestCase):
    """Condition 5: the script the program manager runs on koopa, run here in a scratch folder."""

    def test_a_folder_that_is_not_empty_is_refused(self):
        scratch = Path(tempfile.mkdtemp(prefix='rehearsal-'))
        self.addCleanup(shutil.rmtree, scratch, ignore_errors=True)
        (scratch / 'something').write_text('x', encoding='utf-8')
        done = subprocess.run([sys.executable, str(KIT / 'tools' / 'fenced_rollback_rehearsal.py'),
                               '--scratch', str(scratch)], capture_output=True, text=True, timeout=120)
        self.assertNotEqual(0, done.returncode)
        self.assertIn('is not empty', done.stderr)
        self.assertEqual(['something'], [p.name for p in scratch.iterdir()])

    def refused(self, *arguments):
        done = subprocess.run([sys.executable, str(KIT / 'tools' / 'fenced_rollback_rehearsal.py')] + list(arguments),
                              capture_output=True, text=True, timeout=300)
        self.assertNotEqual(0, done.returncode)
        self.assertIn('nothing was changed', done.stderr)
        return done.stderr

    def test_the_trust_rules_refuse_before_anything_is_made(self):
        # kittrial-5bb.607 r2, item 5 (codexrev's SHOULD): an absolute folder, no symlink on its way, outside the
        # checkout, new or empty; --older a full commit id git knows, never a ref or an option.
        parent = Path(tempfile.mkdtemp(prefix='rehearsal-'))
        self.addCleanup(shutil.rmtree, parent, ignore_errors=True)
        self.assertIn('absolute', self.refused('--scratch', 'relative/run'))
        (parent / 'real').mkdir()
        (parent / 'link').symlink_to(parent / 'real')
        self.assertIn('symlink', self.refused('--scratch', str(parent / 'link' / 'run')))
        self.assertIn('outside', self.refused('--scratch', str(KIT / 'rehearsal-run')))
        self.assertFalse((KIT / 'rehearsal-run').exists())
        for older in ('HEAD', '--help', 'b1f2356c', '0' * 40):
            with self.subTest(older=older):
                self.assertIn('--older', self.refused('--scratch', str(parent / 'run'), '--older=' + older))
        self.assertFalse((parent / 'run').exists())

    @unittest.skipUnless(older_kit_present(), 'b1f2356c is not in this repository (a shallow clone)')
    def test_the_script_passes_and_touches_nothing_outside_its_folder(self):
        parent = Path(tempfile.mkdtemp(prefix='rehearsal-'))
        self.addCleanup(shutil.rmtree, parent, ignore_errors=True)
        source = parent / 'source'                      # a separate folder beside it, listed as the kit is
        source.mkdir()
        (source / 'kept.txt').write_text('kept', encoding='utf-8')
        before = (checkout_listing(), listing(source), sorted(p.name for p in parent.iterdir()))
        done = subprocess.run([sys.executable, '-B', str(KIT / 'tools' / 'fenced_rollback_rehearsal.py'),
                               '--scratch', str(parent / 'run')], capture_output=True, text=True, timeout=1800)
        self.assertEqual(0, done.returncode, done.stdout[-3000:] + done.stderr[-3000:])
        self.assertIn('REHEARSAL PASSED', done.stdout)
        self.assertEqual(before, (checkout_listing(), listing(source), sorted(p.name for p in parent.iterdir() if p.name != 'run')))
        self.assertEqual([], [p for p in (parent / 'run' / 'jobs').iterdir()])     # every job file deleted
        # No secret on a command line: a step's argv is the interpreter, the code, the kit and the job file.
        script = (KIT / 'tools' / 'fenced_rollback_rehearsal.py').read_text(encoding='utf-8')
        self.assertIn("[sys.executable, '-I', '-B', '-c', code, str(kit), str(path)]", script)


class NoTouchListingTests(unittest.TestCase):
    """r4 (zcrev S2): the no-touch check sees ignored paths too, the test scratch root aside."""

    def test_ignored_paths_are_listed_and_the_scratch_root_is_not(self):
        scratch = Path(os.environ.get('ORCHESTRA_TEST_TMP', str(KIT / '.runtime' / 'test-tmp')))
        made = [KIT / '.runtime' / 'rehearsal-607-probe' / 'x.json', KIT / '__pycache__' / 'rehearsal_607_probe.pyc',
                scratch / 'rehearsal-607-probe' / 'y.json']
        for path in made:                       # cleanups run last-first: the file, then its folder if this made it
            if not path.parent.exists():
                path.parent.mkdir(parents=True)
                self.addCleanup(path.parent.rmdir)
            path.write_bytes(b'x')
            self.addCleanup(path.unlink)
        names = {row[0] for row in checkout_listing()}
        self.assertIn('.runtime/rehearsal-607-probe/x.json', names)
        self.assertIn('__pycache__/rehearsal_607_probe.pyc', names)
        self.assertFalse([name for name in names if 'rehearsal-607-probe/y.json' in name])


def checkout_listing():
    """Every file of the checkout, listed as :func:`listing` does: tracked, untracked, AND ignored (.runtime,
    __pycache__, *.private.json; r4, zcrev S2), so a rehearsal that wrote into an ignored path is seen. The one
    exception is the test scratch root (ORCHESTRA_TEST_TMP, by default .runtime/test-tmp), where other test
    processes of this suite make their temporary folders."""
    def git_files(*args):
        return subprocess.run(['git', '-C', str(KIT), 'ls-files', '-z'] + list(args), capture_output=True,
                              check=True, timeout=120).stdout.split(b'\0')
    tracked = git_files('--cached', '--others', '--exclude-standard') + \
        git_files('--others', '--ignored', '--exclude-standard')
    scratch = Path(os.environ.get('ORCHESTRA_TEST_TMP', str(KIT / '.runtime' / 'test-tmp'))).resolve()

    def in_scratch(name):
        try:
            (KIT / name).resolve().relative_to(scratch)
            return True
        except ValueError:
            return False
    import hashlib
    rows = []
    for name in sorted({n.decode() for n in tracked if n} - {''}):
        if in_scratch(name):
            continue
        path = KIT / name
        if not path.is_file() or path.is_symlink():
            rows.append((name, None, None, None))
            continue
        info = path.stat()
        rows.append((name, info.st_size, info.st_mtime_ns, hashlib.sha256(path.read_bytes()).hexdigest()))
    return rows


def listing(root):
    """(path, size, mtime_ns, sha256) of every file under ``root``, .git and __pycache__ aside: the rehearsal runs
    with -B, and other test processes sharing the checkout (a parallel suite lane) write bytecode there."""
    import hashlib
    rows = []
    for folder, names, files in os.walk(str(root)):
        names[:] = sorted(n for n in names if n not in ('.git', '__pycache__'))
        for name in sorted(files):
            path = os.path.join(folder, name)
            info = os.lstat(path)
            digest = None
            if os.path.isfile(path):
                with open(path, 'rb') as handle:
                    digest = hashlib.sha256(handle.read()).hexdigest()
            rows.append((os.path.relpath(path, str(root)), info.st_size, info.st_mtime_ns, digest))
    return rows


if __name__ == '__main__':
    unittest.main()
