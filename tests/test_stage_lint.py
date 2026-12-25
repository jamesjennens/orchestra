"""tools/stage_lint.py: the staging lint (kittrial-5bb.749).

Every fixture is built under $TMPDIR from a tiny repository made here with a fixed author and date; no real bundle,
state, actor or key file is opened. The tool is loaded by path (the tests/test_stack_trial.py pattern); when the file
is missing the loader gives None, and every test asserts it first, so on an older commit these tests FAIL rather than
ERROR. Assertion messages name the property they pin (P1-P32 of the plan's section 8 and the build brief), and the
mutant runner (tests/stage_lint_mutants.py) requires each mutant to fail on the assertion naming its property.
"""
import hashlib
import importlib.util
import io
import json
import os
import shutil
import stat
import struct
import subprocess
import sys
import tempfile
import threading
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

KIT = Path(__file__).resolve().parents[1]
TOOL_PATH = KIT / 'tools' / 'stage_lint.py'


def _tool():
    if not TOOL_PATH.is_file():
        return None
    spec = importlib.util.spec_from_file_location('stage_lint', TOOL_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


TOOL = _tool()
NOT_REGULAR = 'not a regular file'
UNDEFINED = '**Undefined term rule:** if a term is unclear to you, write it as a QUESTION. Never guess.'
FIXTURE_ENV = dict(GIT_AUTHOR_NAME='fixture', GIT_AUTHOR_EMAIL='fixture@localhost',
                   GIT_COMMITTER_NAME='fixture', GIT_COMMITTER_EMAIL='fixture@localhost',
                   GIT_AUTHOR_DATE='@1700000000 +0000', GIT_COMMITTER_DATE='@1700000000 +0000',
                   GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL=os.devnull, GIT_TERMINAL_PROMPT='0')
EMPTY_PACK = b'PACK' + struct.pack('>II', 2, 0)
EMPTY_PACK += hashlib.sha1(EMPTY_PACK).digest()
REAL_OPEN = os.open
#: W-01: every lint run opens FOLDER and walks it through POSIX directory descriptors (O_DIRECTORY, O_NOFOLLOW,
#: O_NONBLOCK and dir_fd). Where they are missing (Windows) the tool refuses with exit 2, so the stage tests skip.
POSIX_ONLY_NAMES = ('O_DIRECTORY', 'O_NOFOLLOW', 'O_NONBLOCK')
POSIX_FDS = (all(hasattr(os, name) for name in POSIX_ONLY_NAMES) and os.open in os.supports_dir_fd
             and os.stat in os.supports_dir_fd)
NO_POSIX_FDS = ('the lint needs POSIX directory descriptors (os.O_DIRECTORY, os.O_NOFOLLOW, os.O_NONBLOCK and '
                'dir_fd), and this system lacks them (Windows)')


def git(repo, *args, data=None):
    env = {k: v for k, v in os.environ.items() if not k.startswith('GIT_')}
    env.update(FIXTURE_ENV)
    done = subprocess.run(['git', '-C', str(repo), *args], input=data, capture_output=True, env=env, check=False)
    if done.returncode:
        raise RuntimeError('fixture git %s failed: %s' % (' '.join(args), done.stderr.decode('utf-8', 'replace')))
    return done.stdout


def sha256(data):
    return hashlib.sha256(data).hexdigest()


class Fixture:
    """One small repository and its bundles, built once per module under $TMPDIR.

    A-B-C-D on feat (base B, head D, so 2 commits on base); branch base at B and mid at C. lone is an unrelated root
    commit L. two is a merge of D and L, so a bundle of two ^feat ^lone has two prerequisites (D and L).
    """

    def __init__(self, root):
        self.root = Path(root)
        repo = self.repo = self.root / 'repo'
        repo.mkdir()
        git(repo, 'init', '-q')
        for name, text in (('a.txt', 'a'), ('b.txt', 'b'), ('c.txt', 'c'), ('d.txt', 'the blob only D has')):
            (repo / name).write_text(text + '\n')
            git(repo, 'add', name)
            git(repo, 'commit', '-q', '-m', name)
            if name == 'b.txt':
                git(repo, 'branch', 'base')
            if name == 'c.txt':
                git(repo, 'branch', 'mid')
        git(repo, 'branch', '-M', 'feat')
        self.A = git(repo, 'rev-parse', 'feat~3').decode().strip()
        self.B = git(repo, 'rev-parse', 'base').decode().strip()
        self.C = git(repo, 'rev-parse', 'mid').decode().strip()
        self.D = git(repo, 'rev-parse', 'feat').decode().strip()
        git(repo, 'checkout', '-q', '--orphan', 'lone')
        git(repo, 'rm', '-q', '-r', '--cached', '.')
        for name in ('a.txt', 'b.txt', 'c.txt', 'd.txt'):
            (repo / name).unlink()
        (repo / 'lone.txt').write_text('the blob only L has\n')
        git(repo, 'add', 'lone.txt')
        git(repo, 'commit', '-q', '-m', 'lone')
        self.L = git(repo, 'rev-parse', 'lone').decode().strip()
        git(repo, 'checkout', '-q', '-b', 'two', 'feat')
        git(repo, 'merge', '-q', '--allow-unrelated-histories', '-m', 'two', 'lone')
        self.M = git(repo, 'rev-parse', 'two').decode().strip()
        git(repo, 'checkout', '-q', 'feat')
        self.bundles = {}
        self.make('full_D', 'feat')
        self.make('full_B', 'base')
        self.make('full_L', 'lone')
        self.make('thin_C', 'mid', '^base')           # prerequisite B, head mid C
        self.make('thin_DC', 'feat', '^mid')          # prerequisite C, head feat D
        self.make('thin_DB', 'feat', '^base')         # prerequisite B, head feat D
        two = self.make('two', 'two', '^feat', '^lone')  # prerequisites D and L
        self.bundles['two'] = self.reorder_prerequisites(two, [self.D, self.L])
        self.bundles['miss_D'] = self.missing_blob('feat', 'd.txt')
        self.bundles['miss_L'] = self.missing_blob('lone', 'lone.txt')
        self.bundles['p8'] = ('# v2 git bundle\n-%s c\n%s refs/heads/old\n\n' % (self.C, self.B)).encode() + EMPTY_PACK
        self.bundles['zero'] = b'# v2 git bundle\n\n' + EMPTY_PACK

    def make(self, name, *revs):
        path = self.root / (name + '.bundle')
        git(self.repo, 'bundle', 'create', '-q', str(path), *revs)
        self.bundles[name] = path.read_bytes()
        return self.bundles[name]

    def reorder_prerequisites(self, data, order):
        header, _, pack = data.partition(b'\n\n')
        lines = header.split(b'\n')
        prerequisites = {line[1:41].decode(): line for line in lines if line.startswith(b'-')}
        assert sorted(prerequisites) == sorted(order), (prerequisites, order)
        rest = [line for line in lines[1:] if not line.startswith(b'-')]
        return b'\n'.join([lines[0]] + [prerequisites[sha] for sha in order] + rest) + b'\n\n' + pack

    def missing_blob(self, branch, path):
        """A full bundle of ``branch`` whose pack lacks the blob of ``path``: unbundle takes it, fsck does not."""
        head = git(self.repo, 'rev-parse', branch).decode().strip()
        blob = git(self.repo, 'rev-parse', '%s:%s' % (branch, path)).decode().strip()
        objects = [line.split()[0] for line in git(self.repo, 'rev-list', '--objects', branch).decode().splitlines()]
        listing = ''.join(sha + '\n' for sha in objects if sha != blob).encode()
        pack = git(self.repo, 'pack-objects', '--stdout', data=listing)
        return ('# v2 git bundle\n%s refs/heads/%s\n\n' % (head, branch)).encode() + pack

    def with_header(self, name, header):
        """The pack of bundle ``name`` behind a hand-written header (text, without the blank line)."""
        return header.encode() + b'\n\n' + self.bundles[name].partition(b'\n\n')[2]


FIX = None
FIX_ROOT = None


def fixture():
    global FIX, FIX_ROOT
    if FIX is None:
        FIX_ROOT = tempfile.mkdtemp(prefix='k749-fixture-')
        FIX = Fixture(FIX_ROOT)
    return FIX


def tearDownModule():
    if FIX_ROOT is not None:
        shutil.rmtree(FIX_ROOT, ignore_errors=True)


def default_fields(fix):
    return [('task', 'kittrial-5bb.1'), ('kind', 'build'), ('base-sha', fix.B), ('base-bundle', 'main.bundle'),
            ('head-sha', fix.D), ('head-bundle', 'main.bundle'), ('branch', 'feat'), ('commits-on-base', '2'),
            ('builder-vendor', 'claude'), ('security', 'no'), ('needs-loopback', 'no'),
            ('runs-from', 'user=fixture; cwd=its own task folder; readable=yes'),
            ('binding-inputs', 'NOTES.md'), ('property', 'P1: the fixture property holds; mutant: M1')]


def set_field(fields, key, value):
    """Replace every ``key`` line by one line (value None removes them); appended when absent."""
    out, done = [], False
    for k, v in fields:
        if k == key:
            if not done and value is not None:
                out.append((k, value))
            done = True
        else:
            out.append((k, v))
    if not done and value is not None:
        out.append((key, value))
    return out


def brief_text(fields, undefined=UNDEFINED, extra='', fence='```'):
    block = ''.join(('%s: %s\n' % (key, value)) if value is not None else key + '\n' for key, value in fields)
    head = '# Build: kittrial-5bb.1, a fixture. Builder: fixture (Claude).\n\nFrom the Kittrial coordinator.\n\n'
    if undefined is not None:
        head += undefined + '\n\n'
    return head + '## The block\n\n' + fence + 'brief-v2\n' + block + fence + '\n' + extra


@unittest.skipUnless(POSIX_FDS, NO_POSIX_FDS)
class StageCase(unittest.TestCase):
    """A clean stage per test: in/ with TASK-k1.md, NOTES.md, sub/data.txt, main.bundle (A-D, feat at D) and
    SHA256SUMS."""

    def setUp(self):
        self.assertIsNotNone(TOOL, 'tools/stage_lint.py missing')
        self.fix = fixture()
        self.tmp = Path(tempfile.mkdtemp(prefix='k749-t-'))
        self.addCleanup(self.cleanup)
        self.stage = self.tmp / 'in'
        self.stage.mkdir()
        self.fields = default_fields(self.fix)
        self.put('main.bundle', self.fix.bundles['full_D'])
        self.put('NOTES.md', b'notes the brief cites\n')
        self.put('sub/data.txt', b'a file in a subfolder\n')
        self.write_brief()
        self.write_sums()

    def cleanup(self):
        for path in self.tmp.rglob('*'):
            try:
                if path.is_dir() and not path.is_symlink():
                    path.chmod(0o700)
            except OSError:
                pass
        shutil.rmtree(self.tmp, ignore_errors=True)

    def put(self, rel, data):
        path = self.stage / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data if isinstance(data, bytes) else data.encode())
        return path

    def write_brief(self, fields=None, name='TASK-k1.md', **kwargs):
        if fields is not None:
            self.fields = fields
        self.put(name, brief_text(self.fields, **kwargs))

    def regular_files(self):
        found = []
        for path in sorted(self.stage.rglob('*')):
            rel = path.relative_to(self.stage).as_posix()
            if path.is_file() and not path.is_symlink() and rel not in ('SHA256SUMS', 'SHA256SUMS.stage'):
                found.append(rel)
        return found

    def write_sums(self, name='SHA256SUMS', mode=' ', prefix='', skip=(), extra=(), final_newline=True):
        lines = []
        for rel in self.regular_files():
            if rel not in skip:
                lines.append('%s %s%s%s' % (sha256((self.stage / rel).read_bytes()), mode, prefix, rel))
        lines.extend(extra)
        for old in ('SHA256SUMS', 'SHA256SUMS.stage'):
            if (self.stage / old).exists() and old != name:
                (self.stage / old).unlink()
        text = '\n'.join(lines) + ('\n' if final_newline else '')
        (self.stage / name).write_text(text, encoding='utf-8', errors='surrogateescape')

    def refresh(self, **kwargs):
        """Rewrite the brief from self.fields and the sums file over what is now in the stage."""
        self.write_brief(**kwargs)
        self.write_sums()

    def lint(self, *extra, folder=None):
        self.assertIsNotNone(TOOL, 'tools/stage_lint.py missing')
        out, err = io.StringIO(), io.StringIO()
        try:
            with redirect_stdout(out), redirect_stderr(err):
                code = TOOL.main(['--json', str(folder or self.stage), *extra])
        except SystemExit as exit_:
            code = exit_.code
        except Exception as error:                      # noqa: BLE001 - a traceback is a test failure, not an error
            self.fail('the lint raised %r: a traceback, not a finding' % (error,))
        text = out.getvalue()
        report = None
        if code in (0, 1):
            try:
                report = json.loads(text)
            except ValueError:
                self.fail('exit %r without a JSON report: %r %r' % (code, text, err.getvalue()))
        return code, report, err.getvalue()

    @staticmethod
    def findings(report):
        return [(f['rule'], f['path'], f['reason']) for f in (report or {}).get('findings', [])]

    def assert_clean(self, *extra, msg='the stage should pass'):
        code, report, err = self.lint(*extra)
        self.assertEqual((code, self.findings(report)), (0, []), '%s: %s' % (msg, err))
        return report

    def assert_refused(self, rule, path, reason, *extra, msg='', only=False):
        """Exit 1 with a finding of ``rule`` on ``path`` whose reason holds ``reason``; ``only``: no other finding."""
        code, report, err = self.lint(*extra)
        found = self.findings(report)
        hits = [f for f in found if f[0] == rule and (path is None or f[1] == path) and reason in f[2]]
        self.assertTrue(hits, '%s: no %s finding on %r holding %r; findings: %r %s' % (msg, rule, path, reason, found, err))
        self.assertEqual(code, 1, '%s: exit %r' % (msg, code))
        if only:
            self.assertEqual(len(found), 1, '%s: one finding expected: %r' % (msg, found))
        return found

    @staticmethod
    def run_with_timeout(function, seconds=20, label='call'):
        """Run ``function()`` with a wall-clock timeout (the tests/test_attest_delivery_host.py:337-351 pattern): a
        mutant that blocks fails this by assertion instead of hanging the module."""
        box = {}

        def target():
            try:
                box['value'] = function()
            except BaseException as error:              # noqa: BLE001 - ferried to the caller
                box['error'] = error

        worker = threading.Thread(target=target, daemon=True)
        worker.start()
        worker.join(seconds)
        if worker.is_alive():
            raise AssertionError('%s did not return within %s s (blocked)' % (label, seconds))
        if 'error' in box:
            raise box['error']
        return box.get('value')


class OpenSpy:
    """Records the (st_dev, st_ino) of everything os.open opens, and can run a hook before a chosen open."""

    def __init__(self, before=None):
        self.opened = set()
        self.before = before

    def __call__(self, path, flags, mode=0o777, *, dir_fd=None):
        if self.before is not None:
            self.before(path, flags, dir_fd)
        fd = REAL_OPEN(path, flags, mode, dir_fd=dir_fd)
        try:
            info = os.fstat(fd)
            self.opened.add((info.st_dev, info.st_ino))
        except OSError:
            pass
        return fd


def identity(path):
    info = os.stat(path, follow_symlinks=False)
    return info.st_dev, info.st_ino


class SkeletonTests(StageCase):
    """S1: usage, exit codes and the clean stage."""

    def test_usage_gives_2(self):
        for argv in ([], ['--bogus', str(self.stage)], [str(self.stage), 'extra']):
            with self.subTest(argv=argv):
                err = io.StringIO()
                try:
                    with redirect_stdout(io.StringIO()), redirect_stderr(err):
                        code = TOOL.main(argv)
                except SystemExit as exit_:
                    code = exit_.code
                self.assertEqual(code, 2, 'P12: usage is exit 2: %r' % err.getvalue())

    def test_a_clean_minimal_folder_gives_0(self):
        report = self.assert_clean()
        self.assertEqual(report['exit'], 0)
        self.assertEqual(report['brief'], 'TASK-k1.md')

    def test_an_unopenable_folder_gives_2(self):
        link = self.tmp / 'link-to-in'
        link.symlink_to(self.stage, target_is_directory=True)
        for folder in (self.tmp / 'absent', self.stage / 'NOTES.md', link):
            with self.subTest(folder=folder.name):
                code, report, err = self.lint(folder=folder)
                self.assertEqual(code, 2, 'P12: an unopenable FOLDER is exit 2: %r' % err)
                self.assertNotIn('Traceback', err)

    def test_the_text_output_names_each_finding_and_the_result(self):
        self.put('stray.txt', b'unlisted\n')
        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(io.StringIO()):
            code = TOOL.main([str(self.stage)])
        self.assertEqual(code, 1)
        self.assertIn('L1 stray.txt: not listed in the sums file', out.getvalue())
        self.assertIn('REFUSED', out.getvalue())


class SumsTests(StageCase):
    """S1: the sums sweep and the sums-file sweep (P1, P2, P17)."""

    def test_p01_every_listed_file_changed_by_one_byte_is_refused(self):
        for rel in self.regular_files():
            with self.subTest(file=rel):
                path = self.stage / rel
                original = path.read_bytes()
                path.write_bytes(original[:-1] + bytes([original[-1] ^ 1]))
                try:
                    self.assert_refused('L1', rel, 'digest does not match', msg='P1: every listed digest is checked')
                finally:
                    path.write_bytes(original)
        self.assert_clean()

    def test_p02_every_file_dropped_from_the_list_is_refused(self):
        for rel in self.regular_files():
            with self.subTest(file=rel):
                self.write_sums(skip=(rel,))
                self.assert_refused('L1', rel, 'not listed in the sums file', msg='P2: an unlisted file is refused')
        self.write_sums()
        self.put('extra.txt', b'not in the list\n')
        self.assert_refused('L1', 'extra.txt', 'not listed in the sums file', msg='P2: an unlisted file is refused')

    def test_a_listed_file_that_is_absent_is_refused(self):
        self.write_sums(extra=('%s  gone.txt' % ('0' * 64),))
        self.assert_refused('L1', 'gone.txt', 'not in the folder', only=True)

    def test_symlinks_to_a_file_and_to_a_folder_are_refused_and_never_read(self):
        outside = self.tmp / 'outside'
        outside.mkdir()
        (outside / 'secret.txt').write_bytes(b'outside the stage\n')
        for name, target, is_dir in (('link.txt', outside / 'secret.txt', False), ('linkdir', outside, True)):
            with self.subTest(link=name):
                link = self.stage / name
                link.symlink_to(target, target_is_directory=is_dir)
                spy = OpenSpy()
                with patch.object(os, 'open', spy):
                    found = self.assert_refused('L1', name, NOT_REGULAR, msg='P3: a symlink is not a regular file')
                self.assertNotIn(identity(outside / 'secret.txt'), spy.opened, 'P15: the link target was opened')
                self.assertNotIn(identity(outside), spy.opened, 'P15: the linked folder was opened')
                self.assertNotIn(sha256(b'outside the stage\n'), json.dumps(found))
                link.unlink()

    def test_p17_either_sums_name_alone_passes(self):
        for name in ('SHA256SUMS', 'SHA256SUMS.stage'):
            with self.subTest(name=name):
                self.write_sums(name=name)
                self.assert_clean(msg='P17: %s alone is a sums file' % name)

    def test_p17_both_sums_files_together_are_refused(self):
        self.write_sums(name='SHA256SUMS')
        shutil.copy(str(self.stage / 'SHA256SUMS'), str(self.stage / 'SHA256SUMS.stage'))
        self.assert_refused('L1', '.', 'two sums files', msg='P17: exactly one sums file')

    def test_p17_no_sums_file_is_refused(self):
        (self.stage / 'SHA256SUMS').unlink()
        self.assert_refused('L1', '.', 'no sums file', msg='P17: exactly one sums file')

    def test_p17_text_and_binary_lines_and_a_dot_slash_prefix_pass(self):
        for mode, prefix in ((' ', ''), ('*', ''), (' ', './'), ('*', './')):
            with self.subTest(mode=mode, prefix=prefix):
                self.write_sums(mode=mode, prefix=prefix)
                self.assert_clean(msg='P17: mode %r with prefix %r is accepted' % (mode, prefix))
        self.write_sums(final_newline=False)
        self.assert_clean(msg='a last line with no newline is accepted')

    def test_p17_two_dot_slash_prefixes_are_refused(self):
        self.write_sums(prefix='././')
        self.assert_refused('L1', None, 'segment', msg='P17: at most one leading ./')

    def test_an_escaped_or_malformed_sums_line_is_refused(self):
        for line, reason in (('\\%s  NOTES.md' % sha256(b'x'), 'escaped'),
                             ('%s NOTES.md' % sha256(b'x'), 'malformed'),
                             ('xyz  NOTES.md', 'malformed')):
            with self.subTest(line=line):
                self.write_sums(extra=(line,))
                self.assert_refused('L1', None, reason)


class ContainmentTests(StageCase):
    """S1: every path from the sums file stays inside the folder (P15)."""

    def test_p15_the_containment_sweep(self):
        beside = self.tmp / 'beside.txt'
        beside.write_bytes(b'beside the stage, never to be read\n')
        digest = sha256(beside.read_bytes())
        cases = (('../beside.txt', 'leaves the folder'), ('sub/../../beside.txt', 'leaves the folder'),
                 (str(beside), 'absolute'), ('C:beside.txt', 'drive letter'), ('sub\\data.txt', 'backslash'),
                 ('sub\x00data.txt', 'NUL'), ('sub//data.txt', 'empty segment'), ('sub/./data.txt', '. segment'))
        for path, reason in cases:
            with self.subTest(path=path):
                self.write_sums(extra=('%s  %s' % (digest, path),))
                spy = OpenSpy()
                with patch.object(os, 'open', spy):
                    found = self.assert_refused('L1', None, reason, only=True,
                                                msg='P15: paths stay inside the folder (%r)' % path)
                self.assertNotIn(identity(beside), spy.opened, 'P15: the file beside the stage was opened')
                self.assertNotIn(digest, json.dumps(found), 'P15: the digest of the file beside the stage appeared')

    def test_p15_a_duplicate_line_is_refused_whatever_its_spelling(self):
        digest = sha256((self.stage / 'NOTES.md').read_bytes())
        for spelling in ('NOTES.md', './NOTES.md'):
            with self.subTest(spelling=spelling):
                self.write_sums(extra=('%s  %s' % (digest, spelling),))
                self.assert_refused('L1', 'NOTES.md', 'listed twice', only=True, msg='P15: no duplicate')


@unittest.skipUnless(hasattr(os, 'mkfifo'), 'FIFOs are POSIX-only')
class FifoTests(StageCase):
    """S1: a FIFO is refused at once, wherever it is named (P3, P16)."""

    def release(self, fifo):
        """Unblock a reader a mutant left waiting on ``fifo``."""
        try:
            fd = REAL_OPEN(str(fifo), os.O_WRONLY | os.O_NONBLOCK)
            os.close(fd)
        except OSError:
            pass

    def test_p03_a_fifo_in_the_folder(self):
        fifo = self.stage / 'pipe'
        os.mkfifo(str(fifo))
        self.addCleanup(self.release, fifo)
        self.run_with_timeout(lambda: self.assert_refused('L1', 'pipe', NOT_REGULAR, msg='P3'), label='lint')

    def test_p03_a_fifo_named_by_the_sums_file(self):
        fifo = self.stage / 'pipe.bundle'
        os.mkfifo(str(fifo))
        self.addCleanup(self.release, fifo)
        self.write_sums(extra=('%s  pipe.bundle' % sha256(b''),))
        found = self.run_with_timeout(lambda: self.assert_refused('L1', 'pipe.bundle', NOT_REGULAR, msg='P3'),
                                      label='lint')
        self.assertEqual(len([f for f in found if f[1] == 'pipe.bundle']), 1, 'reported once: %r' % found)

    def test_p03_a_fifo_as_the_brief(self):
        fifo = self.stage / 'TASK-pipe.md'
        os.mkfifo(str(fifo))
        self.addCleanup(self.release, fifo)
        self.run_with_timeout(lambda: self.assert_refused('L1', 'TASK-pipe.md', NOT_REGULAR, '--brief', 'TASK-pipe.md',
                                                          msg='P3'), label='lint')

    def test_p03_p16_a_file_swapped_for_a_fifo_before_it_is_opened(self):
        """The walk saw a regular file; it is a FIFO by the time it is opened. O_NONBLOCK keeps the open from blocking
        (P16), and the fstat of the opened descriptor says it is not a regular file (P3)."""
        target = self.stage / 'NOTES.md'
        self.addCleanup(self.release, target)
        state = {'done': False}

        def swap(path, flags, dir_fd):
            if path == 'NOTES.md' and dir_fd is not None and not state['done'] and not flags & os.O_DIRECTORY:
                state['done'] = True
                target.unlink()
                os.mkfifo(str(target))

        def run():
            with patch.object(os, 'open', OpenSpy(before=swap)):
                return self.assert_refused('L1', 'NOTES.md', NOT_REGULAR,
                                           msg='P3: the opened descriptor is judged by fstat')

        self.run_with_timeout(run, seconds=15, label='P16: lint over a file swapped for a FIFO (O_NONBLOCK)')
        self.assertTrue(state['done'], 'the swap never ran: NOTES.md was not opened')


class WalkTests(StageCase):
    """S1: the walk never leaves the folder (P32)."""

    def test_p32_a_subfolder_swapped_for_a_symlink_is_never_followed(self):
        outside = self.tmp / 'outside'
        outside.mkdir()
        (outside / 'data.txt').write_bytes(b'outside the stage\n')
        state = {'done': False}

        def swap(path, flags, dir_fd):
            if path == 'sub' and dir_fd is not None and not state['done']:
                state['done'] = True
                os.rename(str(self.stage / 'sub'), str(self.tmp / 'sub-moved'))
                (self.stage / 'sub').symlink_to(outside, target_is_directory=True)

        spy = OpenSpy(before=swap)
        with patch.object(os, 'open', spy):
            found = self.assert_refused('L1', 'sub', '', msg='P32: a swapped subfolder is refused')
        self.assertTrue(state['done'], 'the swap never ran: sub was not opened')
        self.assertNotIn(identity(outside), spy.opened, 'P32: the walk followed a symlinked subfolder out of the stage')
        self.assertNotIn(sha256(b'outside the stage\n'), json.dumps(found))

    def test_a_folder_nested_too_deep_is_refused(self):
        deep = 'd1/d2/d3/d4/d5/d6/d7/d8/d9'
        self.put(deep + '/x.txt', b'deep\n')
        self.write_sums()
        self.assert_refused('L1', None, 'deeper than')


class BriefChoiceTests(StageCase):
    """S1: which file is the brief (P24c, Q7)."""

    def test_one_task_file_is_the_brief(self):
        report = self.assert_clean()
        self.assertEqual(report['brief'], 'TASK-k1.md')

    def test_p24_two_task_files_without_brief_are_refused_and_ask_for_it(self):
        self.put('TASK-k0.md', b'the previous round\n')
        self.write_sums()
        self.assert_refused('L1', '.', '--brief', msg='P24: two TASK-*.md need --brief')
        self.assert_clean('--brief', 'TASK-k1.md', msg='with --brief the stage passes')

    def test_no_task_file_is_refused(self):
        (self.stage / 'TASK-k1.md').rename(self.stage / 'BRIEF.md')
        self.write_sums()
        self.assert_refused('L1', '.', 'no TASK-*.md')

    def test_an_escaping_brief_is_refused_and_never_opened(self):
        beside = self.tmp / 'TASK-beside.md'
        beside.write_text(brief_text(self.fields))
        spy = OpenSpy()
        with patch.object(os, 'open', spy):
            self.assert_refused('L1', None, 'leaves the folder', '--brief', '../TASK-beside.md',
                                msg='P15: --brief stays inside the folder')
        self.assertNotIn(identity(beside), spy.opened, 'P15: the brief beside the stage was opened')

    def test_examples_files_are_still_checked_by_l1(self):
        self.put('examples/TASK-old.md', b'an example brief\n')
        self.write_sums()
        self.assert_clean(msg='examples/ TASK files are not candidates for the brief')
        (self.stage / 'examples' / 'TASK-old.md').write_bytes(b'an example brief, changed\n')
        self.assert_refused('L1', 'examples/TASK-old.md', 'digest does not match')
        self.write_sums(skip=('examples/TASK-old.md',))
        self.assert_refused('L1', 'examples/TASK-old.md', 'not listed in the sums file')



class PlatformTests(unittest.TestCase):
    """W-01 (CI run 51114609388): the tool loads where the POSIX-only names are missing (Windows), and there it
    refuses with exit 2 and says why, before anything is opened."""

    def test_w01_the_tool_loads_without_the_posix_only_names_and_refuses_with_2(self):
        self.assertTrue(TOOL_PATH.is_file(), 'tools/stage_lint.py missing')
        saved = {name: getattr(os, name) for name in POSIX_ONLY_NAMES + ('mkfifo',) if hasattr(os, name)}
        for name in saved:
            delattr(os, name)
        try:
            spec = importlib.util.spec_from_file_location('stage_lint_w01', TOOL_PATH)
            module = importlib.util.module_from_spec(spec)
            try:
                spec.loader.exec_module(module)
            except Exception as error:                  # noqa: BLE001 - the CI import error is a test failure here
                self.fail('W-01: the tool does not load without os.%s: %r' % (', os.'.join(sorted(saved)), error))
            folder = tempfile.mkdtemp(prefix='k749-w01-')
            self.addCleanup(shutil.rmtree, folder, True)
            out, err = io.StringIO(), io.StringIO()
            try:
                with redirect_stdout(out), redirect_stderr(err):
                    code = module.main([folder])
            except Exception as error:                  # noqa: BLE001 - a traceback is a test failure, not an error
                self.fail('W-01: the lint raised %r without the POSIX-only names' % (error,))
        finally:
            for name, value in saved.items():
                setattr(os, name, value)
        said = err.getvalue()
        self.assertEqual(code, 2, 'W-01: without POSIX directory descriptors the lint is a tool error: %r' % said)
        self.assertEqual(out.getvalue(), '', 'W-01: no report is printed')
        self.assertIn('nothing was checked', said, 'W-01')
        for name in POSIX_ONLY_NAMES:
            self.assertIn(name, said, 'W-01: the refusal names what is missing')


class GitSpy:
    """Wraps the tool's one git executor: records every command line, its environment and its timeout, and the digest
    of every bundle file handed to unbundle (read when git is called)."""

    def __init__(self, real):
        self.real = real
        self.calls = []
        self.unbundled = []

    def __call__(self, command, env, cwd, timeout):
        self.calls.append((list(command), dict(env), timeout))
        if 'unbundle' in command:
            path = command[-1]
            try:
                with open(path, 'rb') as handle:
                    self.unbundled.append((path, sha256(handle.read())))
            except OSError:
                self.unbundled.append((path, None))
        return self.real(command, env, cwd, timeout)

    def subcommands(self):
        found = []
        for command, _, _ in self.calls:
            rest = [part for part in command[1:] if not part.startswith('-') and part not in
                    ('protocol.allow=never', 'core.hooksPath=/dev/null')]
            found.append(rest[0] if rest else command[-1])
        return found


def spy_git():
    """patch TOOL._execute with a GitSpy (create=True, so an older tool simply records nothing)."""
    spy = GitSpy(getattr(TOOL, '_execute', None))
    return spy, patch.object(TOOL, '_execute', spy, create=True)


class HeaderTests(StageCase):
    """S2: the bundle header sweep (P21, P27, P29) and the anchored signature."""

    def extra(self, data, name='x.bundle'):
        self.put(name, data)
        self.write_sums()

    def test_a_v3_header_passes(self):
        data = self.fix.bundles['full_D']
        self.put('main.bundle', b'# v3 git bundle\n@object-format=sha1\n' + data[len(b'# v2 git bundle\n'):])
        self.write_sums()
        self.assert_clean(msg='a v3 header with @object-format=sha1')

    def test_one_and_several_prerequisites_parse(self):
        self.put('thin.bundle', self.fix.bundles['thin_DB'])
        self.put('two.bundle', self.fix.bundles['two'])
        self.put('lone.bundle', self.fix.bundles['full_L'])
        self.write_sums()
        self.assert_clean(msg='bundles with 1 and 2 prerequisite lines')

    def test_the_signature_is_anchored(self):
        data = self.fix.bundles['full_D']
        self.extra(b'# v2 git bundleJUNK\n' + data[len(b'# v2 git bundle\n'):])
        self.assert_refused('L4', 'x.bundle', 'not a git bundle', msg='the signature is the whole first line')

    def test_a_file_named_bundle_that_is_not_one(self):
        self.extra(b'just some text\n')
        self.assert_refused('L4', 'x.bundle', 'not a git bundle')

    def test_a_partial_bundle_is_refused(self):
        data = self.fix.bundles['full_D']
        self.extra(b'# v3 git bundle\n@object-format=sha1\n@filter=blob:none\n' + data[len(b'# v2 git bundle\n'):])
        self.assert_refused('L4', 'x.bundle', '@filter')

    def test_p21_a_header_with_no_blank_line(self):
        self.extra(('# v2 git bundle\n%s refs/heads/feat\n' % self.fix.D).encode())
        self.assert_refused('L4', 'x.bundle', 'header not terminated', msg='P21: a header with no end is a finding')

    def test_p21_a_header_line_over_4_kib(self):
        self.extra(self.fix.with_header('full_D', '# v2 git bundle\n%s refs/heads/%s' % (self.fix.D, 'a' * 5120)))
        self.assert_refused('L4', 'x.bundle', 'header line is longer than', msg='P21: the header line cap')

    def test_p21_a_header_over_a_lowered_header_cap(self):
        with patch.object(TOOL, 'HEADER_MAX_BYTES', 40, create=True):
            self.assert_refused('L4', 'main.bundle', 'header not terminated', msg='P21: the header cap holds')

    def test_p21_a_bundle_over_a_lowered_byte_cap(self):
        with patch.object(TOOL, 'BUNDLE_MAX_BYTES', 100, create=True):
            found = self.assert_refused('L4', 'main.bundle', 'larger than', msg='P21: the byte cap holds')
        self.assertNotIn('digest does not match', json.dumps(found))

    def test_p21_a_bundle_that_grows_past_the_cap_while_it_is_copied(self):
        """F3.2: the size passed the cap on fstat; the bundle then grows before it is read, and the running total of
        the copy is held to the cap: refused by L4 before its digest is compared, and never given to git."""
        path = self.stage / 'main.bundle'
        size = path.stat().st_size
        real = getattr(TOOL, 'open_listed', None)
        self.assertIsNotNone(real, 'tools/stage_lint.py has no open_listed')
        state = {'grown': False}

        def growing(root_fd, rel, found):
            handle, info = real(root_fd, rel, found)
            if rel == 'main.bundle' and not state['grown']:
                state['grown'] = True
                with open(str(path), 'ab') as more:
                    more.write(b'\0' * 4096)
            return handle, info

        spy, patcher = spy_git()
        with patch.object(TOOL, 'BUNDLE_MAX_BYTES', size + 100, create=True), \
                patch.object(TOOL, 'open_listed', growing, create=True), patcher:
            found = self.assert_refused('L4', 'main.bundle', 'grew', msg='P21: the byte cap holds while it is copied')
        self.assertTrue(state['grown'], 'main.bundle was never opened')
        self.assertNotIn('digest does not match', json.dumps(found), 'P21: refused by the cap, before the digest')
        self.assertEqual(spy.unbundled, [], 'P21: git was given a bundle over the cap')

    def test_p27_each_refused_ref_name_shape(self):
        for ref in ('refs/remotes/origin/feat', 'refs/heads/a..b', 'refs/heads/.hidden', 'refs/heads/x.lock',
                    'refs/heads/x/', 'refs/heads/x.', 'refs/heads/a//b', 'refs/heads/a b', 'refs/heads/a:b',
                    'refs/heads/a~1', 'feat', 'refs/heads/'):
            with self.subTest(ref=ref):
                self.extra(self.fix.with_header('full_D', '# v2 git bundle\n%s %s' % (self.fix.D, ref)))
                self.assert_refused('L4', 'x.bundle', 'ref name', msg='P27: advertised ref names are checked')

    def test_accepted_ref_names(self):
        for ref in ('HEAD', 'refs/tags/v1.0', 'refs/heads/kittrial-5bb.650.5-A', 'refs/heads/a/b_c'):
            with self.subTest(ref=ref):
                self.extra(self.fix.with_header('full_D', '# v2 git bundle\n%s %s' % (self.fix.D, ref)))
                self.assert_clean(msg='%s is an accepted name' % ref)

    def test_a_header_sha_of_the_wrong_length(self):
        self.extra(self.fix.with_header('full_D', '# v2 git bundle\n%s refs/heads/feat' % self.fix.D[:39]))
        self.assert_refused('L4', 'x.bundle', 'sha')

    def test_p29_a_bundle_that_advertises_no_head(self):
        self.extra(self.fix.bundles['zero'])
        self.assert_refused('L4', 'x.bundle', 'advertises no head', msg='P29: a bundle with 0 heads is refused')


class CopyTests(StageCase):
    """S2: git reads only the scratch copy, made from the descriptor that was hashed (P16b)."""

    def test_p16_no_stage_path_reaches_git(self):
        spy, patcher = spy_git()
        with patcher:
            self.assert_clean()
        self.assertTrue(spy.unbundled, 'P16: no bundle was unbundled')
        stage = str(self.stage)
        for command, _, _ in spy.calls:
            for part in command:
                self.assertNotIn(stage, part, 'P16: a stage path reached git: %r' % command)
        self.assertEqual([digest for _, digest in spy.unbundled], [sha256(self.fix.bundles['full_D'])],
                         'P16: git read other bytes than the ones hashed')

    def test_an_unlisted_or_changed_bundle_is_never_given_to_git(self):
        self.put('x.bundle', self.fix.bundles['full_L'])          # unlisted
        spy, patcher = spy_git()
        with patcher:
            self.assert_refused('L1', 'x.bundle', 'not listed in the sums file')
        self.assertEqual(len(spy.unbundled), 1, 'only main.bundle is loaded: %r' % spy.unbundled)


class BaseTests(StageCase):
    """S2: L3, a full base bundle from whose heads base-sha is reachable (P4, P18)."""

    def test_p18_the_base_need_not_be_advertised(self):
        self.assertNotIn(self.fix.B.encode(), self.fix.bundles['full_D'].partition(b'\n\n')[0])
        spy, patcher = spy_git()
        with patcher:
            self.assert_clean(msg='P18: the base need not be advertised (the examples\' shape)')
        self.assertIn('merge-base', spy.subcommands(), 'L3 checks reachability with merge-base --is-ancestor')

    def test_a_base_bundle_that_is_not_in_the_stage(self):
        self.fields = set_field(self.fields, 'base-bundle', 'absent.bundle')
        self.refresh()
        self.assert_refused('L3', 'absent.bundle', 'not a bundle of this stage')

    def test_p04_a_thin_base_bundle_is_refused(self):
        self.put('main.bundle', self.fix.bundles['thin_DB'])
        self.put('z-base.bundle', self.fix.bundles['full_B'])
        self.write_sums()
        self.assert_refused('L3', 'main.bundle', 'has prerequisites', msg='P4: the base bundle must be full')

    def test_a_base_not_reachable_from_any_head_of_the_base_bundle(self):
        self.put('lone.bundle', self.fix.bundles['full_L'])
        self.fields = set_field(self.fields, 'base-sha', self.fix.L)
        self.refresh()
        self.assert_refused('L3', 'main.bundle', 'not reachable from any head')

    def test_a_base_that_is_not_a_commit(self):
        self.fields = set_field(self.fields, 'base-sha', 'f' * 40)
        self.refresh()
        self.assert_refused('L3', 'main.bundle', 'not a commit')

    def test_a_base_bundle_refused_by_l1_is_noted_not_checked(self):
        (self.stage / 'main.bundle').write_bytes(self.fix.bundles['full_B'])     # digest mismatch
        code, report, _ = self.lint()
        self.assertEqual(code, 1)
        self.assertTrue([f for f in self.findings(report) if f[:2] == ('L1', 'main.bundle')
                         and f[2].startswith('digest does not match')], self.findings(report))
        self.assertIn({'path': 'main.bundle', 'note': 'not checked: refused by L1'}, report['notes'])


class ResolveTests(StageCase):
    """S3: L4, every bundle loaded by passes from the stage only (P5, P19, P20, P22)."""

    def test_p19_a_thin_bundle_whose_prerequisite_is_in_the_base_bundle_passes(self):
        self.put('thin.bundle', self.fix.bundles['thin_DB'])
        self.write_sums()
        spy, patcher = spy_git()
        with patcher:
            self.assert_clean(msg='P19: a thin bundle that resolves from the stage is allowed')
        self.assertEqual(len(spy.unbundled), 2, 'P19: the thin bundle was not loaded: %r' % spy.unbundled)

    def test_p19_a_two_hop_chain_passes_whatever_the_order_of_its_names(self):
        for needs_c, needs_b in (('a-thin2.bundle', 'thin1.bundle'), ('thin2.bundle', 'a-thin1.bundle')):
            with self.subTest(order=(needs_c, needs_b)):
                for old in self.stage.glob('*.bundle'):
                    old.unlink()
                self.put('main.bundle', self.fix.bundles['full_B'])
                self.put(needs_c, self.fix.bundles['thin_DC'])
                self.put(needs_b, self.fix.bundles['thin_C'])
                self.fields = set_field(default_fields(self.fix), 'head-bundle', needs_c)
                self.refresh()
                spy, patcher = spy_git()
                with patcher:
                    self.assert_clean(msg='P19: the passes load a two-hop chain in any name order')
                self.assertEqual(len(spy.unbundled), 3, 'P19: %r' % spy.unbundled)

    def test_p05_p19_a_missing_prerequisite_is_named_and_git_never_sees_the_bundle(self):
        for order in ((self.fix.D, self.fix.L), (self.fix.L, self.fix.D)):
            with self.subTest(missing_on_line=order.index(self.fix.L) + 1):
                self.put('x.bundle', self.fix.reorder_prerequisites(self.fix.bundles['two'], list(order)))
                self.write_sums()
                spy, patcher = spy_git()
                with patcher:
                    found = self.assert_refused('L4', 'x.bundle', 'prerequisite %s is not in any bundle of this stage'
                                                % self.fix.L, msg='P5/P19: every prerequisite line is checked')
                self.assertFalse([f for f in found if self.fix.D in f[2]], 'D resolves: %r' % found)
                self.assertEqual(len(spy.unbundled), 1, 'P19: git was given an unresolvable bundle: %r'
                                 % spy.unbundled)

    def test_p20_a_prerequisite_only_bundle_is_refused(self):
        self.put('x.bundle', self.fix.bundles['p8'])
        self.write_sums()
        self.assert_refused('L4', 'x.bundle', 'prerequisite-only', msg='P20: judged on the objects, not the header')

    def test_p22_a_truncated_bundle_is_a_finding_not_a_tool_error(self):
        self.put('z.bundle', self.fix.bundles['full_L'][:120])
        self.write_sums()
        self.assert_refused('L4', 'z.bundle', 'unbundle failed', msg='P22: a content failure is exit 1')


class ChainTests(StageCase):
    """S3: L5, the chain checks out (P6, P7, P8, P10, P31)."""

    def test_p06_the_base_must_be_an_ancestor_of_the_head(self):
        self.assert_clean(msg='P6: B is an ancestor of D')
        self.put('base.bundle', self.fix.bundles['full_B'])
        for key, value in (('base-sha', self.fix.D), ('head-sha', self.fix.B), ('head-bundle', 'base.bundle'),
                           ('branch', 'base'), ('commits-on-base', '0')):
            self.fields = set_field(self.fields, key, value)
        self.refresh()
        self.assert_refused('L5', 'base.bundle', 'not an ancestor', msg='P6: D is not an ancestor of B')

    def test_p07_the_head_must_be_advertised_under_its_branch(self):
        self.fields = set_field(self.fields, 'branch', 'other')
        self.refresh()
        self.assert_refused('L5', 'main.bundle', 'refs/heads/other', msg='P7: the ref is checked, not only the sha')

    def test_a_head_that_is_not_advertised(self):
        for key, value in (('head-sha', self.fix.C), ('commits-on-base', '1')):
            self.fields = set_field(self.fields, key, value)
        self.refresh()
        self.assert_refused('L5', 'main.bundle', 'does not advertise')

    def test_the_branch_written_short_or_in_full(self):
        for branch in ('feat', 'refs/heads/feat'):
            with self.subTest(branch=branch):
                self.fields = set_field(self.fields, 'branch', branch)
                self.refresh()
                self.assert_clean(msg='branch %r' % branch)

    def test_p10_a_commit_count_off_by_one(self):
        for count in ('1', '3'):
            with self.subTest(count=count):
                self.fields = set_field(self.fields, 'commits-on-base', count)
                self.refresh()
                self.assert_refused('L5', 'main.bundle', 'commits on base', msg='P10: the count must be equal')

    def test_p08_a_missing_blob_in_the_head_bundle(self):
        self.put('main.bundle', self.fix.bundles['miss_D'])
        self.write_sums()
        self.assert_refused('L5', '.', 'fsck', msg='P8: checks out is fsck over the heads')

    def test_p31_a_missing_blob_in_a_bundle_the_brief_does_not_name(self):
        self.put('lone.bundle', self.fix.bundles['miss_L'])
        self.write_sums()
        self.assert_refused('L5', '.', 'fsck', msg='P31: fsck is given every head of every bundle')

    def test_a_plan_brief_with_no_head_fields_passes(self):
        fields = set_field(default_fields(self.fix), 'kind', 'plan')
        for key in ('head-sha', 'head-bundle', 'branch', 'commits-on-base', 'property'):
            fields = set_field(fields, key, None)
        self.fields = fields
        self.refresh()
        self.assert_clean(msg='a plan stage checks the base only')


class ExitMappingTests(StageCase):
    """S3: every content failure is exit 1, a bounded git call included (P22, P28); a missing or old git is 2."""

    def stub(self, body):
        folder = self.tmp / 'bin'
        folder.mkdir(exist_ok=True)
        path = folder / 'git'
        path.write_text('#!/bin/sh\n' + body)
        path.chmod(0o755)
        return patch.dict(os.environ, {'PATH': str(folder) + os.pathsep + os.environ.get('PATH', '')})

    def test_p28_a_git_call_that_hangs_is_a_finding(self):
        real = shutil.which('git')
        with self.stub('for a in "$@"; do if [ "$a" = unbundle ]; then exec sleep 40; fi; done\nexec %s "$@"\n'
                       % real), patch.object(TOOL, 'GIT_TIMEOUT', 2, create=True):
            self.run_with_timeout(lambda: self.assert_refused('L4', 'main.bundle', 'ran out its',
                                                              msg='P28: a git call that runs out its time'),
                                  seconds=20, label='P28: every git call is bounded')

    def test_git_older_than_2_20_is_a_tool_error(self):
        with self.stub('echo "git version 2.19.0"\n'):
            code, _, err = self.lint()
        self.assertEqual(code, 2, err)
        self.assertIn('2.20', err)

    def test_no_git_is_a_tool_error(self):
        empty = self.tmp / 'nogit'
        empty.mkdir()
        with patch.dict(os.environ, {'PATH': str(empty)}):
            code, _, err = self.lint()
        self.assertEqual(code, 2, err)


class OfflineTests(StageCase):
    """S3: git runs offline, confined, bounded and without user configuration (P9, P13, P26)."""

    ALLOWED = {'--version', 'init', 'bundle', 'cat-file', 'merge-base', 'rev-list', 'fsck'}

    def test_p09_p26_every_git_call_is_confined(self):
        self.put('z.bundle', self.fix.bundles['full_L'][:120])           # unbundle fails: no fallback may follow
        self.put('thin.bundle', self.fix.bundles['thin_DB'])
        self.write_sums()
        spy, patcher = spy_git()
        with patcher:
            self.assert_refused('L4', 'z.bundle', 'unbundle failed')
        self.assertTrue(spy.calls, 'no git call was made')
        names = spy.subcommands()
        self.assertIn('fsck', names)
        self.assertIn('--version', names)
        for (command, env, timeout), name in zip(spy.calls, names):
            with self.subTest(command=command):
                self.assertIn(name, self.ALLOWED, 'P9: %s is not on the allow-list' % name)
                if name == 'bundle':
                    self.assertEqual(command[command.index('bundle') + 1], 'unbundle', 'P9')
                for setting in ('protocol.allow=never', 'core.hooksPath=' + os.devnull):
                    self.assertIn(setting, command, 'P9: %s is set' % setting)
                    self.assertEqual(command[command.index(setting) - 1], '-c', 'P9: %s' % setting)
                if name == 'init':
                    self.assertIn('--template=', command)
                self.assertEqual(timeout, TOOL.GIT_TIMEOUT, 'P28: every call has the timeout')
                home = env.get('HOME', '')
                self.assertEqual(env.get('XDG_CONFIG_HOME'), home, 'P26: XDG_CONFIG_HOME is the scratch HOME')
                self.assertTrue(Path(home).parent.name.startswith('stage-lint-'),
                                'P26: HOME is not in the scratch folder: %r' % home)
                self.assertNotEqual(home, os.environ.get('HOME'), 'P26')
                self.assertEqual(env.get('GIT_CONFIG_NOSYSTEM'), '1', 'P26: GIT_CONFIG_NOSYSTEM is 1')
                self.assertEqual(env.get('GIT_CONFIG_GLOBAL'), os.devnull, 'P26: GIT_CONFIG_GLOBAL is the null device')
                self.assertFalse([k for k in env if k.startswith('GIT_') and k not in (
                    'GIT_CONFIG_NOSYSTEM', 'GIT_CONFIG_GLOBAL', 'GIT_TERMINAL_PROMPT', 'GIT_NO_LAZY_FETCH')], env)

    def test_a_hostile_user_configuration_changes_nothing(self):
        home = self.tmp / 'hostile-home'
        (home / 'hooks').mkdir(parents=True)
        (home / '.config' / 'git').mkdir(parents=True)
        config = ('[url "file:///nonexistent/"]\n\tinsteadOf = /\n[remote "origin"]\n\turl = https://example.invalid/x\n'
                  '[core]\n\thooksPath = %s\n[protocol]\n\tallow = always\n' % (home / 'hooks'))
        (home / '.gitconfig').write_text(config)
        (home / '.config' / 'git' / 'config').write_text(config)
        with patch.dict(os.environ, {'HOME': str(home), 'XDG_CONFIG_HOME': str(home / '.config'),
                                     'GIT_DIR': str(home), 'GIT_CONFIG_PARAMETERS': "'core.bare=false'"}):
            self.assert_clean(msg='P26: user configuration leaves the result unchanged')

    def test_p13_nothing_is_written_in_the_stage_folder(self):
        def listing():
            return sorted((str(p.relative_to(self.stage)), p.lstat().st_size, p.lstat().st_mtime_ns)
                          for p in self.stage.rglob('*'))
        before = listing()
        during = []
        spy, patcher = spy_git()
        real = spy.real

        def watching(command, env, cwd, timeout):
            during.append(listing())
            return real(command, env, cwd, timeout)

        spy.real = watching
        with patcher:
            self.assert_clean()
        self.assertTrue(during, 'no git call was watched')
        for seen in during:
            self.assertEqual(seen, before, 'P13: the stage folder changed during the run')
        self.assertEqual(listing(), before, 'P13: the stage folder changed')


def review_fields(fix, halves=('gemini (agy): tests and mutants; sockets: yes',)):
    fields = set_field(default_fields(fix), 'kind', 'review')
    fields = set_field(fields, 'property', None)
    for half in halves:
        fields.append(('vendor-halves', half))
    return fields


class BriefFieldTests(StageCase):
    """S4: L2, the brief-v2 field sweep, one finding each (P11, P12, P24, P25)."""

    def refused_l2(self, reason, msg, fields=None, **kwargs):
        if fields is not None:
            self.fields = fields
        self.refresh(**kwargs)
        return self.assert_refused('L2', 'TASK-k1.md', reason, msg=msg)

    def test_p11_each_always_required_field_removed(self):
        for key in ('task', 'kind', 'base-sha', 'base-bundle', 'builder-vendor', 'security', 'needs-loopback',
                    'runs-from', 'binding-inputs'):
            with self.subTest(key=key):
                self.refused_l2('%s is missing' % key, 'P11: %s is required' % key,
                                fields=set_field(default_fields(self.fix), key, None))

    def test_p12_l2_findings_alone_set_exit_1(self):
        self.fields = set_field(self.fields, 'runs-from', None)
        self.refresh()
        code, report, _ = self.lint()
        self.assertEqual({f[0] for f in self.findings(report)}, {'L2'})
        self.assertEqual(code, 1, 'P12: findings set the exit code, L2 alone included')

    def test_p11_an_unknown_key_and_a_repeated_key(self):
        self.refused_l2('unknown key', 'P11: unknown keys are refused',
                        fields=default_fields(self.fix) + [('colour', 'blue')])
        self.refused_l2('more than once', 'P11: a single key appears at most once',
                        fields=default_fields(self.fix) + [('task', 'kittrial-5bb.2')])
        self.refused_l2('empty value', 'an empty value', fields=set_field(default_fields(self.fix), 'runs-from', ''))
        self.refused_l2('not a key: value line', 'a line with no key',
                        fields=default_fields(self.fix) + [('just some words', None)])

    def test_p11_a_kind_outside_the_five(self):
        self.refused_l2('kind', 'P11: kind is one of five', fields=set_field(default_fields(self.fix), 'kind', 'hotfix'))

    def test_p11_head_fields_on_the_head_kinds_only(self):
        for kind in ('build', 'review', 'delta-review'):
            for key in ('head-sha', 'head-bundle', 'branch', 'commits-on-base'):
                with self.subTest(kind=kind, key=key):
                    fields = set_field(review_fields(self.fix), 'kind', kind)
                    if kind != 'review':
                        fields.append(('property', 'P1: a property; mutant: M1'))
                    self.refused_l2('%s is missing' % key, 'P11: head fields for %s' % kind,
                                    fields=set_field(fields, key, None))
        for kind in ('plan', 'answer'):
            with self.subTest(kind=kind):
                fields = set_field(default_fields(self.fix), 'kind', kind)
                for key in ('head-sha', 'head-bundle', 'branch', 'commits-on-base', 'property'):
                    fields = set_field(fields, key, None)
                self.fields = fields
                self.refresh()
                self.assert_clean(msg='no head fields on %s' % kind)

    def test_p11_sha_and_count_syntax(self):
        self.refused_l2('base-sha', 'P11: a 39-hex sha', fields=set_field(default_fields(self.fix), 'base-sha',
                                                                           self.fix.B[:39]))
        self.refused_l2('head-sha', 'P11: an upper-case sha', fields=set_field(default_fields(self.fix), 'head-sha',
                                                                                self.fix.D.upper()))
        self.refused_l2('commits-on-base', 'P11: a whole number',
                        fields=set_field(default_fields(self.fix), 'commits-on-base', 'two'))
        self.refused_l2('.bundle', 'P11: base-bundle names a .bundle',
                        fields=set_field(default_fields(self.fix), 'base-bundle', 'NOTES.md'))

    def test_p11_builder_vendor_and_security_values(self):
        self.refused_l2('builder-vendor', 'P11: a vendor token',
                        fields=set_field(default_fields(self.fix), 'builder-vendor', 'acme'))
        self.refused_l2('security', 'P11: yes or no', fields=set_field(default_fields(self.fix), 'security', 'maybe'))
        self.fields = set_field(default_fields(self.fix), 'builder-vendor', 'Claude')
        self.refresh()
        self.assert_clean(msg='vendor tokens are compared case-blind')

    def test_p24_a_half_of_the_builders_vendor(self):
        self.refused_l2('builder', 'P24: no half may be the builder\'s vendor',
                        fields=review_fields(self.fix, ('Claude (opusrev): the code; sockets: no',)))

    def test_p24_security_needs_two_vendors(self):
        fields = set_field(review_fields(self.fix, ('gemini (agy): tests; sockets: yes',
                                                    'gemini (agy2): code; sockets: yes')), 'security', 'yes')
        self.refused_l2('two vendors', 'P24: security: yes needs two distinct vendors', fields=fields)
        fields = set_field(review_fields(self.fix, ('gemini (agy): tests; sockets: yes',
                                                    'codex (codexrev): code; sockets: no')), 'security', 'yes')
        self.fields = fields
        self.refresh()
        self.assert_clean(msg='gemini and codex: two vendors')

    def test_vendor_halves_on_the_review_kinds(self):
        self.refused_l2('vendor-halves is missing', 'a review needs at least one half',
                        fields=set_field(review_fields(self.fix), 'vendor-halves', None))
        self.refused_l2('vendor-halves', 'a half in the wrong shape',
                        fields=review_fields(self.fix, ('gemini agy tests sockets yes',)))
        self.fields = review_fields(self.fix)
        self.refresh()
        self.assert_clean(msg='one half is enough without security')

    def test_p11_needs_loopback_names_modules(self):
        for value in ('yes', 'yes:', 'maybe'):
            with self.subTest(value=value):
                self.refused_l2('needs-loopback', 'P11: needs-loopback: yes names modules',
                                fields=set_field(review_fields(self.fix), 'needs-loopback', value))
        self.fields = set_field(review_fields(self.fix), 'needs-loopback', 'yes: tests.test_http_service')
        self.refresh()
        self.assert_clean(msg='yes with modules, and a half with sockets')

    def test_p11_loopback_needs_a_half_with_sockets(self):
        fields = set_field(review_fields(self.fix, ('gemini (agy): tests; sockets: no',)), 'needs-loopback',
                           'yes: tests.test_http_service')
        self.refused_l2('sockets: yes', 'P11: needs-loopback on a review needs a half with sockets', fields=fields)

    def test_a_codex_half_cannot_open_sockets(self):
        fields = review_fields(self.fix, ('codex (codexrev): the code; sockets: yes',))
        self.refused_l2('codex', 'row 2026-12-18T23:49:57Z: codex opens no socket', fields=fields)
        fields = set_field(review_fields(self.fix, ('codex (codexrev): the code; sockets: no',)), 'needs-loopback',
                           'yes: tests.test_http_service')
        self.refused_l2('sockets: yes', 'a codex-only review with loopback', fields=fields)

    def test_p11_runs_from_present(self):
        self.refused_l2('runs-from is missing', 'P11: runs-from is required',
                        fields=set_field(default_fields(self.fix), 'runs-from', None))

    def test_p25_binding_inputs_absent_unlisted_or_escaping(self):
        self.refused_l2('binding input', 'P25: every binding input is present',
                        fields=set_field(default_fields(self.fix), 'binding-inputs', 'GONE.md'))
        self.put('LATE.md', b'not listed\n')
        self.fields = set_field(default_fields(self.fix), 'binding-inputs', 'LATE.md')
        self.write_brief()
        self.write_sums(skip=('LATE.md',))
        self.assert_refused('L2', 'TASK-k1.md', 'binding input', msg='P25: an unlisted binding input')
        (self.stage / 'LATE.md').unlink()
        self.refused_l2('leaves the folder', 'P15: binding-inputs stay inside the folder',
                        fields=set_field(default_fields(self.fix), 'binding-inputs', '../NOTES.md'))
        self.refused_l2('binding input', 'P25: a bare folder name is not a staged file',
                        fields=set_field(default_fields(self.fix), 'binding-inputs', 'sub'))
        self.fields = default_fields(self.fix) + [('binding-inputs', 'sub/data.txt'),
                                                  ('binding-inputs', './main.bundle')]
        self.refresh()
        self.assert_clean(msg='several binding inputs, one with ./')

    def test_p11_property_on_build_and_delta_review(self):
        for kind in ('build', 'delta-review'):
            with self.subTest(kind=kind):
                fields = set_field(review_fields(self.fix), 'kind', kind)
                self.refused_l2('property', 'P11: %s needs a property line' % kind, fields=fields)
        self.fields = review_fields(self.fix)
        self.refresh()
        self.assert_clean(msg='a review needs no property line')

    def test_p11_one_mutant_per_property(self):
        for value, reason in (('P1: holds', 'mutant'), ('P1: holds; mutant: M1; mutant: M2', 'mutant'),
                              ('holds; mutant: M1', 'P<n>')):
            with self.subTest(value=value):
                self.refused_l2(reason, 'P11: exactly one mutant per property',
                                fields=set_field(default_fields(self.fix), 'property', value))
        fields = default_fields(self.fix) + [('property', 'P1: again; mutant: M2')]
        self.refused_l2('P1', 'P11: a unique P<n>', fields=fields)

    def test_p11_the_undefined_term_line(self):
        self.refused_l2('Undefined term rule', 'P11: the undefined-term line is required', undefined=None)
        for line in ('Undefined term rule: if a term is unclear to you, write it as a QUESTION. Never guess.',
                     '**Undefined term rule:** if a term is unclear to you, write it as a QUESTION. Never guess.',
                     '- **Undefined term rule:** if a term is unclear to you, write it as a QUESTION. Never guess.',
                     'Undefined term rule: if a term is unclear to you, write it as a QUESTION in your BLOCKED file. '
                     'Never guess.'):
            with self.subTest(line=line):
                self.refresh(undefined=line)
                self.assert_clean(msg='the canonical line, as written: %r' % line)
        self.refresh(undefined=None, extra='```\n' + UNDEFINED + '\n```\n')
        self.assert_refused('L2', 'TASK-k1.md', 'Undefined term rule', msg='P11: a line inside a fence does not count')

    def test_no_block_or_two_blocks(self):
        self.put('TASK-k1.md', '# Build\n\n%s\n\nNo block.\n' % UNDEFINED)
        self.write_sums()
        self.assert_refused('L2', 'TASK-k1.md', 'no brief-v2 block')
        self.refresh(extra='~~~brief-v2\ntask: again\n~~~\n')
        self.assert_refused('L2', 'TASK-k1.md', 'more than one brief-v2 block')

    def test_a_tilde_block_and_comments_in_it(self):
        self.fields = default_fields(self.fix) + [('# a comment line', None)]
        self.refresh(fence='~~~')
        self.assert_clean(msg='a ~~~ block with a comment line')


class WalkFixtureTests(StageCase):
    """S4: the three walks of plan section 3.3, over stand-in bundles of the same shape; each gives exit 0."""

    def fresh(self, files, bundle_name, refname):
        for path in sorted(self.stage.rglob('*'), reverse=True):
            if path.is_dir():
                path.rmdir()
            else:
                path.unlink()
        for name in files:
            self.put(name, ('stand-in for %s\n' % name).encode())
        self.put(bundle_name, self.fix.with_header('full_D', '# v2 git bundle\n%s refs/heads/%s' % (self.fix.D, refname)))

    def test_the_examples_walk_two_security_review_briefs(self):
        """3.3.1: one complete-history bundle advertising the head; the base is an ancestor, not advertised."""
        common = ['PLAN-6505.md', 'RULING-kitco-k6505plan.md', '6505-build-start.md', '6505-form-verified.md',
                  'REPORT-650.5-A.md', 'S0-REPORT-comment.md', 'code-A.diff', 'tests-A.diff']
        agy_only = ['failfirst-650.5-A.log', 'mods-650.5-A.log', 's0-runs-650.5-A.log', 'mutants-650.5-A.tar.gz']
        self.fresh(common + agy_only, 'kittrial-5bb.650.5-A.bundle', 'kittrial-5bb.650.5-A')
        base = [('task', 'kittrial-5bb.650.5'), ('kind', 'review'), ('base-sha', self.fix.B),
                ('base-bundle', 'kittrial-5bb.650.5-A.bundle'), ('head-sha', self.fix.D),
                ('head-bundle', 'kittrial-5bb.650.5-A.bundle'), ('branch', 'kittrial-5bb.650.5-A'),
                ('commits-on-base', '2'), ('builder-vendor', 'claude'), ('security', 'yes'),
                ('vendor-halves', 'gemini (agy): tests and mutants; sockets: yes'),
                ('vendor-halves', 'codex (codexrev): code reading and the named tests; sockets: no'),
                ('needs-loopback', 'no'), ('runs-from', 'user=the reviewer\'s lane user; cwd=its own task folder; '
                                                         'readable=yes')]
        line = ('Undefined term rule: if a term is unclear to you, write it as a QUESTION in your BLOCKED file. '
                'Never guess.')
        self.put('TASK-review-k6505A-agy.md', brief_text(base + [('binding-inputs', n) for n in common + agy_only],
                                                         undefined=line))
        self.put('TASK-review-k6505A-codexrev.md', brief_text(base + [('binding-inputs', n) for n in common],
                                                              undefined=line))
        self.write_sums()
        for brief in ('TASK-review-k6505A-agy.md', 'TASK-review-k6505A-codexrev.md'):
            with self.subTest(brief=brief):
                self.assert_clean('--brief', brief, msg='P18: the examples\' walk passes')

    def test_the_plan_stage_walk(self):
        """3.3.2: a plan stage; two TASK files, so --brief."""
        inputs = ['PLAN-k749.md', 'TASK-plan-k749.md', '749-plan-verified.md', '749-plan-rc.md', 'rev-749plan-agy.md',
                  'triage-F-rows.md', 'examples/TASK-review-k6505A-agy.md', 'examples/TASK-review-k6505A-codexrev.md']
        self.fresh(inputs, 'main-2bf223b48.bundle', 'rsibase1222')
        fields = [('task', 'kittrial-5bb.749'), ('kind', 'plan'), ('base-sha', self.fix.D),
                  ('base-bundle', 'main-2bf223b48.bundle'), ('builder-vendor', 'claude'), ('security', 'no'),
                  ('needs-loopback', 'no'), ('runs-from', 'user=the plan author\'s lane user; cwd=its task folder; '
                                                          'readable=yes')]
        fields += [('binding-inputs', n) for n in inputs + ['main-2bf223b48.bundle']]
        self.put('TASK-plan-k749-r2.md', brief_text(fields))
        self.write_sums(name='SHA256SUMS.stage', prefix='./')
        self.assert_refused('L1', '.', '--brief', msg='two TASK files without --brief')
        self.assert_clean('--brief', 'TASK-plan-k749-r2.md', msg='the plan stage walk passes')

    def test_the_plan_review_walk(self):
        """3.3.3: agy's plan review folder; a plan review is kind: review with head = base, 0 commits (Q13, N3)."""
        inputs = ['PLAN-k749.md', '749-plan-verified.md', 'TASK-plan-k749.md', 'triage-F-rows.md',
                  'examples/TASK-review-k6505A-agy.md', 'examples/TASK-review-k6505A-codexrev.md']
        self.fresh(inputs, 'main-2bf223b48.bundle', 'rsibase1222')
        fields = [('task', 'kittrial-5bb.749'), ('kind', 'review'), ('base-sha', self.fix.D),
                  ('base-bundle', 'main-2bf223b48.bundle'), ('head-sha', self.fix.D),
                  ('head-bundle', 'main-2bf223b48.bundle'), ('branch', 'rsibase1222'), ('commits-on-base', '0'),
                  ('builder-vendor', 'claude'), ('security', 'no'),
                  ('vendor-halves', 'gemini (agy): the whole plan review; sockets: yes'), ('needs-loopback', 'no'),
                  ('runs-from', 'user=the reviewer\'s lane user; cwd=its task folder; readable=yes')]
        fields += [('binding-inputs', n) for n in inputs + ['main-2bf223b48.bundle']]
        self.put('TASK-review-k749plan-agy.md', brief_text(fields))
        self.write_sums(name='SHA256SUMS.stage', prefix='./')
        self.assert_clean('--brief', 'TASK-review-k749plan-agy.md', msg='the plan review walk passes')


BODIES = ('echo $HOME', 'echo `sudo su - im2c0`', 'echo $(date -u)')
FENCES = (('```', '```'), ('```sh', '```'), ('```bash', '```'), ('~~~', '~~~'), ('~~~SH', '~~~'), ('````Bash', '````'))


class HeredocTests(StageCase):
    """S5: L6, unquoted heredocs whose body expands, in the brief's shell fences and in *.sh files (P14, P23, P30)."""

    def in_sh(self, text, name='run.sh'):
        self.put(name, text)
        self.write_sums()
        return name

    def in_brief(self, text, fence=FENCES[0]):
        self.refresh(extra='\n%s\n%s\n%s\n' % (fence[0], text, fence[1]))
        return 'TASK-k1.md'

    def refused(self, path, word, msg):
        return self.assert_refused('L6', path, 'delimiter %s (' % word, msg=msg)

    def clean(self, msg):
        code, report, err = self.lint()
        self.assertEqual((code, [f for f in self.findings(report) if f[0] == 'L6']), (0, []), '%s %s' % (msg, err))

    def reset(self):
        for name in ('run.sh', 'sub/run.sh'):
            if (self.stage / name).exists():
                (self.stage / name).unlink()
        self.refresh()

    def test_p14_p23_unquoted_heredocs_are_refused_in_sh_files_and_every_shell_fence(self):
        for opener, close, prop in (('<<EOF', 'EOF', 'P23'), ('<< EOF', 'EOF', 'P23: a blank after <<'),
                                    ('<<-EOF', '\tEOF', 'P14: <<- is a heredoc'),
                                    ('<<- EOF', '\tEOF', 'P14: <<- is a heredoc')):
            for body in BODIES:
                text = 'cat %s\n%s\n%s\necho after' % (opener, body, close)
                with self.subTest(where='sh', opener=opener, body=body):
                    self.reset()
                    self.refused(self.in_sh(text), 'EOF', prop)
                for fence in FENCES:
                    with self.subTest(where=fence[0], opener=opener, body=body):
                        self.reset()
                        self.refused(self.in_brief(text, fence), 'EOF', '%s, P23: the %s fence is read' % (prop, fence[0]))

    def test_p23_quoted_delimiters_pass(self):
        for opener in ("<<'EOF'", '<<"EOF"', '<<\\EOF', '<<E"OF"', "<<-'EOF'", "<< 'EOF'"):
            for body in BODIES:
                text = 'cat %s\n%s\nEOF\n' % (opener, body)
                with self.subTest(opener=opener, body=body):
                    self.reset()
                    self.in_sh(text)
                    self.clean('P23: a quoted delimiter is never a finding')
                    self.reset()
                    self.in_brief(text)
                    self.clean('P23: a quoted delimiter is never a finding')

    def test_here_strings_arithmetic_and_plain_bodies_pass(self):
        for text in ('cat <<< "$HOME"', 'echo $((1 << 2))', 'x=$(( y <<2 ))', 'cat <<EOF\nplain text\nEOF\n',
                     'cat <<EOF\nno dollar, no backtick\nEOF\necho $HOME'):
            with self.subTest(text=text):
                self.reset()
                self.in_sh(text)
                self.clean('nothing to refuse')

    def test_two_heredocs_on_one_line_take_their_bodies_in_order(self):
        self.reset()
        self.refused(self.in_sh("cat <<A <<'B'\necho $X\nA\necho $Y\nB\n"), 'A', 'the first body is A\'s')
        self.reset()
        found = self.refused(self.in_sh("cat <<'A' <<B\necho $X\nA\necho $Y\nB\n"), 'B', 'the second body is B\'s')
        self.assertFalse([f for f in found if 'delimiter A (' in f[2]], found)

    def test_p30_a_quoted_body_cannot_hide_a_later_unquoted_heredoc(self):
        for opener in ("<<'EOF'", '<<"EOF"', '<<\\EOF', '<<E"OF"'):
            text = 'cat %s\necho $SAFE\nEOF\ncat <<BAD\necho $X\nBAD\n' % opener
            with self.subTest(opener=opener):
                self.reset()
                self.refused(self.in_sh(text), 'BAD', 'P30: the closing line is the unquoted word (N2 b)')

    def test_p30_comments_are_not_scanned(self):
        for text in ('# cat <<EOF\necho $HOME\n', 'echo hi # cat <<EOF\necho $HOME\n', '  #<<EOF\necho `date`\n',
                     'echo hi;# cat <<EOF\necho $HOME\n'):
            with self.subTest(text=text):
                self.reset()
                self.in_sh(text)
                self.clean('P30: text after an unquoted # that starts a word is a comment (N2 a)')
        self.reset()
        self.refused(self.in_sh('echo a#b <<EOF\necho $X\nEOF\n'), 'EOF', 'a # inside a word starts no comment')
        self.reset()
        self.refused(self.in_sh("echo '# not a comment' <<EOF\necho $X\nEOF\n"), 'EOF', 'a quoted # starts no comment')

    def test_the_word_ends_at_a_shell_metacharacter(self):
        for opener in ('<<EOF;', '<<EOF|wc -l', '<<EOF>out.txt', '<<EOF&', '<<EOF)', '<<EOF<in.txt'):
            text = 'cat %s\necho $X\nEOF\n' % opener
            with self.subTest(opener=opener):
                self.reset()
                self.refused(self.in_sh(text), 'EOF', 'N2 c: the word ends at ; | & > < ( )')

    def test_an_unclosed_fence_runs_to_the_end_of_the_brief(self):
        self.reset()
        self.refresh(extra='\n```sh\ncat <<EOF\necho $X\n')
        self.refused('TASK-k1.md', 'EOF', 'P23: an unclosed fence is still read')

    def test_what_is_not_scanned(self):
        self.reset()
        self.refresh(extra='\nText with ```sh cat <<EOF in the middle of a line.\necho $X\nEOF\n')
        self.clean('a ``` in the middle of a line opens nothing')
        self.reset()
        self.refresh(extra='\n```python\ncat <<EOF\necho $X\nEOF\n```\n')
        self.clean('a python fence is not shell')
        self.reset()
        self.put('PLAN.md', '```sh\ncat <<EOF\necho $X\nEOF\n```\n')
        self.put('examples/run.sh', 'cat <<EOF\necho $X\nEOF\n')
        self.put('examples/TASK-old.md', '```sh\ncat <<EOF\necho $X\nEOF\n```\n')
        self.put('script', '#!/bin/sh\ncat <<EOF\necho $X\nEOF\n')
        self.write_sums()
        self.clean('other .md files, examples/ and shebang scripts without .sh are not scanned')
        (self.stage / 'PLAN.md').unlink()
        for name in ('examples/run.sh', 'examples/TASK-old.md', 'script'):
            (self.stage / name).unlink()

    def test_a_sh_file_in_a_subfolder_and_the_line_number(self):
        self.reset()
        found = self.refused(self.in_sh('echo start\n\ncat <<EOF\necho $X\nEOF\n', name='sub/run.sh'), 'EOF', 'P23')
        self.assertTrue([f for f in found if f[1] == 'sub/run.sh' and '(line 3)' in f[2]], found)

    def test_a_sh_file_refused_by_l1_is_not_read(self):
        self.reset()
        self.put('run.sh', 'cat <<EOF\necho $X\nEOF\n')       # unlisted
        found = self.assert_refused('L1', 'run.sh', 'not listed')
        self.assertFalse([f for f in found if f[0] == 'L6'], found)

if __name__ == '__main__':
    unittest.main()
