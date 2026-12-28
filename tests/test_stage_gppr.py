"""Staging a folder for a lane: tools/stage/stage.py task and into (kittrial-gppr slice 1, H1 and H3).

The programs are started as subprocesses and nothing of tools/stage is imported here, so a missing
program is a FAIL and never an ERROR. `sudo` and `ssh` are only ever the stand-ins of StageCase: scripts
in a temporary folder that is first on the child's PATH. They log their arguments and run the command
locally, with a temporary folder as the lane's home. run_program() and probe() assert that both names
resolve to the stand-ins before every run, so no real lane or host can be reached.

StageCase, need() and the source builders are shared by the other test_*_gppr.py files.
"""
import ast
import hashlib
import json
import os
import py_compile
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

KIT = Path(__file__).resolve().parents[1]
STAGE = KIT / 'tools' / 'stage'
sys.path.insert(0, str(KIT / 'tests'))
LINT = KIT / 'tools' / 'stage_lint.py'

POSIX_SKIP_REASON = 'the sudo, ssh and typer stand-ins are POSIX shell scripts, and the lane side is Linux'
posix_only = unittest.skipIf(os.name == 'nt', POSIX_SKIP_REASON)

LANE = 'lane1'

#: Both stand-ins. rules.json names a call as sudo1, ssh2, ... (counted from 1 per program):
#:   before  a shell command run first           exit   do not run the command, exit with this code
#:   front / end  text around its output         middle text put before the second member of its tar stream
#:   code    exit with this code after running it
STAND_IN = r'''
import json, os, subprocess, sys
name, args = sys.argv[1], sys.argv[2:]
base = os.environ['STAND_IN_DIR']
log = os.path.join(base, name + '.log')
with open(log, 'a', encoding='utf-8') as handle:
    handle.write(json.dumps(args) + '\n')
with open(log, encoding='utf-8') as handle:
    call = len(handle.readlines())
with open(os.path.join(base, name + '.pid'), 'w', encoding='utf-8') as handle:
    handle.write(str(os.getpid()))              # of the latest call; the exec below keeps it
with open(os.path.join(base, 'rules.json'), encoding='utf-8') as handle:
    rule = json.load(handle).get('%s%d' % (name, call), {})
env = dict(os.environ)
at = 0
if name == 'sudo':
    while args[at].startswith('-'):
        if args[at] == '-u':
            at += 1
            user = args[at]
        at += 1
    if '-H' in args[:at]:
        env['HOME'] = os.path.join(base, 'homes', user)
    command = args[at:]
else:
    while args[at].startswith('-'):
        at += 2 if args[at] == '-o' else 1
    env['HOME'] = os.path.join(base, 'homes', args[at])
    command = ['sh', '-c', ' '.join(args[at + 1:])]
if 'before' in rule:
    subprocess.run(['sh', '-c', rule['before']], check=True)
if 'exit' in rule:
    sys.stderr.write('stand-in %s: call %d refused\n' % (name, call))
    raise SystemExit(rule['exit'])
if not rule:
    os.execvpe(command[0], command, env)        # the common case costs one interpreter start, no more
if not {'front', 'middle', 'end'} & set(rule):
    raise SystemExit(rule.get('code', subprocess.run(command, env=env).returncode))
ran = subprocess.run(command, env=env, stdout=subprocess.PIPE)
out = ran.stdout
if 'middle' in rule:
    import io, tarfile
    with tarfile.open(fileobj=io.BytesIO(out), mode='r:') as archive:
        cut = archive.getmembers()[1].offset
    out = out[:cut] + rule['middle'].encode() + out[cut:]
sys.stdout.buffer.write(rule.get('front', '').encode() + out + rule.get('end', '').encode())
sys.stdout.buffer.flush()
raise SystemExit(rule.get('code', ran.returncode))
'''


def digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def snapshot(root):
    """Every entry below root: kind, mode, time and content."""
    root = Path(root)
    found = {}
    for path in [root] + sorted(root.rglob('*')):
        info = path.lstat()
        found[str(path.relative_to(root))] = (info.st_mode, info.st_mtime_ns,
                                              path.read_bytes() if stat.S_ISREG(info.st_mode) else None)
    return found


def tree(root):
    """The files below root, relative with '/'."""
    return sorted(path.relative_to(root).as_posix() for path in Path(root).rglob('*') if path.is_file())


def listed(sums):
    """The paths a sums file lists, without a leading ./ ."""
    lines = Path(sums).read_text(encoding='utf-8').splitlines()
    return sorted(line[66:][2:] if line[66:].startswith('./') else line[66:] for line in lines)


def write_sums(root, names=None, name='SHA256SUMS'):
    root = Path(root)
    names = [each for each in tree(root) if each != name] if names is None else names
    text = ''.join('%s  ./%s\n' % (digest(root / each), each) for each in names)
    (root / name).write_text(text, encoding='utf-8', newline='\n')


def runs(pid):
    """Whether the process pid is there and is not a zombie."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    try:
        return Path('/proc/%d/stat' % pid).read_text(encoding='utf-8').rpartition(')')[2].split()[0] != 'Z'
    except FileNotFoundError:                       # just gone, or a platform without /proc
        return not Path('/proc/self/stat').exists()
    except ProcessLookupError:
        return False


def unlock(root):
    for path, _, _ in os.walk(root):
        os.chmod(path, 0o700)


def write_script(path, body):
    path.write_text('#!/bin/sh\n%s\n' % body, encoding='utf-8', newline='\n')
    path.chmod(0o755)


def make_stand_ins(base):
    """The stand-ins for sudo, ssh and python3 in base/bin, and an environment with them first on PATH."""
    (base / 'bin').mkdir(parents=True)
    (base / 'stand_in.py').write_text(STAND_IN, encoding='utf-8')
    for name in ('sudo', 'ssh'):
        write_script(base / 'bin' / name, 'exec %s -I -S %s %s "$@"' % (
            shlex.quote(sys.executable), shlex.quote(str(base / 'stand_in.py')), name))
        if os.name == 'nt':                         # only for a probe: which() needs a suffix there
            (base / 'bin' / (name + '.bat')).write_text('@exit /b 99\n', encoding='utf-8')
    write_script(base / 'bin' / 'python3', 'printf "%%s\\n" "$*" >> %s; exec %s "$@"' % (
        shlex.quote(str(base / 'python3.log')), shlex.quote(sys.executable)))
    (base / 'rules.json').write_text('{}', encoding='utf-8')
    return dict(os.environ, PATH=str(base / 'bin') + os.pathsep + os.environ.get('PATH', os.defpath),
                STAND_IN_DIR=str(base), PYTHONDONTWRITEBYTECODE='1')


def check_stand_ins(case, env, base):
    """Fail, before anything is started, unless sudo and ssh are the stand-ins of base."""
    for name in ('sudo', 'ssh'):
        wanted = str(base / 'bin' / name) + ('.bat' if os.name == 'nt' else '')
        case.assertEqual(os.path.normcase(shutil.which(name, path=env['PATH']) or ''), os.path.normcase(wanted),
                         '%s is not the stand-in: nothing was run' % name)


def probe(case, argv):
    """Start a program of tools/stage outside a StageCase: with stand-ins of its own, which are looked at first."""
    with tempfile.TemporaryDirectory(prefix='gppr-') as folder:
        base = Path(folder).resolve() / 'standins'
        env = make_stand_ins(base)
        check_stand_ins(case, env, base)
        return subprocess.run([str(each) for each in argv], env=env, stdin=subprocess.DEVNULL,
                              capture_output=True, text=True)


#: The commands need() has found already, so that it asks once.
FOUND = set()


def need(case, name, *words):
    """Fail (never error) when a program of tools/stage, or one command of it, is not there."""
    if not (STAGE / name).is_file():
        case.fail('tools/stage/%s is not there' % name)
    if words and (name, words) not in FOUND:
        if probe(case, [sys.executable, STAGE / name] + list(words) + ['--help']).returncode:
            case.fail('tools/stage/%s has no command %s' % (name, ' '.join(words)))
        FOUND.add((name, words))


class StageCase(unittest.TestCase):
    """A temporary folder with stand-ins for sudo and ssh, and a home folder for each stand-in lane or host."""

    maxDiff = None

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix='gppr-')).resolve()     # physical: the tools record physical paths
        self.addCleanup(shutil.rmtree, str(self.tmp))
        self.addCleanup(unlock, str(self.tmp))
        self.base = self.tmp / 'standins'
        self.bin = self.base / 'bin'
        self.env = make_stand_ins(self.base)
        self.home = self.base / 'homes' / LANE
        self.home.mkdir(parents=True)
        self.source = self.tmp / 'source'
        self.receipt = self.tmp / 'job.receipt'

    def script(self, path, body):
        write_script(path, body)

    def rules(self, rules):
        (self.base / 'rules.json').write_text(json.dumps(rules), encoding='utf-8')

    def state(self):
        """snapshot() of the whole temporary folder but the stand-ins' own logs and rules."""
        return {name: each for name, each in snapshot(self.tmp).items() if name.split(os.sep)[0] != 'standins'}

    def calls(self, name):
        log = self.base / (name + '.log')
        if name == 'python3':                       # the python3 stand-in logs its arguments as one line
            return log.read_text(encoding='utf-8').splitlines() if log.exists() else []
        return [json.loads(line) for line in log.read_text(encoding='utf-8').splitlines()] if log.exists() else []

    def forget_calls(self):
        for name in ('sudo', 'ssh', 'python3'):
            if (self.base / (name + '.log')).exists():
                (self.base / (name + '.log')).unlink()

    def run_program(self, argv, **options):
        """Run argv with the stand-ins first on PATH, and only if sudo and ssh are the stand-ins."""
        check_stand_ins(self, self.env, self.base)
        options = dict({'stdout': subprocess.PIPE, 'stderr': subprocess.PIPE, 'cwd': str(self.tmp)}, **options)
        return subprocess.run([str(each) for each in argv], env=self.env, stdin=subprocess.DEVNULL, text=True,
                              **options)

    def first_on_path(self, name, body):
        """A stand-in for the program `name`, for the far side too, after sudo and ssh on PATH. Its folder."""
        folder = Path(tempfile.mkdtemp(prefix='late-', dir=str(self.base)))
        self.script(folder / name, body)
        self.env['PATH'] = self.env['PATH'].replace(str(self.bin), str(self.bin) + os.pathsep + str(folder), 1)
        return folder

    def fails_at_the_end(self, name, when):
        """Put a stand-in for `name` on PATH: the real one does all its work, and then its exit code is 1 where the
        shell pattern `when` fits its arguments. Its folder; the file ran is there once it has failed."""
        real = shutil.which(name)
        folder = self.first_on_path(name, 'true')
        self.script(folder / name, '%s "$@" || exit; case " $* " in %s) : > %s; exit 1 ;; esac' % (
            shlex.quote(real), when, shlex.quote(str(folder / 'ran'))))
        return folder

    def program(self, name, *args):
        return self.run_program([sys.executable, STAGE / name] + list(args))

    def hanging(self, program, args, killable=True, limit=2, hangs='the check of what arrived',
                name='sha256sum', body='exec sleep 60'):
        """Run program with a far-side sha256sum (or `name`, which runs `body`) that never ends, and `limit` seconds
        for that check. With hangs='the copy' it is COPY_LIMIT that is set, for the one copy of the run.

        The seam is the constant ASK_LIMIT of stagelib, set in the child just before the check whose name begins
        with `hangs`: every other check keeps the real limit, so a loaded host cannot time it out.
        killable=False stands for the real sudo, which runs as root: the PM's account may not send it a signal.
        Returns (exit code, stderr).
        self.outlived: whether the sudo or ssh that hung still ran 5 seconds after the program had ended.
        """
        late = Path(tempfile.mkdtemp(prefix='late-', dir=str(self.tmp)))
        self.script(late / name, ': > %s; %s' % (shlex.quote(str(late / 'ran')), body))
        env = dict(self.env, PATH=str(self.bin) + os.pathsep + str(late) + os.pathsep + self.env['PATH'])
        check_stand_ins(self, env, self.base)
        code = ('import subprocess, sys\n'
                'sys.path.insert(0, sys.argv[1])\n'
                'import stagelib\n'
                'def ask(argv, what, real=stagelib.ask, usual=stagelib.ASK_LIMIT):\n'
                '    stagelib.ASK_LIMIT = float(sys.argv[2]) if what.startswith(sys.argv[5]) else usual\n'
                '    return real(argv, what)\n'
                'stagelib.ask = ask\n'
                'if sys.argv[5] == "the copy":\n'
                '    stagelib.COPY_LIMIT = float(sys.argv[2])\n'
                'if sys.argv[3] == "unkillable":\n'
                '    def refuse(self, number):\n'
                '        raise PermissionError(1, "Operation not permitted")\n'
                '    subprocess.Popen.send_signal = refuse\n'
                'sys.exit(__import__(sys.argv[4]).main(sys.argv[6:]))\n')
        argv = [sys.executable, '-c', code, STAGE, limit, 'killable' if killable else 'unkillable', program,
                hangs] + args
        with open(self.tmp / 'stderr', 'w+', encoding='utf-8') as told:     # a pipe would wait for the sleep too
            process = subprocess.Popen([str(each) for each in argv], env=env, cwd=str(self.tmp), text=True,
                                       stdin=subprocess.DEVNULL, stdout=told, stderr=told, start_new_session=True)
            try:
                code = process.wait(timeout=limit + 25)      # less than the sleep
                child = int((self.base / ('sudo.pid' if program == 'stage' else 'ssh.pid')).read_text())
                for _ in range(50 if killable else 0):
                    if not runs(child):
                        break
                    time.sleep(0.1)
                self.outlived = runs(child)
            except subprocess.TimeoutExpired:
                code = None
            finally:
                try:
                    os.killpg(process.pid, signal.SIGKILL)      # the sleep, and whatever else is left of it
                except ProcessLookupError:                      # nothing is
                    pass
                process.wait()
            told.seek(0)
            text = told.read()
        self.assertTrue((late / 'ran').exists(), 'the far-side %s did not run: %s' % (name, text))
        self.assertIsNotNone(code, 'it still hangs after the limit')
        return code, text

    def fill(self, sums=True):
        """A source with a brief, a nested folder with its own sums files, and (by default) a top-level SHA256SUMS."""
        nested = self.source / 'candidate'
        nested.mkdir(parents=True)
        (self.source / 'TASK-x.md').write_text('# Task\n', encoding='utf-8')
        (self.source / 'two words.txt').write_text('two\n', encoding='utf-8')
        (nested / 'file.txt').write_text('nested\n', encoding='utf-8')
        write_sums(nested)
        (nested / 'SHA256SUMS.stage').write_text('a nested file of that name\n', encoding='utf-8')
        if sums:
            write_sums(self.source)
        return self.source

    def task(self, *extra, name='job', user=LANE, source=None):
        return self.program('stage.py', 'task', '--user=' + user, '--task=' + name,
                            '--receipt', self.receipt, *extra, source or self.source)

    def into(self, dest, *extra):
        return self.program('stage.py', 'into', '--user', LANE, '--dest=%s' % dest,
                            '--receipt', self.receipt, *extra, self.source)

    def assertRan(self, ran):
        self.assertEqual(ran.returncode, 0, ran.stderr)
        return ran

    def assertRefused(self, ran, *words):
        """Non-zero, a reason on stderr, not a byte on stdout, and no traceback."""
        self.assertNotEqual(ran.returncode, 0, ran.stdout)
        self.assertEqual(ran.stdout, '')
        self.assertNotIn('Traceback', ran.stderr)
        self.assertNotIn('usage:', ran.stderr)
        self.assertNotEqual(ran.stderr.strip(), '')
        for word in words:
            self.assertIn(word, ran.stderr)
        return ran


@posix_only
class StageTests(StageCase):
    """H1: a stage is whole and checked, or it is refused and nothing stands under the final name."""

    def setUp(self):
        need(self, 'stage.py', 'type')              # --receipt, which every stage here passes, came with it
        super().setUp()
        self.job = self.home / 'work' / 'job'

    def test_task_makes_the_whole_folder_and_prints_one_line(self):
        self.fill()
        ran = self.assertRan(self.task())
        inside = self.job / 'in'
        self.assertEqual(sorted(p.name for p in self.job.iterdir()), ['in', 'out', 'work'])
        self.assertTrue((self.job / 'work' / 'tmp').is_dir())
        self.assertEqual(ran.stdout, 'staged %s stage=%s files=5\n'
                         % (inside, digest(inside / 'SHA256SUMS.stage')[:8]))
        self.assertEqual(sorted(p.name for p in (self.home / 'work').iterdir()), ['job'])   # no partial folder left
        for path in [inside] + list(inside.rglob('*')):
            self.assertEqual(path.stat().st_mode & 0o222, 0, path)
        for name in ('out', 'work/tmp'):
            self.assertTrue((self.job / name).stat().st_mode & 0o200, name)
        self.assertEqual(len(self.calls('sudo')), 3)
        self.assertEqual(self.calls('ssh'), [])

    def test_the_tar_call_runs_tar_and_nothing_else(self):
        self.fill()
        self.assertRan(self.task())
        call = self.calls('sudo')[1]
        self.assertEqual(call[:8], ['-n', '-H', '-u', LANE, 'tar', '-xf', '-', '-C'])
        self.assertEqual(len(call), 9)

    @unittest.skipIf(hasattr(os, 'geteuid') and os.geteuid() == 0, 'root writes into a read-only folder')
    def test_a_read_only_source_stages_and_is_unchanged(self):
        self.fill()
        for path in [self.source] + list(self.source.rglob('*')):
            path.chmod(path.stat().st_mode & ~0o222)
        before = snapshot(self.source)
        self.assertRan(self.task())
        self.assertEqual(snapshot(self.source), before)

    def test_a_writable_source_is_unchanged_too(self):
        self.fill()
        before = snapshot(self.source)
        self.assertRan(self.into(self.home / 'dest'))
        self.assertEqual(snapshot(self.source), before)

    def test_every_failure_is_refused_with_nothing_under_the_final_name(self):
        each = 'for p in %s/.job.partial-*; do %%s; done' % shlex.quote(str(self.home / 'work'))
        cases = [
            ('sudo fails at the first call', {'sudo1': {'exit': 1}}, 'free failed (exit 1)'),
            ('the first answer has another line in front', {'sudo1': {'front': 'welcome\n'}}, 'unexpected answer'),
            ('the first answer has another line at the end', {'sudo1': {'end': 'bye\n'}}, 'unexpected answer'),
            ('sudo fails at the tar call', {'sudo2': {'exit': 1}}, 'the copy failed (exit 1)'),
            ('tar unpacks and then fails', {'sudo2': {'code': 2}}, 'the copy failed (exit 2)'),
            ('sudo fails at the check', {'sudo3': {'exit': 1}}, 'arrived failed (exit 1)'),
            ('a file changed on the way', {'sudo3': {'before': each % 'echo x >> "$p/in/TASK-x.md"'}},
             'does not verify'),
            ('a file was lost on the way', {'sudo3': {'before': each % 'rm -f "$p/in/TASK-x.md"'}}, 'does not verify'),
            ('a file was added on the way', {'sudo3': {'before': each % 'echo x > "$p/in/more"'}},
             '7 files arrived, 6 were sent'),
        ]
        self.fill()
        for name, rules, reason in cases:
            with self.subTest(name):
                self.forget_calls()
                self.rules(rules)
                self.assertRefused(self.task(), reason)
                self.assertFalse(self.job.exists())
        self.forget_calls()
        self.rules({})
        self.assertRan(self.task())                 # what the failures left behind never blocks a retry

    def test_a_destination_that_appears_before_the_rename_is_a_clash(self):
        """Item 5 (S2), mutant R7 (no CLASH check just before mv -T): mv -T would put the new folder over an
        empty folder that appeared meanwhile, and fails with another reason over a file or a link."""
        self.fill()
        for number, (what, make, check) in enumerate((
                ('an empty folder', 'mkdir %s', lambda job: self.assertEqual(list(job.iterdir()), [])),
                ('a file', 'echo theirs > %s',
                 lambda job: self.assertEqual(job.read_text(encoding='utf-8'), 'theirs\n')),
                ('a link', 'ln -s nowhere %s', lambda job: self.assertEqual(os.readlink(job), 'nowhere')))):
            with self.subTest(what):
                job = self.home / 'work' / ('job%d' % number)      # a fresh folder: no failure can cascade
                self.receipt = self.tmp / ('job%d.receipt' % number)
                self.forget_calls()
                self.rules({'sudo3': {'before': make % shlex.quote(str(job))}})
                self.assertRefused(self.task(name=job.name), 'CLASH', str(job), 'appeared')
                check(job)
                self.assertFalse(self.receipt.exists())

    def test_a_failed_partial_folder_is_named_and_left(self):
        self.fill()
        self.rules({'sudo3': {'exit': 1}})
        ran = self.assertRefused(self.task())
        left = [p for p in (self.home / 'work').iterdir()]
        self.assertEqual(len(left), 1)
        self.assertIn(str(left[0]), ran.stderr)

    def test_a_failed_sudo_is_not_read_as_absent(self):
        """K5: the CLASH test must be answered; a sudo that fails answers nothing, and no tar may follow."""
        self.fill()
        self.rules({'sudo1': {'exit': 1}})
        self.assertRefused(self.task())
        self.assertEqual(len(self.calls('sudo')), 1)

    def test_a_far_side_check_that_hangs_is_refused_after_the_limit(self):
        """r3 item 5 (S3): also when sudo cannot be killed, as it runs as root."""
        self.fill()
        for killable in (True, False):
            with self.subTest(killable=killable):
                self.job = self.home / 'work' / ('job%d' % killable)
                code, told = self.hanging('stage', ['task', '--user', LANE, '--task', self.job.name, '--receipt',
                                                    self.receipt, self.source], killable)
                self.assertEqual(code, 1, told)
                self.assertIn('the check of what arrived', told)
                self.assertIn('no answer within 2 seconds', told)
                self.assertNotIn('Traceback', told)
                self.assertNotIn('staged ', told)
                self.assertFalse(self.receipt.exists())

    def test_a_sudo_that_can_be_killed_is_gone_after_the_limit(self):
        """r4 S3, mutant RM5 (no kill): hanging() looks before it kills what is left itself. r5 S4: a first call
        that is slower than the short limit, as on a loaded host, is no failure."""
        self.fill()
        self.rules({'sudo1': {'before': 'sleep 3'}})
        code, told = self.hanging('stage', ['task', '--user', LANE, '--task', 'job', '--receipt', self.receipt,
                                            self.source])
        self.assertEqual(code, 1, told)
        self.assertFalse(self.outlived, 'the sudo that hung still runs')

    #: r8 point 2: what the far-side tar does that never lets the copy end.
    STALLS = (('it reads nothing', 'exec sleep 60'),
              ('it never ends after the last byte', 'cat > /dev/null; exec sleep 60'),
              ('it reads, but too slowly', 'while :; do dd bs=4096 count=1 > /dev/null 2>&1; sleep 0.3; done'))

    def test_a_copy_that_stands_still_is_refused_after_the_limit(self):
        """r8 point 2: a write, the close and the wait have one limit together, also when sudo cannot be killed."""
        self.fill(sums=False)
        (self.source / 'large').write_bytes(b'x' * 1000000)     # more than a pipe holds
        for number, (what, body) in enumerate(self.STALLS):
            for killable in (True, False) if number < 2 else (True,):
                with self.subTest(what, killable=killable):
                    self.forget_calls()
                    job = self.home / 'work' / ('job%d%d' % (number, killable))
                    code, told = self.hanging('stage', ['task', '--user', LANE, '--task', job.name, '--receipt',
                                                        self.receipt, self.source], killable, hangs='the copy',
                                              name='tar', body=body)
                    self.assertEqual(code, 1, told)
                    self.assertIn('the copy: no answer within 2 seconds. Something may still run there', told)
                    self.assertNotIn('Traceback', told)
                    left, = job.parent.glob('.%s.partial-*' % job.name)
                    self.assertIn('left there, for you to remove: %s\n' % left, told)
                    self.assertEqual(len(self.calls('sudo')), 2)
                    self.assertFalse(job.exists())
                    self.assertFalse(self.receipt.exists())
                    if killable:
                        self.assertFalse(self.outlived, 'the sudo that hung still runs')

    def test_a_count_of_the_files_whose_find_or_tr_fails_is_refused(self):
        """r8 point 6: the status of a pipe is that of its last command, so a listing that broke off could pass."""
        self.fill()
        for name, when in (('find', "*' -type f -print0 '*"), ('tr', '*')):
            with self.subTest(name):
                self.job = self.home / 'work' / name
                self.receipt = self.tmp / (name + '.receipt')
                path = self.env['PATH']
                failed = self.fails_at_the_end(name, when)
                ran = self.task(name=name)
                self.env['PATH'] = path
                self.assertTrue((failed / 'ran').exists(), 'the stand-in did not fail')
                self.assertRefused(ran, 'could not be counted')
                self.assertFalse(self.job.exists())
                self.assertFalse(self.receipt.exists())

    def test_the_scratch_folder_never_lies_inside_the_source(self):
        """r8 point 4: TMPDIR may point there. tempfile.gettempdir() alone would write a file there to try it."""
        self.fill()
        (self.source / 'tmp').mkdir()
        (self.tmp / 'linked').symlink_to(self.source / 'tmp')
        scratch = self.tmp / 'scratch'
        scratch.mkdir()
        before = snapshot(self.source)
        for number, place in enumerate((self.source, self.source / 'tmp', self.tmp / 'linked', 'source/tmp')):
            with self.subTest(str(place)):
                self.env['TMPDIR'] = str(place)
                ran = self.task(name='job%d' % number)
                self.assertEqual(snapshot(self.source), before)
                self.assertRefused(ran, 'scratch folder', 'inside the source')
                self.assertEqual(self.calls('sudo'), [])
        for place in (scratch, self.tmp / 'not-there'):     # tempfile passes over a folder that is not there
            with self.subTest(str(place)):
                self.env['TMPDIR'] = str(place)
                self.assertRan(self.task(name='good-' + place.name))
                self.assertEqual(snapshot(self.source), before)
        self.assertEqual(list(scratch.iterdir()), [])
        self.env['TMPDIR'] = str(self.source)               # --keep-stage needs no scratch folder
        self.assertRan(self.into('dest', '--keep-stage', self.tmp / 'kept'))
        self.assertEqual(snapshot(self.source), before)

    def test_a_clash_leaves_the_old_folder_alone(self):
        self.fill()
        for what in ('a folder', 'a file', 'a dangling link'):
            with self.subTest(what):
                self.forget_calls()
                if what == 'a folder':
                    (self.job / 'in').mkdir(parents=True)
                    (self.job / 'in' / 'old').write_text('old', encoding='utf-8')
                elif what == 'a file':
                    self.job.write_text('old', encoding='utf-8')
                else:
                    self.job.symlink_to('nowhere')
                before = snapshot(self.home)
                self.assertRefused(self.task(), 'CLASH', str(self.job))
                self.assertEqual(snapshot(self.home), before)
                self.assertEqual(len(self.calls('sudo')), 1)
                shutil.rmtree(self.job) if self.job.is_dir() else self.job.unlink()

    def test_a_source_that_fails_its_own_sums_never_reaches_the_lane(self):
        self.fill()
        (self.source / 'TASK-x.md').write_text('changed\n', encoding='utf-8')
        self.assertRefused(self.task(), 'TASK-x.md', 'digest differs')
        (self.source / 'TASK-x.md').unlink()
        self.assertRefused(self.task(), 'TASK-x.md', 'missing')
        self.assertEqual(self.calls('sudo'), [])

    def test_sources_that_cannot_travel_checked_are_refused(self):
        def fifo(root):
            if not hasattr(os, 'mkfifo'):
                self.skipTest('this platform has no os.mkfifo')
            os.mkfifo(root / 'pipe')

        def unreadable(root):
            (root / 'closed').write_text('x', encoding='utf-8')
            (root / 'closed').chmod(0)

        cases = {
            'symbolic link': lambda root: (root / 'link').symlink_to('TASK-x.md'),
            'neither a file nor a folder': fifo,
            'control character': lambda root: (root / 'a\nb').write_text('x', encoding='utf-8'),
            'backslash': lambda root: (root / 'a\\b').write_text('x', encoding='utf-8'),
            'closed': unreadable,
        }
        if hasattr(os, 'geteuid') and os.geteuid() == 0:
            del cases['closed']                     # root reads every file
        for number, (word, spoil) in enumerate(cases.items()):
            with self.subTest(word):
                self.source = self.tmp / ('source-%d' % number)     # a fresh folder: no failure can cascade
                self.fill(sums=False)
                spoil(self.source)
                self.assertRefused(self.task(), word)
        self.source = self.tmp / 'source-empty'
        self.source.mkdir()
        self.assertRefused(self.task(), 'no files')
        write_sums(self.source, [])
        self.assertRefused(self.task())
        self.assertRefused(self.task(source=self.tmp / 'not-there'))
        self.assertEqual(self.calls('sudo'), [])

    def test_names_that_would_leave_their_place_are_refused(self):
        self.fill()
        for name in ('', '.', '..', 'a/b', '../x', '-x', 'a b'):
            with self.subTest(task=name):
                self.assertRefused(self.task(name=name), 'task folder name')
        for dest in ('', '/', '~/x', 'a/../../x', '/a/../b', 'a\nb'):
            with self.subTest(dest=dest):
                self.assertRefused(self.into(dest))
        for user in ('', '-u', '#0', 'a b'):
            with self.subTest(user=user):
                self.assertRefused(self.task(user=user), 'user name')
        self.assertEqual(self.calls('sudo'), [])

    def test_a_destination_is_an_argument_and_never_shell_text(self):
        self.fill()
        dest = self.home / 'far' / "it's $(touch hit) `touch hit`; x"
        self.assertRan(self.into(dest))
        self.assertTrue((dest / 'TASK-x.md').is_file())
        self.assertEqual([p for p in self.tmp.rglob('hit')], [])

    def test_into_takes_a_path_from_the_lanes_home(self):
        self.fill()
        ran = self.assertRan(self.into('some/place'))
        self.assertIn(str(self.home / 'some' / 'place'), ran.stdout)
        self.assertTrue((self.home / 'some' / 'place' / 'TASK-x.md').is_file())

    def test_keep_stage_keeps_what_was_sent(self):
        self.fill()
        kept = self.tmp / 'stages' / 'one'
        self.assertRan(self.into(self.home / 'dest', '--keep-stage', kept))
        self.assertEqual(tree(kept), tree(self.home / 'dest'))
        self.assertEqual(digest(kept / 'SHA256SUMS.stage'), digest(self.home / 'dest' / 'SHA256SUMS.stage'))
        self.assertEqual((kept / 'TASK-x.md').stat().st_mode & 0o222, 0)
        before = snapshot(kept)
        self.assertRefused(self.into(self.home / 'dest2', '--keep-stage', kept), str(kept))
        self.assertEqual(snapshot(kept), before)

    def test_keep_stage_is_gone_after_a_failure_so_the_retry_works(self):
        self.fill()
        kept = self.tmp / 'one'
        self.rules({'sudo3': {'exit': 1}})
        self.assertRefused(self.into(self.home / 'dest', '--keep-stage', kept))
        self.assertFalse(kept.exists())
        self.rules({})
        self.assertRan(self.into(self.home / 'dest', '--keep-stage', kept))

    def test_keep_stage_is_taken_without_trailing_slashes(self):
        """Item 3 (M3)."""
        self.fill()
        kept = self.tmp / 'stages' / 'one'
        self.assertRan(self.into(self.home / 'dest', '--keep-stage', str(kept) + '//'))
        self.assertEqual(tree(kept), tree(self.home / 'dest'))

    def test_a_keep_stage_that_names_no_new_folder_is_refused_before_anything(self):
        """Item 3 (M3): empty, ., .., / and the like; the folders stay as they are."""
        self.fill()
        for keep in ('', '.', '..', '/', '//', 'a/.', 'a/..', 'a/./', str(self.tmp) + '/..'):
            with self.subTest(keep=keep):
                before = self.state()
                self.assertRefused(self.into(self.home / 'dest', '--keep-stage', keep), 'the path of a new folder')
                self.assertEqual(self.calls('sudo'), [])
                self.assertEqual(self.state(), before)

    def test_the_receipt_may_not_sit_inside_the_keep_stage_folder(self):
        """Item 3 (M3)."""
        self.fill()
        kept = self.tmp / 'mykeep'
        for receipt, word in ((kept / 'r', 'not a folder that is there'), (kept, 'inside'),
                              (kept / 'sub' / 'r', 'not a folder that is there')):
            with self.subTest(str(receipt)):
                self.receipt = receipt
                self.assertRefused(self.into(self.home / 'dest', '--keep-stage', kept), word)
                self.assertFalse(kept.exists())
                self.assertEqual(self.calls('sudo'), [])

    def test_a_keep_stage_below_the_receipt_is_refused_before_anything(self):
        """Item 3 (M3, outside attack r2): --receipt R --keep-stage R/k was found only when the receipt was written."""
        self.fill()
        for keep in (Path(str(self.receipt)) / 'k', Path(str(self.receipt)) / 'a' / 'k'):
            with self.subTest(str(keep)):
                before = self.state()
                self.assertRefused(self.into('dest', '--keep-stage', keep), 'inside')
                self.assertEqual(self.calls('sudo'), [])
                self.assertEqual(self.state(), before)

    def test_a_keep_stage_or_receipt_below_a_file_is_refused_before_anything(self):
        """Item 3 (outside attack r2): a parent that is a file is an argument error too."""
        self.fill()
        (self.tmp / 'a-file').write_text('x', encoding='utf-8')
        for extra in (['--keep-stage', self.tmp / 'a-file' / 'k'], ['--keep-stage', self.tmp / 'a-file' / 'b' / 'k']):
            with self.subTest(str(extra[-1])):
                before = self.state()
                self.assertRefused(self.into('dest', *extra), 'cannot be made', 'a-file')
                self.assertEqual(self.calls('sudo'), [])
                self.assertEqual(self.state(), before)
        self.receipt = self.tmp / 'a-file' / 'r'
        self.assertRefused(self.task(), 'is not a folder that is there', 'a-file')

    def test_a_refused_run_leaves_no_new_folder(self):
        """Item 3 (M3): every argument is checked before anything is made or removed; what was made goes again."""
        self.fill()
        before = self.state()
        for name in ('a/b', ''):
            with self.subTest(task=name):
                self.assertRefused(self.task(name=name), 'task folder name')
                self.assertEqual(self.state(), before)
        for rules in ({'sudo1': {'exit': 1}}, {'sudo2': {'exit': 1}}, {'sudo3': {'exit': 1}}):
            with self.subTest(rules):
                self.rules(rules)
                self.assertRefused(self.into('dest', '--keep-stage', self.tmp / 'k1' / 'k2' / 'S'))
                self.assertFalse((self.tmp / 'k1').exists())

    def test_nothing_is_written_inside_the_source(self):
        self.fill()
        self.assertRefused(self.into(self.home / 'dest', '--keep-stage', self.source / 'kept'), 'inside')
        self.assertFalse((self.source / 'kept').exists())


@posix_only
class LinkTests(StageCase):
    """Item 2 (M2): nothing lands outside the lane's home folder, and no link below it is followed.

    Each refusal comes from the first call, before anything is unpacked: the folder outside is unchanged and
    holds no partial folder, and there is no tar call.
    """

    def setUp(self):
        need(self, 'stage.py', 'type')
        super().setUp()
        self.fill()
        self.outside = self.tmp / 'outside'
        self.outside.mkdir()
        (self.outside / 'keep.txt').write_text('mine\n', encoding='utf-8')

    def assertNothingOutside(self, run, *words):
        """run() is refused, and leaves the folder outside as it was before it."""
        before = snapshot(self.outside)
        self.assertRefused(run(), *words)
        self.assertEqual(snapshot(self.outside), before)
        self.assertEqual(len(self.calls('sudo')), 1, 'more than the first call ran')
        self.assertFalse(self.receipt.exists())

    def test_task_refuses_a_work_folder_that_is_a_link(self):
        (self.home / 'work').symlink_to(self.outside)
        self.assertNothingOutside(self.task, 'link')

    def test_into_refuses_a_link_anywhere_below_the_home_folder(self):
        for dest, link in (('linkdir/landed', 'linkdir'), ('a/linkdir/b/landed', 'a/linkdir'),
                           (str(self.home / 'linkdir' / 'landed'), 'linkdir')):
            with self.subTest(dest):
                self.forget_calls()
                (self.home / link).parent.mkdir(parents=True, exist_ok=True)
                (self.home / link).symlink_to(self.outside)
                try:
                    self.assertNothingOutside(lambda: self.into(dest), 'link')
                finally:
                    (self.home / link).unlink()

    def test_into_refuses_a_destination_outside_the_home_folder(self):
        for dest in (self.outside / 'landed', self.outside / 'new' / 'landed'):
            with self.subTest(str(dest)):
                self.forget_calls()
                self.assertNothingOutside(lambda: self.into(dest), 'home folder')

    def test_a_partial_folder_swapped_for_a_link_is_refused(self):
        """Item 2 (M2, outside attack r2): between the first call and the tar call the lane, which owns the
        partial folder, puts a link to a folder outside in its place. Nothing may get the final name."""
        for number, (run, final, inner) in enumerate((
                (lambda: self.into('landed0'), self.home / 'landed0', ''),
                (lambda: self.task(name='job1'), self.home / 'work' / 'job1', ''),
                (lambda: self.task(name='job2'), self.home / 'work' / 'job2', '/in'))):
            with self.subTest(str(final.name)):
                self.forget_calls()
                target = self.outside / ('t%d' % number)
                target.mkdir()
                if final.parent.name == 'work':
                    (target / 'in').mkdir()             # what tar unpacks into, so that the swap reaches the check
                swap = ('for p in %s/.%s.partial-*; do mv "$p$1" "$p.moved"; ln -s %s "$p$1"; done' % (
                    shlex.quote(str(final.parent)), final.name, shlex.quote(str(target / inner.strip('/')))
                    if inner else shlex.quote(str(target))))
                self.rules({'sudo2': {'before': 'set -- %s; %s' % (shlex.quote(inner), swap)}})
                self.assertRefused(run(), 'not where it was looked at')
                self.assertFalse(os.path.lexists(final), 'something got the final name')
                self.assertFalse(self.receipt.exists())

    def test_an_in_folder_swapped_for_a_link_at_the_rename_is_refused(self):
        """Item 2 (outside attack r2, re-check): the lane swaps partial/in for a link after the last check and
        before mv. Here a one-shot mv first on the PATH there does the swap, then the real mv runs."""
        late = self.tmp / 'late'
        late.mkdir()
        target = self.outside / 'in'
        target.mkdir()
        real = shutil.which('mv')
        self.script(late / 'mv', 'if [ ! -e %(flag)s ]; then : > %(flag)s; p=$3\n'
                    '  %(mv)s -- "$p/in" "$p/in.moved"; ln -s %(target)s "$p/in"; fi\nexec %(mv)s "$@"' % {
                        'flag': shlex.quote(str(late / 'done')), 'mv': shlex.quote(real),
                        'target': shlex.quote(str(target))})
        self.env['PATH'] = self.env['PATH'].replace(str(self.bin), str(self.bin) + ':' + str(late), 1)
        self.assertRefused(self.task(), 'not where it was looked at')
        self.assertTrue((late / 'done').exists(), 'the swap did not run')
        self.assertFalse(self.receipt.exists())

    def test_a_home_folder_reached_through_a_link_stages_by_its_physical_path(self):
        real = self.tmp / 'real-home'
        real.mkdir()
        (self.base / 'homes' / 'lane3').symlink_to(real)
        ran = self.assertRan(self.task(user='lane3'))
        inside = real / 'work' / 'job' / 'in'
        self.assertTrue((inside / 'TASK-x.md').is_file())
        self.assertEqual(ran.stdout, 'staged %s stage=%s files=5\n' % (inside, digest(inside / 'SHA256SUMS.stage')[:8]))
        self.assertEqual(json.loads(self.receipt.read_text(encoding='utf-8'))['dest'], str(inside))
        gate = self.program('stage.py', 'type', '--user', 'lane3', '--dest', 'work/job/in', '--receipt',
                            self.receipt, '--', 'sh', '-c', 'exit 9')
        self.assertEqual(gate.returncode, 9, gate.stderr)


@posix_only
class SumsTests(StageCase):
    """H3: only the source's own top-level SHA256SUMS stays behind."""

    def setUp(self):
        need(self, 'stage.py', 'type')              # --receipt, which every stage here passes, came with it
        super().setUp()

    def both(self):
        """Stage the source with task and with into; the two staged folders."""
        self.assertRan(self.task())
        self.assertRan(self.into(self.home / 'dest'))
        return [self.home / 'work' / 'job' / 'in', self.home / 'dest']

    def test_nested_sums_files_arrive_and_are_listed(self):
        self.fill()
        (self.source / 'SHA256SUMS.stage').write_text('from an older stage\n', encoding='utf-8')
        expected = ['TASK-x.md', 'candidate/SHA256SUMS', 'candidate/SHA256SUMS.stage', 'candidate/file.txt',
                    'two words.txt']
        for staged in self.both():
            with self.subTest(staged.name):
                self.assertEqual(listed(staged / 'SHA256SUMS.stage'), expected)
                self.assertEqual(tree(staged), sorted(expected + ['SHA256SUMS.stage']))
                self.assertEqual((staged / 'candidate' / 'SHA256SUMS').read_bytes(),
                                 (self.source / 'candidate' / 'SHA256SUMS').read_bytes())
                ran = subprocess.run(['sha256sum', '-c', '--strict', '--quiet', 'SHA256SUMS.stage'],
                                     cwd=str(staged), capture_output=True, text=True)
                self.assertEqual((ran.returncode, ran.stdout), (0, ''))

    def test_every_line_of_the_stage_sums_names_its_file_with_dot_slash(self):
        """Item 1: a file named - verifies too (sha256sum reads a bare - from stdin)."""
        self.fill()
        (self.source / '-').write_text('hyphen\n', encoding='utf-8')
        write_sums(self.source)
        for staged in self.both():
            with self.subTest(staged.name):
                lines = (staged / 'SHA256SUMS.stage').read_text(encoding='utf-8').splitlines()
                self.assertIn('./-', [line[66:] for line in lines])
                for line in lines:
                    self.assertRegex(line, r'\A[0-9a-f]{64}  \./')
                ran = subprocess.run(['sha256sum', '-c', '--strict', '--quiet', 'SHA256SUMS.stage'],
                                     cwd=str(staged), stdin=subprocess.DEVNULL, capture_output=True, text=True)
                self.assertEqual((ran.returncode, ran.stdout), (0, ''), ran.stderr)

    def test_a_source_without_top_level_sums_stages(self):
        self.fill(sums=False)
        for staged in self.both():
            self.assertIn('candidate/SHA256SUMS', listed(staged / 'SHA256SUMS.stage'))

    def test_require_sums_makes_the_missing_file_an_error(self):
        self.fill(sums=False)
        self.assertRefused(self.task('--require-sums'), 'SHA256SUMS')
        self.assertEqual(self.calls('sudo'), [])
        write_sums(self.source)
        self.assertRan(self.task('--require-sums'))

    def test_sums_that_list_themselves_are_refused_by_name(self):
        self.fill()
        sums = self.source / 'SHA256SUMS'
        sums.write_text(sums.read_text(encoding='utf-8') + '%s  ./SHA256SUMS\n' % hashlib.sha256(b'').hexdigest(),
                        encoding='utf-8')
        self.assertRefused(self.task(), 'SHA256SUMS lists itself', 'egenerate')

    def test_files_the_sums_do_not_list_are_counted_and_covered(self):
        self.fill()
        (self.source / 'extra.txt').write_text('extra\n', encoding='utf-8')
        ran = self.assertRan(self.task())
        self.assertIn('1 file', ran.stderr)
        self.assertIn('extra.txt', listed(self.home / 'work' / 'job' / 'in' / 'SHA256SUMS.stage'))

    def test_a_malformed_sums_file_is_refused(self):
        self.fill()
        for text in ('', 'not a sums line\n', '%s  /etc/hosts\n' % ('0' * 64)):
            with self.subTest(text):
                (self.source / 'SHA256SUMS').write_text(text, encoding='utf-8')
                self.assertRefused(self.task(), 'SHA256SUMS')

    def test_a_staged_folder_passes_rule_l1_of_the_stage_lint(self):
        """C2: exactly one top-level sums file, every file listed. The lint is run, not copied."""
        self.fill()
        for staged in self.both():
            with self.subTest(staged.name):
                ran = subprocess.run([sys.executable, str(LINT), str(staged), '--json'],
                                     capture_output=True, text=True)
                self.assertIn(ran.returncode, (0, 1), ran.stderr)
                findings = json.loads(ran.stdout)['findings']
                self.assertEqual([each for each in findings if each['rule'] == 'L1'], [])


@posix_only
class PlatformTests(unittest.TestCase):
    """Item 8 (W-1): a POSIX platform may lack os.mkfifo or os.geteuid. The tests that use them must skip
    that part there, and one failing subtest must not break the next one through a shared folder."""

    def test_the_tests_skip_where_os_lacks_mkfifo_and_geteuid(self):
        need(self, 'stage.py', 'type')
        code = ('import os, sys, unittest\n'
                'del os.mkfifo, os.geteuid\n'
                'sys.path.insert(0, sys.argv[1])\n'
                'unittest.main(module=None, argv=["unittest", "-v"] + sys.argv[2:])\n')
        ran = subprocess.run([sys.executable, '-c', code, str(KIT / 'tests'),
                              'test_stage_gppr.StageTests.test_sources_that_cannot_travel_checked_are_refused',
                              'test_stage_gate_gppr.ReceiptTests.'
                              'test_a_receipt_that_could_not_be_written_is_refused_before_the_stage'],
                             cwd=str(KIT), stdin=subprocess.DEVNULL, capture_output=True, text=True)
        self.assertEqual(ran.returncode, 0, ran.stderr[-4000:])
        self.assertNotIn('ERROR', ran.stderr)
        self.assertIn('Ran 2 tests', ran.stderr)
        self.assertIn('os.mkfifo', ran.stderr)          # the fifo case is skipped, and says why


class GenericTests(unittest.TestCase):
    """The kit stays generic, and both programs load wherever CI runs."""

    def setUp(self):
        need(self, 'stage.py')

    def test_no_host_home_folder_task_id_or_secret(self):
        """C3: the patterns are those of the wake tools' own test."""
        import test_wake_tools as wake
        for path in sorted(STAGE.iterdir()):
            if path.is_file():
                with self.subTest(path.name):
                    text = path.read_text(encoding='utf-8')
                    self.assertIsNone(wake.HOST_SPECIFIC.search(text))
                    self.assertIsNone(wake.SECRET.search(text))
                    self.assertNotIn('/home/', text)    # also '/home/%s', which the pattern does not see

    def test_every_program_compiles_and_refuses_an_old_interpreter(self):
        for path in sorted(STAGE.glob('*.py')):
            with self.subTest(path.name), tempfile.TemporaryDirectory() as folder:
                py_compile.compile(str(path), cfile=os.path.join(folder, 'out.pyc'), doraise=True)
                source = path.read_text(encoding='utf-8')
                if '__main__' not in source:
                    continue                            # the shared module; only the programs import it
                ast.parse(source, feature_version=(3, 6))
                ran = probe(self, [sys.executable, '-c', 'import runpy, sys; sys.version_info = (3, 9, 1); '
                                   'runpy.run_path(sys.argv[1], run_name="__main__")', path])
                self.assertEqual((ran.returncode, ran.stdout), (2, ''))
                self.assertIn('%s needs Python 3.10 or newer and was started with Python 3.9.1' % path.name,
                              ran.stderr)

    def test_no_program_starts_without_the_stand_ins(self):
        """r8 point 9: need() and the test of the old interpreter start a program with stand-ins of their own."""
        seen, real = [], subprocess.run

        def looked_at(argv, **options):
            path = (options.get('env') or os.environ)['PATH']
            seen.append([Path(shutil.which(name, path=path) or '').parent.name for name in ('sudo', 'ssh')]
                        + [Path(shutil.which('sudo', path=path) or '').parent.parent.name])
            return real(argv, **options)

        old = GenericTests('test_every_program_compiles_and_refuses_an_old_interpreter')
        for what, run, count in (('need()', lambda: need(self, 'stage.py', 'task'), 1),
                                 ('the old interpreter', old.debug, 2)):
            with self.subTest(what), mock.patch.object(subprocess, 'run', looked_at):
                FOUND.discard(('stage.py', ('task',)))
                del seen[:]
                run()
                self.assertEqual(seen, [['bin', 'bin', 'standins']] * count)

    def test_no_program_writes_bytecode_beside_itself(self):
        """r8 point 7: a __pycache__ in a kit folder breaks the sums of that folder."""
        with tempfile.TemporaryDirectory(prefix='gppr-') as folder:
            base = Path(folder).resolve() / 'standins'
            env = make_stand_ins(base)
            for name in ('PYTHONDONTWRITEBYTECODE', 'PYTHONPYCACHEPREFIX'):
                env.pop(name, None)
            tools = Path(folder) / 'tools'
            shutil.copytree(STAGE, tools, ignore=shutil.ignore_patterns('__pycache__'))
            before = sorted(os.listdir(tools))
            for name in ('stage.py', 'pm_deliver.py'):
                with self.subTest(name):
                    check_stand_ins(self, env, base)
                    ran = subprocess.run([sys.executable, str(tools / name), '--help'], env=env, cwd=folder,
                                         stdin=subprocess.DEVNULL, capture_output=True, text=True)
                    self.assertEqual(ran.returncode, 0, ran.stderr)
                    self.assertEqual(sorted(os.listdir(tools)), before)
                    shutil.rmtree(tools / '__pycache__', ignore_errors=True)

    def test_the_readme_is_there(self):
        need(self, 'README.md')


if __name__ == '__main__':
    unittest.main()
