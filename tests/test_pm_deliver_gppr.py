"""Copying a lane's delivery: tools/stage/pm_deliver.py pull (kittrial-gppr slice 4, H4).

The checks are one ssh call and the tar stream is the next, in that order, and nothing but tar writes to the
stream. `ssh` and `sudo` are the stand-ins of test_stage_gppr.py; a rule for ssh2 puts stray bytes into the
stream or changes the lane's folder between the two calls.
"""
import io
import os
import shlex
import shutil
import signal
import subprocess
import sys
import tarfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_stage_gppr as shared  # noqa: E402

LANE = shared.LANE
HOST = 'host1'
SSH = ['-T', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=10', HOST]


class PullCase(shared.StageCase):
    def setUp(self):
        shared.need(self, 'pm_deliver.py', 'pull')
        super().setUp()
        self.out = self.home / 'work' / 'job' / 'out'
        (self.out / 'logs').mkdir(parents=True)
        (self.out / 'empty').mkdir()
        (self.out / 'REPORT.md').write_text('# Report\n', encoding='utf-8')
        (self.out / 'logs' / 'run 1.log').write_text('line\n' * 5000, encoding='utf-8')
        shared.write_sums(self.out / 'logs')
        shared.write_sums(self.out)
        (self.out / 'DONE-job').write_text('done\n', encoding='utf-8')
        self.shelf = self.tmp / 'deliveries'
        self.shelf.mkdir()
        self.target = self.shelf / 'job'

    def fresh_shelf(self, number):
        """A shelf of its own for one subtest, so that what one failure leaves cannot fail the next."""
        self.shelf = self.tmp / ('deliveries-%d' % number)
        self.shelf.mkdir()
        self.target = self.shelf / 'job'

    def pull_args(self, *extra, **options):
        given = dict({'host': HOST, 'user': LANE, 'out': self.out, 'marker': 'DONE-job', 'to': self.target}, **options)
        return ['pull'] + ['--%s=%s' % each for each in given.items()] + list(extra)

    def pull(self, *extra, **options):
        return self.program('pm_deliver.py', *self.pull_args(*extra, **options))

    def assertNoDelivery(self, ran, *words):
        self.assertRefused(ran, *words)
        self.assertFalse(self.target.exists())
        self.assertEqual([p.name for p in self.shelf.iterdir() if '.stream-' in p.name], [])


@shared.posix_only
class PullTests(PullCase):
    def test_a_far_side_check_that_hangs_is_refused_after_the_limit(self):
        """r3 item 5 (S3): call A gets no answer; there is no call B, and nothing is delivered."""
        code, told = self.hanging('pm_deliver', self.pull_args(), hangs='the checks of ')
        self.assertEqual(code, 1, told)
        self.assertIn('the checks of %s: no answer within 2 seconds' % self.out, told)
        self.assertNotIn('Traceback', told)
        self.assertEqual(len(self.calls('ssh')), 1)
        self.assertEqual(list(self.shelf.iterdir()), [])

    def test_an_ssh_that_can_be_killed_is_gone_after_the_limit(self):
        """r5 N2: as for sudo in test_stage_gppr.py; both programs share stagelib.ask()."""
        code, told = self.hanging('pm_deliver', self.pull_args(), hangs='the checks of ')
        self.assertEqual(code, 1, told)
        self.assertFalse(self.outlived, 'the ssh that hung still runs')

    def test_a_copy_that_stands_still_is_refused_after_the_limit(self):
        """r8 point 2: call B sends a part and then nothing, also when ssh cannot be killed. No stream is left."""
        body = '%s "$@" | head -c 3000; exec sleep 60' % shlex.quote(shutil.which('tar'))
        for number, killable in enumerate((True, False)):
            with self.subTest(killable=killable):
                self.fresh_shelf(number)
                self.forget_calls()
                code, told = self.hanging('pm_deliver', self.pull_args(), killable, hangs='the copy', name='tar',
                                          body=body)
                self.assertEqual(code, 1, told)
                self.assertIn('the copy: no answer within 2 seconds. Something may still run there', told)
                self.assertNotIn('Traceback', told)
                self.assertEqual(list(self.shelf.iterdir()), [])
                if killable:
                    self.assertFalse(self.outlived, 'the ssh that hung still runs')

    def test_a_file_that_can_be_executed_still_can_after_the_pull(self):
        """r8 point 10, mutant T1: the mode of a file is made anew here, and keeps its execute bits."""
        (self.out / 'run.sh').write_text('#!/bin/sh\n', encoding='utf-8')
        (self.out / 'run.sh').chmod(0o755)
        (self.out / 'SHA256SUMS').unlink()
        (self.out / 'DONE-job').unlink()
        shared.write_sums(self.out)
        (self.out / 'DONE-job').write_text('done\n', encoding='utf-8')
        self.assertRan(self.pull())
        self.assertEqual((self.target / 'run.sh').stat().st_mode & 0o777, 0o555)
        self.assertEqual((self.target / 'REPORT.md').stat().st_mode & 0o777, 0o444)

    def test_an_archive_ends_with_two_zero_blocks_or_more(self):
        """r8 point 10, mutant T2: exactly two are enough, and one is not."""
        whole = self.tmp / 'whole.tar'
        subprocess.run(['tar', '-C', str(self.out), '-cf', str(whole), '.'], check=True)
        with tarfile.open(str(whole), 'r:') as archive:
            last = archive.getmembers()[-1]
        end = last.offset_data + (last.size + 511) // 512 * 512
        path = self.env['PATH']
        for number, blocks in enumerate((2, 1)):
            with self.subTest(blocks=blocks):
                self.fresh_shelf(number)
                self.forget_calls()
                self.first_on_path('tar', 'head -c %d %s' % (end + blocks * 512, shlex.quote(str(whole))))
                ran = self.pull()
                self.env['PATH'] = path
                if blocks == 2:
                    self.assertRan(ran)
                else:
                    self.assertNoDelivery(ran, 'no end of archive')

    def test_a_marker_that_does_not_arrive_is_refused(self):
        """r8 point 5: another allowed file came in its place, so the count fits."""
        self.rules({'ssh2': {'before': 'cd %s && mv DONE-job late.log' % shlex.quote(str(self.out))}})
        ran = self.pull('--allow-unlisted=late.log')
        self.assertNoDelivery(ran, 'the marker DONE-job is not among the files that arrived')
        self.assertEqual(len(self.calls('ssh')), 2)

    def test_a_listing_that_fails_in_call_a_is_refused(self):
        """r8 point 6: the status of a pipe is that of its last command."""
        for number, (name, when, word) in enumerate((('find', "*' . -print0 '*", 'could not be listed'),
                                                     ('iconv', '*', 'UTF-8'),
                                                     ('find', "*' -type f -print0 '*", 'could not be counted'),
                                                     ('tr', '*', 'could not be counted'))):
            with self.subTest(name, when=when):
                self.fresh_shelf(number)
                self.forget_calls()
                path = self.env['PATH']
                failed = self.fails_at_the_end(name, when)
                ran = self.pull()
                self.env['PATH'] = path
                self.assertTrue((failed / 'ran').exists(), 'the stand-in did not fail')
                self.assertRefusedByCallA(ran, word)

    def test_a_target_with_a_dot_dot_is_refused_before_any_call(self):
        """r8 point 8: link/../job was written beside where the link leads, and landed beside the link."""
        (self.tmp / 'outside' / 'sub').mkdir(parents=True)
        (self.shelf / 'link').symlink_to(self.tmp / 'outside' / 'sub')
        here = self.tmp / 'here'                        # what a wrong program makes in .. goes away with the test
        here.mkdir()
        before = self.state()
        for to in (str(self.shelf) + '/link/../job', '../deliveries/link/../job', '../deliveries/job', '../job', '..'):
            with self.subTest(to):
                ran = self.run_program([sys.executable, shared.STAGE / 'pm_deliver.py'] + self.pull_args(to=to),
                                       cwd=str(here))
                self.assertEqual(self.calls('ssh'), [])
                self.assertRefused(ran, '..')
                self.assertEqual(self.state(), before)

    def test_a_delivery_arrives_whole_with_new_sums_over_every_file(self):
        before = shared.snapshot(self.out)
        ran = self.assertRan(self.pull())
        files = ['DONE-job', 'REPORT.md', 'SHA256SUMS.lane', 'logs/SHA256SUMS', 'logs/run 1.log']
        self.assertEqual(shared.tree(self.target), sorted(files + ['SHA256SUMS']))
        self.assertEqual(shared.listed(self.target / 'SHA256SUMS'), files)
        self.assertTrue((self.target / 'empty').is_dir())
        for theirs, ours in (('SHA256SUMS', 'SHA256SUMS.lane'), ('logs/run 1.log', 'logs/run 1.log')):
            self.assertEqual((self.out / theirs).read_bytes(), (self.target / ours).read_bytes())
        self.assertEqual(ran.stdout, 'delivered %s sums=%s files=5\n'
                         % (self.target, shared.digest(self.target / 'SHA256SUMS')[:8]))
        for path in [self.target] + list(self.target.rglob('*')):
            self.assertEqual(path.stat().st_mode & 0o222, 0, path)
        self.assertEqual([p.name for p in self.shelf.iterdir()], ['job'])
        self.assertEqual(shared.snapshot(self.out), before)

    def test_a_file_named_dash_is_delivered_and_its_sums_verify_and_push(self):
        """Item 1 (M1): sha256sum reads a line that names - from stdin, unless the line says ./-."""
        (self.out / '-').write_text('hyphen\n', encoding='utf-8')
        (self.out / 'SHA256SUMS').unlink()
        shared.write_sums(self.out)
        self.assertRan(self.pull())
        lines = (self.target / 'SHA256SUMS').read_text(encoding='utf-8').splitlines()
        self.assertIn('./-', [line[66:] for line in lines])
        for line in lines:
            self.assertRegex(line, r'\A[0-9a-f]{64}  \./')
        ran = subprocess.run(['sha256sum', '-c', '--strict', '--quiet', 'SHA256SUMS'], cwd=str(self.target),
                             stdin=subprocess.DEVNULL, capture_output=True, text=True)
        self.assertEqual((ran.returncode, ran.stdout), (0, ''), ran.stderr)
        (self.base / 'homes' / 'host2').mkdir()
        self.assertRan(self.program('pm_deliver.py', 'push', '--host=host2', '--from=%s' % self.target,
                                    '--to=inbox/job'))
        self.assertEqual((self.base / 'homes' / 'host2' / 'inbox' / 'job' / '-').read_text(encoding='utf-8'),
                         'hyphen\n')

    def test_the_checks_are_one_ssh_call_and_the_tar_is_the_next(self):
        """K9 and K10: the second command is this fixed string, and nothing is joined to it."""
        self.assertRan(self.pull())
        self.assertEqual(len(self.calls('ssh')), 2)
        checks, copy = self.calls('ssh')
        self.assertEqual(copy, SSH + ['sudo -n -u %s tar -C %s -cf - .' % (LANE, self.out)])
        self.assertEqual(checks[:-1], SSH)
        self.assertTrue(checks[-1].startswith('sudo -n -u %s sh -c ' % LANE), checks[-1])
        self.assertNotIn('tar -', checks[-1])
        self.assertEqual([call[3] for call in self.calls('sudo')], ['sh', 'tar'])

    def test_stray_bytes_in_the_stream_are_refused_wherever_they_are(self):
        """A tar reader passes over stray bytes between members and after the archive without a word."""
        for where in ('front', 'middle', 'end'):
            for stray in ('sums ok\n', 'x' * 512, 'x' * 10240):
                with self.subTest(where=where, length=len(stray)):
                    self.forget_calls()
                    self.rules({'ssh2': {where: stray}})
                    self.assertNoDelivery(self.pull(), 'stream')

    def test_a_stream_that_is_cut_short_or_fails_is_refused(self):
        self.rules({'ssh2': {'code': 255}})
        self.assertNoDelivery(self.pull(), 'exit 255')
        self.forget_calls()
        self.rules({'ssh2': {'exit': 0}})
        self.assertNoDelivery(self.pull(), 'stream')
        # Cut at a member: every member that is there is whole, and only the end of the archive is missing.
        cut = self.tmp / 'cut'
        cut.mkdir()
        self.script(cut / 'tar', '%s "$@" | head -c 1024' % shlex.quote(shutil.which('tar')))
        self.env['PATH'] = self.env['PATH'].replace(str(self.bin), str(self.bin) + ':' + str(cut), 1)
        self.forget_calls()
        self.rules({})
        self.assertNoDelivery(self.pull(), 'stream')

    def test_a_stream_with_an_entry_that_leaves_the_folder_or_is_a_link_is_refused(self):
        """Item 5 (S2), mutant R8 (unpack no longer refuses an absolute name or a .. in a name). Call A passes on
        the real folder; call B's tar is replaced by one that sends a crafted archive."""
        def archive(path, name, kind=tarfile.REGTYPE, link=''):
            with tarfile.open(str(path), 'w', format=tarfile.PAX_FORMAT) as made:
                for each, data, each_kind, each_link in (('./REPORT.md', b'# Report\n', tarfile.REGTYPE, ''),
                                                         (name, b'escaped\n', kind, link)):
                    info = tarfile.TarInfo(each)
                    info.type, info.linkname, info.mode = each_kind, each_link, 0o644
                    info.size = len(data) if each_kind == tarfile.REGTYPE else 0
                    made.addfile(info, io.BytesIO(data) if each_kind == tarfile.REGTYPE else None)

        crafted = self.tmp / 'crafted'
        crafted.mkdir()
        self.script(crafted / 'tar', 'cat %s' % shlex.quote(str(crafted / 'stream.tar')))
        self.env['PATH'] = self.env['PATH'].replace(str(self.bin), str(self.bin) + ':' + str(crafted), 1)
        for number, (name, kind, link, words) in enumerate((
                ('../escape%d.txt', tarfile.REGTYPE, '', ['entry with the name', '../escape']),
                ('./sub/../../escape%d.txt', tarfile.REGTYPE, '', ['entry with the name', 'escape']),
                ('./../../escape%d.txt', tarfile.REGTYPE, '', ['entry with the name', 'escape']),
                (str(self.tmp / 'abs-escape%d.txt'), tarfile.REGTYPE, '', ['entry with the name', 'abs-escape']),
                ('./link', tarfile.SYMTYPE, '../../escape%d.txt', ['link']),
                ('./hard', tarfile.LNKTYPE, './REPORT.md', ['link']))):
            with self.subTest(name):
                self.fresh_shelf(number)
                archive(crafted / 'stream.tar', name.replace('%d', str(number)), kind,
                        link.replace('%d', str(number)))
                self.forget_calls()
                self.assertNoDelivery(self.pull(), *words)
                self.assertEqual(len(self.calls('ssh')), 2)
                self.assertEqual(sorted(str(p) for p in self.tmp.rglob('*escape%d*' % number)), [])

    def test_a_folder_that_changed_after_the_checks_is_refused(self):
        """K11: what counts is what arrived."""
        report = shlex.quote(str(self.out / 'REPORT.md'))
        sums = shlex.quote(str(self.out / 'SHA256SUMS'))
        for name, change, undo in (
                ('a file changed', 'echo more >> ' + report, 'printf "# Report\\n" > ' + report),
                ('a file went', 'mv %s %s.x' % (report, report), 'mv %s.x %s' % (report, report)),
                ('a file came', 'echo x > %s.new' % report, 'rm %s.new' % report),
                ('the sums changed', 'cp {0} {0}.x; tail -n 1 {0}.x > {0}; rm {0}.x; rm {1}'.format(sums, report),
                 'true')):
            with self.subTest(name):
                self.forget_calls()
                self.rules({'ssh2': {'before': change}})
                self.assertNoDelivery(self.pull())
                self.assertEqual(len(self.calls('ssh')), 2)
                self.rules({})
                self.run_program(['sh', '-c', undo])

    def test_when_the_checks_fail_there_is_no_copy(self):
        def spoil(path, text='changed\n'):
            return lambda: (self.out / path).write_text(text, encoding='utf-8')

        cases = [
            ('ssh fails', {'ssh1': {'exit': 255}}, None),
            ('sudo fails', {'sudo1': {'exit': 1}}, None),
            ('a login script prints first', {'ssh1': {'front': 'welcome\n'}}, None),
            ('something prints last', {'ssh1': {'end': 'bye\n'}}, None),
            ('a symbolic link', {}, lambda: (self.out / 'link').symlink_to('REPORT.md')),
            ('a bad sum', {}, spoil('REPORT.md')),
            ('a malformed sums file', {}, spoil('SHA256SUMS', 'nothing\n')),
            ('no sums file', {}, lambda: (self.out / 'SHA256SUMS').unlink()),
            ('no marker', {}, lambda: (self.out / 'DONE-job').unlink()),
            ('no folder', {}, lambda: shutil.rmtree(self.out)),
        ]
        for name, rules, change in cases:
            with self.subTest(name):
                self.forget_calls()
                self.rules(rules)
                if change:
                    change()
                self.assertNoDelivery(self.pull())
                self.assertEqual(len(self.calls('ssh')), 1)
                self.assertEqual(list(self.shelf.iterdir()), [])

    def real_sums(self):
        """The lane's SHA256SUMS as GNU sha256sum writes it (a name with a newline or a backslash is escaped)."""
        names = sorted('./' + each for each in shared.tree(self.out) if each not in ('SHA256SUMS', 'DONE-job'))
        ran = subprocess.run(['sha256sum', '--'] + names, cwd=str(self.out), capture_output=True, check=True)
        (self.out / 'SHA256SUMS').write_bytes(ran.stdout)

    def assertRefusedByCallA(self, ran, *words):
        """Item 6 (S3): refused in ssh call A, so there was no call B and nothing was copied."""
        self.assertNoDelivery(ran, *words)
        self.assertEqual(len(self.calls('ssh')), 1, 'there was a call B')
        self.assertEqual(list(self.shelf.iterdir()), [])

    def test_call_a_refuses_hard_links_before_any_copy(self):
        """Item 6 (S3): a file with a link count above 1, whether its other name is in the folder or not."""
        report = self.out / 'REPORT.md'
        for number, (name, other) in enumerate((('both names inside', self.out / 'REPORT-2.md'),
                                                 ('the other name outside', self.tmp / 'outside-name'))):
            with self.subTest(name):
                self.fresh_shelf(number)
                self.forget_calls()
                os.link(str(report), str(other))
                self.real_sums()
                try:
                    self.assertRefusedByCallA(self.pull(), 'hard link')
                finally:
                    other.unlink()
                    self.real_sums()

    def test_call_a_refuses_names_that_a_sums_file_must_escape(self):
        """Item 6 (S3): sha256sum writes such a name escaped, with a backslash in front of the line."""
        for number, name in enumerate(('bad\nname', 'back\\slash', 'tab\there')):
            with self.subTest(repr(name)):
                self.fresh_shelf(number)
                self.forget_calls()
                (self.out / name).write_text('x\n', encoding='utf-8')
                self.real_sums()
                try:
                    self.assertRefusedByCallA(self.pull(), 'name')
                finally:
                    (self.out / name).unlink()
                    self.real_sums()

    def test_call_a_refuses_sums_lines_that_are_absolute_escaped_or_leave_the_folder(self):
        """Item 6 (S3): sha256sum -c opens what such a line names, so call A passed and only the copy failed."""
        outside = self.out.parent / 'outside.txt'
        outside.write_text('not the lane\'s delivery\n', encoding='utf-8')
        line = '%s  %%s\n' % shared.digest(outside)
        report = '\\%s  ./REPORT.md\n' % shared.digest(self.out / 'REPORT.md')
        good = (self.out / 'SHA256SUMS').read_text(encoding='utf-8')
        for number, (name, extra) in enumerate((('absolute', line % outside), ('..', line % '../outside.txt'),
                                                 ('.. below a folder', line % './logs/../../outside.txt'),
                                                 ('escaped with a backslash', report))):
            with self.subTest(name):
                self.fresh_shelf(number)
                self.forget_calls()
                (self.out / 'SHA256SUMS').write_text(good + extra, encoding='utf-8')
                check = subprocess.run(['sha256sum', '-c', '--strict', '--quiet', 'SHA256SUMS'], cwd=str(self.out),
                                       stdin=subprocess.DEVNULL, capture_output=True)
                if name != 'escaped with a backslash':      # uutils sha256sum does not verify GNU's escaped form
                    self.assertEqual(check.returncode, 0, 'the line must verify, or call A refused it before too')
                self.assertRefusedByCallA(self.pull(), 'SHA256SUMS')
        self.assertEqual(outside.read_text(encoding='utf-8'), 'not the lane\'s delivery\n')

    def pull_within(self, seconds):
        """pull, but a call A that never returns is a FAIL, and its whole process group is stopped."""
        argv = [sys.executable, str(shared.STAGE / 'pm_deliver.py')] + self.pull_args()
        for name in ('sudo', 'ssh'):
            self.assertEqual(shutil.which(name, path=self.env['PATH']), str(self.bin / name))
        child = subprocess.Popen(argv, env=self.env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                 stderr=subprocess.PIPE, text=True, cwd=str(self.tmp), start_new_session=True)
        try:
            out, err = child.communicate(timeout=seconds)
        except subprocess.TimeoutExpired:
            os.killpg(child.pid, signal.SIGKILL)
            child.communicate()
            self.fail('pull did not return within %d s: call A hangs' % seconds)
        return subprocess.CompletedProcess(argv, child.returncode, out, err)

    def test_call_a_looks_at_what_each_name_is_before_it_opens_any_file(self):
        """Item 6 (S3, outside attack r2): sha256sum -c opened a file through a link, or hung on a FIFO."""
        def through_a_link():
            (self.out / 'e').symlink_to(self.tmp / 'nowhere')
            return '%s  ./e/hostname\n' % ('0' * 64)

        def a_fifo():
            os.mkfifo(str(self.out / 'pipe'))
            return '%s  ./pipe\n' % ('0' * 64)

        good = (self.out / 'SHA256SUMS').read_text(encoding='utf-8')
        cases = [('a line through a linked folder', through_a_link, 'e')]
        if hasattr(os, 'mkfifo'):
            cases.append(('a line that names a FIFO', a_fifo, 'pipe'))
        for number, (name, make, odd) in enumerate(cases):
            with self.subTest(name):
                self.fresh_shelf(number)
                self.forget_calls()
                (self.out / 'SHA256SUMS').write_text(good + make(), encoding='utf-8')
                try:
                    self.assertRefusedByCallA(self.pull_within(20), 'neither a file nor a folder', odd)
                finally:
                    os.unlink(str(self.out / odd))
                    (self.out / 'SHA256SUMS').write_text(good, encoding='utf-8')

    def test_call_a_refuses_a_name_that_is_not_utf8(self):
        """Item 6 (outside attack r2): it was refused only after the copy, which left a partial folder."""
        bad = os.path.join(os.fsencode(str(self.out)), b'bad\xffname')
        with open(bad, 'wb') as handle:
            handle.write(b'x\n')
        with open(str(self.out / 'SHA256SUMS'), 'ab') as handle:     # not by sha256sum: uutils may refuse the name
            handle.write(shared.digest(os.fsdecode(bad)).encode('ascii') + b'  ./bad\xffname\n')
        self.fresh_shelf(0)
        self.assertRefusedByCallA(self.pull(), 'UTF-8')

    def test_a_target_that_is_there_is_refused_before_any_call(self):
        self.target.mkdir()
        self.assertRefused(self.pull(), 'already there')
        self.assertRefused(self.pull(to=self.tmp / 'none' / 'job'), 'none')
        self.assertEqual(list(self.target.iterdir()), [])
        self.assertEqual(self.calls('ssh'), [])

    def test_a_target_whose_parent_is_or_passes_through_a_link_is_refused(self):
        """Item 2 (M2, PM ruling): --to never goes through a symbolic link here either."""
        outside = self.tmp / 'outside'
        (outside / 'sub').mkdir(parents=True)
        (outside / 'keep.txt').write_text('mine\n', encoding='utf-8')
        link = self.tmp / 'shelf_link'
        link.symlink_to(outside)
        before = shared.snapshot(outside)
        for to in (link / 'got', link / 'sub' / 'got'):
            with self.subTest(str(to)):
                self.assertRefused(self.pull(to=to), 'link')
                self.assertEqual(shared.snapshot(outside), before)
        self.assertEqual(self.calls('ssh'), [])

    def test_files_the_lanes_sums_do_not_list_are_refused_unless_they_are_allowed(self):
        (self.out / 'logs' / 'late.log').write_text('late\n', encoding='utf-8')
        ran = self.pull()
        self.assertNoDelivery(ran, 'logs/late.log', '--allow-unlisted')
        left, = self.shelf.iterdir()                # the partial folder stays, and is named
        self.assertIn(str(left), ran.stderr)
        self.assertRan(self.pull('--allow-unlisted=logs/late.log'))
        self.assertIn('logs/late.log', shared.listed(self.target / 'SHA256SUMS'))

    def test_bad_arguments_never_reach_ssh(self):
        for options in ({'host': '-oProxyCommand=x'}, {'host': ''}, {'user': '-x'}, {'out': 'work/job/out'},
                        {'out': '/a/../b'}, {'marker': '../DONE'}, {'marker': ''}, {'to': ''}):
            with self.subTest(options):
                self.assertNoDelivery(self.pull(**options))
        self.assertEqual(self.calls('ssh'), [])

    def test_a_marker_of_dot_or_dot_dot_never_reaches_ssh(self):
        """Item 7 (N3): . and .. are folders, never the file a lane writes last."""
        for marker in ('.', '..', 'SHA256SUMS', 'SHA256SUMS.lane'):
            with self.subTest(marker=marker):
                self.forget_calls()
                self.assertNoDelivery(self.pull(marker=marker), 'marker')
                self.assertEqual(self.calls('ssh'), [])

    def test_the_out_folder_is_an_argument_and_never_shell_text(self):
        strange = self.out.parent / "o'ut $(touch hit); x"
        self.out.rename(strange)
        self.assertRan(self.pull(out=strange))
        self.assertEqual(list(self.tmp.rglob('hit')), [])

    def test_the_shell_name_runs_the_same_program(self):
        shared.need(self, 'pm-deliver.sh')
        self.assertRan(self.run_program(['sh', shared.STAGE / 'pm-deliver.sh'] + self.pull_args()))
        self.assertTrue(self.target.is_dir())
        self.assertRefused(self.run_program(['sh', shared.STAGE / 'pm-deliver.sh'] + self.pull_args()))


if __name__ == '__main__':
    unittest.main()
