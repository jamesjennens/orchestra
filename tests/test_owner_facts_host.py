"""Confined launcher and signed private adapter regression pins for owner facts."""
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
class HostOwnerFactsTests(unittest.TestCase):
    def setUp(self):
        scratch = TemporaryDirectory(prefix='owner-host-', dir=os.environ.get('ORCHESTRA_TEST_TMP'))
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        (self.root / 'deployment.private.json').write_text('{"operators":["operator"]}')
        for project in ('north', 'south'):
            path = self.root / 'projects' / project
            (path / '.beads').mkdir(parents=True)
            (path / '.beads' / 'metadata.json').write_text('{}')
            (path / '.sessions.json').write_text(json.dumps(dict(schema_version=1, records={},
                owners={'worker-' + project: 'lane:' + project})))
        self.service = Service(Store(self.root / 'state.json'))
        self.service.state['projects']['north'] = {'id': 'north', 'archived': False}
        self.service.store.save()
        self.enroll()
        running = host_notes.start(self.root, self.service, lambda *_: False)
        self.addCleanup(running.close)

    def enroll(self, **options):
        return host_notes.enroll(self.root, 'north', 'lane:north', 'operator',
                                 approved_by='person:owner', approval='decision:reviewed', **options)

    def request(self, *, project='north', actor='worker-north', principal='lane:north',
                scope=('north',), **fields):
        request = {'project': project, 'actor': actor, 'action': 'coordinator',
                   'args': ['owner-facts', 'list'], **fields}
        return endpoint.execute(self.root, request, key_projects=scope, key_principal=principal)

    def test_named_scope_is_independent_and_live_launcher_bindings_are_required(self):
        try:
            unenrolled = self.request()
        except ValueError as error:
            self.fail(str(error))
        self.assertEqual(403, unenrolled.get('owner_facts_status'))
        self.enroll(scope='owner-facts')
        self.assertEqual({'items': [], 'next_cursor': None, 'schema': 'owner-facts-v1'},
                         json.loads(self.request()['stdout']))
        for options in (dict(scope=None), dict(principal=None),
                        dict(actor='worker-south'), dict(principal='lane:south')):
            with self.subTest(options=options):
                self.assertEqual(403, self.request(**options).get('owner_facts_status'))
        with self.assertRaisesRegex(ValueError, 'project'):
            self.request(project='south')
        self.assertEqual(422, self.request(subject_id='james').get('owner_facts_status'))
        self.enroll(scope='owner-facts', revoke=True)
        self.assertEqual(403, self.request().get('owner_facts_status'))

    def test_n6_host_read_limits_task_links_to_the_enrolled_project(self):
        import owner_ledger

        self.enroll(scope='owner-facts')
        visible = {'project_id': 'north', 'task_id': 'north-fixture'}
        hidden = {'project_id': 'south', 'task_id': 'south-fixture'}
        with self.service.store.lock, owner_ledger.transaction(self.service.store, write=True, initialize=True) as db:
            owner_ledger.insert(db, ('north', 'fixture-subject'), {
                'type': 'fact', 'stated_on': '2026-12-03', 'statement': 'Synthetic fixture.',
                'links': [visible, hidden],
            }, ('fixture-recorder', 'Fixture recorder'), '2026-12-03T00:00:00Z', status='current')
        result = self.request()
        self.assertEqual(0, result['returncode'], result['stderr'])
        item, = json.loads(result['stdout'])['items']
        self.assertEqual([visible], item['links'])

    def test_signed_service_rechecks_owner_scope_and_actor(self):
        wire = {'project': 'north', 'actor': 'worker-north', 'principal': 'lane:north',
                'projects': ['north'], 'scope': 'owner-facts', 'payload': {}}
        with self.assertRaises(host_notes.Refusal) as first:
            host_notes.call(self.root, wire)
        self.assertEqual(403, first.exception.status)
        self.enroll(scope='owner-facts')
        self.assertEqual([], host_notes.call(self.root, wire)['items'])
        altered = dict(wire, actor='worker-south')
        with self.assertRaises(host_notes.Refusal) as foreign:
            host_notes.call(self.root, altered)
        self.assertEqual(403, foreign.exception.status)
