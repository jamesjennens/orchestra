"""Refuse partial native evidence and exercise the synthetic scale workload."""
import csv
import io
import json
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / 'tests')]
import agent_page_direct as direct
import briefing
import task_direct
import reserved_comments as reserved
from test_history_direct import answer


class Candidates(unittest.TestCase):
    def read(self, extra, inventory=b'correction\nflag\n'):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / 'deployment.private.json').write_text(json.dumps(dict(port='9876', password='test')))
            proc = Mock()
            proc.communicate.return_value = (b'finished\ncomplete\n', b'')
            proc.returncode = 0
            with patch.object(direct, 'project_database', return_value='pp'), \
                    patch.object(direct, 'database_owners', return_value={'pp': ['pp']}), \
                    patch.object(task_direct, '_read_until', side_effect=[answer(), extra, inventory]), \
                    patch('subprocess.Popen') as popen:
                popen.return_value.__enter__.return_value = proc
                return briefing._direct_task_rows(root, 'pp', 'pp-a')

    @staticmethod
    def response(*rows):
        data = io.StringIO(newline='')
        writer = csv.writer(data, lineterminator='\n')
        writer.writerow(['related'])
        for row in rows:
            item = dict(row)
            item['_count'] = len(item.pop('comments'))
            writer.writerow([json.dumps(item).encode().hex()])
        writer.writerow(['comment_id', 'issue_id', 'author', 'created_at', 'size', 'text'])
        for row in rows:
            for c in row['comments']:
                writer.writerow([c['id'], c['issue_id'], c['author'], c['created_at'],
                                 len(c['text'].encode()), c['text']])
        return data.getvalue().encode()

    def candidate(self, body='Plain note'):
        comment = dict(id='two', issue_id='pp-b', author='reader', text=body, created_at='2026-01-02 12:00:00')
        return dict(id='pp-b', title='Sample', status='closed', issue_type='task',
                    labels=['reference'], comments=[comment])

    @unittest.skipUnless(sys.platform == 'linux', 'Direct client needs Linux')
    def test_exact_candidate_body_and_count(self):
        text = 'A, "note"\r\nrelated\n紙'
        wire = self.response(self.candidate(text))
        self.assertEqual(self.read(wire)[1]['comments'][0]['text'], text)
        self.assertIsNone(self.read(wire.replace(b'note', b'notes')))
        self.assertIsNone(self.read(wire.split(b'two,pp-b')[0]))

    @unittest.skipUnless(sys.platform == 'linux', 'Direct client needs Linux')
    def test_bad_candidate_defers_to_export(self):
        self.assertIsNotNone(self.read(self.response(self.candidate())))
        row = self.candidate(reserved.REFERENCE_ENTRY_PREFIX + '{}')
        self.assertIsNone(self.read(self.response(row)))
        with self.assertRaises(ValueError):
            task_direct._related(self.response(row).split(b'related\n')[1], [], time.monotonic() + 2)

    @unittest.skipUnless(sys.platform == 'linux', 'Direct client needs Linux')
    def test_unreadable_acceptance_or_alias_defers_to_export(self):
        for label, prefix in [('requirement', reserved.ACCEPTANCE_PREFIX),
                              ('capability', reserved.CAPABILITY_ALIAS_PREFIX)]:
            row = self.candidate(prefix + '{}')
            row['labels'] = [label]
            with self.subTest(label=label):
                self.assertIsNone(self.read(self.response(row)))

    @unittest.skipUnless(sys.platform == 'linux', 'Direct client needs Linux')
    def test_duplicate_id_defers_to_export(self):
        row = self.candidate()
        self.assertIsNotNone(self.read(self.response(row)))
        self.assertIsNone(self.read(self.response(row, row)))

    @unittest.skipUnless(sys.platform == 'linux', 'Direct client needs Linux')
    def test_unbound_correction_defers_to_export(self):
        self.assertIsNotNone(self.read(self.response()))
        self.assertIsNone(self.read(self.response(), b'correction\n00\nflag\n'))

    @unittest.skipUnless(sys.platform == 'linux', 'Linux direct client')
    def test_slow_journal_cannot_extend_the_failed_attempt(self):
        def slow(*args):
            time.sleep(briefing.DIRECT_TASK_READ_SECONDS + 4)
            return dict(entries={}, invalid=[])
        with patch('lifecycle_voids.read_journal', side_effect=slow):
            start = time.monotonic()
            result = self.read(self.response())
            self.assertLess(time.monotonic() - start, briefing.DIRECT_TASK_READ_SECONDS + 1)
            self.assertIsNone(result)


class Evidence(unittest.TestCase):
    def test_secondary_event_with_other_parent_cannot_certify_a_verification(self):
        import task_evidence
        query = task_evidence.query('pp', {'entries': {}}, True, task_direct._quoted)
        self.assertNotIn('SELECT COUNT(*)', query)
        pair = dict(parent='pp-a', other_parent='outside-edge',
                    event=dict(id='pp-a.1', issue_type='event', created_at='2026-01-02 03:04:05'))
        raw = b'owner\nfact\n' + json.dumps(pair).encode().hex().encode() + b'\nledger\n'
        with self.assertRaises(ValueError):
            task_evidence.merge(raw, [dict(id='pp-a')], {}, {}, True, time.monotonic()+2)
        pair['other_parent'] = None
        rows = [dict(id='pp-a')]
        raw = b'owner\nfact\n' + json.dumps(pair).encode().hex().encode() + b'\nledger\n'
        task_evidence.merge(raw, rows, {}, {}, True, time.monotonic()+2)
        self.assertEqual(rows[-1]['id'], 'pp-a.1')


    def test_a_correction_that_names_another_task_is_unreadable(self):
        """A correction's comment stands on the task its binding names; the host journal alone does not say so (M-P7)."""
        import lifecycle_voids as voids
        import task_evidence
        binding = dict(event_id='pp-a.1', task='pp-a', dimension='implemented', value='passed', created_by='reader',
                       created_at='2026-01-02T03:04:05Z', payload=None, payload_sha256=None, native_sha256='a' * 64)
        payload = dict(schema_version=1, operation='void', operation_id='void-1', actor='op', reason='Sample',
                       evidence=['sample'], binding=binding, target_void=None)
        text = voids.PREFIX + json.dumps(payload)

        def inventory(task):
            comment = dict(id='one', issue_id=task, author='op', text=text, created_at='2026-01-02 03:04:06')
            return b'correction\n' + json.dumps(comment).encode().hex().encode() + b'\nflag\n'
        journal = dict(entries={'void-1': dict(payload=payload)}, invalid=[])
        with patch.object(voids, 'read_journal', return_value=journal):
            _, _, found = task_evidence.corrections(inventory('pp-a'), None, time.monotonic() + 5)
            self.assertEqual(found['void-1']['issue_id'], 'pp-a')
            with self.assertRaisesRegex(ValueError, 'Unreadable correction'):
                task_evidence.corrections(inventory('pp-b'), None, time.monotonic() + 5)


class ExactCatalogText(unittest.TestCase):
    def test_check_canonical_text_once_per_revision(self):
        import capability_records
        import export_requirements
        import proposal_records
        import reference_records
        import requirements
        from tools.slow_pages.task_records import catalogs

        parsers = ((reference_records, reference_records.parse_entry),
                   (capability_records, capability_records.parse_entry),
                   (proposal_records, proposal_records.parse_revision),
                   (requirements, reserved.parse_requirement_record))
        for (module, parse), row in zip(parsers, catalogs(1)):
            body = row['comments'][0]['text']
            with self.subTest(kind=row['labels'][0]):
                self.assertIsNone(parse(body + ' '))
                record = parse(body)
                self.assertIsNotNone(record)
                encode = Mock(wraps=requirements.canonical_bytes)
                with patch.object(module, 'canonical_bytes', encode), \
                        patch.object(export_requirements, 'canonical_bytes', encode):
                    self.assertEqual(parse(body), record)
                self.assertEqual(sum(call.args[0] == record for call in encode.call_args_list), 1)
