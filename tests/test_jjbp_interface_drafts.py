"""Route-bound proposal and acceptance checks with isolated deployment state."""
import copy
import json
import os
from pathlib import Path
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch

from test_interfaces import payload
from test_reference_records import OPERATOR, RefNative, acceptance

PROGRAM = 'program'
AREA = 'jjbp'
ACTOR = 'jjbp-coordinator'
PRINCIPAL = 'person:jjbp-test'
PM = 'usr_' + 'd' * 16
CONFIG = 'jjbp_interface_drafts'


@unittest.skipIf(os.name == 'nt', 'canonical endpoint uses POSIX locks')
class JJBPInterfaceDrafts(unittest.TestCase):
    def setUp(self):
        import endpoint
        import http_authority
        import reference_records

        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.wrapper = self.root / 'staging_endpoint.py'
        self.wrapper.touch()
        self.other_wrapper = self.root / 'other' / self.wrapper.name
        self.other_wrapper.parent.mkdir()
        self.other_wrapper.touch()
        self.natives = {name: RefNative() for name in (PROGRAM, AREA)}
        for project, native in self.natives.items():
            path = self.root / 'projects' / project
            (path / '.beads').mkdir(parents=True)
            (path / '.beads' / 'metadata.json').write_text('{}', encoding='utf-8')
            (path / '.sessions.json').write_text(json.dumps({
                'schema_version': 1, 'records': {}, 'owners': {ACTOR: PRINCIPAL},
            }), encoding='utf-8')
            native.seed('decision-42', issue_type='decision')
            native.actor = OPERATOR
            key, statement = {
                PROGRAM: ('program.area.jjbp', 'Area: jjbp\nState: in'),
                AREA: ('program.member-of', 'Program: program\nState: in'),
            }[project]
            reference_records.apply_native(
                {'schema_version': 1, 'operation': 'draft', 'operation_id': 'test-' + key,
                 'key': key, 'title': 'Synthetic link', 'statement': statement,
                 'authority': {'type': 'decision', 'id': 'decision-42'}, 'owner': 'person:example',
                 'review_by': payload()['review_by'], 'tags': [], 'decisions': [],
                 'acceptance_state': 'accepted', 'acceptance': acceptance()},
                OPERATOR, native, path, operator=True, operators=[OPERATOR],
            )
        self.project_path = self.root / 'projects' / PROGRAM
        self.config_file = self.root / 'deployment.private.json'
        self.config = {'password': 'synthetic', 'unit': 'none', 'operators': [OPERATOR],
                       'coordinator_writes': True, 'independent_approval': False,
                       CONFIG: {'enabled': True, 'wrapper': str(self.wrapper), 'program': PROGRAM,
                                'principal': PRINCIPAL, 'coordinator': ACTOR,
                                'proof_secret': 'a' * 64}}
        self.write_config()
        self.state_file = self.root / 'http-state.json'
        self.state = {
            'schema_version': 1,
            'users': {PM: {'id': PM, 'disabled': False, 'username': 'reviewer'}},
            'projects': {name: {'id': name} for name in self.natives},
            'memberships': {name: {PM: 'owner'} for name in self.natives},
            'sessions': {'pm-session': {'user_id': PM, 'absolute_expires': time.time() + 3600,
                                        'idle_expires': time.time() + 3600}},
            'agents': {}, 'delegations': [],
        }
        self.write_state()
        self.web_config = http_authority.AuthorityConfig(str(self.state_file))
        self.endpoint = endpoint
        native_patch = patch.object(endpoint.native, 'run', side_effect=self.native_run)
        native_patch.start()
        self.addCleanup(native_patch.stop)

    def write_config(self):
        self.config_file.write_text(json.dumps(self.config), encoding='utf-8')
        self.config_file.chmod(0o600)

    def write_state(self):
        self.state_file.write_text(json.dumps(self.state), encoding='utf-8')

    def native_run(self, command, env, timeout=60):
        project = Path(command[command.index('--directory') + 1]).name
        native = self.natives[project]
        args = command[command.index('--sandbox') + 1:]
        if args[:1] == ['--actor']:
            native.actor, args = args[1], args[2:]
        return subprocess.CompletedProcess(command, 0, native(args), '')

    def request(self, verb, body=None, *, route='stage', wrapper=None,
                projects=frozenset({PROGRAM, AREA}), principal=PRINCIPAL,
                actor=None, trusted=True, request_fields=None):
        actor = actor or (PM if route == 'web' else ACTOR)
        args = [verb]
        request = {'project': PROGRAM, 'actor': actor, 'action': 'interface', 'args': args}
        if isinstance(body, dict):
            args.append('@attachment:p')
            body = {key: value for key, value in body.items() if key != 'operation'}
            request['attachments'] = {'p': {'flag': '--file', 'text': json.dumps(body)}}
        elif body is not None:
            args.append(body)
        if request_fields:
            request.update(request_fields)
        try:
            if route == 'web':
                # Test the interface's real web identity callback, with the authority
                # descriptor verifier and transport journal supplied by the fixture.
                request['authority'] = {'user_id': actor, 'via': 'session', 'session_hash': 'pm-session'}
                with patch.object(self.endpoint, 'http_actor_denial', return_value=None), \
                     patch.object(self.endpoint, 'descriptor_actor_denial', return_value=None), \
                     patch.object(self.endpoint, 'block_mismatch_denial', return_value=None), \
                     patch.object(self.endpoint, 'verified_web_authority', return_value=trusted), \
                     patch.object(self.endpoint, 'guarded_write', side_effect=self.web_guard):
                    return self.endpoint.execute(self.root, request, authority_config=self.web_config,
                                                 require_authority=True)
            if route == 'stage' and hasattr(self.endpoint, 'execute_jjbp_staging'):
                return self.endpoint.execute_jjbp_staging(
                    self.root, request, wrapper=wrapper or self.wrapper,
                    key_projects=projects, key_principal=principal,
                )
            # Released reference path: the actual wrapper calls execute in process.
            return self.endpoint.execute(self.root, request, key_projects=projects,
                                         key_principal=principal)
        except ValueError as error:
            return {'returncode': 2, 'stderr': str(error), 'records_status': getattr(error, 'status', None)}

    @staticmethod
    def web_guard(root, request, journal, effect, *, identity_check=None, **options):
        if identity_check is not None:
            identity_check()
        return effect()

    def draft(self, **changes):
        return payload(**{'owner_project': AREA, **changes})

    def success(self, *args, **kwargs):
        response = self.request(*args, **kwargs)
        self.assertEqual(0, response['returncode'], response)
        return json.loads(response['stdout'])

    def snapshot(self):
        return (copy.deepcopy(self.natives[PROGRAM].rows),
                {file.relative_to(self.project_path): file.read_bytes()
                 for file in self.project_path.glob('.*/*.json') if file.is_file()})

    def refused(self, *args, message=None, **kwargs):
        before = self.snapshot()
        response = self.request(*args, **kwargs)
        self.assertNotEqual(0, response['returncode'], response)
        if message is not None:
            self.assertIn(message, response['stderr'])
        self.assertEqual(before, self.snapshot())
        return response

    def proposed(self):
        return self.success('propose', self.draft())

    def revised(self, first, **changes):
        return self.draft(operation_id='draft-revision', revision=first['revision'] + 1,
                          expected_sha256=first['sha256'], meaning='Revised synthetic meaning', **changes)

    def accept_body(self, draft, **changes):
        return dict({'schema_version': 1, 'operation_id': 'pm-accept',
                     'key': self.draft()['key'], 'revision': draft['revision'],
                     'record_sha256': draft['sha256'], 'acceptance_state': 'accepted',
                     'acceptance': acceptance()}, **changes)

    def test_non_jjbp_key_over_ssh_is_refused(self):
        foreign = self.draft(owner_project='elsewhere', operation_id='foreign-key')
        self.refused('propose', foreign)
        self.assertEqual(1, self.proposed()['revision'])

    def test_accept_over_ssh_is_refused(self):
        draft = self.proposed()
        denied = self.refused('accept', self.accept_body(draft), message='Interface writes need authenticated web authority')
        self.assertEqual(403, denied['records_status'])

    def test_other_endpoint_cannot_propose_over_ssh(self):
        self.refused('propose', self.draft(), route='ordinary')
        self.refused('propose', self.draft(), wrapper=self.other_wrapper)
        self.assertEqual(1, self.proposed()['revision'])

    def test_forged_owner_project_over_ssh_is_refused(self):
        first = self.proposed()
        self.refused('revise', self.revised(first, owner_project='elsewhere'))
        self.assertEqual(2, self.success('revise', self.revised(first))['revision'])

    def test_http_interface_path_is_unchanged(self):
        web_draft = self.draft(key='iface.web-only.v1', operation_id='web-draft')
        self.refused('propose', web_draft, route='web', trusted=False)
        normal = self.success('propose', web_draft, route='web')
        current = self.success('get', web_draft['key'], route='web')
        self.assertEqual(normal['sha256'], current['proposed']['sha256'])
        self.assertNotIn('proposal_origin', current)
        staged = self.proposed()
        self.assertEqual(2, self.success('accept', self.accept_body(staged), route='web')['revision'])

    def test_audit_shows_jjbp_ssh_route_and_principal(self):
        draft = self.proposed()
        for route in ('ordinary', 'web'):
            read = self.success('get', self.draft()['key'], route=route)
            self.assertEqual(ACTOR, read['proposed_by'])
            self.assertEqual(draft['sha256'], read['proposed']['sha256'])
            self.assertEqual({'route': 'ssh-jjbp-staging', 'principal': PRINCIPAL, 'actor': ACTOR},
                             read['proposal_origin'])
