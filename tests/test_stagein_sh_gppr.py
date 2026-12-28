"""tools/stage/stagein.sh: the shell function stagein SRC S U D (kittrial-gppr slice 3, H2).

Existing scripts source a function of that name. This one runs in a subshell and hands over to stage.py, so
the caller's variables, folder and shell options are the same after it, on success and on failure.
"""
import shlex
import shutil
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_stage_gppr as shared  # noqa: E402

LANE = shared.LANE
STAGEIN = shared.STAGE / 'stagein.sh'
SHELLS = [name for name in ('bash', 'dash') if shutil.which(name)]


@shared.posix_only
class StageinTests(shared.StageCase):
    def setUp(self):
        shared.need(self, 'stagein.sh')
        super().setUp()
        self.fill()
        self.kept = self.tmp / 'stages' / 'one'
        self.kept.parent.mkdir()                        # the folder of S holds the receipt, so it must be there
        self.dest = self.home / 'far' / 'dest'

    def shell(self, name, body):
        """Source stagein.sh in a caller that has its own SRC, S, U, D and I, and run body."""
        lines = ['SRC=mine-src S=mine-s U=mine-u D=mine-d I=mine-i']
        if name != 'bash':                              # only bash can tell where a sourced file is
            lines.append('KIT_STAGE_DIR=%s' % shlex.quote(str(shared.STAGE)))
        lines += ['. %s' % shlex.quote(str(STAGEIN)), body]
        return self.run_program([name, '-c', '\n'.join(lines)])

    def call(self):
        return 'stagein %s' % ' '.join(shlex.quote(str(each)) for each in (self.source, self.kept, LANE, self.dest))

    def clean(self):
        for path in (self.kept, self.dest):
            if path.exists():
                shared.unlock(str(path))
                shutil.rmtree(path)
        self.rules({})
        self.forget_calls()

    def test_it_stages_keeps_s_and_writes_a_receipt(self):
        for name in SHELLS:
            with self.subTest(name):
                ran = self.assertRan(self.shell(name, self.call()))
                self.assertEqual(ran.stdout, 'staged %s stage=%s files=5\n'
                                 % (self.dest, shared.digest(self.dest / 'SHA256SUMS.stage')[:8]))
                self.assertEqual(shared.tree(self.kept), shared.tree(self.dest))
                self.assertIn('candidate/SHA256SUMS', shared.tree(self.dest))
                gate = self.program('stage.py', 'type', '--user', LANE, '--dest', self.dest,
                                    '--receipt', str(self.kept) + '.receipt', '--', 'sh', '-c', 'exit 9')
                self.assertEqual(gate.returncode, 9, gate.stderr)
                self.clean()

    def test_the_caller_is_unchanged_after_it(self):
        """K6: D, S, U and SRC keep their values; so do every other variable, the folder and the options."""
        look = 'set > %s; pwd >> %s; set -o >> %s'
        for name in SHELLS:
            for fails in (False, True):
                with self.subTest(shell=name, fails=fails):
                    if fails:
                        self.rules({'sudo2': {'exit': 1}})
                    before, after = self.tmp / 'before', self.tmp / 'after'
                    # The first look defines nothing new, so only the call stands between the two.
                    ran = self.shell(name, '\n'.join([
                        'code=none', look % ((shlex.quote(str(before)),) * 3), self.call() + ' && code=0 || code=1',
                        'told=$code; code=none', 'last=$told; unset told',
                        look % ((shlex.quote(str(after)),) * 3), 'echo "code $last $SRC $S $U $D $I"']))
                    self.assertEqual(ran.stdout.splitlines()[-1],
                                     'code %d mine-src mine-s mine-u mine-d mine-i' % fails, ran.stderr)
                    # The shell's own bookkeeping, and `last` above, are not the caller's state.
                    own = ('_=', 'PIPESTATUS=', 'BASH_LINENO=', 'LINENO=', 'BASH_ARGC=', 'BASH_ARGV=', 'last=')
                    kept = [[line for line in path.read_text(encoding='utf-8').splitlines()
                             if not line.startswith(own)] for path in (before, after)]
                    self.assertIn('mine-d', '\n'.join(kept[0]))
                    self.assertEqual(kept[0], kept[1])
                    self.clean()

    def test_an_s_in_a_folder_that_is_not_there_is_refused(self):
        """r8 point 3: S.receipt lies beside S, and the folder of a receipt is never made."""
        self.kept = self.tmp / 'stagse' / 'one'
        before = self.state()
        for name in SHELLS:
            with self.subTest(name):
                ran = self.shell(name, self.call())
                self.assertEqual(self.calls('sudo'), [])
                self.assertRefused(ran, '%s is not a folder that is there' % self.kept.parent)
                self.assertEqual(self.state(), before)

    def test_a_failure_is_the_functions_status_and_the_caller_lives_on(self):
        for name in SHELLS:
            with self.subTest(name):
                self.rules({'sudo3': {'exit': 1}})
                ran = self.shell(name, self.call() + '; echo "still here $?"')
                self.assertEqual(ran.stdout, 'still here 1\n', ran.stderr)
                self.assertFalse(self.dest.exists())
                self.clean()

    def test_a_trailing_slash_on_s_stages_correctly(self):
        """Item 3 (M3): S/ and S// are S; the receipt is S.receipt, never S/.receipt."""
        for name in SHELLS:
            for slashes in ('/', '//'):
                with self.subTest(shell=name, s=str(self.kept) + slashes):
                    ran = self.shell(name, 'stagein %s' % ' '.join(shlex.quote(str(each)) for each in (
                        self.source, str(self.kept) + slashes, LANE, self.dest)))
                    self.assertRan(ran)
                    self.assertEqual(shared.tree(self.kept), shared.tree(self.dest))
                    self.assertFalse((self.kept / '.receipt').exists())
                    gate = self.program('stage.py', 'type', '--user', LANE, '--dest', self.dest,
                                        '--receipt', str(self.kept) + '.receipt', '--', 'sh', '-c', 'exit 9')
                    self.assertEqual(gate.returncode, 9, gate.stderr)
                    self.clean()

    def test_an_empty_or_dot_s_is_refused_and_touches_nothing(self):
        """Item 3 (M3): S empty, ., .., / or // is refused; an unrelated ./.receipt stays."""
        here = self.tmp / 'here'
        here.mkdir()
        text = '{"schema": "kit-stage-receipt-v1", "user": "%s", "dest": "/x", "sums": "%s", "files": 1}\n' % (
            LANE, '0' * 64)
        for name in ('.receipt', '..receipt', '...receipt'):
            (here / name).write_text(text, encoding='utf-8')
        before = self.state()
        for name in SHELLS:
            for s in ('', '.', '..', '/', '//'):
                with self.subTest(shell=name, s=s):
                    lines = ['. %s' % shlex.quote(str(STAGEIN)), 'stagein %s' % ' '.join(
                        shlex.quote(str(each)) for each in (self.source, s, LANE, self.dest))]
                    if name != 'bash':
                        lines.insert(0, 'KIT_STAGE_DIR=%s' % shlex.quote(str(shared.STAGE)))
                    ran = self.run_program([name, '-c', '\n'.join(lines)], cwd=str(here))
                    self.assertRefused(ran)
                    self.assertEqual(self.state(), before)
                    self.assertEqual(self.calls('sudo'), [])

    def test_it_works_when_sourced_as_dot_stagein_sh_in_bash(self):
        """Item 4 (S1): from inside tools/stage, bash's BASH_SOURCE is the bare name stagein.sh."""
        if 'bash' not in SHELLS:
            self.skipTest('bash is not installed')
        before = sorted(path.name for path in shared.STAGE.iterdir())
        ran = self.run_program(['bash', '-c', '. stagein.sh\n' + self.call()], cwd=str(shared.STAGE))
        self.assertRan(ran)
        self.assertTrue((self.dest / 'TASK-x.md').is_file())
        self.assertEqual(sorted(path.name for path in shared.STAGE.iterdir()), before)

    def test_any_count_of_arguments_but_four_is_refused(self):
        """Item 4 (S1): exit 2 and a reason; an extra argument (an unquoted name with a space) is no longer lost."""
        given = [str(each) for each in (self.source, self.kept, LANE, self.dest, 'EXTRA', 'MORE')]
        for name in SHELLS:
            for count in (0, 1, 2, 3, 5, 6):
                with self.subTest(shell=name, count=count):
                    self.clean()
                    ran = self.shell(name, 'set -u; stagein %s; echo "code $?"' % ' '.join(
                        shlex.quote(each) for each in given[:count]))
                    self.assertEqual(ran.stdout, 'code 2\n', ran.stderr)
                    self.assertIn('4 arguments', ran.stderr)
                    self.assertIn('got %d' % count, ran.stderr)
                    self.assertEqual((self.calls('python3'), self.calls('sudo')), ([], []))
                    self.assertFalse(self.dest.exists())
                    self.assertFalse(self.kept.exists())

    def test_without_bash_source_and_kit_stage_dir_it_refuses_and_runs_nothing(self):
        """Item 4 (S1): dash has no BASH_SOURCE; without KIT_STAGE_DIR it must not run /stage.py."""
        if 'dash' not in SHELLS:
            self.skipTest('dash is not installed')
        self.env.pop('KIT_STAGE_DIR', None)
        self.env.pop('BASH_SOURCE', None)
        ran = self.run_program(['dash', '-c', '. %s\n%s; echo "code $?"' % (shlex.quote(str(STAGEIN)), self.call())])
        self.assertRegex(ran.stdout, r'\Acode [1-9][0-9]*\n\Z', ran.stderr)
        self.assertIn('KIT_STAGE_DIR', ran.stderr)
        self.assertEqual((self.calls('python3'), self.calls('sudo')), ([], []))
        self.assertFalse(self.dest.exists())

    def test_missing_arguments_are_refused(self):
        for name in SHELLS:
            with self.subTest(name):
                ran = self.shell(name, 'set -u; stagein %s; echo "code $?"' % shlex.quote(str(self.source)))
                self.assertNotIn('code 0', ran.stdout)
                self.assertEqual(self.calls('sudo'), [])


if __name__ == '__main__':
    unittest.main()
