"""kittrial-5bb.618 slice 3: the install check and the installed-interfaces records.

The rules (INTERFACE_DISCIPLINE section 2; the PM's answers Q2-Q4, 2026-12-06 04:09Z; coordinator C1, C3):
- A box keeps installed-interfaces/<component>.json: that component's current interfaces.json.
- A release REFUSES when one of its consumed keys has no installed provider, or the installed provider of that
  interface is at another major. It WARNS when the provider's revision is below min_revision in the same major, for
  any revision difference on a '-draft.' key, and for an entry carrying a note. implements gets no provider check.
- It also refuses when installing it would leave an INSTALLED component without a provider it had (the release drops
  or re-majors a key someone consumes).
- --first-release downgrades a missing provider to a warning, only when no installed file names that interface at
  all; it is refused when the release's own component already has a file (release two or later); its use is logged.
- check-interfaces is reusable for any component's release and never runs vectors (Q3). The kit ships no contract
  vectors, so the kit's installer runs none (C2 dropped).
- The record is written atomically, read-only, only after a successful switch; a refused or failed install leaves it
  unchanged (C3). The same-release reinstall and activate re-run the check before switching; rollback re-runs it and
  only warns, and restores the previous release's file (C1, C3).
- register-installed writes a component's file once, for a box that holds it without one.
"""
import json
import os
import stat
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / 'tools'), str(ROOT / 'tests')]
import interfaces_manifest as manifest  # noqa: E402

RELEASE = 'a' * 40
SHA = 'b' * 64


def doc(component, provides=(), consumes=(), implements=()):
    return {'schema_version': 1, 'component': component, 'release': RELEASE,
            'provides': [dict({'schema_sha256': SHA}, **p) for p in provides],
            'consumes': list(consumes), 'implements': list(implements)}


def refdata(revision=4, key='iface.im-refdata.v1'):
    return doc('refdata', provides=[{'key': key, 'revision': revision}])


def needs(key='iface.im-refdata.v1', min_revision=3, component='im2', **more):
    return doc(component, consumes=[dict({'key': key, 'min_revision': min_revision}, **more)])


def levels(findings):
    return [level for level, _ in findings]


class TheCheck(unittest.TestCase):
    def test_a_met_need_is_clean(self):
        self.assertEqual([], manifest.check(needs(), {'refdata': refdata(4)}))
        self.assertEqual([], manifest.check(needs(min_revision=4), {'refdata': refdata(4)}))

    def test_a_missing_provider_refuses_and_names_the_key(self):
        findings = manifest.check(needs(), {})
        self.assertEqual(['refuse'], levels(findings))
        self.assertIn('iface.im-refdata.v1', findings[0][1])

    def test_a_major_mismatch_refuses_and_names_the_installed_major(self):
        findings = manifest.check(needs(key='iface.im-refdata.v2'), {'refdata': refdata(4)})
        self.assertEqual(['refuse'], levels(findings))
        self.assertIn('v1', findings[0][1])

    def test_a_lower_revision_in_the_same_major_only_warns(self):
        self.assertEqual(['warn'], levels(manifest.check(needs(min_revision=5), {'refdata': refdata(4)})))

    def test_a_draft_warns_on_any_revision_difference(self):
        draft = 'iface.enquiry-draft.v1'
        self.assertEqual(['warn'], levels(manifest.check(needs(key=draft, min_revision=2), {'refdata': refdata(3, draft)})))
        self.assertEqual(['warn'], levels(manifest.check(needs(key=draft, min_revision=4), {'refdata': refdata(3, draft)})))
        self.assertEqual([], manifest.check(needs(key=draft, min_revision=3), {'refdata': refdata(3, draft)}))
        # not a draft: a higher installed revision is fine
        self.assertEqual([], manifest.check(needs(min_revision=2), {'refdata': refdata(3)}))

    def test_implements_gets_no_provider_check_and_a_note_warns(self):
        release = doc('refdata', implements=[{'key': 'iface.component-status.v1', 'revision': 1}])
        self.assertEqual([], manifest.check(release, {}))
        noted = doc('refdata', implements=[{'key': 'iface.component-status.v1', 'revision': 1, 'note': 'rev 2 pending'}])
        self.assertEqual(['warn'], levels(manifest.check(noted, {})))

    def test_the_releases_own_old_file_is_not_its_provider(self):
        # refdata needs what only its OLD release provided: the new release replaces that file.
        release = doc('refdata', consumes=[{'key': 'iface.im-refdata.v1', 'min_revision': 1}])
        self.assertEqual(['refuse'], levels(manifest.check(release, {'refdata': refdata(4)})))

    def test_an_installed_consumer_is_not_left_without_its_provider(self):
        installed = {'refdata': refdata(4), 'im2': needs(min_revision=3)}
        dropping = doc('refdata', provides=[{'key': 'iface.refdata-limits.v1', 'revision': 1}])
        findings = manifest.check(dropping, installed)
        self.assertEqual(['refuse'], levels(findings))
        self.assertIn('im2', findings[0][1])
        self.assertEqual(['refuse'], levels(manifest.check(refdata(4, 'iface.im-refdata.v2'), installed)))
        self.assertEqual(['warn'], levels(manifest.check(refdata(2), installed)))           # lower, same major
        self.assertEqual([], manifest.check(refdata(5), installed))
        # a need that was already unmet before this install is not this release's refusal
        self.assertEqual([], manifest.check(refdata(4), {'im2': needs(key='iface.other.v1')}))

    def test_first_release_downgrades_only_a_provider_with_no_file_at_all(self):
        self.assertEqual(['warn'], levels(manifest.check(needs(), {}, first_release=True)))
        # a file names the interface at another major: a real major mismatch, still refused
        self.assertEqual(['refuse'], levels(manifest.check(needs(key='iface.im-refdata.v2'), {'refdata': refdata(4)},
                                                           first_release=True)))

    def test_first_release_is_refused_from_release_two(self):
        # r2 (Neon SHOULD 2): a refusal FINDING, printed and exited like any other (exit 2), not an error (exit 1).
        findings = manifest.check(needs(), {'im2': needs()}, first_release=True)
        self.assertEqual('refuse', findings[0][0])
        self.assertIn('im2', findings[0][1])
        self.assertIn('--first-release', findings[0][1])

    def test_refusals_come_first_and_each_finding_is_one_line(self):
        release = doc('im2', consumes=[{'key': 'iface.a.v1', 'min_revision': 9}, {'key': 'iface.b.v1', 'min_revision': 1}])
        findings = manifest.check(release, {'refdata': doc('refdata', provides=[{'key': 'iface.a.v1', 'revision': 1}])})
        self.assertEqual(['refuse', 'warn'], levels(findings))
        self.assertTrue(all('\n' not in line for _, line in findings))


class TheRecords(unittest.TestCase):
    def setUp(self):
        import tempfile
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name) / 'installed-interfaces'

    def raw(self, document):
        return json.dumps(document, indent=1, sort_keys=True).encode('utf-8') + b'\n'

    def test_a_record_is_written_atomically_read_only_and_read_back(self):
        manifest.write_record(self.dir, self.raw(refdata()))
        path = self.dir / 'refdata.json'
        self.assertEqual(refdata(), json.loads(path.read_text()))
        self.assertFalse(os.stat(str(path)).st_mode & (stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH))
        self.assertEqual({'refdata': refdata()}, manifest.load_installed(self.dir))
        manifest.write_record(self.dir, self.raw(refdata(5)))                    # replaced although read-only
        self.assertEqual(5, manifest.load_installed(self.dir)['refdata']['provides'][0]['revision'])
        self.assertEqual(['refdata.json'], sorted(p.name for p in self.dir.iterdir() if p.suffix == '.json'))

    def test_a_record_that_is_not_its_component_or_not_v1_is_refused_by_name(self):
        self.dir.mkdir()
        (self.dir / 'other.json').write_bytes(self.raw(refdata()))
        with self.assertRaises(manifest.ManifestError) as caught:
            manifest.load_installed(self.dir)
        self.assertIn('other.json', str(caught.exception))
        (self.dir / 'other.json').unlink()
        (self.dir / 'refdata.json').write_bytes(b'{"schema_version": 2}')
        with self.assertRaises(manifest.ManifestError) as caught:
            manifest.load_installed(self.dir)
        self.assertIn('refdata.json', str(caught.exception))

    def test_an_absent_folder_is_an_empty_box_and_the_log_is_not_a_record(self):
        self.assertEqual({}, manifest.load_installed(self.dir))
        manifest.log_event(self.dir, {'action': 'test'})
        self.assertEqual({}, manifest.load_installed(self.dir))
        self.assertEqual('test', json.loads((self.dir / manifest.LOG_NAME).read_text().splitlines()[0])['action'])

    def test_a_read_only_record_is_replaced_and_removed_where_the_system_refuses_read_only_files(self):
        # r2 (Windows CI WinError 5): Windows refuses to replace or delete a read-only file. The record is made
        # writable just before, and left read-only after. Simulated: replace and remove refuse a read-only target.
        from unittest import mock
        real_replace, real_remove = os.replace, os.remove

        def strict(target):
            return os.path.exists(target) and not os.stat(target).st_mode & stat.S_IWUSR

        def replace(src, dst):
            if strict(dst):
                raise PermissionError(5, 'Access is denied', dst)
            return real_replace(src, dst)

        def remove(path):
            if strict(path):
                raise PermissionError(5, 'Access is denied', path)
            return real_remove(path)
        manifest.write_record(self.dir, self.raw(refdata()))
        with mock.patch.object(manifest.os, 'replace', replace), mock.patch.object(manifest.os, 'remove', remove):
            manifest.write_record(self.dir, self.raw(refdata(5)))
            path = self.dir / 'refdata.json'
            self.assertEqual(5, json.loads(path.read_text())['provides'][0]['revision'])
            self.assertFalse(os.stat(str(path)).st_mode & (stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH))
            manifest.remove_record(self.dir, 'refdata')
        self.assertFalse((self.dir / 'refdata.json').exists())

    def test_a_failed_replace_or_removal_leaves_the_record_read_only_and_no_temporary(self):
        # r3 (GLM N-1): the record was made writable before a replace or removal that then failed, and stayed so;
        # a failed replace also left its temporary file.
        from unittest import mock
        manifest.write_record(self.dir, self.raw(refdata()))
        path = self.dir / 'refdata.json'

        def refuse(*_args, **_kwargs):
            raise PermissionError(13, 'refused')
        with mock.patch.object(manifest.os, 'replace', refuse), self.assertRaises(PermissionError):
            manifest.write_record(self.dir, self.raw(refdata(5)))
        self.assertFalse(os.stat(str(path)).st_mode & (stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH))
        self.assertEqual(['refdata.json'], sorted(p.name for p in self.dir.iterdir()))
        self.assertEqual(4, json.loads(path.read_text())['provides'][0]['revision'])
        with mock.patch.object(manifest.os, 'remove', refuse), self.assertRaises(PermissionError):
            manifest.remove_record(self.dir, 'refdata')
        self.assertFalse(os.stat(str(path)).st_mode & (stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH))

    def test_a_record_is_removed_when_the_release_gone_back_to_had_none(self):
        manifest.write_record(self.dir, self.raw(refdata()))
        manifest.remove_record(self.dir, 'refdata')
        self.assertEqual({}, manifest.load_installed(self.dir))


import test_office_release as office  # noqa: E402


@unittest.skipUnless(sys.platform.startswith('linux'), 'Linux release install only')
class TheInstaller(office.ReleaseFixture):
    """The kit's own installer over releases that consume iface.im-refdata.v1 (and one that does not)."""

    def setUp(self):
        super().setUp()
        self.root = self.base / 'install'
        self.records = self.base / 'installed-interfaces'
        view = {'key': 'iface.im-refdata.v1', 'state': 'accepted',
                'record': {'key': 'iface.im-refdata.v1', 'revision': 4, 'state': 'accepted',
                           'schema': {'type': 'repo-path', 'path': 'x.json', 'commit': 'c' * 40, 'anchor': None,
                                      'media_type': 'application/schema+json', 'sha256': SHA}}}
        self.register_snapshot.write_text(json.dumps({'schema_version': 1, 'items': [view]}), encoding='utf-8')

    def release(self, build_id, consumes=()):
        (self.repo / 'interfaces.declared.json').write_text(json.dumps(
            {'schema_version': 1, 'component': 'orchestra-kit', 'provides': [], 'consumes': list(consumes),
             'implements': []}), encoding='utf-8')
        (self.repo / 'VERSION').write_text(build_id + '\n', encoding='utf-8')    # a new commit for each release
        self.commit()
        output = self.build(build_id)
        return output

    def install(self, output, *more):
        return self.run_tool('install', '--archive', output, '--sha256', office.sha(output.read_bytes()),
                             '--install-root', self.root, '--installed-interfaces', self.records, *more)

    def current(self):
        return os.readlink(str(self.root / 'current'))

    def record(self):
        path = self.records / 'orchestra-kit.json'
        return json.loads(path.read_text()) if path.exists() else None

    def provide_refdata(self):
        self.records.mkdir(exist_ok=True)
        path = self.records / 'refdata.json'
        if path.exists():
            os.chmod(str(path), 0o644)
        path.write_text(json.dumps(refdata(4)), encoding='utf-8')

    def test_a_refused_install_switches_nothing_and_writes_no_record(self):
        plain = self.release('k1')
        self.assertEqual(0, self.install(plain).returncode)
        before = (self.current(), self.record())
        needing = self.release('k2', consumes=[{'key': 'iface.im-refdata.v1', 'min_revision': 3}])
        refused = self.install(needing)
        self.assertEqual(2, refused.returncode, refused.stderr)
        self.assertIn('iface.im-refdata.v1', refused.stdout + refused.stderr)
        self.assertEqual(before, (self.current(), self.record()))
        self.assertFalse((self.root / 'releases' / 'k2').exists())

    def test_an_install_writes_the_record_after_the_switch(self):
        self.provide_refdata()
        needing = self.release('k3', consumes=[{'key': 'iface.im-refdata.v1', 'min_revision': 3}])
        done = self.install(needing)
        self.assertEqual(0, done.returncode, done.stderr)
        self.assertEqual('releases/k3', self.current())
        self.assertEqual('orchestra-kit', self.record()['component'])
        self.assertEqual([{'key': 'iface.im-refdata.v1', 'min_revision': 3}], self.record()['consumes'])

    def test_a_failed_install_leaves_the_record_unchanged(self):
        plain = self.release('k4')
        self.assertEqual(0, self.install(plain).returncode)
        before = self.record()
        broken = self.release('k5')
        os.chmod(str(self.records), 0o555)                     # the record folder cannot be written
        try:
            failed = self.install(broken)
        finally:
            os.chmod(str(self.records), 0o755)
        self.assertNotEqual(0, failed.returncode)
        self.assertEqual('releases/k4', self.current())        # refused BEFORE the switch: nothing changed
        self.assertEqual(before, self.record())

    def test_first_release_downgrades_and_is_logged_and_refused_from_release_two(self):
        needing = self.release('k6', consumes=[{'key': 'iface.im-refdata.v1', 'min_revision': 3}])
        done = self.install(needing, '--first-release')
        self.assertEqual(0, done.returncode, done.stderr)
        log = [json.loads(line) for line in (self.records / manifest.LOG_NAME).read_text().splitlines()]
        self.assertTrue(any(entry.get('first_release') is True for entry in log), log)
        again = self.release('k7', consumes=[{'key': 'iface.im-refdata.v1', 'min_revision': 3}])
        refused = self.install(again, '--first-release')
        self.assertNotEqual(0, refused.returncode)
        self.assertEqual('releases/k6', self.current())

    def needing_then_plain(self):
        self.provide_refdata()
        needing = self.release('k8', consumes=[{'key': 'iface.im-refdata.v1', 'min_revision': 3}])
        plain = self.release('k9')
        self.assertEqual(0, self.install(needing).returncode)
        self.assertEqual(0, self.install(plain).returncode)
        (self.records / 'refdata.json').chmod(0o644)
        (self.records / 'refdata.json').unlink()                  # the provider has gone meanwhile
        return needing, plain

    def test_rollback_only_warns_and_restores_the_previous_record(self):
        self.needing_then_plain()
        back = self.run_tool('rollback', '--install-root', self.root, '--installed-interfaces', self.records)
        self.assertEqual(0, back.returncode, back.stderr)        # C1: the way back stays open
        self.assertIn('WARNING', back.stdout)
        self.assertIn('iface.im-refdata.v1', back.stdout)
        self.assertEqual('releases/k8', self.current())
        self.assertEqual([{'key': 'iface.im-refdata.v1', 'min_revision': 3}], self.record()['consumes'])   # k8's file

    def test_activate_and_the_same_release_reinstall_re_run_the_check(self):
        needing, _ = self.needing_then_plain()
        forward = self.run_tool('activate', '--install-root', self.root, '--release', 'k8',
                                '--installed-interfaces', self.records)
        self.assertEqual(2, forward.returncode, forward.stderr)
        self.assertEqual('releases/k9', self.current())
        self.assertEqual([], self.record()['consumes'])
        again = self.install(needing)
        self.assertEqual(2, again.returncode, again.stderr)
        self.assertEqual('releases/k9', self.current())
        self.assertEqual([], self.record()['consumes'])

    def test_a_failed_switch_leaves_the_record_unchanged(self):
        # r2 (Neon SHOULD 1, C3): the record is written only AFTER the switch; a switch that fails, on install and on
        # activate, leaves it as it was. Mutant M4a (the record before the switch) passed every r1 test.
        import argparse
        from unittest import mock
        tools_dir = str(ROOT / 'tools')
        if tools_dir not in sys.path:
            sys.path.insert(0, tools_dir)
        import office_release as tool
        self.provide_refdata()
        first = self.release('k12')
        second = self.release('k13', consumes=[{'key': 'iface.im-refdata.v1', 'min_revision': 3}])
        self.assertEqual(0, self.install(first).returncode)
        before = (self.current(), self.record())

        def failing(*_args, **_kwargs):
            raise OSError('the switch failed')
        install_args = argparse.Namespace(archive=str(second), sha256=office.sha(second.read_bytes()),
                                          install_root=str(self.root), installed_interfaces=str(self.records),
                                          first_release=False)
        with mock.patch.object(tool, '_switch', failing), mock.patch.dict(os.environ, {'TMPDIR': str(self.scratch)}):
            with self.assertRaises(OSError):
                tool.install(install_args)
        self.assertEqual(before, (self.current(), self.record()))
        activate_args = argparse.Namespace(install_root=str(self.root), release='k13',
                                           installed_interfaces=str(self.records), first_release=False)
        with mock.patch.object(tool, '_switch', failing):
            with self.assertRaises(OSError):
                tool.activate(activate_args)
        self.assertEqual(before, (self.current(), self.record()))

    def test_an_interrupted_rollback_leaves_the_record_matching_current(self):
        # r3 (GLM N-4, C3): rollback links `current`, then writes the record, then links `previous`. Interrupted at
        # either link, the record names the release `current` names. Mutant M4c (the record before the links) dies.
        import argparse
        from unittest import mock
        tools_dir = str(ROOT / 'tools')
        if tools_dir not in sys.path:
            sys.path.insert(0, tools_dir)
        import office_release as tool
        self.provide_refdata()
        first = self.release('k14', consumes=[{'key': 'iface.im-refdata.v1', 'min_revision': 3}])
        second = self.release('k15')
        self.assertEqual(0, self.install(first).returncode)
        self.assertEqual(0, self.install(second).returncode)
        args = argparse.Namespace(install_root=str(self.root), installed_interfaces=str(self.records))
        real_link = tool._link
        for failing_at in (1, 2):
            calls = []

            def link(root, name, target, _n=failing_at):
                calls.append(name)
                if len(calls) == _n:
                    raise OSError('interrupted at link %d' % _n)
                return real_link(root, name, target)
            with self.subTest(failing_at=failing_at):
                with mock.patch.object(tool, '_link', link), self.assertRaises(OSError):
                    tool.rollback(args)
                expected = {'releases/k15': [], 'releases/k14': [{'key': 'iface.im-refdata.v1', 'min_revision': 3}]}
                self.assertEqual(expected[self.current()], self.record()['consumes'], (failing_at, self.current()))
            if failing_at == 2:
                break

    def test_a_release_without_interfaces_json_is_said_and_its_record_removed_on_the_way_back(self):
        first = self.release('k10')
        self.assertEqual(0, self.install(first).returncode)
        (self.root / 'releases' / 'k10' / 'kit' / 'interfaces.json').unlink()    # an older release: no file
        second = self.release('k11')
        self.assertEqual(0, self.install(second).returncode)
        self.assertIsNotNone(self.record())
        back = self.run_tool('rollback', '--install-root', self.root, '--installed-interfaces', self.records)
        self.assertEqual(0, back.returncode, back.stderr)
        self.assertIn('interfaces.json', back.stdout)
        self.assertIsNone(self.record())

    # -- the tool alone, without its companion (C1; kittrial-rzpl) ------------------------

    def two_installed_and_the_tool_alone(self):
        """r1 then r2 installed (r2 current, r1 previous), and office_release.py copied to a folder of its own."""
        import shutil
        for build_id in ('r1', 'r2'):
            done = self.install(self.release(build_id))
            self.assertEqual(0, done.returncode, done.stderr)
        self.assertEqual(('releases/r2', 'releases/r1'), self.both_links())
        alone = self.base / 'alone'
        alone.mkdir()
        shutil.copy(str(ROOT / 'tools' / 'office_release.py'), str(alone / 'office_release.py'))
        return alone / 'office_release.py'

    def run_alone(self, tool, *args):
        import subprocess
        return subprocess.run([sys.executable, '-I', str(tool), *map(str, args)], capture_output=True, text=True,
                              env=dict(os.environ, TMPDIR=str(self.scratch)))

    def both_links(self):
        return tuple(os.readlink(str(self.root / name)) for name in ('current', 'previous'))

    def test_the_tool_alone_says_it_needs_its_companion_and_still_rolls_back(self):
        # The docs publish "this installation tool" as a file: without interfaces_manifest.py beside it, an install
        # is refused with a sentence (no traceback) and the way back still works (C1), to a release that can be used
        # (kittrial-rzpl: rollback checks it first).
        tool = self.two_installed_and_the_tool_alone()
        needing = self.base / 'im2.json'
        needing.write_text(json.dumps(needs()), encoding='utf-8')
        said = self.run_alone(tool, 'check-interfaces', '--release', needing, '--installed', self.records)
        self.assertEqual(1, said.returncode)
        self.assertIn('interfaces_manifest.py', said.stderr)
        self.assertNotIn('Traceback', said.stderr)
        record = self.record()
        back = self.run_alone(tool, 'rollback', '--install-root', self.root)
        self.assertEqual(0, back.returncode, back.stderr)
        self.assertEqual(('releases/r1', 'releases/r2'), self.both_links())
        self.assertIn('record was not updated', back.stdout)
        self.assertEqual(record, self.record())                  # as the warning says

    def test_the_tool_alone_does_not_go_back_to_a_release_without_a_manifest(self):
        # The other side (kittrial-rzpl): the check of the release gone back to needs no companion either.
        tool = self.two_installed_and_the_tool_alone()
        (self.root / 'releases' / 'r1' / 'manifest.json').unlink()
        refused = self.run_alone(tool, 'rollback', '--install-root', self.root)
        self.assertEqual(('releases/r2', 'releases/r1'), self.both_links(), 'rollback switched to a release without a manifest')
        self.assertEqual(1, refused.returncode, refused.stdout + refused.stderr)
        self.assertIn('Nothing was changed: the release to go back to, r1, cannot be used', refused.stderr)
        self.assertIn('the release has no manifest', refused.stderr)
        self.assertIn('manifest.json is missing', refused.stderr)
        self.assertNotIn('Errno', refused.stderr)
        self.assertNotIn('Traceback', refused.stderr)


class TheCommands(unittest.TestCase):
    def setUp(self):
        import tempfile
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.records = self.base / 'installed-interfaces'

    def run_tool(self, *args):
        import subprocess
        return subprocess.run([sys.executable, str(ROOT / 'tools' / 'office_release.py'), *map(str, args)],
                              capture_output=True, text=True)

    def file(self, name, document):
        path = self.base / name
        path.write_text(json.dumps(document), encoding='utf-8')
        return path

    def test_check_interfaces_refuses_warns_and_passes_with_exit_codes(self):
        release = self.file('im2.json', needs())
        refused = self.run_tool('check-interfaces', '--release', release, '--installed', self.records)
        self.assertEqual(2, refused.returncode, refused.stderr)
        self.assertIn('REFUSED', refused.stdout)
        self.assertEqual(0, self.run_tool('check-interfaces', '--release', release, '--installed', self.records,
                                          '--first-release').returncode)
        self.records.mkdir()
        (self.records / 'refdata.json').write_text(json.dumps(refdata(4)), encoding='utf-8')
        self.assertEqual(0, self.run_tool('check-interfaces', '--release', release, '--installed', self.records).returncode)
        self.assertFalse([p for p in self.records.iterdir() if p.name != 'refdata.json'])   # the check writes nothing

    def test_first_release_on_release_two_is_a_printed_refusal_with_exit_2(self):
        # r2 (Neon SHOULD 2): it exited 1 with an error and skipped phone().
        self.records.mkdir()
        (self.records / 'im2.json').write_text(json.dumps(needs()), encoding='utf-8')
        release = self.file('im2-next.json', needs())
        done = self.run_tool('check-interfaces', '--release', release, '--installed', self.records, '--first-release')
        self.assertEqual(2, done.returncode, done.stderr)
        self.assertIn('REFUSED', done.stdout)
        self.assertIn('--first-release', done.stdout)
        self.assertTrue(all(len(line) <= 72 for line in done.stdout.splitlines()), done.stdout)

    def test_register_installed_writes_once(self):
        path = self.file('refdata-rc7.json', refdata(4))
        done = self.run_tool('register-installed', '--interfaces', path, '--installed', self.records)
        self.assertEqual(0, done.returncode, done.stderr)
        self.assertEqual(refdata(4), json.loads((self.records / 'refdata.json').read_text()))
        self.assertTrue(any(json.loads(line).get('action') == 'register-installed'
                            for line in (self.records / manifest.LOG_NAME).read_text().splitlines()))
        again = self.run_tool('register-installed', '--interfaces', path, '--installed', self.records)
        self.assertNotEqual(0, again.returncode)
        bad = self.base / 'bad.json'
        bad.write_text('{"schema_version": 1}')
        self.assertNotEqual(0, self.run_tool('register-installed', '--interfaces', bad, '--installed', self.base / 'x').returncode)
        self.assertFalse((self.base / 'x').exists())

    def test_no_vector_runner_in_the_check(self):
        # Q3: check-interfaces never runs vectors; the kit ships none, so its installer runs none (C2 dropped).
        source = (ROOT / 'tools' / 'interfaces_manifest.py').read_text(encoding='utf-8')
        self.assertNotIn('subprocess', source)
        self.assertNotIn('vector', source.lower().replace('never runs vectors', ''))


if __name__ == '__main__':
    unittest.main()
