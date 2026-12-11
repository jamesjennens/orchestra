import copy
import json
import sys
import unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import review_workflow as w


class ReviewWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.issue = dict(id='task-1', assignee='worker', status='in_progress', comments=[])
        self.actor = 'worker'
        self.count = 0

    def payload(self, op, **extra):
        self.count += 1
        return dict(schema_version=1, operation=op, operation_id='op-'+str(self.count),
                    task='task-1', previous=w.project(self.issue)['latest_comment_id'], **extra)

    def contribution(self, **extra):
        p = dict(repository='ssh://git.example/project', commit='a'*40, base_commit='b'*40,
                 delivery=dict(kind='bundle', path='koopa:/deliveries/revision-1.bundle', sha256='c'*64),
                 summary='Implementation and test evidence',
                 supersedes=(w.project(self.issue)['contribution'] or {}).get('comment_id'))
        p.update(extra)
        return self.payload('contribute', **p)

    def run_native(self, args):
        self.assertEqual(args[:3], ['comments', 'add', 'task-1'])
        cid = str(len(self.issue['comments'])+1)
        self.issue['comments'].append(dict(id=cid, text=args[3], author=self.actor,
                                          created_at='2026-09-16T00:00:00Z'))
        return json.dumps({'id': cid})

    def send(self, p, actor='worker'):
        self.actor = actor
        return w.execute([self.issue], 'task-1', actor, p, self.run_native, ci_gate={'mode': 'off'})

    def request(self):
        return self.send(self.payload('request-changes', contribution=w.project(self.issue)['contribution']['comment_id'],
                                      items=[dict(id='fix', text='Correct the edge case')]), 'reviewer')['comment_id']

    def test_approval_refusal_names_assignee_response_and_reread(self):
        contribution = self.send(self.contribution())['comment_id']
        self.request()
        before = len(self.issue['comments'])
        with self.assertRaises(ValueError) as raised:
            self.send(self.payload('approve', contribution=contribution, summary='Looks good'), 'reviewer')
        expected = ('Cannot approve while requested changes remain unresolved: the task assignee (worker) '
                    'must use operation respond for every open item, then the reviewer must reread the current '
                    'review before approving.')
        self.assertEqual(expected, str(raised.exception))
        self.assertEqual(expected, w.unresolved_changes_approval_refusal('worker'))
        self.assertEqual(before, len(self.issue['comments']))

    def test_feedback_survives_new_revision_and_old_checkpoint(self):
        first = self.send(self.contribution())['comment_id']
        request = self.request()
        self.issue['comments'].append(dict(id='checkpoint', author='worker', created_at='2026-09-16T00:00:00Z',
                                           text='Kind: task-checkpoint-v1\n{"summary":"Ready for review"}'))
        second = self.send(self.contribution(commit='d'*40, delivery=dict(kind='remote', remote='ssh://git.example/project', branch='fix/revised')))['comment_id']
        state = w.project(self.issue)
        self.assertEqual(state['review_state'], 'changes-requested')
        self.assertEqual(state['pending_requests'][0]['contribution'], first)
        self.assertEqual(state['contribution']['comment_id'], second)
        self.assertEqual(state['contribution']['supersedes'], first)
        with self.assertRaisesRegex(ValueError, 'unresolved'):
            self.send(self.payload('approve', contribution=second, summary='Looks good'), 'reviewer')
        self.send(self.payload('respond', contribution=second, resolutions=[dict(request=request, item='fix', reason='Corrected', evidence=second)]))
        self.assertEqual(w.project(self.issue)['review_state'], 'awaiting-review')
        self.send(self.payload('approve', contribution=second, summary='Reviewed revised tests'), 'reviewer')
        self.assertEqual(w.project(self.issue)['review_state'], 'awaiting-integration')
        self.assertNotIn('lifecycle', w.project(self.issue))

    def test_stale_revision_review_and_cas(self):
        first = self.send(self.contribution())['comment_id']
        stale = self.payload('approve', contribution=first, summary='Reviewed')
        second = self.send(self.contribution())['comment_id']
        with self.assertRaisesRegex(ValueError, 'Stale'):
            self.send(stale, 'reviewer')
        stale['previous'] = second
        with self.assertRaisesRegex(ValueError, 'current contribution'):
            self.send(stale, 'reviewer')

    def test_idempotent_retry_after_handoff_and_later_records(self):
        p = self.contribution(); receipt = self.send(p)
        self.request(); self.issue['assignee'] = 'replacement'
        self.assertEqual(self.send(p)['comment_id'], receipt['comment_id'])
        self.assertTrue(self.send(p)['reconciled'])
        with self.assertRaisesRegex(ValueError, 'different payload or actor'):
            self.send(p, 'replacement')
        changed = dict(p, summary='Changed')
        with self.assertRaisesRegex(ValueError, 'different payload or actor'):
            self.send(changed)

    def test_owner_enforcement_and_closed_review(self):
        with self.assertRaisesRegex(ValueError, 'assigned owner'):
            self.send(self.contribution(), 'other')
        self.issue['assignee'] = None
        with self.assertRaisesRegex(ValueError, 'assigned owner'):
            self.send(self.contribution())
        self.issue['assignee'] = 'worker'; self.send(self.contribution()); self.issue['status'] = 'closed'
        with self.assertRaisesRegex(ValueError, 'Reopen'):
            self.request()

    def test_wrong_supersedes_and_unknown_resolution_do_not_write(self):
        self.send(self.contribution()); n = len(self.issue['comments'])
        with self.assertRaisesRegex(ValueError, 'supersede'):
            self.send(self.contribution(supersedes=None))
        with self.assertRaisesRegex(ValueError, 'unresolved request'):
            self.send(self.payload('respond', contribution='1', resolutions=[dict(request='none', item='fix', reason='done', evidence='commit')]))
        self.assertEqual(len(self.issue['comments']), n)

    def test_malformed_fork_and_unlinked_history_fail_closed(self):
        p = self.contribution(); self.send(p)
        original = copy.deepcopy(self.issue)
        for change in ('malformed', 'fork', 'unlinked'):
            self.issue = copy.deepcopy(original)
            bad = dict(p, operation_id='other')
            if change == 'unlinked': bad['previous'] = 'missing'
            raw = 'not-json' if change == 'malformed' else json.dumps(bad)
            self.issue['comments'].append(dict(id='other', text=w.PREFIX+raw, author='worker', created_at='now'))
            with self.assertRaises(ValueError): w.project(self.issue)

    def test_bounds_duplicate_items_and_exact_commits(self):
        for extra in ({'commit':'abc'}, {'base_commit':'z'*40}, {'summary':'x'*1201},
                      {'delivery':dict(kind='bundle', path='p', sha256='z'*64)}):
            with self.assertRaises(ValueError): self.send(self.contribution(**extra))
        self.send(self.contribution())
        items = [dict(id='i'+str(i), text='Fix') for i in range(20)]
        self.send(self.payload('request-changes', contribution='1', items=items), 'reviewer')
        with self.assertRaisesRegex(ValueError, '20 unresolved'):
            self.request()
        with self.assertRaisesRegex(ValueError, 'Duplicate'):
            self.send(self.payload('request-changes', contribution='1', items=[items[0], items[0]]), 'reviewer')

    def test_new_revision_invalidates_approval_but_no_native_status_change(self):
        self.send(self.contribution())
        self.send(self.payload('approve', contribution='1', summary='Approved'), 'reviewer')
        self.send(self.contribution())
        self.assertEqual(w.project(self.issue)['review_state'], 'awaiting-review')
        self.assertEqual(self.issue['status'], 'in_progress')

    def test_response_requires_owner_and_each_item_is_resolved_once(self):
        self.send(self.contribution(commit='a'*64, base_commit='b'*64))
        request = self.request()
        p = self.payload('respond', contribution='1', resolutions=[dict(request=request, item='fix', reason='Fixed', evidence='commit')])
        with self.assertRaisesRegex(ValueError, 'assigned owner'):
            self.send(p, 'reviewer')
        self.send(p)
        with self.assertRaisesRegex(ValueError, 'unresolved request'):
            self.send(self.payload('respond', contribution='1', resolutions=p['resolutions']))

    def test_no_contribution_is_explicit_and_ordinary_comments_are_ignored(self):
        self.issue['comments'] = [dict(text='Ready for review and deployed')]
        state = w.project(self.issue)
        self.assertEqual(state['review_state'], 'none')
        self.assertEqual(state['pending_requests'], [])
        self.assertIsNone(state['contribution'])
        with self.assertRaisesRegex(ValueError, 'current contribution'):
            self.send(self.payload('approve', contribution='unknown', summary='Approved'), 'reviewer')

    def test_field_diagnostics_name_every_missing_and_unknown_field(self):
        payload = self.contribution(extra_unknown=1, another_unknown=2)
        del payload['repository'], payload['summary']
        with self.assertRaises(ValueError) as raised:
            w.validate(payload, 'task-1')
        self.assertEqual('Invalid review workflow fields: missing required field(s): repository, summary; '
                         'unknown field(s): another_unknown, extra_unknown', str(raised.exception))
        missing = self.contribution()
        del missing['summary']
        with self.assertRaises(ValueError) as raised:
            w.validate(missing, 'task-1')
        self.assertEqual('Invalid review workflow fields: missing required field(s): summary',
                         str(raised.exception))
        with self.assertRaises(ValueError) as raised:
            w.validate(self.contribution(unknown=1), 'task-1')
        self.assertEqual('Invalid review workflow fields: unknown field(s): unknown', str(raised.exception))
        with self.assertRaises(ValueError) as raised:
            w.fields({'kind': 'bundle', 'branch': 'main'}, {'kind', 'path', 'sha256'})
        self.assertEqual('Invalid review workflow fields: missing required field(s): path, sha256; '
                         'unknown field(s): branch', str(raised.exception))

    def test_bundle_delivery_shape_rules_are_named(self):
        path = {'kind': 'bundle', 'path': 'host:/tmp/revision.bundle', 'sha256': 'c' * 64}
        attachment = {'kind': 'bundle', 'attachment': 'revision.bundle', 'sha256': 'c' * 64, 'bytes': 6}
        w.validate(self.contribution(delivery=path), 'task-1')
        w.validate(self.contribution(delivery=attachment), 'task-1')
        without_bytes = dict(attachment)
        del without_bytes['bytes']
        w.validate(self.contribution(delivery=without_bytes), 'task-1')
        cases = [
            (dict(path, branch='worker/task'),
             'Invalid bundle delivery fields: unknown field(s): branch'),
            ({'kind': 'bundle', 'path': 'host:/tmp/revision.bundle'},
             'Invalid bundle delivery fields: missing required field(s): sha256'),
            ({'kind': 'bundle', 'sha256': 'c' * 64},
             'Invalid bundle delivery fields: give exactly one of path or attachment'),
            (dict(path, attachment='revision.bundle'),
             'Invalid bundle delivery fields: give exactly one of path or attachment'),
            (dict(path, bytes=6),
             'Invalid bundle delivery fields: bytes is allowed only with attachment'),
            ({'kind': 'bundle', 'sha256': 'c' * 64, 'bytes': 6},
             'Invalid bundle delivery fields: bytes is allowed only with attachment'),
        ]
        for delivery, message in cases:
            with self.subTest(message=message):
                with self.assertRaises(ValueError) as raised:
                    w.validate(self.contribution(delivery=delivery), 'task-1')
                self.assertEqual(message, str(raised.exception))
        for name in ('/tmp/revision.bundle', '../revision.bundle', '', '.', ' revision.bundle', 'x' * 129):
            with self.subTest(name=name):
                with self.assertRaisesRegex(ValueError,
                                            '^Invalid bundle attachment: expected a plain task-file name$'):
                    w.validate(self.contribution(delivery=dict(attachment, attachment=name)), 'task-1')
        for count in (-1, True, 1.5, '6', None):
            with self.subTest(count=count):
                with self.assertRaisesRegex(ValueError, '^Invalid bundle bytes: expected a non-negative integer$'):
                    w.validate(self.contribution(delivery=dict(attachment, bytes=count)), 'task-1')

    def attachment_file(self, project, body=b'bundle', name='revision.bundle'):
        import hashlib
        import task_files
        digest = hashlib.sha256(body).hexdigest()
        blob = task_files.blob_path(project, digest, create=True)
        blob.write_bytes(body)
        entry = {'schema_version': 1, 'task': 'task-1', 'sha256': digest, 'name': name,
                 'bytes': len(body), 'media_type': task_files.OPAQUE, 'direction': 'from-worker',
                 'note': None, 'by': 'worker', 'at': '2026-11-28T00:00:00Z',
                 'record_comment': 'file-comment', 'withdrawn': None}
        task_files._write_entry(project, entry)
        return entry, blob

    def attachment_payload(self, entry, include_bytes=True):
        delivery = {'kind': 'bundle', 'attachment': entry['name'], 'sha256': entry['sha256']}
        if include_bytes:
            delivery['bytes'] = entry['bytes']
        return self.contribution(delivery=delivery)

    def send_with_journal(self, payload, journal, review_writes=True):
        self.actor = 'worker'
        return w.execute([self.issue], 'task-1', 'worker', payload, self.run_native, journal=journal,
                         review_writes=review_writes)

    def test_attachment_payload_is_verified_and_preserved_after_withdrawal(self):
        import tempfile
        import task_files
        with tempfile.TemporaryDirectory() as temp:
            entry, blob = self.attachment_file(temp, b'exact bundle bytes')
            payload = self.attachment_payload(entry)
            payload['delivery']['sha256'] = payload['delivery']['sha256'].upper()
            receipt = self.send_with_journal(payload, temp)
            self.assertFalse(receipt['reconciled'])
            stored = w.project(self.issue)['contribution']['delivery']
            self.assertEqual(payload['delivery'], stored)
            self.assertEqual(payload['delivery'], w.contribution_delivery_records(self.issue)[0]['delivery'])
            entry['withdrawn'] = {'by': 'worker', 'at': '2026-11-28T01:00:00Z'}
            task_files._write_entry(temp, entry)
            blob.unlink()
            self.assertEqual(payload['delivery'], w.project(self.issue)['contribution']['delivery'])
            retry = self.send_with_journal(payload, temp)
            self.assertTrue(retry['reconciled'])
            self.assertEqual(receipt['comment_id'], retry['comment_id'])

    def test_attachment_liveness_uniqueness_and_declared_size_refuse_before_write(self):
        import tempfile
        from unittest.mock import patch
        message = 'Bundle attachment is not a live task file of this task with the declared SHA256 and bytes'
        for case in ('missing', 'ambiguous', 'withdrawn', 'purged', 'declared-bytes'):
            with self.subTest(case=case), tempfile.TemporaryDirectory() as temp:
                self.issue = dict(id='task-1', assignee='worker', status='in_progress', comments=[])
                self.count = 0
                if case == 'missing':
                    entry = {'name': 'revision.bundle', 'sha256': 'c' * 64, 'bytes': 6}
                    blob = None
                else:
                    entry, blob = self.attachment_file(temp)
                payload = self.attachment_payload(entry, include_bytes=case != 'declared-bytes')
                if case == 'declared-bytes':
                    payload['delivery']['bytes'] = entry['bytes'] + 1
                if case in ('withdrawn', 'purged'):
                    import task_files
                    key = 'withdrawn' if case == 'withdrawn' else 'purged'
                    entry[key] = {'by': 'operator', 'at': '2026-11-28T01:00:00Z'}
                    task_files._write_entry(temp, entry)
                context = patch('task_files.live', return_value=[entry, entry]) if case == 'ambiguous' \
                    else patch('task_files.live', wraps=__import__('task_files').live)
                with context:
                    with self.assertRaises(ValueError) as raised:
                        self.send_with_journal(payload, temp)
                self.assertEqual(message, str(raised.exception))
                self.assertEqual([], self.issue['comments'])

    def test_attachment_requires_a_journal_and_verifies_actual_size_and_digest(self):
        import tempfile
        with tempfile.TemporaryDirectory() as temp:
            entry, blob = self.attachment_file(temp, b'abcdef')
            payload = self.attachment_payload(entry)
            with self.assertRaisesRegex(ValueError,
                                        '^Bundle attachment cannot be verified without the task-file journal$'):
                self.send_with_journal(payload, None)
            self.assertEqual([], self.issue['comments'])
            blob.write_bytes(b'abcdefg')
            without_declared_size = self.attachment_payload(entry, include_bytes=False)
            with self.assertRaisesRegex(ValueError, '^Bundle attachment bytes do not match the stored task file$'):
                self.send_with_journal(without_declared_size, temp)
            self.assertEqual([], self.issue['comments'])
            blob.write_bytes(b'Xbcdef')
            with self.assertRaisesRegex(ValueError, '^Bundle attachment SHA256 does not match the stored task file$'):
                self.send_with_journal(payload, temp)
            self.assertEqual([], self.issue['comments'])

    def test_attachment_write_gate_protects_the_old_reader_and_switch_on_accepts(self):
        import importlib.util
        import subprocess
        import tempfile
        self.send(self.contribution())
        with tempfile.TemporaryDirectory() as temp:
            entry, _blob = self.attachment_file(temp)
            payload = self.attachment_payload(entry)
            with self.assertRaisesRegex(ValueError,
                                        'contribute delivery attachment.*review_workflow_writes off'):
                self.send_with_journal(payload, temp, review_writes=False)
            self.assertEqual(1, len(self.issue['comments']))
            old_source = subprocess.check_output(
                ['git', 'show', '4e3e4c7982745dc901aeb6f076a528c91709fa80:review_workflow.py'])
            old_path = Path(temp) / 'old_review_workflow.py'
            old_path.write_bytes(old_source)
            spec = importlib.util.spec_from_file_location('old_review_workflow', old_path)
            old = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(old)
            state = old.project(self.issue)
            self.assertEqual(self.contribution()['delivery'], state['contribution']['delivery'])
            self.send_with_journal(payload, temp)
            self.assertEqual(payload['delivery'], w.project(self.issue)['contribution']['delivery'])
            with self.assertRaises(ValueError):
                old.project(self.issue)

    def test_attachment_match_requires_the_task_and_declared_sha(self):
        import tempfile
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as temp:
            other, _blob = self.attachment_file(temp, b'abcdef')
            other['task'] = 'another-task'
            with patch('task_files.live', return_value=[other]):
                with self.assertRaisesRegex(ValueError, 'not a live task file of this task'):
                    self.send_with_journal(self.attachment_payload(other), temp)
            self.assertEqual([], self.issue['comments'])
            first, _first_blob = self.attachment_file(temp, b'aaaaaa')
            second, _second_blob = self.attachment_file(temp, b'bbbbbb')
            self.assertEqual(first['bytes'], second['bytes'])
            receipt = self.send_with_journal(self.attachment_payload(first), temp)
            self.assertFalse(receipt['reconciled'])
            self.assertEqual(first['sha256'], w.project(self.issue)['contribution']['delivery']['sha256'])

    def test_client_review_file_reports_named_refusal_text(self):
        import contextlib
        import io
        import tempfile
        from unittest import mock
        import client
        payload = self.contribution(extra_unknown=1, another_unknown=2)
        del payload['repository'], payload['summary']
        with tempfile.TemporaryDirectory() as temp:
            config = Path(temp) / 'client.json'
            config.write_text('{}', encoding='utf-8')
            source = Path(temp) / 'payload.json'
            source.write_text(json.dumps(payload), encoding='utf-8')
            argv = ['client.py', '--config', str(config), '--project', 'demo', '--actor', 'worker',
                    '--', 'review', 'task-1', '--file', str(source)]

            def transport(_config, _project, _actor, args, action, path):
                self.assertEqual((action, path, args[:2]), ('review', None, ['task-1', '--file']))
                body = json.loads(Path(args[2]).read_text(encoding='utf-8'))
                try:
                    w.validate(body, 'task-1')
                except ValueError as error:
                    return {'returncode': 2, 'stdout': '', 'stderr': str(error) + '\n'}
                return {'returncode': 0, 'stdout': '{}\n', 'stderr': ''}

            stderr = io.StringIO()
            with mock.patch.object(client, 'request', side_effect=transport), \
                    mock.patch.object(sys, 'argv', argv), contextlib.redirect_stderr(stderr):
                code = client.main()
        self.assertEqual(code, 2)
        self.assertEqual('Invalid review workflow fields: missing required field(s): repository, summary; '
                         'unknown field(s): another_unknown, extra_unknown\n', stderr.getvalue())

    def test_host_revert_journal_delegates_and_preserves_the_exact_file_bound(self):
        import tempfile
        payload = dict(schema_version=1, operation=w.REVERT_OPERATION, operation_id='revert-1',
                       task='task-1', contribution='c1', integration_commit='a' * 40,
                       revert_commit='b' * 40, operator='ops', reason='Restore the prior release')
        entry = w.revert_journal_entry(w.JOURNAL_REVERT, payload, 'c9', 'ops', task='task-1',
                                      contribution='c1', integration_commit='a' * 40,
                                      revert_commit='b' * 40)
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            path = root / w.JOURNAL_DIR / (entry['sha256'] + '.json')
            path.parent.mkdir()
            raw = w.canonical_bytes(entry)
            path.write_bytes(raw + b' ' * (w.JOURNAL_FILE_LIMIT - len(raw)))
            reverts, retractions, invalid = w.host_revert_journal(root)
            self.assertEqual((list(reverts), retractions, invalid), (['c9'], {}, []))
            path.write_bytes(raw + b' ' * (w.JOURNAL_FILE_LIMIT + 1 - len(raw)))
            self.assertEqual(w.host_revert_journal(root), ({}, {}, [w.JOURNAL_DIR + '/' + path.name]))
            path.write_text('{"payload":{},"payload":{}}', encoding='utf-8')
            self.assertEqual(w.host_revert_journal(root), ({}, {}, [w.JOURNAL_DIR + '/' + path.name]))


if __name__ == '__main__': unittest.main()
