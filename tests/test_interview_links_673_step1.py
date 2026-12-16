"""kittrial-5bb.673 (S2) step 1: the two conditions the .672 r7 GLM merge review (21e35a5a) carried into S2,
by coordinator ruling with the PM on 2026-12-12 (review-k672r7-glm.md, SHOULD-1 and SHOULD-2).

- SHOULD-1: ``restore-new --restore-http-state --credentials keep`` counts the fenced credentials that were revoked
  IN THE BACKUP, not the interview credentials this restore revoked (``interview_links.revoke_unfinished`` runs
  first and revokes them). Those are listed only on their own "Fenced credentials revoked:" line.
- SHOULD-2: ``admin.py interview-links prepare-downgrade|revoke-unfinished`` rewrites http-state.json through
  ``http_auth.write_state_bytes``. When the live file is trusted (``writer_trusted_entry``), it keeps .607's writer
  record, so the next load suspends nothing. When it is not trusted, no trusted writer entry is created, so the
  next load still suspends the fenced credentials until an operator confirms or revokes them.

Every test runs the real service on a real store (GuestCase), with a rooms-scoped fenced credential made through
POST /v1/agents, as .607's own tests do.
"""
import json
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

_KIT = Path(__file__).resolve().parents[1]
for _entry in (str(_KIT), str(_KIT / 'tests')):
    if _entry not in sys.path:
        sys.path.insert(0, _entry)

import admin
from http_auth import Store
from http_authority import WRITER_SUFFIX, writer_entry, writer_trusted_entry
import record_json
from test_interview_links_guest import GuestCase

ROOMS = ['rooms']


class FencedRestoreCase(GuestCase):
    """Two rooms-scoped fenced credentials of carl's agents: ``self.free`` is assigned to nothing and
    ``self.held`` is the interviewer credential of one started (unfinished) link, ``self.made``."""

    def setUp(self):
        super().setUp()
        self.free = self.rooms_credential('Scribe one')
        self.held = self.rooms_credential('Scribe two')
        self.made = self.create(label='Restore desk', check_code=False)
        self.start(self.made)
        with self.store.lock:
            self.record(self.made)['interviewer_credential_id'] = self.held
            self.store.save()

    def rooms_credential(self, label):
        status, body = self.call('POST', '/v1/agents', {'name': label, 'working_directory': '/home/x/' + label,
                                                        'projects': ['north'], 'scopes': ROOMS}, self.carl)
        self.assertEqual(201, status, body)
        return body['credential']['id']

    def on_disk(self):
        return record_json.loads(self.state_path.read_text(encoding='utf-8'))

    def trusted_now(self):
        """The writer record's entry that names the live file as it is now, or None."""
        raw = self.state_path.read_bytes()
        return writer_trusted_entry(self.state_path, writer_entry(raw, os.stat(str(self.state_path))))

    def reload(self):
        """The live file read by a new kit, as after a restart: the fenced ids it suspended."""
        store = Store(self.state_path, clock=self.clock)
        return sorted(key for key, record in store.state['credentials'].items() if record.get('suspended'))


class ShouldOneKeepReportTests(FencedRestoreCase):
    """SHOULD-1: the keep report's "revoked in the backup" count is taken before the restore revokes anything."""

    def restore_keep(self, document):
        backups = self.tmp / 'backups'
        backups.mkdir(exist_ok=True)
        (backups / admin.HTTP_STATE_JSON).write_text(json.dumps(document), encoding='utf-8')
        with patch.object(admin, 'http_service_processes', return_value=[]):
            return admin.restore_http_state(self.tmp, named=str(self.state_path), credentials='keep',
                                            now=self.clock())

    def test_should1_none_revoked_in_the_backup_counts_zero_and_lists_the_interview_credential_once(self):
        document = self.on_disk()
        self.assertEqual({self.free, self.held}, set(document['fenced_credentials']))
        self.assertFalse(any(row.get('revoked') for row in document['fenced_credentials'].values()))
        report = self.restore_keep(document)
        self.assertIn('Fenced credentials in it: 2 (0 revoked in the backup and stay revoked)', report)
        self.assertIn('Fenced credentials revoked: %s.' % self.held, report)
        restored = self.on_disk()['fenced_credentials']
        self.assertIs(True, restored[self.held]['revoked'])          # the restore did revoke it
        self.assertFalse(restored[self.free].get('revoked'))          # the unassigned one stays live

    def test_should1_one_revoked_in_the_backup_counts_one_beside_the_one_this_restore_revoked(self):
        gone = self.rooms_credential('Scribe three')
        document = self.on_disk()
        document['fenced_credentials'][gone]['revoked'] = True
        report = self.restore_keep(document)
        self.assertIn('Fenced credentials in it: 3 (1 revoked in the backup and stay revoked)', report)
        self.assertIn('Fenced credentials revoked: %s.' % self.held, report)

    def test_should1_control_no_unfinished_link_no_revocation_line(self):
        document = self.on_disk()
        for record in document['interview_links'].values():
            record['interviewer_credential_id'] = None
        report = self.restore_keep(document)
        self.assertIn('Fenced credentials in it: 2 (0 revoked in the backup and stay revoked)', report)
        self.assertNotIn('Fenced credentials revoked:', report)


@unittest.skipUnless(os.name == 'posix', 'The stopped-office lock needs POSIX fcntl')
class ShouldTwoWriterRecordTests(FencedRestoreCase):
    """SHOULD-2: the maintenance commands write the way every writer of this kit does."""

    def maintain(self, action):
        with patch.object(admin, 'http_service_processes', return_value=[]):
            if action == 'prepare-downgrade':
                return admin.interview_link_maintenance(self.tmp, str(self.state_path), action)
            return admin.interview_link_maintenance(self.tmp, str(self.state_path), action,
                                                    reason='upgrade after rollback', now=self.clock())

    def flag_an_interviewer(self):
        """An enabled interviews-flagged agent with an ordinary credential, so prepare-downgrade changes something."""
        status, body = self.call('POST', '/v1/agents', {'name': 'Asker', 'working_directory': '/home/x/asker',
                                                        'projects': ['north'], 'scopes': ['read']}, self.carl)
        self.assertEqual(201, status, body)
        with self.store.lock:
            self.service.state['agents'][body['agent']['id']]['interviews'] = True
            self.store.save()
        return body['credential']['id']

    def test_should2_a_trusted_file_stays_trusted_after_revoke_unfinished(self):
        self.assertIsNotNone(self.trusted_now())
        self.assertEqual([], self.reload())                           # control: trusted before
        result = self.maintain('revoke-unfinished')
        self.assertEqual([self.made['link']['id']], result['links'])
        self.assertIsNotNone(self.trusted_now(), 'the writer record must name the rewritten file')
        self.assertEqual([], self.reload())                           # nothing suspended on the next load
        self.assertEqual(0o600, self.state_path.stat().st_mode & 0o777)
        on_disk = self.on_disk()['fenced_credentials']
        self.assertIs(True, on_disk[self.held]['revoked'])
        self.assertFalse(on_disk[self.free].get('revoked'))
        self.assertIsNone(on_disk[self.free].get('suspended'))

    def test_should2_a_trusted_file_stays_trusted_after_prepare_downgrade(self):
        stray = self.flag_an_interviewer()
        self.assertIsNotNone(self.trusted_now())
        result = self.maintain('prepare-downgrade')
        self.assertIn(stray, result['credentials'])
        self.assertIsNotNone(self.trusted_now(), 'the writer record must name the rewritten file')
        self.assertEqual([], self.reload())

    def test_should2_an_untrusted_file_gets_no_trusted_entry_and_still_suspends(self):
        # Another kit's write: the same bytes in a new file, so the writer record names neither its identity nor
        # (after the maintenance) its bytes.
        raw = self.state_path.read_bytes()
        os.unlink(str(self.state_path))
        self.state_path.write_bytes(raw)
        os.chmod(str(self.state_path), 0o600)
        self.assertIsNone(self.trusted_now())
        record_before = Path(str(self.state_path) + WRITER_SUFFIX).read_bytes()
        result = self.maintain('revoke-unfinished')
        self.assertEqual([self.made['link']['id']], result['links'])
        self.assertIsNone(self.trusted_now(), 'an untrusted file must not become trusted by a maintenance write')
        self.assertEqual(record_before, Path(str(self.state_path) + WRITER_SUFFIX).read_bytes())
        self.assertEqual([self.free], self.reload())                  # .607 still suspends the live fenced one

    def test_should2_a_refused_replace_leaves_the_trusted_file_trusted(self):
        """A service started during the write: the check before the replace refuses, the live file is unchanged,
        and the pending writer record still trusts it (write_state_bytes keeps the old entry beside the new)."""
        before = self.state_path.read_bytes()
        self.assertIsNotNone(self.trusted_now())
        real = admin.refuse_running_http_service
        calls = []

        def started_meanwhile(*args, **kwargs):
            calls.append(1)
            if len(calls) == 1:
                return real(*args, **kwargs)
            raise ValueError('Stop the service first (started during the write)')
        with patch.object(admin, 'http_service_processes', return_value=[]), \
                patch.object(admin, 'refuse_running_http_service', side_effect=started_meanwhile):
            with self.assertRaisesRegex(ValueError, 'started during the write'):
                admin.interview_link_maintenance(self.tmp, str(self.state_path), 'revoke-unfinished',
                                                 reason='upgrade after rollback', now=self.clock())
        self.assertEqual(2, len(calls))
        self.assertEqual(before, self.state_path.read_bytes())
        self.assertIsNotNone(self.trusted_now(), 'a refused replace must not leave the old file untrusted')
        self.assertEqual([], self.reload())

    def test_should2_nothing_to_change_writes_nothing(self):
        self.maintain('revoke-unfinished')
        before = (self.state_path.read_bytes(), Path(str(self.state_path) + WRITER_SUFFIX).read_bytes())
        again = self.maintain('revoke-unfinished')
        self.assertFalse(any(again.values()))
        self.assertEqual(before, (self.state_path.read_bytes(),
                                  Path(str(self.state_path) + WRITER_SUFFIX).read_bytes()))


if __name__ == '__main__':
    unittest.main()
