"""Copying a locked delivery to another host: tools/stage/pm_deliver.py push (kittrial-gppr slice 5, H4).

Three ssh calls: is the target free, tar and nothing else, check and rename. `ssh` is the stand-in of
test_stage_gppr.py, with a temporary folder as the home on the other host.
"""
import os
import shlex
import shutil
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_stage_gppr as shared  # noqa: E402

HOST = 'host2'
SSH = ['-T', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=10', HOST]


@shared.posix_only
class PushTests(shared.StageCase):
    def setUp(self):
        shared.need(self, 'pm_deliver.py', 'push')
        super().setUp()
        self.there = self.base / 'homes' / HOST
        self.there.mkdir()
        self.target = self.there / 'inbox' / 'job'
        self.parcel = self.tmp / 'deliveries' / 'job'
        self.fill(sums=False)
        self.parcel.parent.mkdir()
        self.source.rename(self.parcel)
        shared.write_sums(self.parcel)
        self.lock()

    def lock(self):
        for path in [self.parcel] + list(self.parcel.rglob('*')):
            if not path.is_symlink():
                path.chmod(path.stat().st_mode & ~0o222)

    def push(self, **options):
        given = dict({'host': HOST, 'from': self.parcel, 'to': 'inbox/job'}, **options)
        return self.program('pm_deliver.py', 'push', *['--%s=%s' % each for each in given.items()])

    def test_the_locked_folder_arrives_whole_and_read_only(self):
        before = shared.snapshot(self.parcel)
        ran = self.assertRan(self.push())
        self.assertEqual(shared.tree(self.target), shared.tree(self.parcel))
        for name in shared.tree(self.parcel):
            self.assertEqual((self.target / name).read_bytes(), (self.parcel / name).read_bytes(), name)
        for path in [self.target] + list(self.target.rglob('*')):
            self.assertEqual(path.stat().st_mode & 0o222, 0, path)
        self.assertEqual(ran.stdout, 'pushed %s:%s sums=%s files=5\n'
                         % (HOST, self.target, shared.digest(self.parcel / 'SHA256SUMS')[:8]))
        self.assertEqual([p.name for p in self.target.parent.iterdir()], ['job'])
        self.assertEqual(shared.snapshot(self.parcel), before)

    def test_the_stream_goes_to_tar_and_nothing_else(self):
        self.assertRan(self.push())
        calls = self.calls('ssh')
        self.assertEqual([call[:-1] for call in calls], [SSH] * 3)
        self.assertRegex(calls[1][-1], r'\Atar -xf - -C %s/\.job\.partial-[0-9a-f]+\Z' % self.target.parent)
        self.assertTrue(calls[0][-1].startswith('sh -c ') and calls[2][-1].startswith('sh -c '))
        self.assertEqual(self.calls('sudo'), [])

    def test_a_target_that_is_there_is_a_clash_and_nothing_is_sent(self):
        self.target.mkdir(parents=True)
        self.assertRefused(self.push(), 'CLASH')
        self.assertEqual(len(self.calls('ssh')), 1)
        self.assertEqual(list(self.target.iterdir()), [])

    def test_every_failure_leaves_no_target_and_the_retry_works(self):
        each = 'for p in %s/.job.partial-*; do %%s; done' % shlex.quote(str(self.target.parent))
        for rules, reason in (
                ({'ssh1': {'exit': 255}}, 'exit 255'),
                ({'ssh1': {'front': 'welcome\n'}}, 'unexpected answer'),
                ({'ssh2': {'exit': 255}}, 'the copy failed'),
                ({'ssh2': {'code': 2}}, 'the copy failed'),
                ({'ssh3': {'exit': 255}}, 'exit 255'),
                ({'ssh3': {'before': each % 'echo x >> "$p/TASK-x.md"'}}, 'does not verify'),
                ({'ssh3': {'before': each % 'echo x > "$p/more"'}}, 'files arrived')):
            with self.subTest(rules):
                self.forget_calls()
                self.rules(rules)
                self.assertRefused(self.push(), reason)
                self.assertFalse(self.target.exists())
        self.forget_calls()
        self.rules({})
        self.assertRan(self.push())

    def test_a_partial_folder_swapped_for_a_link_is_refused(self):
        """Item 2 (M2, outside attack r2): the far account swaps its partial folder for a link after call 1."""
        outside = self.base / 'outside'
        outside.mkdir()
        self.rules({'ssh2': {'before': 'for p in %s/.job.partial-*; do mv "$p" "$p.moved"; ln -s %s "$p"; done' % (
            shlex.quote(str(self.target.parent)), shlex.quote(str(outside)))}})
        self.assertRefused(self.push(), 'not where it was looked at')
        self.assertFalse(os.path.lexists(self.target), 'something got the final name')

    def test_an_absolute_target_outside_the_home_folder_arrives(self):
        """r3 item 1: a drop folder may lie outside the far account's home; push alone may go there."""
        for name in ('drops/job', 'drops/new/deep/job'):
            with self.subTest(name):
                target = self.base / name
                ran = self.assertRan(self.push(to=target))
                self.assertEqual(shared.tree(target), shared.tree(self.parcel))
                self.assertEqual(target.stat().st_mode & 0o222, 0)
                self.assertTrue(ran.stdout.startswith('pushed %s:%s sums=' % (HOST, target)), ran.stdout)
                self.assertEqual([p.name for p in target.parent.glob('.*')], [])
                self.forget_calls()
                self.assertRefused(self.push(to=target), 'CLASH')
        self.assertEqual(list(self.there.iterdir()), [])

    def test_an_absolute_target_through_a_link_is_refused_before_anything_is_made(self):
        """r3 item 1: no component of the way may be a link, and nothing is made behind one."""
        real = self.base / 'real'
        (real / 'sub').mkdir(parents=True)
        (self.base / 'drops').mkdir()
        (self.base / 'linked').symlink_to(real)
        (self.base / 'drops' / 'linked').symlink_to(real / 'sub')
        (self.base / 'to-home').symlink_to(self.there)
        for name in ('linked/job', 'linked/sub/job', 'linked/new/job', 'drops/linked/job', 'drops/linked/new/job',
                     'to-home/inbox/job'):
            with self.subTest(name):
                before = shared.snapshot(real), shared.snapshot(self.there), shared.snapshot(self.base / 'drops')
                self.forget_calls()
                self.assertRefused(self.push(to=self.base / name), 'is a symbolic link: refused')
                self.assertEqual(len(self.calls('ssh')), 1, 'more than the first call ran')
                self.assertEqual((shared.snapshot(real), shared.snapshot(self.there),
                                  shared.snapshot(self.base / 'drops')), before)

    def test_a_target_below_a_home_folder_reached_through_a_link_still_arrives(self):
        """r3 item 1 changes nothing for a target below the home folder, also when that is given absolutely."""
        real = self.base / 'real-home'
        self.there.rename(real)
        self.there.symlink_to(real)
        for number, to in enumerate(('inbox/job0', self.there / 'inbox' / 'job1', real / 'inbox' / 'job2')):
            with self.subTest(str(to)):
                self.assertRan(self.push(to=to))
                self.assertTrue((real / 'inbox' / ('job%d' % number) / 'SHA256SUMS').is_file())

    def test_a_link_below_the_home_folder_is_refused_for_both_forms(self):
        outside = self.base / 'outside'
        outside.mkdir()
        (self.there / 'inbox').symlink_to(outside)
        for to in ('inbox/job', self.target):
            with self.subTest(str(to)):
                self.assertRefused(self.push(to=to), 'is a symbolic link: refused')
                self.assertEqual(list(outside.iterdir()), [])

    def test_a_folder_that_is_not_a_locked_delivery_is_never_sent(self):
        def spoiled(change, *words):
            shared.unlock(str(self.parcel))
            for path in self.parcel.rglob('*'):
                path.chmod(0o700)
            kept = self.tmp / 'kept'
            shutil.copytree(self.parcel, kept)
            change()
            self.lock()
            self.assertRefused(self.push(), *words)
            shared.unlock(str(self.parcel))
            shutil.rmtree(self.parcel)
            kept.rename(self.parcel)

        spoiled(lambda: (self.parcel / 'TASK-x.md').write_text('x', encoding='utf-8'), 'digest differs')
        spoiled(lambda: (self.parcel / 'more').write_text('x', encoding='utf-8'), 'more')
        spoiled(lambda: (self.parcel / 'SHA256SUMS').unlink(), 'SHA256SUMS')
        spoiled(lambda: (self.parcel / 'link').symlink_to('TASK-x.md'), 'symbolic link')
        self.assertRefused(self.push(**{'from': self.tmp / 'none'}))
        self.assertEqual(self.calls('ssh'), [])

    def test_bad_arguments_never_reach_ssh(self):
        for options in ({'host': '-x'}, {'to': ''}, {'to': '~/inbox/job'}, {'to': 'a/../../b'}, {'from': ''}):
            with self.subTest(options):
                self.assertRefused(self.push(**options))
        self.assertEqual(self.calls('ssh'), [])


if __name__ == '__main__':
    unittest.main()
