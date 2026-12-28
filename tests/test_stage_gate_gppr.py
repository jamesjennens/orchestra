"""The gate between a stage and the typing step: receipts and stage.py type (kittrial-gppr slice 2, H1).

An exit code alone is lost under ';', in a pipe and under a suspended `set -e`. So a stage leaves a one-use
receipt, and `stage.py type` starts the typer only with it. The typer here is a stand-in that writes a file:
"never ran" means that file is absent. See test_stage_gppr.py for the sudo and ssh stand-ins.
"""
import errno
import json
import os
import shlex
import shutil
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_stage_gppr as shared  # noqa: E402

LANE = shared.LANE
#: The one line after any usage error (exit 2) of stage.py.
USAGE_ERROR = ('stage.py: usage error: nothing was changed. A receipt that was already at --receipt is still '
               'usable; run stage and type joined with &&.')


class GateCase(shared.StageCase):
    def setUp(self):
        shared.need(self, 'stage.py', 'type')
        super().setUp()
        self.fill()
        self.job = self.home / 'work' / 'job'
        self.typed = self.tmp / 'typed'
        self.typer = self.tmp / 'typer.sh'
        self.script(self.typer, 'printf "%%s\\n" "$@" > %s; exit 7' % shlex.quote(str(self.typed)))

    def gate_args(self, dest='work/job/in', user=LANE):
        return ['stage.py', 'type', '--user', user, '--dest', str(dest), '--receipt', str(self.receipt), '--',
                str(self.typer), LANE, 'message.md']

    def gate(self, **options):
        return self.program(*self.gate_args(**options))

    def assertNotTyped(self, ran, *words):
        self.assertFalse(self.typed.exists(), 'the typer ran')
        self.assertRefused(ran, *words)


@shared.posix_only
class ReceiptTests(GateCase):
    def test_the_receipt_says_what_was_staged(self):
        self.assertRan(self.task())
        inside = self.job / 'in'
        self.assertEqual(json.loads(self.receipt.read_text(encoding='utf-8')), {
            'schema': 'kit-stage-receipt-v1', 'user': LANE, 'dest': str(inside),
            'sums': shared.digest(inside / 'SHA256SUMS.stage'), 'files': 5})

    def test_a_failed_stage_leaves_no_receipt_not_even_an_old_one(self):
        def spoil_sums():
            (self.source / 'TASK-x.md').write_text('changed', encoding='utf-8')

        cases = [
            ('sudo fails first', {'sudo1': {'exit': 1}}, None, {}),
            ('tar fails', {'sudo2': {'exit': 1}}, None, {}),
            ('the check fails', {'sudo3': {'exit': 1}}, None, {}),
            ('the source fails its sums', {}, spoil_sums, {}),
        ]
        for number, (name, rules, spoil, options) in enumerate(cases):
            with self.subTest(name):
                self.rules({})
                self.forget_calls()
                self.assertRan(self.task(name='old%d' % number))
                self.assertTrue(self.receipt.exists())
                self.forget_calls()
                self.rules(rules)
                if spoil:
                    spoil()
                self.assertRefused(self.task(**options))
                self.assertFalse(self.receipt.exists())

    def test_a_run_refused_at_its_arguments_voids_the_older_receipt(self):
        """r3 item 2: an unused receipt left by a refused run would let the next step type a new message over
        the old inputs. So R is renamed to R.void before any other check, and the chained typer never runs."""
        kept = self.tmp / 'kept'
        kept.mkdir()
        # The first word is the command; a later --task, --user or --dest wins over the one before it.
        cases = [
            ('a bad task name', ['task', '--task=a/b', self.source]),
            ('a bad user name', ['task', '--task=new', '--user=-x', self.source]),
            ('no such source', ['task', '--task=new', self.tmp / 'not-there']),
            ('an empty source', ['task', '--task=new', '']),
            ('a bad destination', ['into', '--dest=a/../../x', self.source]),
            ('an empty --keep-stage', ['into', '--dest=new', '--keep-stage=', self.source]),
            ('a --keep-stage that is there', ['into', '--dest=new', '--keep-stage', kept, self.source]),
            ('a --keep-stage below the receipt', ['into', '--dest=new', '--keep-stage', '%s/k' % self.receipt,
                                                  self.source]),
            ('a --keep-stage inside the source', ['into', '--dest=new', '--keep-stage', self.source / 'k',
                                                  self.source]),
        ]
        void = Path(str(self.receipt) + '.void')
        for number, (name, words) in enumerate(cases):
            with self.subTest(name):
                for path in (self.receipt, void, self.typed):
                    if path.exists():
                        path.unlink()
                old = 'old%d' % number
                self.assertRan(self.task(name=old))
                text = self.receipt.read_text(encoding='utf-8')
                self.forget_calls()
                stage = [sys.executable, shared.STAGE / 'stage.py', words[0], '--user', LANE, '--receipt',
                         self.receipt] + words[1:]
                gate = self.gate_args(dest='work/%s/in' % old)
                gate = [sys.executable, shared.STAGE / gate[0]] + gate[1:]
                ran = self.run_program(['sh', '-c', '; '.join(
                    ' '.join(shlex.quote(str(each)) for each in line) for line in (stage, gate))])
                self.assertFalse(self.typed.exists(), 'the typer ran')
                self.assertEqual((ran.returncode, ran.stdout), (1, ''))
                self.assertIn('no receipt', ran.stderr)
                self.assertNotIn('Traceback', ran.stderr)
                self.assertFalse(os.path.lexists(self.receipt), 'the older receipt is still there')
                self.assertTrue(void.is_file(), 'there is no R.void')
                self.assertEqual(void.read_text(encoding='utf-8'), text)
                self.assertEqual(self.calls('sudo'), [])

    def assertUsageErrorChangesNothing(self, words):
        """Exit 2 and the one line; R, SRC and every folder are as they were, and no sudo or ssh was called."""
        self.forget_calls()
        before = self.state()
        ran = self.program('stage.py', *words)
        self.assertEqual((ran.returncode, ran.stdout), (2, ''), ran.stderr)
        self.assertNotIn('Traceback', ran.stderr)
        self.assertEqual(self.state(), before)
        self.assertEqual((self.calls('sudo'), self.calls('ssh')), ([], []))
        self.assertEqual(ran.stderr.splitlines().count(USAGE_ERROR), 1, ran.stderr)
        self.assertEqual(ran.stderr.splitlines()[-1], USAGE_ERROR)      # argparse's own lines may come before it

    def receipt_in_source(self):
        """An unused receipt that lies inside SRC."""
        self.assertRan(self.task(name='old'))
        inside = self.source / 'r'
        self.receipt.rename(inside)
        self.receipt = inside

    def test_a_usage_error_changes_nothing_inside_the_source(self):
        """r5 G1 (r4 M1): R lies inside SRC."""
        self.receipt_in_source()
        other = self.tmp / 'other'
        other.mkdir()
        start = ['task', '--user', LANE, '--receipt', self.receipt]
        for name, words in (('a misspelled command', ['tsak'] + start[1:] + ['--task', 'new', self.source]),
                            ('a misspelled option', start + ['--tsak', 'new', self.source]),
                            ('two folders, SRC first', start + ['--task', 'new', self.source, other]),
                            ('two folders, SRC last', start + ['--task', 'new', other, self.source]),
                            ('SRC after --', start + ['--tsak', '--', self.source]),
                            ('SRC taken as the value of --task', start + ['--task', self.source]),
                            ('SRC before a misspelled command', ['--bad', self.source, 'tsak'] + start[1:])):
            with self.subTest(name):
                self.assertUsageErrorChangesNothing(words)

    def test_a_usage_error_changes_nothing(self):
        """r5 G1: no guess at what a mistyped command line meant."""
        self.assertRan(self.task(name='old'))
        user, new, receipt = ['--user', LANE], ['--task', 'new'], ['--receipt', self.receipt]
        rest = user + new + receipt + [self.source]
        for name, words in (
                ('a misspelled command', ['tsak'] + rest),
                ('a bad flag before the command', ['--bad', 'task'] + rest),
                ('a misspelled option', ['task'] + user + receipt + ['--tsak', 'new', self.source]),
                ('a repeated --receipt that ends empty', ['task', '--bad'] + user + new + receipt
                 + ['--receipt', '', self.source]),
                ('a trailing --receipt', ['task'] + rest + ['--receipt']),
                ('a misspelled --receipt', ['task'] + user + new + ['--reciept', self.receipt, self.source]),
                ('-h after a misspelled command', ['tsak', '-h'] + rest),
                ('--receipt=R with a bad flag', ['task', '--bad'] + user + new
                 + ['--receipt=%s' % self.receipt, self.source]),
                ('a source name split at a space', ['task'] + rest + ['more']),
                ('no value for --task', ['task'] + user + receipt + [self.source, '--task']),
                ('into without --dest', ['into'] + user + receipt + [self.source]),
                ('type without a typer', ['type'] + user + ['--dest', 'work/old/in'] + receipt),
                ('no words at all', [])):
            with self.subTest(name):
                self.assertUsageErrorChangesNothing(words)
        self.assertNotIn('usage error', self.program('stage.py', 'task', '--help').stderr)

    def test_after_a_usage_error_the_older_receipt_types_only_its_own_folder(self):
        """r5 G1, the residual on purpose: R still types the folder it was made for, as it was checked, once."""
        self.assertRan(self.task(name='other'))
        self.assertRan(self.task(name='old'))
        self.assertUsageErrorChangesNothing(['tsak', '--user', LANE, '--task', 'new', '--receipt', self.receipt,
                                             self.source])
        self.assertNotTyped(self.gate(dest='work/new/in'))
        self.assertNotTyped(self.gate(dest='work/other/in'), 'the receipt is for %s' % (
            self.home / 'work' / 'old' / 'in'))
        self.assertEqual(self.gate(dest='work/old/in').returncode, 7)
        self.assertTrue(self.typed.exists())
        self.typed.unlink()
        self.assertNotTyped(self.gate(dest='work/old/in'), 'no receipt')

    def test_only_the_last_receipt_argument_counts(self):
        """r5 G2: without a usage error, `--receipt R --receipt ''` names no receipt; it is refused, and R stays."""
        self.assertRan(self.task(name='old'))
        self.forget_calls()
        before = self.state()
        self.assertRefused(self.task('--receipt', '', name='new'), '--receipt is empty')
        self.assertEqual(self.state(), before)
        self.assertEqual(self.calls('sudo'), [])

    def test_a_usage_error_of_type_voids_nothing(self):
        """r4 M1, r5 G1: type is no exception any more, nor is a user called type."""
        self.assertRan(self.task(name='old'))
        rest = ['--user', LANE, '--dest', 'work/old/in', '--receipt', self.receipt]
        for words in (['type'] + rest + ['--bad', '--', 'true'], ['--bad', 'type'] + rest + ['--', 'true'],
                      ['--user', 'type', 'task', '--receipt', self.receipt, self.source]):
            with self.subTest(words[0]):
                self.assertUsageErrorChangesNothing(words)

    def test_an_invalid_receipt_argument_changes_nothing(self):
        """r3 item 2: with a --receipt that is itself refused, nothing is made, renamed or removed."""
        self.assertRan(self.task(name='old'))
        old = self.receipt
        text = old.read_text(encoding='utf-8')
        (self.source / 'r').write_text(text, encoding='utf-8')          # a true receipt, in a source: only read
        (self.tmp / 'notes').write_text('my notes\n', encoding='utf-8')
        (self.tmp / 'folder').mkdir()
        (self.tmp / 'link').symlink_to(old)
        for end in ('.used', '.void'):
            Path(str(old) + end).write_text(text, encoding='utf-8')
        self.forget_calls()
        before = self.state()
        for receipt in ('', self.source / 'r', self.tmp / 'notes', self.tmp / 'notes' / 'r', self.tmp / 'folder',
                        self.tmp / 'link', str(old) + '.used', str(old) + '.void'):
            for name in ('new', 'a/b'):                 # alone, and with another bad argument
                with self.subTest(receipt=str(receipt), task=name):
                    self.receipt = receipt
                    self.assertRefused(self.task(name=name), 'receipt')
                    self.assertEqual(self.state(), before)
        self.assertEqual(self.calls('sudo'), [])

    def test_help_and_a_run_without_a_receipt_argument_void_nothing(self):
        self.assertRan(self.task(name='old'))
        before = self.state()
        for words, code in ((['--help'], 0), (['--task'], 2), (['--task=a/b', self.source], 2)):
            with self.subTest(words):
                extra = ['--receipt', self.receipt] if code == 0 else []
                self.assertEqual(self.program('stage.py', 'task', '--user', LANE, *extra, *words).returncode, code)
                self.assertEqual(self.state(), before)

    def test_a_void_name_that_is_taken_is_kept_and_the_older_receipt_still_goes(self):
        void = Path(str(self.receipt) + '.void')
        void.write_text('my notes\n', encoding='utf-8')
        self.assertRan(self.task(name='old'))
        self.assertRefused(self.task(name='a/b'), 'task folder name')
        self.assertFalse(self.receipt.exists(), 'the older receipt is still there')
        self.assertEqual(void.read_text(encoding='utf-8'), 'my notes\n')

    def stage_that_cannot(self, calls, number, *words):
        """Run stage.py with every one of these os functions failing on the receipt R (replace, unlink)."""
        code = ('import os, sys\n'
                'sys.path.insert(0, sys.argv[1])\n'
                'import stage\n'
                'names, number, receipt = sys.argv[2].split(","), int(sys.argv[3]), sys.argv[4]\n'
                'def failing(real):\n'
                '    def call(path, *rest, **options):\n'
                '        if os.fspath(path) == receipt:\n'
                '            raise OSError(number, os.strerror(number), path)\n'
                '        return real(path, *rest, **options)\n'
                '    return call\n'
                'for name in names:\n'
                '    setattr(os, name, failing(getattr(os, name)))\n'
                'sys.exit(stage.main(sys.argv[5:]))\n')
        return self.run_program([sys.executable, '-c', code, shared.STAGE, ','.join(calls), number, self.receipt,
                                 'task', '--user', LANE, '--receipt', self.receipt] + list(words))

    def test_a_receipt_that_cannot_be_renamed_is_removed(self):
        """r4 M2: ENOSPC and EPERM at os.replace(R, R.void), with and without an R.used, as in the review."""
        void, used = (Path(str(self.receipt) + end) for end in ('.void', '.used'))
        for round_, (number, with_used) in enumerate(((errno.ENOSPC, False), (errno.ENOSPC, True),
                                                      (errno.EPERM, False))):
            with self.subTest(errno.errorcode[number], used=with_used):
                old = 'old%d' % round_
                self.assertRan(self.task(name=old))
                if with_used:
                    shutil.copyfile(self.receipt, used)
                self.forget_calls()
                ran = self.assertRefused(self.stage_that_cannot(['replace'], number, '--task=a/b', self.source),
                                         'task folder name')
                told = [line for line in ran.stderr.splitlines() if os.strerror(number) in line]
                self.assertEqual(len(told), 1, ran.stderr)
                self.assertIn('removed instead', told[0])
                self.assertFalse(os.path.lexists(self.receipt), 'the older receipt is still there')
                self.assertFalse(void.exists())
                self.assertNotTyped(self.gate(dest='work/%s/in' % old), 'no receipt')

    def test_a_receipt_that_cannot_be_removed_either_is_refused_and_says_so(self):
        """r4 M2: for a plain stage, and when R.void is no receipt. r5 G1: a usage error does not even try."""
        self.assertRan(self.task(name='old'))
        self.forget_calls()
        void = Path(str(self.receipt) + '.void')
        ran = self.stage_that_cannot(['replace', 'unlink'], errno.EPERM, '--task=new', '--bad', self.source)
        self.assertEqual((ran.returncode, ran.stdout), (2, ''), ran.stderr)
        self.assertNotIn('could not be voided', ran.stderr)
        self.assertTrue(self.receipt.exists())
        for name, taken in (('a plain stage', False), ('R.void is taken', True)):
            with self.subTest(name):
                if taken:
                    void.write_text('my notes\n', encoding='utf-8')
                ran = self.stage_that_cannot(['replace', 'unlink'], errno.EPERM, '--task=new', self.source)
                self.assertEqual((ran.returncode, ran.stdout), (1, ''), ran.stderr)
                self.assertIn('%s could not be voided and may still be usable' % self.receipt, ran.stderr)
                self.assertNotIn('Traceback', ran.stderr)
                self.assertNotIn('removed instead', ran.stderr)
                self.assertTrue(self.receipt.exists())
                self.assertEqual(self.calls('sudo'), [])

    def test_a_file_that_is_not_a_receipt_is_never_replaced(self):
        for text in ('my notes\n', '{}', '[]', '{"schema": "kit-stage-receipt-v1"}'):
            with self.subTest(text):
                self.receipt.write_text(text, encoding='utf-8')
                self.assertRefused(self.task(), 'not a receipt')
                self.assertEqual(self.receipt.read_text(encoding='utf-8'), text)
        self.receipt.unlink()
        self.receipt.mkdir()
        self.assertRefused(self.task(), 'not a receipt')
        self.receipt.rmdir()
        self.receipt.symlink_to(self.typer)
        self.assertRefused(self.task(), 'not a receipt')
        self.assertEqual(self.calls('sudo'), [])

    def test_a_receipt_that_could_not_be_written_is_refused_before_the_stage(self):
        for number, place in enumerate(('', 'closed')):
            with self.subTest(place):
                self.receipt = place
                if place == 'closed':
                    if not hasattr(os, 'geteuid'):
                        self.skipTest('this platform has no os.geteuid, so it cannot tell whether root runs this')
                    if os.geteuid() == 0:
                        self.skipTest('root writes into a read-only folder')
                    closed = self.tmp / ('closed-%d' % number)  # a fresh folder: no failure can cascade
                    closed.mkdir()
                    closed.chmod(0o500)
                    self.receipt = closed / 'r'
                self.assertRefused(self.task(), 'receipt')
        self.assertEqual(self.calls('sudo'), [])

    def test_a_receipt_that_ends_in_a_slash_is_refused_with_the_arguments(self):
        """r3 item 4 (S2, 2F-1): it was found only when the receipt was written, after the lane folder was sealed."""
        for number, end in enumerate(('/', '//')):
            with self.subTest(end):
                before = self.state()
                self.receipt = str(self.tmp / 'newdir') + end
                self.forget_calls()
                self.assertRefused(self.task(name='jf%d' % number), 'receipt')
                self.assertEqual(self.calls('sudo'), [])
                self.assertFalse((self.home / 'work' / ('jf%d' % number)).exists(), 'a lane folder was sealed')
                self.assertEqual(self.state(), before)

    def test_a_receipt_named_dot_or_dot_dot_is_refused_with_the_arguments(self):
        """r4 S1: newdir/. and newdir/.. were found only when the receipt was written, after the seal."""
        for number, end in enumerate(('.', '..')):
            with self.subTest(end):
                before = self.state()
                self.receipt = '%s/%s' % (self.tmp / 'newdir', end)
                self.forget_calls()
                ran = self.task(name='dot%d' % number)
                self.assertEqual(self.calls('sudo'), [])
                self.assertFalse((self.home / 'work' / ('dot%d' % number)).exists(), 'a lane folder was sealed')
                self.assertRefused(ran, 'names a folder')
                self.assertEqual(self.state(), before)

    def test_a_receipt_behind_a_missing_folder_and_dot_dot_is_refused_with_the_arguments(self):
        """r5 S1: nonexist/../r was found only when the receipt was written, after the seal."""
        here = self.tmp / 'here'                        # it and ../nonexist both go away with the test
        here.mkdir()

        def task(name):
            return self.run_program([sys.executable, shared.STAGE / 'stage.py', 'task', '--user', LANE, '--task', name,
                                     '--receipt', self.receipt, self.source], cwd=str(here))

        for number, place in enumerate(('nonexist/../r', '%s/nonexist/../r' % here, '../source/../nonexist/r',
                                        '../nonexist/r')):
            with self.subTest(place):
                before = self.state()
                self.receipt = place
                self.forget_calls()
                ran = task('up%d' % number)
                self.assertEqual(self.calls('sudo'), [])
                self.assertFalse((self.home / 'work' / ('up%d' % number)).exists(), 'a lane folder was sealed')
                self.assertRefused(ran, 'is not a folder that is there')
                self.assertEqual(self.state(), before)
        self.receipt = '../source/../r'                 # a .. between folders that are there is fine
        self.assertRan(task('up'))
        self.assertTrue((self.tmp / 'r').is_file())

    def test_a_receipt_folder_that_is_not_there_is_refused_and_never_made(self):
        """r8 point 3: a misspelled folder got the new receipt, and an older one in the right folder stayed usable."""
        (self.tmp / 'stages').mkdir()
        self.receipt = self.tmp / 'stages' / 'r'
        self.assertRan(self.task(name='old'))
        self.forget_calls()
        before = self.state()
        for number, place in enumerate(('stagse/r', './stagse/r', self.tmp / 'stagse' / 'r', 'stages/new/deep/r',
                                        'stagse//r')):
            for words in (['task', '--task', 'new%d' % number], ['into', '--dest', 'new%d' % number],
                          ['into', '--dest', 'new%d' % number, '--keep-stage', 'stagse/S']):
                with self.subTest(str(place), words=words):
                    ran = self.program('stage.py', *words, '--user', LANE, '--receipt', place, self.source)
                    self.assertEqual(self.calls('sudo'), [])
                    self.assertRefused(ran, 'the receipt', 'is not a folder that is there')
                    self.assertEqual(self.state(), before)
        self.receipt = 'r'                              # no folder part: the current one
        self.assertRan(self.task(name='here'))
        self.assertTrue((self.tmp / 'r').is_file())

    def assertSealedWithoutReceipt(self, ran, name, *words):
        """The stage failed after the rename: the folder is named, and there is no receipt that the gate takes."""
        job = self.home / 'work' / name
        self.assertTrue((job / 'in' / 'TASK-x.md').is_file(), 'the stage failed too early')
        self.assertEqual(ran.returncode, 1, ran.stderr)
        self.assertFalse(ran.stdout)
        self.assertNotIn('Traceback', ran.stderr)
        self.assertNotIn('Exception ignored', ran.stderr)
        for word in words:
            self.assertIn(word, ran.stderr)
        self.assertFalse(os.path.lexists(self.receipt), 'there is a receipt')
        self.assertIn('%s has its final name, but there is no receipt for it' % job, ran.stderr.splitlines()[-1])
        self.assertNotTyped(self.gate(dest='work/%s/in' % name), 'no receipt')

    def test_a_stage_that_fails_after_the_rename_leaves_no_receipt_and_names_the_folder(self):
        """r8 point 1: the private copy was removed after the receipt was written; when that failed, R was usable."""
        if not hasattr(os, 'geteuid') or os.geteuid() == 0:
            self.skipTest('root, or no os.geteuid to tell: root writes into a read-only folder')
        scratch, shelf = self.tmp / 'scratch', self.tmp / 'shelf'
        scratch.mkdir()
        shelf.mkdir()
        self.env['TMPDIR'] = str(scratch)
        self.receipt = shelf / 'r'
        for name, closed in (('the copy cannot be removed', scratch), ('the receipt cannot be written', shelf)):
            with self.subTest(name):
                self.forget_calls()
                self.rules({'sudo3': {'before': 'chmod 500 %s' % shlex.quote(str(closed))}})
                try:
                    ran = self.task(name=closed.name)
                finally:
                    closed.chmod(0o700)
                self.rules({})
                self.assertSealedWithoutReceipt(ran, closed.name, 'Permission denied')
                left = [str(path) for path in scratch.iterdir()]
                if closed == scratch:
                    self.assertEqual(len(left), 1)
                    self.assertIn('the copy %s could not be removed' % left[0], ran.stderr)
                    shutil.rmtree(left[0])
                else:
                    self.assertEqual(left, [])

    def test_a_stage_whose_line_cannot_be_printed_voids_its_receipt(self):
        """r8 point 1: the one line on stdout is all that comes after the receipt."""
        def closed_pipe():
            reader, writer = os.pipe()
            os.close(reader)
            return os.fdopen(writer, 'w')

        cases = [('a pipe without a reader', closed_pipe, []),
                 ('a closed stdout', None, ['sh', '-c', 'exec "$@" >&-', 'sh'])]
        if os.path.exists('/dev/full'):
            cases.append(('a full disk', lambda: open('/dev/full', 'w'), []))
        for number, (what, opened, front) in enumerate(cases):
            with self.subTest(what):
                name = 'job%d' % number
                void = Path(str(self.receipt) + '.void')
                if void.exists():
                    void.unlink()
                argv = front + [sys.executable, shared.STAGE / 'stage.py', 'task', '--user', LANE, '--task', name,
                                '--receipt', self.receipt, self.source]
                if opened is None:
                    ran = self.run_program(argv)
                else:
                    with opened() as stdout:
                        ran = self.run_program(argv, stdout=stdout)
                self.assertSealedWithoutReceipt(ran, name, 'the line on stdout could not be written')
                self.assertTrue(void.is_file(), 'the receipt was not voided as an older one is')

    def test_a_last_call_that_fails_after_the_rename_names_the_folder(self):
        """r8 point 1: only the answer is lost, so the partial folder is gone and the folder has its final name."""
        for number, rule in enumerate(({'end': 'bye\n'}, {'code': 1})):
            with self.subTest(rule):
                job = self.home / 'work' / ('job%d' % number)
                self.forget_calls()
                self.rules({'sudo3': rule})
                ran = self.assertRefused(self.task(name=job.name))
                self.assertTrue((job / 'in').is_dir())
                self.assertIn('it has its final name %s already, and there is no receipt for it' % job, ran.stderr)
                self.assertFalse(self.receipt.exists())

    def test_a_receipt_behind_a_link_and_dot_dot_is_refused_when_the_real_folder_is_closed(self):
        """r6 S1: sym/../r, where sym leads into a closed folder, was found only at the write, after the seal."""
        if not hasattr(os, 'geteuid') or os.geteuid() == 0:
            self.skipTest('root, or no os.geteuid to tell: root writes into a read-only folder')
        closed = self.tmp / 'closed'
        (closed / 'sub').mkdir(parents=True)
        closed.chmod(0o500)
        (self.tmp / 'sym').symlink_to(closed / 'sub')
        before = self.state()
        self.receipt = 'sym/../r'
        ran = self.task()
        self.assertEqual(self.calls('sudo'), [])
        self.assertFalse(self.job.exists(), 'a lane folder was sealed')
        self.assertRefused(ran, 'the receipt', 'cannot be written in %s' % closed)
        self.assertEqual(self.state(), before)

    def test_a_receipt_behind_a_link_and_dot_dot_is_written_in_the_real_folder_when_the_current_one_is_closed(self):
        """r6 S1, the other direction: task and into check and write the receipt in the folder sym/.. leads to."""
        if not hasattr(os, 'geteuid') or os.geteuid() == 0:
            self.skipTest('root, or no os.geteuid to tell: root writes into a read-only folder')
        for command, names in (('task', ('--task', 'one')), ('into', ('--dest', 'two'))):
            with self.subTest(command):
                here, there = self.tmp / ('here-' + command), self.tmp / ('there-' + command)
                here.mkdir()
                (there / 'sub').mkdir(parents=True)
                (here / 'sym').symlink_to(there / 'sub')
                here.chmod(0o500)
                self.addCleanup(here.chmod, 0o700)
                ran = self.run_program([sys.executable, shared.STAGE / 'stage.py', command, '--user', LANE,
                                        '--receipt', 'sym/../r', *names, self.source], cwd=str(here))
                self.assertRan(ran)
                self.assertEqual(sorted(os.listdir(str(there))), ['r', 'sub'])
                staged = self.home / 'work' / 'one' / 'in' if command == 'task' else self.home / 'two'
                self.assertEqual(json.loads((there / 'r').read_text(encoding='utf-8')), {
                    'schema': 'kit-stage-receipt-v1', 'user': LANE, 'dest': str(staged),
                    'sums': shared.digest(staged / 'SHA256SUMS.stage'), 'files': 5})
                self.assertEqual(os.listdir(str(here)), ['sym'])

    def test_a_folder_that_cannot_be_written_is_refused_with_the_arguments(self):
        """r3 item 4 (S2, 2F-2): --keep-stage, or a receipt in a missing folder, below a folder that is closed."""
        if not hasattr(os, 'geteuid') or os.geteuid() == 0:
            self.skipTest('root, or no os.geteuid to tell: root writes into a read-only folder')
        closed = self.tmp / 'closed'
        closed.mkdir()
        closed.chmod(0o500)
        void = Path(str(self.receipt) + '.void')
        for number, keep in enumerate((closed / 'S', closed / 'new' / 'S')):
            with self.subTest(keep=str(keep)):
                self.assertRan(self.task(name='old%d' % number))
                text = self.receipt.read_text(encoding='utf-8')
                self.forget_calls()
                self.assertRefused(self.into('dest', '--keep-stage', keep), 'cannot be written in %s' % closed)
                self.assertEqual(self.calls('sudo'), [])
                self.assertFalse((self.home / 'dest').exists())
                self.assertFalse(self.receipt.exists(), 'the older receipt is still there')
                self.assertTrue(void.is_file(), 'the older receipt was deleted, not voided')
                self.assertEqual(void.read_text(encoding='utf-8'), text)
        with self.subTest('a missing folder of the receipt'):
            self.receipt = closed / 'new' / 'r'
            self.forget_calls()
            self.assertRefused(self.task(name='jf'), 'the receipt',
                               '%s is not a folder that is there' % (closed / 'new'))
            self.assertEqual(self.calls('sudo'), [])

    def test_the_receipt_is_never_written_into_the_source(self):
        self.receipt = self.source / 'r'
        self.assertRefused(self.task(), 'inside the source')
        self.assertFalse(self.receipt.exists())


@shared.posix_only
class GateTests(GateCase):
    def test_after_a_good_stage_the_typer_runs_once_with_its_arguments_and_exit_code(self):
        self.assertRan(self.task())
        ran = self.gate()
        self.assertEqual((ran.returncode, ran.stdout), (7, ''), ran.stderr)
        self.assertEqual(self.typed.read_text(encoding='utf-8'), LANE + '\nmessage.md\n')
        self.typed.unlink()
        self.assertNotTyped(self.gate(), 'no receipt')

    def test_the_typers_own_options_are_passed_on(self):
        self.assertRan(self.task())
        argv = self.gate_args()[:-2] + ['--user', 'x', '--', '-n']
        self.assertEqual(self.program(*argv).returncode, 7)
        self.assertEqual(self.typed.read_text(encoding='utf-8'), '--user\nx\n--\n-n\n')

    def test_an_absolute_destination_names_the_same_folder(self):
        self.assertRan(self.task())
        self.assertEqual(self.gate(dest=self.job / 'in').returncode, 7)

    def chained(self, join, shell):
        """Stage and gate in one shell line, as a caller's script would join them."""
        def line(args):
            return ' '.join(shlex.quote(str(each)) for each in args)

        stage = line([sys.executable, shared.STAGE / 'stage.py', 'task', '--user', LANE, '--task', 'job',
                      '--receipt', self.receipt, self.source])
        gate = self.gate_args()
        gate = line([sys.executable, shared.STAGE / gate[0]] + gate[1:])
        return self.run_program([shell, '-c', join % (stage, gate)])

    def test_a_failed_stage_types_nothing_however_the_steps_are_joined(self):
        """K1: with ';' the exit code of the stage is lost, and only the receipt stops the typer."""
        shells = {str(Path(found).resolve()): found for found in map(shutil.which, ('dash', 'bash', 'sh')) if found}
        for shell in shells.values():
            for join in ('%s; %s', '%s | tail -n 1 || exit 3; %s', 'set -e; if %s; then :; fi; %s',
                         'set -e; f() { %s; %s; }; f || exit 4'):
                with self.subTest(shell=shell, join=join):
                    self.forget_calls()
                    self.rules({'sudo2': {'exit': 1}})
                    self.assertNotTyped(self.chained(join, shell))
        self.forget_calls()
        self.rules({})
        self.chained('%s; %s', 'sh')
        self.assertTrue(self.typed.exists())        # the same line types after a good stage

    def test_a_clash_with_an_older_valid_folder_types_nothing(self):
        """K4: the old in/ verifies and its unused receipt names it; the new message is not for it."""
        self.assertRan(self.task())
        self.assertTrue(self.receipt.exists())
        (self.source / 'new.txt').write_text('new\n', encoding='utf-8')
        ran = self.chained('%s; %s', 'sh')
        self.assertNotTyped(ran, 'CLASH', 'no receipt')

    def test_a_receipt_for_something_else_is_refused(self):
        other = self.home.parent / 'lane2'
        self.assertRan(self.task())
        shutil.copytree(self.job, other / 'work' / 'job')
        shutil.copytree(self.job, self.home / 'work' / 'job2')
        self.assertNotTyped(self.gate(user='lane2'), 'lane2')
        self.assertNotTyped(self.gate(dest='work/job2/in'), 'job2')
        self.assertNotTyped(self.gate(dest='work/job'))
        self.assertNotTyped(self.gate(dest='work/none'))
        self.assertTrue(self.receipt.exists())      # a refusal does not use the receipt up
        self.assertEqual(self.gate().returncode, 7)

    def test_a_receipt_for_another_user_is_refused_even_for_the_same_folder(self):
        """Item 5 (S2), mutant R2 (the gate does not compare the receipt's user with --user): when two
        accounts have one home folder, the folder, its physical path and its sums all match, so only the user
        check is left (r3 item 3: with a home folder of its own, lane2 is refused by the way to IN already)."""
        (self.home.parent / 'lane2').symlink_to(self.home)
        self.assertRan(self.task())
        for dest in ('work/job/in', self.job / 'in'):
            with self.subTest(str(dest)):
                self.assertNotTyped(self.gate(user='lane2', dest=dest), 'the receipt is for %s, not for lane2' % LANE)
        self.assertTrue(self.receipt.exists())
        self.assertEqual(self.gate(dest=self.job / 'in').returncode, 7)

    def test_a_receipt_for_another_user_with_a_home_of_its_own_is_refused(self):
        """r4 T1: two accounts, two home folders, each with the same task staged. The user check refuses lane2,
        before anything is asked there."""
        (self.home.parent / 'lane2').mkdir()
        self.assertRan(self.task(user='lane2'))
        self.assertRan(self.task())
        for path in (self.home, self.home.parent / 'lane2'):
            self.assertFalse(path.is_symlink())
            self.assertTrue((path / 'work' / 'job' / 'in' / 'TASK-x.md').is_file())
        before = shared.snapshot(self.receipt)
        self.forget_calls()
        for dest in ('work/job/in', self.home.parent / 'lane2' / 'work' / 'job' / 'in', self.job / 'in'):
            with self.subTest(str(dest)):
                ran = self.gate(user='lane2', dest=dest)
                self.assertNotTyped(ran, 'the receipt is for %s, not for lane2. Nothing is typed' % LANE)
                self.assertEqual(ran.returncode, 1)
                self.assertEqual(shared.snapshot(self.receipt), before)
                self.assertFalse(os.path.lexists(str(self.receipt) + '.used'))
        self.assertEqual(self.calls('sudo'), [])
        self.assertEqual(self.gate().returncode, 7)

    def test_a_folder_that_changed_after_the_stage_is_refused(self):
        inside = self.job / 'in'

        def change_a_file():
            (inside / 'TASK-x.md').write_text('changed', encoding='utf-8')

        def add_a_file():
            (inside / 'more').write_text('more', encoding='utf-8')

        def change_a_file_and_its_sum():
            change_a_file()
            names = [each for each in shared.tree(inside) if each != 'SHA256SUMS.stage']
            shared.write_sums(inside, names, 'SHA256SUMS.stage')

        def remove_the_sums():
            (inside / 'SHA256SUMS.stage').unlink()

        for change in (change_a_file, add_a_file, change_a_file_and_its_sum, remove_the_sums):
            with self.subTest(change.__name__):
                self.assertRan(self.task())
                for path in [inside] + list(inside.rglob('*')):
                    path.chmod(path.stat().st_mode | 0o200)
                change()
                self.assertNotTyped(self.gate())
                shutil.rmtree(self.job)

    def test_an_in_folder_that_is_a_link_is_refused(self):
        """Item 2 (M2): in/ moved aside and a link put in its place."""
        self.assertRan(self.task())
        (self.job / 'in').rename(self.job / 'in_moved')
        (self.job / 'in').symlink_to('in_moved')
        self.assertNotTyped(self.gate(), 'link')
        self.assertTrue(self.receipt.exists())

    def test_a_folder_whose_physical_path_changed_is_refused(self):
        """Item 2 (M2), r3 item 3: in/ is no link, but the folder above it is now."""
        self.assertRan(self.task())
        self.job.rename(self.job.parent / 'job-real')
        self.job.symlink_to('job-real')
        for dest in ('work/job/in', self.job / 'in'):
            with self.subTest(str(dest)):
                self.assertNotTyped(self.gate(dest=dest), '%s is a symbolic link: refused' % self.job)
        self.assertTrue(self.receipt.exists())

    def test_a_way_to_the_staged_folder_through_a_link_is_refused(self):
        """r3 item 3 (S1): the link leads to the very folder of the receipt, so its path and sums all match."""
        self.assertRan(self.task(name='job1'))
        (self.home / 'work' / 'job2').symlink_to('job1')
        (self.tmp / 'outside-link').symlink_to(self.home / 'work' / 'job1')
        for dest, word in (('work/job2/in', 'is a symbolic link: refused'),
                           (self.home / 'work' / 'job2' / 'in', 'is a symbolic link: refused'),
                           (self.tmp / 'outside-link' / 'in', 'is not below the home folder')):
            with self.subTest(str(dest)):
                if self.typed.exists():                 # an earlier case typed: this one has to answer for itself
                    self.typed.unlink()
                    os.replace(str(self.receipt) + '.used', self.receipt)
                self.assertNotTyped(self.gate(dest=dest), word)
                self.assertTrue(self.receipt.exists())
        self.assertEqual(self.gate(dest='work/job1/in').returncode, 7)
        self.assertTrue(self.typed.exists())
        self.typed.unlink()
        self.assertNotTyped(self.gate(dest='work/job1/in'), 'no receipt')

    def test_a_count_whose_find_or_tr_fails_is_refused(self):
        """r8 point 6: the gate counts the files as the last call of a stage does."""
        self.assertRan(self.task())
        for name, when in (('find', "*' -type f -print0 '*"), ('tr', '*')):
            with self.subTest(name):
                path = self.env['PATH']
                failed = self.fails_at_the_end(name, when)
                ran = self.gate()
                self.env['PATH'] = path
                self.assertTrue((failed / 'ran').exists(), 'the stand-in did not fail')
                if self.typed.exists():                 # this one typed: the next has to answer for itself
                    self.typed.unlink()
                    os.replace(str(self.receipt) + '.used', self.receipt)
                    self.fail('the typer ran')
                self.assertNotTyped(ran, 'could not be counted')

    def test_a_failed_sudo_or_a_noisy_answer_is_refused(self):
        self.assertRan(self.task())
        for rule in ({'exit': 1}, {'front': 'welcome\n'}, {'end': 'bye\n'}):
            with self.subTest(rule):
                self.forget_calls()
                self.rules({'sudo1': rule})
                self.assertNotTyped(self.gate())

    def test_the_folder_is_read_as_the_lane(self):
        self.assertRan(self.task())
        self.forget_calls()
        self.gate()
        self.assertEqual([call[:4] for call in self.calls('sudo')], [['-n', '-H', '-u', LANE]])

    def test_a_typer_that_is_missing_does_not_use_the_receipt_up(self):
        self.assertRan(self.task())
        self.typer = self.tmp / 'no-such-typer'
        self.assertNotTyped(self.gate(), 'no-such-typer')
        self.assertTrue(self.receipt.exists())
        ran = self.program(*self.gate_args()[:-3])
        self.assertEqual((ran.returncode, ran.stdout), (2, ''))
        self.assertIn('usage', ran.stderr)

    def test_a_used_or_void_receipt_is_refused_by_name(self):
        """r3 item 2: R.void and R.used still hold a whole receipt, so the gate must not take them as --receipt."""
        self.assertRan(self.task())
        whole = self.receipt
        for end in ('.void', '.used'):
            with self.subTest(end):
                self.receipt = Path(str(whole) + end)
                shutil.copyfile(whole, self.receipt)
                self.assertNotTyped(self.gate(), end)
                self.assertTrue(self.receipt.exists())
        self.receipt = whole
        self.assertEqual(self.gate().returncode, 7)

    def test_the_used_receipt_never_replaces_another_file(self):
        self.assertRan(self.task())
        used = Path(str(self.receipt) + '.used')
        used.write_text('my notes\n', encoding='utf-8')
        self.assertNotTyped(self.gate(), 'not a receipt')
        self.assertEqual(used.read_text(encoding='utf-8'), 'my notes\n')


if __name__ == '__main__':
    unittest.main()
