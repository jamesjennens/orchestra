"""Confined CLI owner to-dos and exact host reply delivery."""
import json
import os
import socket
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

import host_notes
from http_auth import Service, Store

try:
    import endpoint
except ModuleNotFoundError as error:
    if error.name != 'fcntl':
        raise
    endpoint = None


@unittest.skipUnless(endpoint is not None and os.name == 'posix' and hasattr(socket, 'AF_UNIX'),
                     'Private host adapter requires fcntl and Unix sockets')
class HostOwnerTodoTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory(prefix='owner-todo-host-', dir=os.environ.get('ORCHESTRA_TEST_TMP'))
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        (self.root / 'deployment.private.json').write_text('{"operators":["operator"]}')
        project = self.root / 'projects/north'
        (project / '.beads').mkdir(parents=True)
        (project / '.beads/metadata.json').write_text('{}')
        (project / '.sessions.json').write_text(json.dumps(dict(
            schema_version=1, records={}, owners={'original': 'lane:one', 'rotated': 'lane:one',
                                                   'other': 'lane:two'})))
        store = Store(self.root / 'state.json')
        self.password = 'synthetic tests only'
        self.subject = Service.bootstrap_superuser(store, 'alex', self.password)['id']
        self.service = Service(store)
        self.service.state['projects']['north'] = {'id': 'north', 'archived': False}
        self.service.state['memberships']['north'] = {self.subject: 'owner'}
        self.service.store.save()
        self.enroll(scope='notes')
        running = host_notes.start(self.root, self.service, lambda *_: False)
        self.addCleanup(running.close)

    def enroll(self, principal='lane:one', *, scope='owner-todos', revoke=False):
        return host_notes.enroll(self.root, 'north', principal, 'operator', scope=scope, revoke=revoke,
                                 approved_by='person:owner', approval='decision:reviewed')

    def request(self, operation, *args, actor='original', principal='lane:one',
                projects=('north',), attachment=None, **overrides):
        request = {'project': 'north', 'actor': actor, 'action': 'coordinator',
                   'args': ['owner-todos', operation, *args], **overrides}
        if attachment is not None:
            request['args'].append('@attachment:0')
            request['attachments'] = {'0': {'flag': '--file', 'text': json.dumps(attachment)}}
        return endpoint.execute(self.root, request, key_projects=projects, key_principal=principal)

    def add(self, **options):
        body = dict(subject_id=self.subject, horizon='now', title='Synthetic date', reason='Pick a date.',
                    default_text='Keep the current date.')
        body.update(options.pop('fields', {}))
        return self.request('add', '--request-id', 'fixture-1', attachment=body, **options)

    def body(self, result):
        self.assertEqual(0, result['returncode'], result['stderr'])
        return json.loads(result['stdout'])

    def test_owner_enrollment_and_registry_binding_are_independent_and_live(self):
        self.assertEqual(403, self.add().get('owner_todos_status'))
        self.enroll(scope='owner-facts')
        self.assertEqual(403, self.add().get('owner_todos_status'))
        self.enroll()
        for options in (dict(projects=None), dict(principal=None), dict(actor='other')):
            with self.subTest(options=options):
                self.assertEqual(403, self.add(**options).get('owner_todos_status'))
        with self.assertRaisesRegex(ValueError, 'Unknown/uninitialized project'):
            self.add(projects=('south',))
        self.assertEqual(422, self.add(fields={'raiser_id': 'lane:two'}).get('owner_todos_status'))
        self.assertEqual(422, self.add(recipient='lane:two').get('owner_todos_status'))
        row = self.body(self.add())
        self.assertEqual(row, self.body(self.add(actor='rotated')))
        self.assertEqual(409, self.add(fields={'title': 'different title'}).get('owner_todos_status'))
        self.enroll(revoke=True)
        self.assertEqual(403, self.add().get('owner_todos_status'))

    def test_addressed_reply_wakes_only_the_exact_project_principal_and_has_no_body(self):
        self.enroll()
        self.enroll('lane:two')
        row = self.body(self.add())
        other = dict(actor='other', principal='lane:two')
        baseline = self.body(self.request('wait'))
        other_baseline = self.body(self.request('wait', **other))

        from owner_todos import OwnerTodos

        session = self.service.login('alex', self.password)
        subject = self.service.authenticate(session['session_token'])
        OwnerTodos(self.service).change_todo(subject, 'north', row['id'], 'answer', 'answer-fixture',
                                             {'expected_revision': 1, 'answer': 'Synthetic private answer.'})
        changed = self.body(self.request('wait', '--since', baseline['fingerprint'], actor='rotated'))
        self.assertTrue(changed['changed'])
        note, = changed['owner_replies']
        self.assertNotIn('Synthetic private answer', json.dumps(changed))
        unchanged = self.body(self.request('wait', '--since', other_baseline['fingerprint'], **other))
        self.assertFalse(unchanged['changed'])
        self.assertEqual([], self.body(self.request('inbox', **other))['items'])
        self.assertEqual(404, self.request('seen', note['id'], **other).get('owner_todos_status'))
        self.assertEqual('Synthetic private answer.', self.body(self.request('inbox', actor='rotated'))['items'][0]['body'])
        self.body(self.request('seen', note['id'], actor='rotated'))
        self.assertEqual([], self.body(self.request('inbox'))['items'])
