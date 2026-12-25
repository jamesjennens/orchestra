"""The gate between a stage and the typing step: receipts and stage.py type (kittrial-gppr slice 2, H1).

An exit code alone is lost under ';', in a pipe and under a suspended `set -e`. So a stage leaves a one-use
receipt, and `stage.py type` starts the typer only with it. The typer here is a stand-in that writes a file:
"never ran" means that file is absent. See test_stage_gppr.py for the sudo and ssh stand-ins.
"""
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

    def test_a_run_refused_at_its_arguments_removes_nothing(self):
        """Item 3 (M3): every argument is checked before anything is removed, so an older receipt stays too.

        It names its own user, folder and digest, so the gate can only ever let it type for that folder.
        """
        for number, (name, options) in enumerate((('a bad task name', {'name': 'a/b'}),
                                                  ('a bad user name', {'user': '-x'}),
                                                  ('no such source', {'source': self.tmp / 'not-there'}))):
            with self.subTest(name):
                self.assertRan(self.task(name='old%d' % number))
                text = self.receipt.read_text(encoding='utf-8')
                self.forget_calls()
                self.assertRefused(self.task(**options))
                self.assertTrue(self.receipt.exists(), 'the older receipt was removed')
                self.assertEqual(self.receipt.read_text(encoding='utf-8'), text)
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
            for join in ('%s; %s', '%s | tail -1 || exit 3; %s', 'set -e; if %s; then :; fi; %s',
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
        """Item 5 (S2), mutant R2 (the gate does not compare the receipt's user with --user): with an absolute
        --dest the folder, its physical path and its sums all match, so only the user check is left."""
        self.assertRan(self.task())
        self.assertNotTyped(self.gate(user='lane2', dest=self.job / 'in'), 'lane2', LANE)
        self.assertTrue(self.receipt.exists())
        self.assertEqual(self.gate(dest=self.job / 'in').returncode, 7)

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
        """Item 2 (M2): in/ is no link, but the folder above it is; the receipt has the physical path."""
        self.assertRan(self.task())
        self.job.rename(self.job.parent / 'job-real')
        self.job.symlink_to('job-real')
        for dest in ('work/job/in', self.job / 'in'):
            with self.subTest(str(dest)):
                self.assertNotTyped(self.gate(dest=dest), str(self.job.parent / 'job-real' / 'in'))
        self.assertTrue(self.receipt.exists())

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

    def test_the_used_receipt_never_replaces_another_file(self):
        self.assertRan(self.task())
        used = Path(str(self.receipt) + '.used')
        used.write_text('my notes\n', encoding='utf-8')
        self.assertNotTyped(self.gate(), 'not a receipt')
        self.assertEqual(used.read_text(encoding='utf-8'), 'my notes\n')


if __name__ == '__main__':
    unittest.main()
