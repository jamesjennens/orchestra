"""kittrial-5bb.607 r2: the writer record names bytes AND identity, and the suspended lifecycle.

The r1 review (01a215dc) found that a digest of the state text cannot tell this kit's write from an older kit's
restore of byte-equal content, that a suspending load recorded the foreign text, that a suspended credential had
no life of its own, that the export and the restore missed the partition, and that the endpoint read the state
another way. Each rule below has a test; each fails on r1 (rebased onto .592 r2, 21a41981) unless said otherwise.

- the record is schema 2 (``http_authority.parse_writer_record``): each entry is sha256, dev, ino, mtime_ns and
  size, at most two; a loaded file is trusted only when one entry matches its bytes and its identity, the
  identity of the descriptor the bytes were read from (items 1-2);
- every write hashes the exact bytes, writes the pending record after the temporary is closed, replaces, and
  confirms the record to the new file's identity stat'ed after the replace (VERIFIED condition 1);
- a load that suspends trusts nothing, saves at once and audits once (condition 6, item 3a);
- a suspended credential is not live, is kept and shown, and is refused at every boundary (item 3, condition 4);
- the export and the backup keep the partition (item 4); the restore refuses a broken one (item 6, condition 3);
- the service, the endpoint and admin read the state through one loader (item 7, condition 5);
- ``admin.py fenced-credentials`` takes the office lock, names itself, saves only on a change and audits.
"""
import copy
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest import mock

KIT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(KIT))
sys.path.insert(0, str(KIT / 'tests'))

import admin
import http_auth
import http_authority
from http_auth import Service, Store, token_hash
import test_fenced_credentials_607 as fenced
from test_fenced_credentials_607_rollback import OLDER, older_kit_present

SUFFIX = getattr(http_authority, 'WRITER_SUFFIX', None) or http_auth.WRITER_SUFFIX   # r1 kept it in http_auth


def record_of(path):
    return json.loads(Path(str(path) + SUFFIX).read_text(encoding='utf-8'))


def replaced_with(path, data, keep_mtime_from=None):
    """Another writer's atomic replace of ``path`` with ``data`` (every kit writer replaces; so does cp + mv)."""
    path = Path(path)
    temporary = path.with_name(path.name + '.other.tmp')
    temporary.write_bytes(data)
    if keep_mtime_from is not None:
        info = os.stat(str(keep_mtime_from))
        os.utime(str(temporary), ns=(info.st_atime_ns, info.st_mtime_ns))
    os.replace(str(temporary), str(path))


class R2Case(fenced.FencedCase):
    def path(self):
        self.service.store.save()
        return Path(self.service.store.path)

    def suspended_in(self, store):
        return bool(store.state['credentials'][self.rooms_id].get('suspended'))

    def assert_refused(self, store):
        service = Service(store, public_url='https://office.example.invalid')
        with self.assertRaises(http_auth.HttpError) as refused:
            service.authenticate(self.rooms)
        self.assertEqual(401, refused.exception.status)
        self.assertIn('suspended', str(refused.exception.body('r')))


class WriterIdentityTests(R2Case):
    def test_byte_equal_content_written_by_another_writer_is_suspended(self):
        path = self.path()
        replaced_with(path, path.read_bytes())          # an older kit's restore of identical bytes
        store = Store(path)
        self.assertTrue(self.suspended_in(store))
        self.assert_refused(store)

    def test_this_kits_own_restart_is_trusted_and_the_record_names_the_exact_bytes(self):
        # Condition 1's restart pin: on Windows CI this runs natively (NTFS moves LastWriteTime at close).
        path = self.path()
        store = Store(path)
        self.assertFalse(self.suspended_in(store))
        entries = record_of(path)['entries']
        self.assertEqual(1, len(entries))
        self.assertEqual(http_authority.writer_entry(path.read_bytes(), os.stat(str(path))), entries[0])
        self.assertNotIn(b'\r\n', path.read_bytes())

    def test_pre_revoke_bytes_put_back_after_a_revoke_are_suspended(self):
        path = self.path()
        before = path.read_bytes()                      # the rooms credential live
        self.service.state['credentials'][self.rooms_id]['revoked'] = True
        self.service.store.save()
        replaced_with(path, before)                     # Neon 5b: the older bytes put back
        self.assertTrue(self.suspended_in(Store(path)))

    def test_foreign_bytes_written_back_after_a_suspending_load_stay_suspended(self):
        path = self.path()
        stored = json.loads(path.read_text(encoding='utf-8'))
        stored['users'][self.ids['carl']]['last_login'] = 'x'
        foreign = (json.dumps(stored, ensure_ascii=False, indent=2) + '\n').encode('utf-8')
        replaced_with(path, foreign)
        self.assertTrue(self.suspended_in(Store(path)))      # suspends, and saves its own file
        entries = record_of(path)['entries']
        self.assertEqual(1, len(entries))
        self.assertNotEqual(http_authority.writer_entry(foreign, os.stat(str(path)))['sha256'], entries[0]['sha256'])
        replaced_with(path, foreign)                    # Neon 5c, Opus R1: the foreign bytes again
        store = Store(path)
        self.assertTrue(self.suspended_in(store))
        self.assert_refused(store)

    def test_a_suspending_load_never_records_the_foreign_file_even_unconfirmed(self):
        # Item 1c (Opus R1): the save a suspending load makes names its own new file; with its confirm failing,
        # the pending record shows what it carried, and the foreign file is not in it.
        path = self.path()
        stored = json.loads(path.read_text(encoding='utf-8'))
        stored['users'][self.ids['carl']]['last_login'] = 'f'
        foreign = (json.dumps(stored, ensure_ascii=False, indent=2) + '\n').encode('utf-8')
        replaced_with(path, foreign)
        foreign_entry = http_authority.writer_entry(foreign, os.stat(str(path)))
        real = http_auth.write_writer_record

        def write(target, entries):
            if len(entries) == 1 and entries[0]['sha256'] != foreign_entry['sha256'] and write.pending_seen:
                raise OSError('stopped before the confirm')
            write.pending_seen = True
            return real(target, entries)
        write.pending_seen = False
        with mock.patch('http_auth.write_writer_record', side_effect=write):
            self.assertTrue(self.suspended_in(Store(path)))
        self.assertNotIn(foreign_entry, record_of(path)['entries'])
        self.assertNotIn(foreign_entry['sha256'], [e['sha256'] for e in record_of(path)['entries']])

    def test_the_pending_entry_is_stated_after_the_handle_is_closed(self):
        # Condition 1, on Linux: a close that moves the mtime (as NTFS's LastWriteTime may), with the confirm
        # failing, leaves only the pending entry; it must name the closed file, so the restart trusts it.
        path = self.path()
        real_open = open

        class Closing:
            def __init__(self, name, *args, **kwargs):
                self.name = name
                self.handle = real_open(name, *args, **kwargs)

            def __enter__(self):
                return self.handle

            def __exit__(self, *exc):
                self.handle.close()
                info = os.stat(self.name)
                os.utime(self.name, ns=(info.st_atime_ns, info.st_mtime_ns + 3_000_000_000))
                return False
        real = http_auth.write_writer_record
        calls = []

        def write(target, entries):
            calls.append(len(entries))
            if len(calls) == 2:
                raise OSError('stopped before the confirm')
            return real(target, entries)
        self.service.state['users'][self.ids['carl']]['last_login'] = 'c'
        with mock.patch('http_auth.open', Closing, create=True), \
                mock.patch('http_auth.write_writer_record', side_effect=write):
            with self.service.store.lock:
                self.service.store._write()
        self.assertFalse(self.suspended_in(Store(path)))

    def test_a_stop_between_the_pending_record_and_the_replace_is_trusted(self):
        path = self.path()
        self.service.state['users'][self.ids['carl']]['last_login'] = 'y'
        with mock.patch.object(Store, '_replace', side_effect=OSError('stopped')):
            with self.assertRaises(OSError):
                with self.service.store.lock:
                    self.service.store._write()
        self.assertEqual(2, len(record_of(path)['entries']))
        self.assertFalse(self.suspended_in(Store(path)))

    def test_a_stop_between_the_replace_and_the_confirm_is_trusted(self):
        path = self.path()
        real = http_auth.write_writer_record
        calls = []

        def write(target, entries):
            calls.append(len(entries))
            if len(calls) == 2:
                raise OSError('stopped before the confirm')
            return real(target, entries)
        self.service.state['users'][self.ids['carl']]['last_login'] = 'z'
        with mock.patch('http_auth.write_writer_record', side_effect=write):
            with self.service.store.lock:
                self.service.store._write()             # the confirm's failure is not the save's
        self.assertEqual(2, len(record_of(path)['entries']))
        self.assertFalse(self.suspended_in(Store(path)))

    def test_the_identity_is_taken_after_the_replace(self):
        # Condition 1: a filesystem that moves the mtime when the handle closes or the file is renamed (NTFS
        # LastWriteTime) must not suspend this kit's own file: the confirm stats the replaced file.
        path = self.path()
        real = Store._replace

        def replace(store, temporary):
            real(store, temporary)
            info = os.stat(str(path))
            os.utime(str(path), ns=(info.st_atime_ns, info.st_mtime_ns + 2_000_000_000))
        self.service.state['users'][self.ids['carl']]['last_login'] = 'w'
        with mock.patch.object(Store, '_replace', replace):
            self.service.store.save()
        self.assertFalse(self.suspended_in(Store(path)))

    def test_a_damaged_or_older_record_suspends(self):
        path = self.path()
        good = record_of(path)
        entry = good['entries'][0]
        bad = {
            'three entries': dict(good, entries=[entry, entry, entry]),
            'bad hex': dict(good, entries=[dict(entry, sha256='X' * 64)]),
            'schema 1 (r1)': {'schema_version': 1, 'kit': 'kittrial-5bb.607', 'digests': [entry['sha256']]},
            'an extra key': dict(good, note='x'),
            'an extra entry key': dict(good, entries=[dict(entry, ctime_ns=1)]),
            'a boolean': dict(good, entries=[dict(entry, ino=True)]),
            'a negative size': dict(good, entries=[dict(entry, size=-1)]),
            'no entries': dict(good, entries=[]),
        }
        for name, record in bad.items():
            with self.subTest(name):
                Path(str(path) + SUFFIX).write_text(json.dumps(record), encoding='utf-8')
                store = Store(path)                     # suspends, and saves its own file
                self.assertTrue(self.suspended_in(store))
                store.state['credentials'][self.rooms_id].pop('suspended', None)
                store.save()                            # trusted again for the next case

    def test_st_ino_zero_compares_device_size_and_mtime(self):
        entry = {'sha256': 'a' * 64, 'dev': 3, 'ino': 0, 'mtime_ns': 5, 'size': 7}
        match = http_authority.writer_entries_match
        self.assertTrue(match(entry, dict(entry)))
        self.assertFalse(match(entry, dict(entry, dev=4)))
        self.assertFalse(match(entry, dict(entry, ino=9)))
        self.assertFalse(match(dict(entry, ino=9), dict(entry, ino=8)))
        self.assertFalse(match(entry, dict(entry, mtime_ns=6)))
        self.assertFalse(match(entry, dict(entry, sha256='b' * 64)))

    def test_a_copy_that_keeps_the_mtime_is_suspended_and_a_move_on_one_filesystem_is_not(self):
        path = self.path()
        copy_source = path.with_name('copy-source.json')
        shutil.copy2(str(path), str(copy_source))       # cp -a / rsync -a: a new inode, the same mtime
        replaced_with(path, copy_source.read_bytes(), keep_mtime_from=copy_source)
        self.assertTrue(self.suspended_in(Store(path)))
        self.service.store.state['credentials'][self.rooms_id].pop('suspended', None)
        fresh = Store(path)
        fresh.state['credentials'][self.rooms_id].pop('suspended', None)
        fresh.save()
        moved = path.with_name('moved-state.json')
        os.rename(str(path), str(moved))                # mv on one filesystem keeps the identity
        os.rename(str(path) + SUFFIX, str(moved) + SUFFIX)
        self.assertFalse(self.suspended_in(Store(moved)))


class WindowsIdentityTests(R2Case):
    """kittrial-5bb.607 r3 (.592 r3 condition 8): the record's identity comes from the same call a load checks it
    with, a handle's fstat. From Python 3.12 a Windows path stat and a handle fstat can disagree; each field the
    entry names is diverged in turn between os.stat and os.fstat, and this kit's own write is still trusted."""

    def test_a_path_stat_that_disagrees_with_fstat_never_suspends_this_kits_own_write(self):
        path = self.path()
        state = os.path.realpath(str(path))
        real_stat = os.stat
        for field in ('st_dev', 'st_ino', 'st_mtime_ns', 'st_size'):
            with self.subTest(field=field):
                def stat(target, *args, **kwargs):
                    info = real_stat(target, *args, **kwargs)
                    try:
                        same = os.path.realpath(os.fspath(target)) == state
                    except TypeError:
                        same = False
                    if not same:
                        return info
                    head = list(info[:10])
                    extra = {name: getattr(info, name) for name in ('st_atime_ns', 'st_mtime_ns', 'st_ctime_ns')}
                    if field == 'st_dev':
                        head[2] += 1
                    elif field == 'st_ino':
                        head[1] += 1
                    elif field == 'st_size':
                        head[6] += 1
                    else:
                        extra['st_mtime_ns'] += 1
                    return os.stat_result(head, extra)
                # r4 (CI, Linux 3.13 red, 3.10 green): from Python 3.11 Path.stat calls os.stat at call time, so
                # the lie also reached the store's OWN generation proof (_path_identity: a path stat compared with
                # the fstat generation, from the .607 base d44f0757), which rightly refused the save as superseded.
                # That proof is not what this test is about. The lie now reaches os.stat AND Path.stat on every
                # version (stricter for the writer identity), and the generation proof alone sees the truth, from
                # an fstat of the open file, as a Linux path stat of a regular file gives.
                store = self.service.store

                def path_stat(self_path, *args, **kwargs):
                    return stat(os.fspath(self_path), *args, **kwargs)

                def true_identity(self_store=store):
                    with open(os.path.realpath(str(self_store.path)), 'rb') as handle:
                        return self_store._identity(os.fstat(handle.fileno()))
                with mock.patch('os.stat', stat), mock.patch('pathlib.Path.stat', path_stat), \
                        mock.patch.object(Store, '_path_identity', true_identity):
                    with self.service.store.lock:
                        self.service.store.state['activity_fixture_nonce'] = field
                        self.service.store.save()
                    # kittrial-5bb.677 (NOTE 3, mutant M4b): pin the load's fstat inside the mocked block too.
                    self.assertFalse(self.suspended_in(Store(path)))
                self.assertFalse(self.suspended_in(Store(path)))


class SuspendingLoadTests(R2Case):
    def foreign(self, path):
        stored = json.loads(path.read_text(encoding='utf-8'))
        stored['users'][self.ids['carl']]['last_login'] = 'q'
        replaced_with(path, (json.dumps(stored, ensure_ascii=False, indent=2) + '\n').encode('utf-8'))

    def test_a_suspending_load_saves_at_once_with_one_audit_event(self):
        path = self.path()
        self.foreign(path)
        Store(path)                                     # and nothing else: a crash right after the load
        on_disk = json.loads(path.read_text(encoding='utf-8'))
        self.assertTrue(on_disk['fenced_credentials'][self.rooms_id].get('suspended'))
        events = [e for e in on_disk['audit'] if e.get('action') == 'credential.suspend']
        self.assertEqual(1, len(events))
        self.assertIn(self.rooms_id, events[0]['reason'])
        Store(path)                                     # its own file now: trusted, no second event
        on_disk = json.loads(path.read_text(encoding='utf-8'))
        self.assertEqual(1, len([e for e in on_disk['audit'] if e.get('action') == 'credential.suspend']))

    def test_a_reload_while_running_suspends_and_saves(self):
        path = self.path()
        self.foreign(path)
        self.service.store.refresh_authority(reload=True)
        self.assertTrue(self.suspended_in(self.service.store))
        on_disk = json.loads(path.read_text(encoding='utf-8'))
        self.assertTrue(on_disk['fenced_credentials'][self.rooms_id].get('suspended'))
        with self.assertRaises(http_auth.HttpError) as refused:
            self.service.authenticate(self.rooms)
        self.assertEqual(401, refused.exception.status)

    def test_the_reconcile_path_checks_the_writer_too(self):
        path = self.path()
        self.foreign(path)
        self.service.store.unsaved_since = self.service.store.clock()     # memory holds what the file does not
        self.service.store.refresh_authority(reload=True)
        self.assertTrue(self.suspended_in(self.service.store))
        on_disk = json.loads(path.read_text(encoding='utf-8'))
        self.assertTrue(on_disk['fenced_credentials'][self.rooms_id].get('suspended'))


    def test_a_failed_reconcile_write_leaves_the_suspensions_as_they_were(self):
        # r4 (Neon SHOULD-1): a failed write restored the state and the trusted entry but left _suspended_unsaved set.
        from unittest import mock
        path = self.path()
        self.foreign(path)
        store = self.service.store
        store.unsaved_since = store.clock()
        before = list(store._suspended_unsaved)

        def failing():
            raise OSError('disk full')
        with mock.patch.object(store, '_write', failing), self.assertRaises((OSError, http_auth.HttpError)):
            store.refresh_authority(reload=True)         # a failed reconcile write is answered as busy
        self.assertEqual(before, store._suspended_unsaved)

class BinaryOpenTests(unittest.TestCase):
    """r4 (Neon NOTE-1): on Windows an os.open descriptor without O_BINARY is text mode, so a 'wb' write through it
    turned each newline into CRLF and the bytes on disk differed from the sha recorded. Both writers open with
    O_BINARY where the platform defines it (patched in here, as Linux has none)."""

    def test_both_writers_open_binary(self):
        import tempfile
        from unittest import mock
        seen = []
        real_open = os.open

        def recording(path, flags, *rest):
            seen.append(flags)
            return real_open(path, flags & ~0x8000, *rest)
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(os, 'O_BINARY', 0x8000, create=True), \
                mock.patch.object(http_auth.os, 'open', recording):
            state = Path(tmp) / 'state.json'
            http_auth.write_writer_record(state, [{'sha256': 'a' * 64}])
            http_auth.write_state_bytes(state, b'{}\n', None, False)
        self.assertGreaterEqual(len(seen), 2)
        self.assertTrue(all(flags & 0x8000 for flags in seen), seen)

    def test_the_docs_say_fstat(self):
        text = (Path(__file__).resolve().parents[1] / 'docs' / 'HTTP_DEPLOYMENT.md').read_text(encoding='utf-8')
        start = text.index('**After another kit wrote the state.**')
        self.assertIn('fstat', text[start:start + 600])
        self.assertNotIn('`os.stat`', text[start:start + 600])

class ReconcileMarkerTests(unittest.TestCase):
    """r4 (Neon hygiene): mark_suspended writes a dict marker, and the reconcile table carried 'suspended' only when
    set to True, so a suspension in unsaved memory was dropped onto a newer image. It is carried now, and never
    overwrites the marker the newer image already has."""

    def states(self, theirs_marker=None):
        def blank():
            return {'credentials': {'c1': {'id': 'c1', 'scopes': ['rooms'], 'revoked': False}}, 'audit': []}
        base, mine, theirs = blank(), blank(), blank()
        mine['credentials']['c1']['suspended'] = {'at': '2026-12-06T00:00:00Z', 'reason': 'mine'}
        if theirs_marker is not None:
            theirs['credentials']['c1']['suspended'] = theirs_marker
        return base, mine, theirs

    def test_an_unsaved_suspension_is_carried(self):
        base, mine, theirs = self.states()
        carried, dropped = http_auth.reconcile_states(base, mine, theirs, appended=[])
        self.assertEqual({'at': '2026-12-06T00:00:00Z', 'reason': 'mine'}, theirs['credentials']['c1']['suspended'])
        self.assertFalse([d for d in dropped if 'suspended' in str(d)], dropped)

    def test_the_newer_images_own_marker_stays(self):
        theirs_marker = {'at': '2026-12-05T00:00:00Z', 'reason': 'theirs'}
        base, mine, theirs = self.states(dict(theirs_marker))
        http_auth.reconcile_states(base, mine, theirs, appended=[])
        self.assertEqual(theirs_marker, theirs['credentials']['c1']['suspended'])

    def test_the_table_names_the_marker_as_a_dict(self):
        self.assertNotIn('suspended', http_auth.RECONCILE_TRUE_NARROWS)
        self.assertIn('suspended', http_auth.RECONCILE_MARKER_NARROWS)

class PendingPairTests(R2Case):
    """r4 (zcrev S1, probe D): a stop between the replace and the confirm leaves the record [old, new], and a load
    trusts either. With the old inode kept by a hard link, the pre-revoke file moved back was TRUSTED. A Store load
    that trusts one entry of a two-entry record now confirms the record to that entry alone (under the exclusive
    lock, while the file is still that entry); a read-only load writes nothing."""

    def stopped_revoke(self):
        path = self.path()
        keep = path.with_name(path.name + '.old-inode')
        os.link(str(path), str(keep))                                   # the pre-revoke inode, kept
        self.addCleanup(lambda: keep.exists() and keep.unlink())
        self.service.store.refresh_authority(reload=True)              # the link moved the ctime: adopt it
        self.assertFalse(self.suspended_in(self.service.store))
        self.service.state['credentials'][self.rooms_id]['revoked'] = True
        with mock.patch.object(http_auth, 'confirm_writer_record', lambda _path, _data, pending: pending):
            self.service.store.save()                                   # stopped before step 5
        self.assertEqual(2, len(record_of(path)['entries']))
        return path, keep

    def test_a_load_that_trusts_one_of_two_entries_confirms_it_alone(self):
        path, keep = self.stopped_revoke()
        reloaded = Store(path)
        self.assertTrue(reloaded.state['credentials'][self.rooms_id]['revoked'])
        self.assertFalse(self.suspended_in(reloaded))
        self.assertEqual(1, len(record_of(path)['entries']))
        os.replace(str(keep), str(path))                                # probe D: the pre-revoke file moved back
        again = Store(path)
        credential = again.state['credentials'][self.rooms_id]
        self.assertTrue(credential.get('suspended') or credential.get('revoked'), credential)
        self.assert_refused(again)

    def test_the_confirm_never_names_an_entry_the_file_no_longer_is(self):
        # The file moved on to the pair's OTHER entry (this kit's own write, not yet confirmed) between the load and
        # the confirm: naming the stale entry alone would make this kit's own file look foreign.
        path, _keep = self.stopped_revoke()
        old, new = record_of(path)['entries']
        store = self.service.store
        store._confirm_pending = old
        store._confirm_trusted()
        self.assertEqual([old, new], record_of(path)['entries'])
        self.assertFalse(self.suspended_in(Store(path)))

    def test_a_read_only_load_writes_nothing(self):
        path, _keep = self.stopped_revoke()
        record = Path(str(path) + http_authority.WRITER_SUFFIX)
        before = record.read_bytes()
        http_authority.load_state_document(path)
        self.assertEqual(before, record.read_bytes())

    def test_a_refresh_at_a_request_boundary_confirms_a_pending_pair_alone(self):
        # kittrial-5bb.677 (NOTE 2, mutant G3e): another Store writes the stopped revoke leaving a two-entry
        # writer record; the running service's refresh_authority(reload=True) must adopt it and confirm the
        # record down to one entry so the pre-revoke inode cannot be trusted again if moved back.
        path = self.path()
        keep = path.with_name(path.name + '.old-inode')
        os.link(str(path), str(keep))
        self.addCleanup(lambda: keep.exists() and keep.unlink())
        other = Store(path)
        self.assertFalse(self.suspended_in(other))
        other.state['credentials'][self.rooms_id]['revoked'] = True
        with mock.patch.object(http_auth, 'confirm_writer_record', lambda _path, _data, pending: pending):
            other.save()
        self.assertEqual(2, len(record_of(path)['entries']))
        self.service.store.refresh_authority(reload=True)
        self.assertTrue(self.service.state['credentials'][self.rooms_id]['revoked'])
        self.assertFalse(self.suspended_in(self.service.store))
        self.assertEqual(1, len(record_of(path)['entries']))
        os.replace(str(keep), str(path))
        again = Store(path)
        credential = again.state['credentials'][self.rooms_id]
        self.assertTrue(credential.get('suspended') or credential.get('revoked'), credential)
        self.assert_refused(again)

class LifecycleTests(R2Case):
    def suspend(self):
        self.service.state['credentials'][self.rooms_id]['suspended'] = {'at': '2026-11-29T00:00:00Z',
                                                                          'reason': 'written or restored by another kit'}

    def test_the_views_say_suspended_and_not_working(self):
        self.suspend()
        credential = self.service.state['credentials'][self.rooms_id]
        view = self.service.agent_credential_expiry_view(credential)
        self.assertFalse(view['working'])
        self.assertEqual({'at': '2026-11-29T00:00:00Z', 'reason': 'written or restored by another kit'}, view['suspended'])
        self.assertEqual(view['suspended'], self.service.credential_view(credential)['suspended'])

    def test_a_suspended_credential_is_not_live_and_extend_answers_409(self):
        self.suspend()
        credential = self.service.state['credentials'][self.rooms_id]
        self.assertFalse(self.service._credential_live(credential))
        self.service.store.save()
        answer = self.request('POST', '/v1/agents/%s/credentials/%s/extend' % (self.rooms_agent, self.rooms_id), {},
                              token=self.tokens['carl'], key='extend-suspended-607')
        self.assertEqual(409, answer.status, answer.data)
        self.assertIn('suspended', json.dumps(answer.data))

    def test_prune_keeps_it_and_the_agent_read_always_shows_it(self):
        agent = self.service.state['agents'][self.rooms_agent]
        self.suspend()
        oldest = self.service.state['credentials'][self.rooms_id]
        oldest['created_at'] = '2000-01-01T00:00:00Z'
        for n in range(http_auth.AGENT_DEAD_CREDENTIALS_KEPT + 3):
            dead = dict(copy.deepcopy(oldest), id='cred_dead%d' % n, revoked=True, created_at='2026-01-%02dT00:00:00Z' % (n + 1),
                        token_hash='dead%d' % n)
            dead.pop('suspended', None)
            self.service.state['credentials'][dead['id']] = dead
        with self.service.store.lock:
            self.service._prune_agent_credentials(agent)
        self.assertIn(self.rooms_id, self.service.state['credentials'])
        shown = [c['id'] for c in self.service._agent_credentials_shown(agent)]
        self.assertIn(self.rooms_id, shown)

    def test_the_request_boundary_refuses_it(self):
        principal = self.service.authenticate(self.rooms)
        self.suspend()
        with self.service.store.lock:
            with self.assertRaises(http_auth.HttpError) as refused:
                self.service._refresh_authority(principal)
        self.assertEqual(401, refused.exception.status)
        self.assertIn('suspended', str(refused.exception.body('r')))

    def test_the_web_labels_it_suspended_not_expired(self):
        node = shutil.which('node')
        if not node:
            self.skipTest('node is not installed')
        script = ("const [shim, lib] = process.argv.slice(1); await import(shim); const m = await import(lib);"
                  "const c = { id: 'c1', expires_at: '2026-12-01T00:00:00Z', working: false, revoked: false,"
                  " suspended: { at: 'x', reason: 'y' } };"
                  "console.log(JSON.stringify(m.expiryLine(c).textContent));")
        done = subprocess.run([node, '--input-type=module', '-e', script, (KIT / 'tests' / 'web_dom_shim.mjs').as_uri(),
                               (KIT / 'web' / 'js' / 'credentialLifetime.js').as_uri()],
                              capture_output=True, text=True, timeout=120)
        self.assertEqual(0, done.returncode, done.stderr[-2000:])
        self.assertTrue(json.loads(done.stdout.strip()).startswith('Suspended until an operator confirms it'))
        agents = (KIT / 'web' / 'js' / 'views' / 'agents.js').read_text(encoding='utf-8')
        self.assertIn("const works = (c) => (c.suspended ? false :", agents)
        self.assertIn("'Suspended: an operator confirms it'", agents)


class ExportAndBackupTests(R2Case):
    def test_the_export_keeps_the_partition(self):
        exported = self.service.export_state()
        self.assertIn(self.rooms_id, exported['fenced_credentials'])
        self.assertEqual(self.rooms_id, exported['fenced_credential_tokens'][token_hash(self.rooms)])
        self.assertNotIn(self.rooms_id, exported['credentials'])
        self.assertNotIn(token_hash(self.rooms), exported['credential_tokens'])
        self.assertIn(self.rooms_id, self.service.state['credentials'])     # memory is unchanged

    def test_the_backup_copy_keeps_both_fenced_keys(self):
        root = Path(tempfile.mkdtemp(prefix='backup-607-'))
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        (root / 'backups').mkdir()
        live = root / admin.HTTP_STATE_JSON
        shutil.copyfile(str(self.path()), str(live))
        admin.backup_http_state(root)
        copied = json.loads((root / 'backups' / admin.HTTP_STATE_JSON).read_text(encoding='utf-8'))
        self.assertIn(self.rooms_id, copied['fenced_credentials'])
        self.assertIn(token_hash(self.rooms), copied['fenced_credential_tokens'])


class RestoreInvariantTests(fenced.RestoreTests):
    """Item 6 and condition 3: what the load would refuse, the restore refuses first, and nothing changes."""

    def refused(self, change):
        before = self.live.read_bytes()
        document = json.loads(self.backed.read_text(encoding='utf-8'))
        change(document)
        self.backed.write_text(json.dumps(document), encoding='utf-8')
        with self.assertRaises(ValueError) as refused:
            admin.restore_http_state(self.root, credentials='keep')
        self.assertIn('nothing was changed', str(refused.exception))
        self.assertEqual(before, self.live.read_bytes())
        return str(refused.exception)

    def test_a_fenced_partition_that_is_not_a_map_of_records(self):
        self.refused(lambda d: d.__setitem__('fenced_credentials', [d['fenced_credentials']['cred_f']]))

    def test_an_id_on_both_sides(self):
        self.refused(lambda d: d['credentials'].__setitem__('cred_f', dict(d['fenced_credentials']['cred_f'])))

    def test_a_token_on_both_sides(self):
        def change(d):
            d.setdefault('credential_tokens', {})['h'] = 'cred_f'
        self.refused(change)

    def test_a_fenced_token_naming_no_fenced_record(self):
        self.refused(lambda d: d['fenced_credential_tokens'].__setitem__('h2', 'cred_missing'))

    def test_an_ordinary_token_naming_a_fenced_record(self):
        def change(d):
            d['fenced_credential_tokens'] = {}
            d.setdefault('credential_tokens', {})['h'] = 'cred_f'
        self.refused(change)

    def test_a_fenced_scope_among_the_ordinary_credentials(self):
        def change(d):
            record = d['fenced_credentials'].pop('cred_f')
            d['fenced_credential_tokens'] = {}
            d['credentials']['cred_f'] = record
        self.assertIn('fenced scope', self.refused(change))

    def test_an_ordinary_record_in_the_fenced_partition(self):
        self.refused(lambda d: d['fenced_credentials']['cred_f'].__setitem__('scopes', ['tasks']))

    def test_a_fenced_record_of_no_agent(self):
        self.assertIn('agent', self.refused(lambda d: d['fenced_credentials']['cred_f'].__setitem__('agent_id', None)))

    def test_keep_counts_the_fenced_credentials(self):
        text = admin.restore_http_state(self.root, credentials='keep')
        self.assertIn('Fenced credentials in it: 1 (0 revoked in the backup and stay revoked)', text)


class TwoAgentsRestoreTests(fenced.RestoreTests):
    """Item 7 (NEON_607_3): two fenced credentials of two agents, each revoked and each kept."""

    def setUp(self):
        super().setUp()
        document = json.loads(self.backed.read_text(encoding='utf-8'))
        second = dict(document['fenced_credentials']['cred_f'], id='cred_g', agent_id='agent_b', token_hash='g')
        document['fenced_credentials']['cred_g'] = second
        document['fenced_credential_tokens']['g'] = 'cred_g'
        self.backed.write_text(json.dumps(document), encoding='utf-8')

    def test_revoke_revokes_both(self):
        admin.restore_http_state(self.root, credentials='revoke')
        restored = json.loads(self.live.read_text(encoding='utf-8'))
        self.assertEqual({'cred_f': True, 'cred_g': True},
                         {key: record['revoked'] for key, record in restored['fenced_credentials'].items()})

    def test_keep_keeps_both_trusted(self):
        admin.restore_http_state(self.root, credentials='keep')
        store = Store(self.live)
        self.assertEqual({'cred_f': None, 'cred_g': None},
                         {key: store.state['credentials'][key].get('suspended') for key in ('cred_f', 'cred_g')})


class SharedLoaderTests(R2Case):
    def test_the_service_and_the_endpoint_see_the_same_credentials_and_suspensions(self):
        path = self.path()
        endpoint = http_authority.read_state(path)
        self.assertEqual(set(self.service.state['credentials']), set(endpoint['credentials']))
        self.assertEqual(set(self.service.state['credential_tokens']), set(endpoint['credential_tokens']))
        replaced_with(path, path.read_bytes())          # another writer: neither may trust it
        with mock.patch.object(Store, '_save_suspension'):              # the service's load, not yet saved
            store = Store(path)
        endpoint = http_authority.read_state(path)
        suspended = lambda state: {k for k, c in state['credentials'].items() if c.get('suspended')}
        self.assertEqual({self.rooms_id}, suspended(store.state))
        self.assertEqual(suspended(store.state), suspended(endpoint))
        with self.assertRaises(http_authority.AuthorityDenied) as refused:
            http_authority.decide(endpoint, http_authority.authority_request(
                self.service.authenticate(self.agent), self.project, http_authority.CAP_READ) | {
                    'credential_id': self.rooms_id})
        self.assertEqual(401, refused.exception.status)

    def test_admin_reads_the_live_state_through_the_loader(self):
        path = self.path()
        with mock.patch('http_authority.load_state_document', wraps=http_authority.load_state_document) as loader:
            admin.http_state_changes(path, json.loads(path.read_text(encoding='utf-8')))
        self.assertEqual(1, loader.call_count)


class FencedCredentialsCommandTests(R2Case):
    def test_nothing_suspended_writes_nothing(self):
        path = self.path()
        before = os.stat(str(path))
        text = admin.fenced_credentials(path, 'confirm')
        after = os.stat(str(path))
        self.assertIn('nothing was changed', text)
        self.assertEqual((before.st_ino, before.st_mtime_ns), (after.st_ino, after.st_mtime_ns))

    def test_each_action_is_audited(self):
        path = self.path()
        for action in ('confirm', 'revoke'):
            replaced_with(path, path.read_bytes())
            Store(path)                                 # suspends
            admin.fenced_credentials(path, action)
            on_disk = json.loads(path.read_text(encoding='utf-8'))
            events = [e for e in on_disk['audit'] if e.get('action') == 'credential.fenced_' + action]
            self.assertEqual(1, len(events), action)
            self.assertIn(self.rooms_id, events[0]['reason'])

    def test_the_refusal_names_the_command(self):
        try:
            import fcntl
        except ImportError:
            self.skipTest('no fcntl')
        root = Path(tempfile.mkdtemp(prefix='office-607-'))
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        fd = os.open(str(root / 'office-service.lock'), os.O_CREAT | os.O_RDWR, 0o600)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with self.assertRaises(ValueError) as refused:
            admin.office_service_lock(root, command='fenced-credentials', again='run fenced-credentials again')
        self.assertTrue(str(refused.exception).startswith('Refusing fenced-credentials:'))
        self.assertNotIn('--restore-http-state', str(refused.exception))
        source = (KIT / 'admin.py').read_text(encoding='utf-8')
        self.assertIn("fd=office_service_lock(root,command='fenced-credentials'", source)


@unittest.skipUnless(older_kit_present(), 'b1f2356c is not in this repository (a shallow clone)')
class OlderKitRestoreTests(unittest.TestCase):
    """b1f2356c's REAL restore_http_state, run on a state whose bytes it gives back unchanged (items 1-2, Neon 5a)."""

    @classmethod
    def setUpClass(cls):
        cls.older = Path(tempfile.mkdtemp(prefix='older-kit-'))
        archive = cls.older / 'kit.tar'
        with open(archive, 'wb') as handle:
            subprocess.run(['git', '-C', str(KIT), 'archive', '--format=tar', OLDER], stdout=handle, check=True,
                           timeout=300)
        with tarfile.open(archive) as bundle:
            if hasattr(tarfile, 'data_filter'):
                bundle.extractall(cls.older / 'kit', filter='data')
            else:
                bundle.extractall(cls.older / 'kit')
        archive.unlink()

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.older, ignore_errors=True)

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix='office-607-'))
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        (self.root / 'backups').mkdir()
        self.live = self.root / admin.HTTP_STATE_JSON
        store = Store(self.live)
        Service.bootstrap_superuser(store, fenced.ADMIN_NAME, fenced.ADMIN_PASSWORD)
        # Nothing b1f2356c's restore would change: no live ordinary credential or session, no unused reset or
        # pending invite. The one fenced credential is invisible to it.
        for session in store.state['sessions'].values():
            session['revoked'] = True
        store.state['reset_tokens'] = {}
        user = next(iter(store.state['users']))
        store.state['agents']['agent_a'] = {'id': 'agent_a', 'owner': user, 'name': 'A', 'enabled': True,
                                            'projects': []}
        store.state['credentials']['cred_f'] = {
            'id': 'cred_f', 'user_id': user, 'agent_id': 'agent_a', 'project_id': None, 'scopes': ['rooms'],
            'token_hash': 'f' * 64, 'revoked': False, 'label': 'rooms', 'created_at': 1.0, 'expires_at': 4102444800.0,
            'actor': None}
        store.state['credential_tokens']['f' * 64] = 'cred_f'
        store.save()
        self.assertFalse(Store(self.live).state['credentials']['cred_f'].get('suspended'))
        shutil.copyfile(str(self.live), str(self.root / 'backups' / admin.HTTP_STATE_JSON))

    def run_older_restore(self, credentials):
        script = ('import sys; from pathlib import Path; sys.path.insert(0, sys.argv[1]); import admin; '
                  'print(admin.restore_http_state(Path(sys.argv[2]), credentials=sys.argv[3]))')
        environment = dict(os.environ, HOME=str(self.root), TMPDIR=str(self.root), PYTHONDONTWRITEBYTECODE='1')
        done = subprocess.run([sys.executable, '-I', '-B', '-c', script, str(self.older / 'kit'), str(self.root),
                               credentials], capture_output=True, text=True, timeout=600, env=environment,
                              cwd=str(self.root))
        self.assertEqual(0, done.returncode, done.stderr[-3000:])

    def check(self, credentials):
        before = self.live.read_bytes()
        self.run_older_restore(credentials)
        after = self.live.read_bytes()
        # r4 (CI 47686046389, Windows): b1f2356c writes the state through a text-mode stream, so on Windows its
        # bytes are this kit's with each LF as CRLF (this kit writes LF, O_BINARY). The same text either way; on an
        # LF platform byte-equal, where a digest could not tell. The suspension is required on both.
        self.assertEqual(before, after.replace(b'\r\n', b'\n'))
        if os.linesep == '\n':
            self.assertEqual(before, after)
        store = Store(self.live)
        self.assertTrue(store.state['credentials']['cred_f'].get('suspended'))

    def test_revoke_on_identical_bytes_is_suspended(self):
        self.check('revoke')

    def test_keep_on_identical_bytes_is_suspended(self):
        self.check('keep')


if __name__ == '__main__':
    unittest.main()
