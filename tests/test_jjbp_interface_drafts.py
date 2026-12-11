"""Route-bound proposal and acceptance checks with isolated deployment state."""
import copy
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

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
        self.root = Path(directory.name).resolve()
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
            'agents': {}, 'credentials': {}, 'delegations': [],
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
                launch_file = wrapper or self.wrapper
                with patch.object(sys.modules['__main__'], '__file__', str(launch_file), create=True):
                    return self.endpoint.execute_jjbp_staging(
                        self.root, request, wrapper=launch_file, key_projects=projects, key_principal=principal,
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

    def proposal_request(self):
        body = {key: value for key, value in self.draft().items() if key != 'operation'}
        return {'project': PROGRAM, 'actor': ACTOR, 'action': 'interface',
                'args': ['propose', '@attachment:p'],
                'attachments': {'p': {'flag': '--file', 'text': json.dumps(body)}}}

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
        import interface_records as interfaces

        foreign = self.draft(owner_project='elsewhere', operation_id='foreign-key')
        self.refused('propose', foreign, message='only owner_project jjbp')
        other = interfaces.entry_record(dict(foreign, key='iface.foreign.v1'), 1, 'draft')
        native = self.natives[PROGRAM]
        native.seed('foreign-1', labels=['interface', 'interface:draft',
                                        interfaces.KIND.key_label(other['key'])], status='closed')
        native.add_comment('foreign-1', interfaces.KIND.entry_comment(other), OPERATOR)
        claimed = self.draft(key=other['key'], operation_id='foreign-change', revision=2,
                             expected_sha256=other['sha256'])
        self.refused('revise', claimed, message='only a draft owned by jjbp')
        self.assertEqual(1, self.proposed()['revision'])

    def test_accept_over_ssh_is_refused(self):
        draft = self.proposed()
        denied = self.refused('accept', self.accept_body(draft), message='Interface writes need authenticated web authority')
        self.assertEqual(403, denied['records_status'])

    def test_other_endpoint_cannot_propose_over_ssh(self):
        self.refused('propose', self.draft(), route='ordinary')
        self.refused('propose', self.draft(), wrapper=self.other_wrapper)
        self.assertEqual(1, self.proposed()['revision'])

    def test_staging_context_requires_the_running_wrapper_before_dispatch(self):
        request = {'project': PROGRAM, 'actor': ACTOR, 'action': 'interface', 'args': ['list']}
        before = self.snapshot()
        for program in (self.endpoint.__file__, str(self.other_wrapper), None, str(self.root / 'missing.py')):
            with self.subTest(program=program), \
                 patch.object(sys.modules['__main__'], '__file__', program, create=True), \
                 patch.object(sys, 'argv', [str(self.wrapper)]), \
                 patch.object(self.endpoint, '_execute', return_value={'returncode': 0}) as dispatch:
                response = self.endpoint.execute_jjbp_staging(
                    self.root, request, wrapper=self.wrapper,
                    key_projects=frozenset((PROGRAM, AREA)), key_principal=PRINCIPAL,
                )
                dispatch.assert_not_called()
                self.assertEqual((2, 403), (response['returncode'], response['records_status']))
                self.assertIn('running staging wrapper', response['stderr'])
                self.assertEqual(before, self.snapshot())

    def test_canonical_main_ignores_request_wrapper_identity(self):
        argv = ['endpoint.py', '--root', str(self.root), '--key-project', PROGRAM,
                '--key-project', AREA, '--key-principal', PRINCIPAL]
        request = self.proposal_request()
        before = self.snapshot()
        for field in ('jjbp_wrapper', '_jjbp_wrapper'):
            with self.subTest(field=field), tempfile.TemporaryFile(mode='w+', encoding='utf-8') as stream:
                stream.write(json.dumps(dict(request, **{field: str(self.wrapper)})))
                stream.seek(0)
                output = io.StringIO()
                with patch.object(sys, 'argv', argv), patch.object(sys, 'stdin', stream), patch.object(sys, 'stdout', output):
                    self.endpoint.main()
                response = json.loads(output.getvalue())
                self.assertEqual((2, 403), (response['returncode'], response.get('records_status')), response)
                self.assertIn('Interface writes need authenticated web authority', response['stderr'])
                self.assertEqual(before, self.snapshot())

    def test_canonical_main_does_not_route_a_staging_hint_to_the_writer(self):
        argv = ['endpoint.py', '--root', str(self.root), '--key-project', PROGRAM,
                '--key-project', AREA, '--key-principal', PRINCIPAL]
        request = {'project': PROGRAM, 'actor': ACTOR, 'action': 'interface',
                   'args': ['propose'], 'staging_wrapper': str(self.wrapper)}
        before = self.snapshot()
        with tempfile.TemporaryFile(mode='w+', encoding='utf-8') as stream:
            stream.write(json.dumps(request))
            stream.seek(0)
            output = io.StringIO()
            with patch.object(sys.modules['__main__'], '__file__', self.endpoint.__file__, create=True), \
                 patch.object(sys, 'argv', argv), patch.object(sys, 'stdin', stream), \
                 patch.object(sys, 'stdout', output), \
                 patch.object(self.endpoint, '_write_jjbp_interface', return_value={'returncode': 0}) as write:
                self.endpoint.main()
                write.assert_not_called()
        response = json.loads(output.getvalue())
        self.assertEqual((2, 403), (response['returncode'], response.get('records_status')), response)
        self.assertEqual(before, self.snapshot())

    def test_admitted_checks_the_process_file_against_the_configured_wrapper(self):
        from jjbp_interface_drafts import admitted

        for program in (self.endpoint.__file__, str(self.other_wrapper), None, str(self.root / 'missing.py')):
            with self.subTest(program=program), \
                 patch.object(sys.modules['__main__'], '__file__', program, create=True), \
                 patch.object(sys, 'argv', [str(self.wrapper)]):
                self.assertIsNone(admitted(self.root, self.project_path, self.wrapper, PROGRAM, ACTOR,
                                           PRINCIPAL, frozenset((PROGRAM, AREA))))
        symlink_wrapper = self.root / 'staging-launch.py'
        symlink_wrapper.symlink_to(self.wrapper)
        with self.subTest(program=str(symlink_wrapper)), \
             patch.object(sys.modules['__main__'], '__file__', str(symlink_wrapper), create=True), \
             patch.object(sys, 'argv', [str(symlink_wrapper)]):
            result = admitted(self.root, self.project_path, self.wrapper, PROGRAM, ACTOR,
                              PRINCIPAL, frozenset((PROGRAM, AREA)))
            self.assertIsNotNone(result)
            self.assertEqual(str(self.wrapper), result['wrapper'])

    def test_private_dispatch_checks_the_running_wrapper_before_writer_dispatch(self):
        request = {'project': PROGRAM, 'actor': ACTOR, 'action': 'interface', 'args': ['propose']}
        before = self.snapshot()
        with patch.object(sys.modules['__main__'], '__file__', self.endpoint.__file__, create=True), \
             patch.object(self.endpoint, '_write_jjbp_interface', return_value={'returncode': 0}) as write:
            response = self.endpoint._execute(
                self.root, request, key_projects=frozenset((PROGRAM, AREA)), key_principal=PRINCIPAL,
                jjbp_wrapper=self.wrapper,
            )
            write.assert_not_called()
        self.assertEqual((2, 403), (response['returncode'], response.get('records_status')), response)
        self.assertEqual(before, self.snapshot())

    def test_staging_writer_checks_running_wrapper_before_opening_authority(self):
        request = self.proposal_request()
        before = self.snapshot()
        with patch.object(sys.modules['__main__'], '__file__', self.endpoint.__file__, create=True), \
             patch('admin.resolve_http_state_path', side_effect=ValueError('Stopped at authority read')) as read:
            run = Mock()
            response = self.endpoint._write_jjbp_interface(
                self.root, self.project_path, request, request['args'], run, [], self.wrapper,
                PROGRAM, ACTOR, frozenset((PROGRAM, AREA)), PRINCIPAL,
                lambda name: self.root / 'projects' / name,
            )
            read.assert_not_called()
            run.assert_not_called()
        self.assertEqual((2, 403), (response['returncode'], response.get('records_status')), response)
        self.assertEqual(before, self.snapshot())

    def test_staging_admission_is_checked_again_under_the_write_lock(self):
        lock = self.endpoint.held_coordination_lock

        @contextmanager
        def changed_identity(path, *, shared=False):
            with lock(path, shared=shared):
                if shared:
                    yield
                else:
                    with patch.object(sys.modules['__main__'], '__file__', self.endpoint.__file__, create=True):
                        yield

        before = self.snapshot()
        with patch.object(self.endpoint, 'held_coordination_lock', side_effect=changed_identity), \
             patch.object(self.endpoint, 'guarded_write', return_value={'returncode': 0}) as write:
            response = self.request('propose', self.draft())
            write.assert_not_called()
        self.assertEqual((2, 403), (response['returncode'], response.get('records_status')), response)
        self.assertEqual(before, self.snapshot())

    def test_adapter_refuses_another_project_even_with_a_bound_actor_there(self):
        other = 'other-area'
        self.natives[other] = RefNative()
        folder = self.root / 'projects' / other
        (folder / '.beads').mkdir(parents=True)
        (folder / '.beads' / 'metadata.json').write_text('{}', encoding='utf-8')
        (folder / '.sessions.json').write_text(json.dumps({
            'schema_version': 1, 'records': {}, 'owners': {ACTOR: PRINCIPAL},
        }), encoding='utf-8')
        self.assertEqual(0, self.success('list')['total'])
        self.refused('list', request_fields={'project': other}, message='Unknown/uninitialized project')
        self.assertEqual([], self.natives[other].calls)

    def test_forged_owner_project_over_ssh_is_refused(self):
        first = self.proposed()
        self.refused('revise', self.revised(first, owner_project='elsewhere'),
                     message='cannot change the stored owner_project')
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
            self.assertIn('proposal_origin', read)
            self.assertEqual({'route': 'ssh-jjbp-staging', 'principal': PRINCIPAL, 'actor': ACTOR},
                             read['proposal_origin'])
        self.success('accept', self.accept_body(draft), route='web')
        accepted = self.success('get', self.draft()['key'], route='web')
        self.assertEqual('accepted', accepted['lifecycle'])
        self.assertEqual(PRINCIPAL, accepted['proposal_origin']['principal'])

    def evidence_file(self):
        folder = self.project_path / '.interface-ssh-provenance'
        evidence, = folder.glob('*.json')
        self.assertEqual(0o600, evidence.stat().st_mode & 0o777)
        self.assertEqual(0o700, folder.stat().st_mode & 0o777)
        return evidence

    def test_operator_disabling_staging_refuses_web_accept_and_preserves_reads(self):
        from jjbp_interface_drafts import configure

        staged = self.proposed()
        ordinary = self.draft(key='iface.web-only.v1', operation_id='web-draft')
        web_draft = self.success('propose', ordinary, route='web')
        options = {key: value for key, value in self.config[CONFIG].items() if key != 'proof_secret'}
        configure(self.root, OPERATOR, dict(options, enabled=False))

        self.refused('accept', self.accept_body(staged), route='web', message='provenance')
        read = self.success('get', self.draft()['key'], route='web')
        self.assertEqual(staged['sha256'], read['proposed']['sha256'])
        self.assertEqual(PRINCIPAL, read['proposal_origin']['principal'])
        accepted = self.accept_body(web_draft, key=ordinary['key'], operation_id='regular-web-accept')
        self.assertEqual(2, self.success('accept', accepted, route='web')['revision'])

    def test_missing_staging_setting_refuses_web_accept_and_preserves_draft(self):
        import interface_records

        staged = self.proposed()
        ordinary = self.draft(key='iface.operator.v1', operation_id='operator-draft')
        record = interface_records.entry_record(ordinary, 1, 'draft')
        kind = interface_records.KIND
        native = self.natives[PROGRAM]
        native.seed('operator-interface', labels=['interface', 'interface:draft', kind.key_label(record['key'])],
                    status='closed')
        native.add_comment('operator-interface', kind.entry_comment(record), OPERATOR)
        del self.config[CONFIG]
        self.write_config()
        self.refused('accept', self.accept_body(staged), route='web', message='provenance')
        read = self.success('get', self.draft()['key'], route='web')
        self.assertEqual(staged['sha256'], read['proposed']['sha256'])
        accepted = self.accept_body(record, key=ordinary['key'], operation_id='operator-draft-web-accept')
        self.assertEqual(2, self.success('accept', accepted, route='web')['revision'])

    def test_missing_staging_setting_preserves_removed_operator_wording(self):
        import interface_records

        self.proposed()  # An unrelated staging binding exists in the same program.
        ordinary = self.draft(key='iface.former-operator.v1', operation_id='ordinary-draft')
        record = interface_records.entry_record(ordinary, 1, 'draft')
        kind = interface_records.KIND
        native = self.natives[PROGRAM]
        native.seed('ordinary-interface', labels=['interface', 'interface:draft', kind.key_label(record['key'])],
                    status='closed')
        native.add_comment('ordinary-interface', kind.entry_comment(record), OPERATOR)
        del self.config[CONFIG]
        self.config['operators'] = ['replacement-operator']
        self.write_config()

        response = self.refused('accept', self.accept_body(record, key=ordinary['key']), route='web')
        self.assertEqual('The stored draft proposer no longer coordinates its defining area',
                         response['stderr'].strip())
        read = self.success('get', ordinary['key'], route='web')
        self.assertEqual(record['sha256'], read['proposed']['sha256'])

    def test_disabled_staging_with_missing_provenance_refuses_web_accept(self):
        from jjbp_interface_drafts import configure

        staged = self.proposed()
        options = {key: value for key, value in self.config[CONFIG].items() if key != 'proof_secret'}
        configure(self.root, OPERATOR, dict(options, enabled=False))
        self.evidence_file().unlink()
        self.refused('accept', self.accept_body(staged), route='web', message='provenance')
        self.assertEqual(staged['sha256'], self.success('get', self.draft()['key'], route='web')['proposed']['sha256'])

    def test_private_provenance_requires_the_expected_file_type(self):
        from jjbp_interface_drafts import _private

        self.proposed()
        evidence = self.evidence_file()
        with self.assertRaisesRegex(ValueError, 'private and host-owned'):
            _private(evidence.parent)
        with self.assertRaisesRegex(ValueError, 'private and host-owned'):
            _private(evidence, directory=True)

    def test_private_provenance_requires_service_ownership(self):
        from jjbp_interface_drafts import _private

        self.proposed()
        evidence = self.evidence_file()
        with patch.object(os, 'geteuid', return_value=evidence.stat().st_uid + 1):
            with self.assertRaisesRegex(ValueError, 'private and host-owned'):
                _private(evidence)

    def test_web_accept_refuses_group_readable_provenance(self):
        staged = self.proposed()
        evidence = self.evidence_file()
        evidence.chmod(0o640)
        self.refused('accept', self.accept_body(staged), route='web', message='provenance')
        evidence.chmod(0o600)
        self.assertEqual(2, self.success('accept', self.accept_body(staged), route='web')['revision'])

    def test_stage_revise_requires_the_prior_drafts_provenance(self):
        staged = self.proposed()
        self.evidence_file().unlink()
        self.refused('revise', self.revised(staged), message='no verified JJBP staging provenance')

    def test_staging_refuses_when_the_bound_coordinator_becomes_an_operator(self):
        staged = self.proposed()
        self.config['operators'].append(ACTOR)
        self.write_config()
        self.refused('propose', self.draft(key='iface.new.v1', operation_id='operator-stage'))
        self.refused('accept', self.accept_body(staged), route='web', message='provenance')

    def test_exact_retry_does_not_recreate_deleted_provenance(self):
        staged = self.proposed()
        evidence = self.evidence_file()
        evidence.unlink()
        self.refused('propose', self.draft(), message='existing draft cannot acquire staging provenance')
        self.assertFalse(evidence.exists())
        self.refused('accept', self.accept_body(staged), route='web', message='provenance')

    def test_web_accept_refuses_signed_provenance_for_another_principal(self):
        from jjbp_interface_drafts import _signature

        staged = self.proposed()
        evidence = self.evidence_file()
        entry = json.loads(evidence.read_text(encoding='utf-8'))
        entry['principal'] = 'person:other-fixture'
        entry['mac'] = _signature(entry, self.config[CONFIG]['proof_secret'])
        evidence.write_text(json.dumps(entry), encoding='utf-8')
        self.refused('accept', self.accept_body(staged), route='web', message='provenance')

    def test_proof_refuses_another_defining_area_with_matching_native_evidence(self):
        import interface_records
        from jjbp_interface_drafts import proof, writer

        draft = interface_records.entry_record(self.draft(owner_project='elsewhere'), 1, 'draft')
        native = self.natives[PROGRAM]
        task = 'synthetic-interface'
        row = native.seed(task)
        options = self.config[CONFIG]
        begin, complete = writer(self.project_path, options, 'fixture-foreign-evidence')
        binding = begin(row, draft, ACTOR, False)
        native.add_comment(task, interface_records.KIND.entry_comment(draft), ACTOR)
        complete(binding, row, draft)
        self.assertIsNone(proof(self.project_path, options, row, draft))

    def test_web_accept_refuses_missing_provenance(self):
        draft = self.proposed()
        self.evidence_file().unlink()
        self.refused('accept', self.accept_body(draft), route='web', message='provenance')

    def test_web_accept_refuses_pending_provenance_and_exact_retry_completes_it(self):
        import jjbp_interface_drafts as staging

        store = staging._store

        def pending_only(path, binding, secret, program):
            if binding['status'] == 'complete':
                raise ValueError('synthetic lost provenance completion')
            return store(path, binding, secret, program)

        with patch.object(staging, '_store', side_effect=pending_only):
            self.assertEqual(124, self.request('propose', self.draft())['returncode'])
        before = self.success('get', self.draft()['key'], route='web')
        self.refused('accept', self.accept_body(before['proposed']), route='web', message='provenance')
        self.assertNotIn('proposal_origin', before)
        self.assertEqual('pending', json.loads(self.evidence_file().read_text())['status'])
        draft = self.proposed()
        self.assertEqual(1, draft['revision'])
        self.assertEqual('complete', json.loads(self.evidence_file().read_text())['status'])
        self.success('accept', self.accept_body(draft), route='web')

    def test_web_accept_refuses_a_different_hash_from_the_signed_revision(self):
        import interface_records as interfaces

        draft = self.proposed()
        row = self.natives[PROGRAM].row(draft['native_id'])
        changed = interfaces.entry_record(self.draft(meaning='Different reviewed bytes'), 1, 'draft')
        comment = next(c for c in row['comments'] if c['text'].startswith(interfaces.ENTRY_PREFIX))
        comment['text'] = interfaces.KIND.entry_comment(changed)
        self.refused('accept', self.accept_body(changed), route='web', message='provenance')

    def test_web_accept_refuses_a_different_native_comment_with_the_same_hash(self):
        import interface_records as interfaces

        draft = self.proposed()
        row = self.natives[PROGRAM].row(draft['native_id'])
        comment = next(c for c in row['comments'] if c['text'].startswith(interfaces.ENTRY_PREFIX))
        comment['id'] = 'different-native-comment-id'
        self.refused('accept', self.accept_body(draft), route='web', message='provenance')

    def test_web_accept_refuses_a_hand_edited_binding(self):
        draft = self.proposed()
        journal = self.evidence_file()
        evidence = json.loads(journal.read_text())
        evidence['operation_id'] = 'changed-private-file'
        journal.write_text(json.dumps(evidence), encoding='utf-8')
        self.refused('accept', self.accept_body(draft), route='web', message='provenance')

    def test_web_accept_refuses_duplicate_evidence_fields(self):
        draft = self.proposed()
        journal = self.evidence_file()
        document = journal.read_text()
        journal.write_text('{"operation_id":"ambiguous",' + document[1:], encoding='utf-8')
        self.refused('accept', self.accept_body(draft), route='web', message='provenance')

    def test_web_accept_never_uses_older_audit_for_a_new_web_revision(self):
        staged = self.proposed()
        new = self.success('revise', self.revised(staged), route='web')
        before = self.success('get', self.draft()['key'], route='web')
        self.assertNotIn('proposal_origin', before)
        self.refused('accept', self.accept_body(new), route='web', message='provenance')
        self.refused('accept', self.accept_body(staged), route='web')

    def test_interface_payloads_cannot_set_private_provenance(self):
        self.refused('propose', self.draft(proposal_origin={'route': 'ssh-jjbp-staging'}), route='web')
        self.refused('propose', self.draft(proof_secret='not-authority'))
        self.refused('propose', self.draft(), route='ordinary', request_fields={
            'proposal_origin': {'route': 'ssh-jjbp-staging'}, 'key_principal': PRINCIPAL,
        })
        self.assertFalse((self.project_path / '.interface-ssh-provenance').exists())
        draft = self.proposed()
        self.refused('accept', self.accept_body(draft, proposal_origin={'route': 'web'}), route='web')
        self.assertEqual(PRINCIPAL, self.success('get', self.draft()['key'], route='web')['proposal_origin']['principal'])

    def test_accept_party_is_independent_even_with_the_general_switch_off(self):
        draft = self.proposed()
        registry = self.project_path / '.sessions.json'
        owners = json.loads(registry.read_text())
        owners['owners'][PM] = PRINCIPAL
        registry.write_text(json.dumps(owners), encoding='utf-8')
        result = self.refused('accept', self.accept_body(draft), route='web', message='independent accepting party')
        self.assertEqual(403, result['records_status'])

    def test_disabled_absent_multiple_and_unreadable_deployment_settings(self):
        original = copy.deepcopy(self.config)
        for invalid in (dict(original[CONFIG], enabled=False), None,
                        [original[CONFIG], dict(original[CONFIG], wrapper=str(self.other_wrapper))],
                        dict(original[CONFIG], coordinator=[ACTOR, 'different-coordinator']),
                        dict(original[CONFIG], coordinator='different-coordinator')):
            with self.subTest(invalid=invalid):
                self.config = copy.deepcopy(original)
                if invalid is None:
                    del self.config[CONFIG]
                else:
                    self.config[CONFIG] = invalid
                self.write_config()
                self.refused('propose', self.draft())
        self.config_file.write_text('{', encoding='utf-8')
        self.refused('propose', self.draft())
        self.config = original
        self.write_config()
        self.proposed()

    def test_staging_requires_the_exact_project_set_and_bound_principal(self):
        for projects in (None, {PROGRAM, AREA}, frozenset({PROGRAM}), frozenset({PROGRAM, AREA, 'other'})):
            with self.subTest(projects=projects):
                self.refused('propose', self.draft(), projects=projects)
        self.refused('propose', self.draft(), principal=None)
        self.refused('propose', self.draft(), principal='lane:other')
        registry = self.project_path / '.sessions.json'
        record = json.loads(registry.read_text())
        record['owners']['different-coordinator'] = PRINCIPAL
        registry.write_text(json.dumps(record), encoding='utf-8')
        self.refused('propose', self.draft(), actor='different-coordinator')
        self.proposed()

    def test_accept_rechecks_the_staging_actor_binding(self):
        draft = self.proposed()
        registry = self.project_path / '.sessions.json'
        record = json.loads(registry.read_text())
        record['owners'][ACTOR] = 'lane:removed'
        registry.write_text(json.dumps(record), encoding='utf-8')
        self.refused('accept', self.accept_body(draft), route='web', message='provenance')

    def test_mutating_verb_allowlist_and_reads(self):
        draft = self.proposed()
        for verb in ('accept', 'web-verify', 'report', 'web-verify-check', 'report-check'):
            with self.subTest(verb=verb):
                denied = self.refused(verb, self.accept_body(draft),
                                      message='Interface writes need authenticated web authority')
                self.assertEqual(403, denied['records_status'])
        for verb in ('decide', 'revise-accept', 'draft', 'retire', 'publish'):
            with self.subTest(verb=verb):
                self.refused(verb, self.accept_body(draft))
        self.assertEqual(1, self.success('list')['total'])
        self.assertEqual(ACTOR, self.success('get', self.draft()['key'])['proposed_by'])

    def test_other_drafter_and_accepted_draft_cannot_be_revised(self):
        web = self.draft(key='iface.web.v1', operation_id='web-draft')
        web_draft = self.success('propose', web, route='web')
        self.refused('revise', self.revised(web_draft, key=web['key']), message='belongs to another actor')
        staged = self.proposed()
        self.success('accept', self.accept_body(staged), route='web')
        self.refused('revise', self.revised(staged), message='never-accepted draft')

    def test_ssh_payload_does_not_offer_a_lifecycle_transition(self):
        self.refused('propose', self.draft(state='retired'), message='only initial interface drafts')
        draft = self.proposed()
        self.refused('revise', self.revised(draft, state='deprecated'), message='only initial interface drafts')

    def test_config_update_is_operator_only_logged_and_never_returns_secret(self):
        from jjbp_interface_drafts import configure

        options = {key: value for key, value in self.config[CONFIG].items() if key != 'proof_secret'}
        options['enabled'] = False
        old_bytes = self.config_file.read_bytes()
        with self.assertRaises(ValueError):
            configure(self.root, ACTOR, options)
        self.assertEqual(old_bytes, self.config_file.read_bytes())
        result = configure(self.root, OPERATOR, options)
        self.assertEqual(dict(options, changed=True), result)
        configured = json.loads(self.config_file.read_text())
        self.assertEqual('a' * 64, configured[CONFIG]['proof_secret'])
        event, = configured[CONFIG + '_audit']
        self.assertEqual(OPERATOR, event['actor'])
        self.assertTrue(event['before']['enabled'])
        self.assertFalse(event['after']['enabled'])
        self.assertNotIn('proof_secret', event['before'])
        self.assertEqual(0o600, self.config_file.stat().st_mode & 0o777)
        self.refused('propose', self.draft())

    def test_provenance_round_trips_in_private_coordination_restore(self):
        import admin

        self.proposed()
        evidence = self.evidence_file()
        name = evidence.relative_to(self.project_path).as_posix()
        data = json.loads(evidence.read_text())
        files = {name: data}
        admin.validate_coordination_files(files)
        with self.assertRaises(ValueError):
            admin.validate_coordination_files({name: dict(data, revision=2)})
        evidence.unlink()
        evidence.parent.rmdir()
        self.assertNotIn('proposal_origin', self.success('get', self.draft()['key'], route='web'))
        with patch.object(admin, 'coordination_backup', return_value=files), \
             patch.object(admin, 'using_last_complete_sidecar', return_value=False), \
             patch.object(admin, 'report_native_backup_change'), \
             patch.object(admin, 'run_bd', side_effect=lambda root, project, args: self.natives[project](args)):
            self.assertTrue(admin.restore_coordination(self.root, PROGRAM, PROGRAM, authority=False))
        self.assertEqual(evidence, self.evidence_file())
        self.assertEqual(data, json.loads(evidence.read_text()))
        self.assertEqual(PRINCIPAL, self.success('get', self.draft()['key'], route='web')['proposal_origin']['principal'])

    def test_unchanged_v1_draft_reads_on_the_prior_kit(self):
        base = os.environ.get('ORCHESTRA_670_BASE_KIT')
        if not base:
            self.skipTest('set ORCHESTRA_670_BASE_KIT to the exact 986aa976 checkout')
        draft = self.proposed()
        script = ('import interface_records as ir, json, sys; '
                  'print(json.dumps(ir.get(json.load(sys.stdin), sys.argv[1], (sys.argv[2],))))')
        completed = subprocess.run([sys.executable, '-c', script, self.draft()['key'], OPERATOR],
                                   cwd=base, input=json.dumps(self.natives[PROGRAM].rows),
                                   text=True, capture_output=True, timeout=30, check=True)
        entry = json.loads(completed.stdout)
        self.assertEqual(('draft-only', 'draft', ACTOR), (entry['state'], entry['lifecycle'], entry['proposed_by']))
        self.assertEqual((1, draft['sha256']), (entry['proposed']['revision'], entry['proposed']['sha256']))
        self.assertIsNone(entry['record'])
        self.assertNotIn('proposal_origin', entry)

    def test_prior_restore_requires_removing_only_staging_entries_from_a_backup_copy(self):
        import admin

        base = os.environ.get('ORCHESTRA_670_BASE_KIT')
        if not base:
            self.skipTest('set ORCHESTRA_670_BASE_KIT to the exact 986aa976 checkout')
        self.proposed()
        binding = self.evidence_file()
        name = binding.relative_to(self.project_path).as_posix()
        remaining = {'.sessions.json': {'schema_version': 1, 'records': {}, 'owners': {ACTOR: PRINCIPAL}}}
        files = dict(remaining)
        files[name] = json.loads(binding.read_text(encoding='utf-8'))
        document = {'schema_version': 1, 'status': 'complete', 'files': files}
        backup = self.root / 'backups' / (PROGRAM + '.coordination.json')
        backup.parent.mkdir()
        backup.write_text(json.dumps(document), encoding='utf-8')
        self.assertEqual(files, admin.coordination_backup(self.root, PROGRAM))

        restore_copy = self.root / 'old-restore' / 'backups' / backup.name
        restore_copy.parent.mkdir(parents=True)
        restore_copy.write_bytes(backup.read_bytes())
        script = '''import json, sys
from pathlib import Path
import admin
path, project = Path(sys.argv[1]), sys.argv[2]
root = path.parent.parent
try:
    admin.coordination_backup(root, project)
except ValueError as error:
    assert 'Invalid coordination backup path' in str(error), error
else:
    raise AssertionError('Older kit accepted a sidecar with staging provenance')
document = json.loads(path.read_text(encoding='utf-8'))
document['files'] = {name: value for name, value in document['files'].items()
                     if not name.startswith('.interface-ssh-provenance/')}
path.write_text(json.dumps(document), encoding='utf-8')
print(json.dumps(admin.coordination_backup(root, project)))
'''
        result = subprocess.run([sys.executable, '-c', script, str(restore_copy), PROGRAM], cwd=base,
                                text=True, capture_output=True, timeout=30)
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual(remaining, json.loads(result.stdout))
        self.assertEqual(document, json.loads(backup.read_text(encoding='utf-8')))

    def competing_writes(self, first, second, hook):
        import jjbp_interface_drafts as staging

        entered = threading.Event()
        released = threading.Event()
        other_request = threading.Event()
        original = getattr(staging, hook)

        def hold(*args):
            entered.set()
            self.assertTrue(released.wait(10))
            return original(*args)

        def compete():
            other_request.set()
            return second()

        with patch.object(staging, hook, side_effect=hold), ThreadPoolExecutor(max_workers=2) as workers:
            earlier = workers.submit(first)
            try:
                self.assertTrue(entered.wait(10))
                later = workers.submit(compete)
                self.assertTrue(other_request.wait(10))
                self.assertFalse(later.done())
            finally:
                released.set()
            return earlier.result(timeout=10), later.result(timeout=10)

    def test_accept_wins_the_lock_and_later_ssh_revision_is_refused(self):
        draft = self.proposed()
        accepted, revised = self.competing_writes(
            lambda: self.request('accept', self.accept_body(draft), route='web'),
            lambda: self.request('revise', self.revised(draft)),
            'web_draft_author',
        )
        self.assertEqual(0, accepted['returncode'], accepted)
        self.assertEqual(403, revised['records_status'], revised)
        self.assertIn('never-accepted', revised['stderr'])

    def test_ssh_revision_wins_the_lock_and_old_web_accept_is_refused(self):
        draft = self.proposed()
        revised, accepted = self.competing_writes(
            lambda: self.request('revise', self.revised(draft)),
            lambda: self.request('accept', self.accept_body(draft), route='web'),
            'check_lineage',
        )
        self.assertEqual(0, revised['returncode'], revised)
        self.assertNotEqual(0, accepted['returncode'], accepted)
        self.assertEqual(2, self.success('get', self.draft()['key'])['proposed']['revision'])

    def _run_interface_apply(self, actor, body, *, reason=None, state_file=None):
        import admin
        import contextlib

        payload_file = self.root / f'apply-{body["operation_id"]}.json'
        payload_file.write_text(json.dumps(body), encoding='utf-8')
        out = io.StringIO()
        argv = ['admin.py', '--root', str(self.root), 'interface-apply', PROGRAM,
                '--actor', actor, '--file', str(payload_file)]
        if reason is not None:
            argv.extend(['--reason', reason])
        if state_file is not None:
            argv.extend(['--state', str(state_file)])
        def fake_run_bd(root, project, args):
            native = self.natives[project]
            if args[:1] == ['--actor']:
                native.actor, args = args[1], args[2:]
            return native(args)

        with patch.object(sys, 'argv', argv), \
             patch.object(admin, 'run_bd', side_effect=fake_run_bd), \
             contextlib.redirect_stdout(out):
            admin.main()
        return json.loads(out.getvalue())

    def _run_interface_reconcile(self, actor, operation_id, *, disposition='complete',
                                 issue_id=None, reason='reconcile after crash'):
        import admin
        import contextlib

        out = io.StringIO()
        argv = ['admin.py', '--root', str(self.root), 'interface-reconcile', PROGRAM,
                '--operation-id', operation_id, '--actor', actor,
                '--disposition', disposition, '--reason', reason]
        if issue_id is not None:
            argv.extend(['--issue-id', issue_id])
        def fake_run_bd(root, project, args):
            native = self.natives[project]
            if args[:1] == ['--actor']:
                native.actor, args = args[1], args[2:]
            return native(args)

        with patch.object(sys, 'argv', argv), \
             patch.object(admin, 'run_bd', side_effect=fake_run_bd), \
             contextlib.redirect_stdout(out):
            admin.main()
        return json.loads(out.getvalue())

    def _seed_post_rollback_lineage(self, *, promote=True):
        rev1 = self.proposed()
        del self.config[CONFIG]
        self.write_config()

        rev2_payload = self.draft(
            operation='revise', operation_id='op-case-b-rev2', revision=2,
            expected_sha256=rev1['sha256'],
            compatibility={'rule': 'additive-within-major', 'change': 'initial'},
            meaning='Operator superseding draft after staging removal',
        )
        rev2_payload.pop('acceptance_state', None)
        rev2 = self._run_interface_apply(OPERATOR, rev2_payload)
        self.assertEqual(2, rev2['revision'])

        if promote:
            # Promote the staging coordinator to a configured operator so target-only would admit rev 2.
            self.config['operators'].append(ACTOR)
            self.write_config()
        return rev2

    def test_absent_setting_refuses_web_accept_across_lineage_case_b(self):
        # Case B: rev 1 staged by staging coordinator; setting removed; rev 2 authored through
        # operator route; staging coordinator later promoted; web accept of rev 2 is REFUSED.
        rev2 = self._seed_post_rollback_lineage(promote=True)
        self.refused('accept', self.accept_body(rev2, operation_id='web-accept-case-b'),
                     route='web', message='provenance')
        read = self.success('get', rev2['key'], route='web')
        self.assertEqual(2, read['proposed']['revision'])
        self.assertEqual(rev2['sha256'], read['proposed']['sha256'])
        self.assertIsNone(read['record'])

    def test_absent_setting_case_c_refuses_web_accept_and_allows_interface_apply_escape_hatch(self):
        # Case C: on the ordinary rollback state (setting removed, staging coordinator NOT an
        # operator), web accept is REFUSED, while admin.py interface-apply by a configured
        # operator ACCEPTS (the audited escape hatch).
        rev2 = self._seed_post_rollback_lineage(promote=False)
        self.assertNotIn(ACTOR, self.config['operators'])
        self.refused('accept', self.accept_body(rev2, operation_id='web-accept-case-c'),
                     route='web', message='provenance')
        accepted = self._run_interface_apply(OPERATOR, {
            'schema_version': 1, 'operation': 'accept', 'operation_id': 'host-accept-case-c',
            'key': rev2['key'], 'revision': rev2['revision'], 'record_sha256': rev2['sha256'],
            'acceptance_state': 'accepted', 'acceptance': acceptance(),
        })
        self.assertEqual('accepted', accepted['state'])
        self.assertEqual(3, accepted['revision'])
        audit = accepted.get('escape_hatch_audit')
        self.assertIsInstance(audit, dict)
        self.assertEqual(OPERATOR, audit['operator'])
        self.assertEqual(3, audit['revision'])
        self.assertEqual(2, audit['target_revision'])
        self.assertEqual(rev2['key'], audit['key'])
        self.assertEqual([1], audit['bound_revisions'])
        self.assertTrue(audit['reason'])
        read = self.success('get', rev2['key'], route='web')
        self.assertEqual('accepted', read['lifecycle'])
        self.assertEqual(3, read['record']['revision'])
        self.assertEqual(accepted['sha256'], read['record']['sha256'])
        self.assertIsNone(read['proposed'])

    def test_absent_setting_refuses_bound_target_and_unreadable_lineage_while_allowing_unrelated_lineage(self):
        import interface_records

        # 1) Bound target revision (rev 1) refused even after setting removed & coordinator promoted
        staged = self.proposed()
        del self.config[CONFIG]
        self.config['operators'].append(ACTOR)
        self.write_config()
        self.refused('accept', self.accept_body(staged, operation_id='web-accept-bound-target'),
                     route='web', message='provenance')

        # 2) Unrelated lineage with no binding takes the ordinary web rule and succeeds
        unrelated = self.draft(key='iface.unrelated.v1', operation_id='unrelated-op-draft')
        record = interface_records.entry_record(unrelated, 1, 'draft')
        kind = interface_records.KIND
        native = self.natives[PROGRAM]
        native.seed('unrelated-interface', labels=['interface', 'interface:draft', kind.key_label(record['key'])],
                    status='closed')
        native.add_comment('unrelated-interface', kind.entry_comment(record), OPERATOR)

        # 3) Unreadable provenance directory fails closed even on the unrelated lineage
        prov_dir = self.project_path / '.interface-ssh-provenance'
        prov_dir.chmod(0o000)
        try:
            self.refused('accept', self.accept_body(record, key=unrelated['key'], operation_id='web-accept-unreadable'),
                         route='web', message='provenance')
        finally:
            prov_dir.chmod(0o700)

        # With provenance directory readable again, the unrelated lineage accepts normally via web
        accepted = self.success(
            'accept', self.accept_body(record, key=unrelated['key'], operation_id='web-accept-unrelated'),
            route='web',
        )
        self.assertEqual(2, accepted['revision'])

    def test_outer_operation_id_retry_after_sidecar_deletion_is_refused_not_replayed(self):
        # agyim NOTE 1 (M-A3): outer request['operation_id'] must not bypass effect()/writer.begin()
        # via guarded_write's replay cache after a provenance sidecar is deleted.
        outer = {'operation_id': 'outer-op-sidecar-deleted'}
        draft = self.success('propose', self.draft(), request_fields=outer)
        self.assertEqual(1, draft['revision'])
        evidence = self.evidence_file()
        self.assertTrue(evidence.is_file())
        evidence.unlink()

        response = self.refused(
            'propose', self.draft(), request_fields=outer,
            message='existing draft cannot acquire staging provenance',
        )
        self.assertEqual(2, response['returncode'])
        self.assertFalse(evidence.exists())
        self.refused('accept', self.accept_body(draft), route='web', message='provenance')

    def _seed_unverified_native_accept(self, rev1, *, op_id='unverified-op'):
        import interface_records
        import keyed_records

        kind = interface_records.KIND
        native = self.natives[PROGRAM]
        native.actor = OPERATOR
        rows = [json.loads(line) for line in native(['export', '--all']).splitlines() if line.strip()]
        row = next(r for r in rows if r.get('id') == rev1['native_id'])
        draft = kind.existing_revisions(row)[rev1['revision']]
        accepted = {k: v for k, v in draft.items() if k != 'sha256'}
        accepted.update(revision=rev1['revision'] + 1, acceptance_state='accepted', successor=None)
        accepted['sha256'] = interface_records.content_hash(accepted)
        bound = keyed_records.bind_acceptance(acceptance(), accepted)
        _, ev_body = kind.acceptance_evidence(bound, row['id'], accepted['revision'], accepted, OPERATOR)
        native.add_comment(row['id'], ev_body, OPERATOR)
        native.add_comment(row['id'], kind.entry_comment(accepted), OPERATOR)
        return accepted

    def test_later_web_authored_cycle_after_unverified_accept_is_refused(self):
        # c1: lineage decision is made once per target, independent of author type (HTTP or host),
        # over (V, target] (1..target when no verified staging acceptance exists).
        # Subcase A: rev 1 staged, accepted natively WITHOUT verified staging provenance, setting
        # removed, then a later web-only cycle (HTTP author PM) is refused on web accept.
        rev1 = self.proposed()
        del self.config[CONFIG]
        self.write_config()
        rev2 = self._seed_unverified_native_accept(rev1)
        web_rev3 = self.success(
            'revise',
            self.draft(operation_id='web-cycle-rev3', revision=3, expected_sha256=rev2['sha256'],
                       compatibility={'rule': 'additive-within-major', 'change': 'additive'},
                       meaning='Later web-authored cycle after unverified accept'),
            route='web',
        )
        self.assertEqual(3, web_rev3['revision'])
        self.refused('accept', self.accept_body(web_rev3, operation_id='web-accept-c1-a'),
                     route='web', message='provenance')

        # Subcase B: rev 1 staged on a second key, setting removed, accepted via interface-apply
        # escape hatch (NO verified staging provenance), then a later web-only cycle is refused.
        self.config[CONFIG] = {'enabled': True, 'wrapper': str(self.wrapper), 'program': PROGRAM,
                               'principal': PRINCIPAL, 'coordinator': ACTOR, 'proof_secret': 'a' * 64}
        self.write_config()
        key2 = 'iface.c1hatch.v1'
        s1 = self.success('propose', self.draft(key=key2, operation_id='c1b-propose'))
        del self.config[CONFIG]
        self.write_config()
        s2 = self._run_interface_apply(OPERATOR, {
            'schema_version': 1, 'operation': 'accept', 'operation_id': 'c1b-hatch-accept',
            'key': key2, 'revision': s1['revision'], 'record_sha256': s1['sha256'],
            'acceptance_state': 'accepted', 'acceptance': acceptance(),
        })
        self.assertEqual(2, s2['revision'])
        web_s3 = self.success(
            'revise',
            self.draft(key=key2, operation_id='c1b-web-rev3', revision=3, expected_sha256=s2['sha256'],
                       compatibility={'rule': 'additive-within-major', 'change': 'additive'},
                       meaning='Web cycle after rollback escape hatch'),
            route='web',
        )
        self.refused('accept', self.accept_body(web_s3, key=key2, operation_id='web-accept-c1-b'),
                     route='web', message='provenance')

    def test_staged_then_operator_verified_accept_allows_later_web_only_cycle(self):
        # PM ruling (2) / r6-1 (kittrial-ci2j): lineage scan stops at V, the most recent revision
        # accepted through the OPERATOR route (admin.py interface-apply) WITH verified staging
        # provenance; covers (V, target].
        # 1) Staged -> verified WEB acceptance does NOT advance V -> after setting removed, a later
        #    web-only cycle is STILL REFUSED on the web.
        rev1 = self.proposed()
        rev2 = self.success('accept', self.accept_body(rev1, operation_id='verified-web-accept'), route='web')
        self.assertEqual(2, rev2['revision'])
        del self.config[CONFIG]
        self.write_config()

        web_rev3 = self.success(
            'revise',
            self.draft(operation_id='post-web-accept-rev3', revision=3, expected_sha256=rev2['sha256'],
                       compatibility={'rule': 'additive-within-major', 'change': 'additive'},
                       meaning='Later web-only cycle after verified web accept'),
            route='web',
        )
        self.refused('accept', self.accept_body(web_rev3, operation_id='post-web-accept-refused'),
                     route='web', message='provenance')

        # 2) Staged -> host interface-apply accept WHILE staging is enabled and binding verifies
        #    (V=2) -> setting removed -> later web-only cycle AND operator cycle are accepted on web.
        self.config[CONFIG] = {'enabled': True, 'wrapper': str(self.wrapper), 'program': PROGRAM,
                               'principal': PRINCIPAL, 'coordinator': ACTOR, 'proof_secret': 'a' * 64}
        self.write_config()
        key2 = 'iface.hostverified.v1'
        h1 = self.success('propose', self.draft(key=key2, operation_id='hv-propose'))
        h2 = self._run_interface_apply(OPERATOR, {
            'schema_version': 1, 'operation': 'accept', 'operation_id': 'hv-accept',
            'key': key2, 'revision': h1['revision'], 'record_sha256': h1['sha256'],
            'acceptance_state': 'accepted', 'acceptance': acceptance(),
        })
        self.assertEqual(2, h2['revision'])
        self.assertTrue(h2['escape_hatch_audit']['verified_staging_provenance'])
        del self.config[CONFIG]
        self.write_config()
        h3 = self.success(
            'revise',
            self.draft(key=key2, operation_id='hv-web-rev3', revision=3, expected_sha256=h2['sha256'],
                       compatibility={'rule': 'additive-within-major', 'change': 'additive'},
                       meaning='Web cycle after host-verified staging accept'),
            route='web',
        )
        h4 = self.success('accept', self.accept_body(h3, key=key2, operation_id='hv-web-accept'), route='web')
        self.assertEqual(4, h4['revision'])

        op_h5_payload = self.draft(
            key=key2, operation='revise', operation_id='hv-op-rev5', revision=5, expected_sha256=h4['sha256'],
            compatibility={'rule': 'additive-within-major', 'change': 'additive'},
            meaning='Operator cycle after host-verified staging accept',
        )
        op_h5_payload.pop('acceptance_state', None)
        op_h5 = self._run_interface_apply(OPERATOR, op_h5_payload)
        h6 = self.success('accept', self.accept_body(op_h5, key=key2, operation_id='hv-op-accept'), route='web')
        self.assertEqual(6, h6['revision'])

    def test_repointed_setting_refuses_bound_target_and_case_b_matrix(self):
        # o-s1 (opusrev P670Lin5 matrix): every setting state that does not name this program and
        # enabled coordinator applies the same lineage rule and refuses both bound target and Case B.
        from jjbp_interface_drafts import configure

        # Prepare second coordinator bound to same principal and second program 'north'.
        registry = self.project_path / '.sessions.json'
        owners = json.loads(registry.read_text(encoding='utf-8'))
        owners['owners']['jjbp-helper'] = PRINCIPAL
        registry.write_text(json.dumps(owners), encoding='utf-8')
        north = self.root / 'projects' / 'north'
        (north / '.beads').mkdir(parents=True)
        (north / '.beads' / 'metadata.json').write_text('{}', encoding='utf-8')
        (north / '.sessions.json').write_text(json.dumps({
            'schema_version': 1, 'records': {}, 'owners': {ACTOR: PRINCIPAL},
        }), encoding='utf-8')

        # Seed bound target (rev 1) on key A and Case B (rev 1 staged, rev 2 by OPERATOR) on key B.
        key_a = 'iface.matrixa.v1'
        key_b = 'iface.matrixb.v1'
        bound_a = self.success('propose', self.draft(key=key_a, operation_id='mat-a-rev1'))
        bound_b = self.success('propose', self.draft(key=key_b, operation_id='mat-b-rev1'))
        rev2_b_payload = self.draft(
            key=key_b, operation='revise', operation_id='mat-b-rev2', revision=2,
            expected_sha256=bound_b['sha256'],
            compatibility={'rule': 'additive-within-major', 'change': 'initial'},
            meaning='Operator Case B draft',
        )
        rev2_b_payload.pop('acceptance_state', None)
        case_b = self._run_interface_apply(OPERATOR, rev2_b_payload)
        self.assertEqual(2, case_b['revision'])

        # Promote ACTOR to operator (Case B premise: ordinary host rule would otherwise accept).
        self.config['operators'].append(ACTOR)
        self.write_config()
        base_opts = {'enabled': True, 'wrapper': str(self.wrapper), 'program': PROGRAM,
                     'principal': PRINCIPAL, 'coordinator': ACTOR}

        def apply_state(name):
            if name == 'absent':
                self.config.pop(CONFIG, None)
                self.write_config()
            elif name == 'disabled-program':
                configure(self.root, OPERATOR, dict(base_opts, enabled=False))
            elif name == 'repointed-coordinator':
                configure(self.root, OPERATOR, dict(base_opts, enabled=True, coordinator='jjbp-helper'))
            elif name == 'disabled-other-program':
                configure(self.root, OPERATOR, dict(base_opts, enabled=False, program='north'))
            elif name == 'enabled-other-program':
                configure(self.root, OPERATOR, dict(base_opts, enabled=True, program='north',
                                                    coordinator='jjbp-helper'))
            elif name == 'malformed':
                self.config[CONFIG] = {'enabled': 'broken'}
                self.write_config()

        # Also put jjbp-helper in north's sessions so enabled-other-program configures cleanly.
        (north / '.sessions.json').write_text(json.dumps({
            'schema_version': 1, 'records': {}, 'owners': {ACTOR: PRINCIPAL, 'jjbp-helper': PRINCIPAL},
        }), encoding='utf-8')

        for idx, state_name in enumerate(('absent', 'disabled-program', 'repointed-coordinator',
                                          'disabled-other-program', 'enabled-other-program', 'malformed')):
            with self.subTest(setting=state_name):
                apply_state(state_name)
                self.refused('accept', self.accept_body(bound_a, key=key_a, operation_id=f'mat-a-acc-{idx}'),
                             route='web', message='provenance')
                self.refused('accept', self.accept_body(case_b, key=key_b, operation_id=f'mat-b-acc-{idx}'),
                             route='web', message='provenance')

    def test_invalid_provenance_directory_dangling_and_redirected_symlinks_refuse(self):
        # c2: validate the provenance journal directory itself via _private; a dangling symlink
        # and a redirected parent directory each refuse and must not read as absent.
        del self.config[CONFIG]
        self.write_config()
        web_draft = self.success('propose', self.draft(key='iface.c2dir.v1', operation_id='c2-draft'), route='web')
        prov_dir = self.project_path / '.interface-ssh-provenance'
        self.assertFalse(prov_dir.exists() or prov_dir.is_symlink())

        # 1) Dangling parent symlink refuses
        prov_dir.symlink_to(self.root / 'nonexistent-provenance-target')
        try:
            self.refused('accept', self.accept_body(web_draft, key='iface.c2dir.v1', operation_id='c2-dangling'),
                         route='web', message='provenance')
        finally:
            prov_dir.unlink()

        # 2) Redirected parent symlink (pointing to a real private empty directory) refuses
        redirected = self.root / 'redirected-provenance'
        redirected.mkdir(mode=0o700)
        prov_dir.symlink_to(redirected)
        try:
            self.refused('accept', self.accept_body(web_draft, key='iface.c2dir.v1', operation_id='c2-redirected'),
                         route='web', message='provenance')
        finally:
            prov_dir.unlink()

        # 3) Genuinely absent provenance directory allows the unrelated web draft to accept
        accepted = self.success('accept', self.accept_body(web_draft, key='iface.c2dir.v1', operation_id='c2-clean'),
                                route='web')
        self.assertEqual(2, accepted['revision'])

    def test_ordinary_rollback_escape_hatch_requires_configured_operator_and_writes_audit(self):
        # o-s2: ordinary rollback state (setting removed, coordinator NOT an operator):
        # coordinator refused, no configured operator refused, configured operator accepts via
        # interface-apply with audit record naming operator, revision, target and reason.
        from requirements import content_hash

        rev1 = self.proposed()
        del self.config[CONFIG]
        self.write_config()
        self.assertNotIn(ACTOR, self.config['operators'])

        accept_payload = {
            'schema_version': 1, 'operation': 'accept', 'operation_id': 'hatch-op-1',
            'key': rev1['key'], 'revision': rev1['revision'], 'record_sha256': rev1['sha256'],
            'acceptance_state': 'accepted', 'acceptance': acceptance(),
        }
        # 1) Staging coordinator is refused
        with self.assertRaisesRegex(ValueError, 'not a server-side configured operator'):
            self._run_interface_apply(ACTOR, dict(accept_payload, operation_id='hatch-coord-refused'))

        # 2) With no configured operator, interface-apply refuses
        self.config['operators'] = []
        self.write_config()
        with self.assertRaisesRegex(ValueError, 'No operator allowlist is configured'):
            self._run_interface_apply(OPERATOR, dict(accept_payload, operation_id='hatch-no-ops'))

        # 3) Configured operator accepts (default reason AND custom --reason) and writes audit record
        self.config['operators'] = [OPERATOR]
        self.write_config()
        accepted = self._run_interface_apply(OPERATOR, accept_payload)
        self.assertEqual('accepted', accepted['state'])
        self.assertEqual(2, accepted['revision'])
        audit = accepted.get('escape_hatch_audit')
        self.assertIsInstance(audit, dict)
        self.assertEqual(OPERATOR, audit['operator'])
        self.assertEqual(2, audit['revision'])
        self.assertEqual(rev1['native_id'], audit['target'])
        self.assertEqual(1, audit['target_revision'])
        self.assertEqual(rev1['key'], audit['key'])
        self.assertEqual([1], audit['bound_revisions'])
        self.assertTrue(audit['reason'])
        self.assertFalse(audit['verified_staging_provenance'])

        receipt_file = (self.project_path / '.interface-requests'
                        / (content_hash({'operation_id': 'hatch-op-1'}) + '.json'))
        receipt = json.loads(receipt_file.read_text(encoding='utf-8'))
        self.assertEqual(audit, receipt.get('staging_escape_audit'))
        self.assertNotIn('staging_provenance_verified', receipt)

        row = next(r for r in self.natives[PROGRAM].rows if r['id'] == rev1['native_id'])
        comments = [c['text'] for c in row.get('comments', []) if c.get('author') == OPERATOR]
        self.assertTrue(
            any(OPERATOR in text and rev1['native_id'] in text and audit['reason'] in text
                and 'revision 2' in text for text in comments),
            comments,
        )

        # 3b) Custom --reason is recorded verbatim in audit record, receipt, and native comment
        self.config[CONFIG] = {'enabled': True, 'wrapper': str(self.wrapper), 'program': PROGRAM,
                               'principal': PRINCIPAL, 'coordinator': ACTOR, 'proof_secret': 'a' * 64}
        self.write_config()
        key_r = 'iface.hatchreason.v1'
        r1 = self.success('propose', self.draft(key=key_r, operation_id='hatch-reason-propose'))
        del self.config[CONFIG]
        self.write_config()
        reason = 'rollback recovery after staging removal'
        r2 = self._run_interface_apply(OPERATOR, {
            'schema_version': 1, 'operation': 'accept', 'operation_id': 'hatch-op-reason',
            'key': key_r, 'revision': r1['revision'], 'record_sha256': r1['sha256'],
            'acceptance_state': 'accepted', 'acceptance': acceptance(),
        }, reason=reason)
        self.assertEqual(reason, r2['escape_hatch_audit']['reason'])
        row_r = next(r for r in self.natives[PROGRAM].rows if r['id'] == r1['native_id'])
        self.assertTrue(any(reason in c['text'] and c.get('author') == OPERATOR for c in row_r.get('comments', [])))

        # 4) An unbound draft by a non-operator host actor is STILL refused by interface-apply
        import interface_records
        rogue_key = 'iface.unbound.v1'
        rogue_record = interface_records.entry_record(
            self.draft(key=rogue_key, operation_id='rogue-op'), 1, 'draft',
        )
        kind = interface_records.KIND
        native = self.natives[PROGRAM]
        native.seed('rogue-anchor', labels=['interface', 'interface:draft', kind.key_label(rogue_key)],
                    status='closed')
        native.add_comment('rogue-anchor', kind.entry_comment(rogue_record), 'rogue-host')
        with self.assertRaisesRegex(ValueError, 'no longer coordinates'):
            self._run_interface_apply(OPERATOR, {
                'schema_version': 1, 'operation': 'accept', 'operation_id': 'hatch-rogue-refused',
                'key': rogue_key, 'revision': 1, 'record_sha256': rogue_record['sha256'],
                'acceptance_state': 'accepted', 'acceptance': acceptance(),
            })

    def test_lineage_scan_past_rev1_when_rev1_binding_deleted(self):
        # opusrev NOTE 1 (P670Lost5): deleting rev 1's binding while rev 2's remains must still
        # refuse web accept on rev 2 and on Case B rev 3 (kills L5-first-only & L5-missing-stops).
        from jjbp_interface_drafts import JOURNAL, _file_name

        rev1 = self.proposed()
        rev2 = self.success('revise', self.revised(rev1))
        self.assertEqual(2, rev2['revision'])
        folder = self.project_path / JOURNAL
        (folder / _file_name(PROGRAM, rev1['native_id'], 1)).unlink()
        self.assertTrue((folder / _file_name(PROGRAM, rev1['native_id'], 2)).is_file())
        del self.config[CONFIG]
        self.config['operators'].append(ACTOR)
        self.write_config()
        self.refused('accept', self.accept_body(rev2, operation_id='lost-rev1-accept-rev2'),
                     route='web', message='provenance')
        rev3_payload = self.draft(
            operation='revise', operation_id='lost-rev1-case-b-rev3', revision=3,
            expected_sha256=rev2['sha256'],
            compatibility={'rule': 'additive-within-major', 'change': 'initial'},
            meaning='Operator Case B after rev 1 binding deleted',
        )
        rev3_payload.pop('acceptance_state', None)
        rev3 = self._run_interface_apply(OPERATOR, rev3_payload)
        self.refused('accept', self.accept_body(rev3, operation_id='lost-rev1-accept-rev3'),
                     route='web', message='provenance')

    def test_r7_2_hatch_refuses_unbound_web_successor_and_allows_bound_and_case_c(self):
        # r6-2 (codexrev item 2): host escape hatch applies ONLY to a BOUND target or the ruled
        # Case C operator-authored supersession — NEVER to an unbound successor by a web author
        # who holds ordinary standing.
        key_web = 'iface.r7websucc.v1'
        rev1 = self.success('propose', self.draft(key=key_web, operation_id='r7-2-propose'))
        del self.config[CONFIG]
        self.write_config()
        self.assertNotIn(ACTOR, self.config['operators'])

        # Web coordinator PM (with ordinary standing in self.state_file) writes an UNBOUND rev 2
        web_rev2 = self.success(
            'revise',
            self.draft(key=key_web, operation_id='r7-2-web-rev2', revision=2,
                       expected_sha256=rev1['sha256'],
                       compatibility={'rule': 'additive-within-major', 'change': 'initial'},
                       meaning='Unbound successor by web author with standing'),
            route='web',
        )
        self.assertEqual(2, web_rev2['revision'])
        # interface-apply with --state self.state_file (so PM holds proposer_holds) MUST REFUSE
        # because target rev 2 is neither bound nor a ruled Case C operator-authored supersession!
        with self.assertRaisesRegex(ValueError, 'no longer coordinates|bound|Case C|hatch|provenance'):
            self._run_interface_apply(OPERATOR, {
                'schema_version': 1, 'operation': 'accept', 'operation_id': 'r7-2-web-succ-refused',
                'key': key_web, 'revision': 2, 'record_sha256': web_rev2['sha256'],
                'acceptance_state': 'accepted', 'acceptance': acceptance(),
            }, state_file=self.state_file)
        # Confirm rev 2 was NOT accepted
        read = self.success('get', key_web, route='web')
        self.assertIsNone(read['record'])

        # Positive control 1: BOUND target (rev 1) IS accepted via hatch with audit
        self.config[CONFIG] = {'enabled': True, 'wrapper': str(self.wrapper), 'program': PROGRAM,
                               'principal': PRINCIPAL, 'coordinator': ACTOR, 'proof_secret': 'a' * 64}
        self.write_config()
        key_b = 'iface.r7bound.v1'
        b1 = self.success('propose', self.draft(key=key_b, operation_id='r7-2-bound-propose'))
        del self.config[CONFIG]
        self.write_config()
        b2 = self._run_interface_apply(OPERATOR, {
            'schema_version': 1, 'operation': 'accept', 'operation_id': 'r7-2-bound-accept',
            'key': key_b, 'revision': 1, 'record_sha256': b1['sha256'],
            'acceptance_state': 'accepted', 'acceptance': acceptance(),
        }, state_file=self.state_file)
        self.assertEqual(2, b2['revision'])
        self.assertEqual([1], b2['escape_hatch_audit']['bound_revisions'])

        # Positive control 2: ruled Case C operator-authored supersession (rev 2 by OPERATOR) IS accepted
        self.config[CONFIG] = {'enabled': True, 'wrapper': str(self.wrapper), 'program': PROGRAM,
                               'principal': PRINCIPAL, 'coordinator': ACTOR, 'proof_secret': 'a' * 64}
        self.write_config()
        key_c = 'iface.r7casec.v1'
        c1 = self.success('propose', self.draft(key=key_c, operation_id='r7-2-casec-propose'))
        del self.config[CONFIG]
        self.write_config()
        c2_payload = self.draft(
            key=key_c, operation='revise', operation_id='r7-2-casec-rev2', revision=2,
            expected_sha256=c1['sha256'],
            compatibility={'rule': 'additive-within-major', 'change': 'initial'},
            meaning='Operator Case C supersession',
        )
        c2_payload.pop('acceptance_state', None)
        c2 = self._run_interface_apply(OPERATOR, c2_payload, state_file=self.state_file)
        c3 = self._run_interface_apply(OPERATOR, {
            'schema_version': 1, 'operation': 'accept', 'operation_id': 'r7-2-casec-accept',
            'key': key_c, 'revision': 2, 'record_sha256': c2['sha256'],
            'acceptance_state': 'accepted', 'acceptance': acceptance(),
        }, state_file=self.state_file)
        self.assertEqual(3, c3['revision'])
        self.assertEqual([1], c3['escape_hatch_audit']['bound_revisions'])

    def test_r7_3_promoted_coordinator_audits_all_operator_accepts_and_blocks_self_accept(self):
        # r6-3 (opusrev SHOULD-1 / P670Lin6Real P2 & P670Hatch5 promoted):
        # Once the staging coordinator ACTOR is added to operators:
        # 1) OPERATOR accepting Case B (rev 1 staged by ACTOR, rev 2 revised by OPERATOR) MUST write
        #    the full audit (stdout, receipt, native comment), even though ACTOR passes proposer_holds;
        # 2) OPERATOR accepting bound target rev 1 staged by ACTOR MUST write the full audit;
        # 3) ACTOR attempting to accept its OWN staged revision (either bound target or Case B) via
        #    interface-apply MUST BE REFUSED (no coordinator may accept its own staged revision).
        from requirements import content_hash

        # Seed bound target p6 while route enabled (before promoting ACTOR), then seed Case B and promote ACTOR.
        key_p6 = 'iface.r7p6.v1'
        p6 = self.success('propose', self.draft(key=key_p6, operation_id='r7-3-p6-propose'))
        rev2_cb = self._seed_post_rollback_lineage(promote=True)
        self.assertIn(ACTOR, self.config['operators'])

        # (3a) ACTOR tries to accept Case B (cycle contains ACTOR's own staged rev 1) -> REFUSED
        with self.assertRaisesRegex(ValueError, 'own staged|cannot accept'):
            self._run_interface_apply(ACTOR, {
                'schema_version': 1, 'operation': 'accept', 'operation_id': 'r7-3-self-caseb',
                'key': rev2_cb['key'], 'revision': 2, 'record_sha256': rev2_cb['sha256'],
                'acceptance_state': 'accepted', 'acceptance': acceptance(),
            })

        # (1) C1 (AUTHORITY-670 v2.1 §4 C1 / v3.2 E5): with ACTOR promoted into operators,
        # ACTOR is in the operator/PM party, so OPERATOR accepting Case B MUST BE REFUSED
        # with no receipt and no audit note.
        rcpt_cb_path = (self.project_path / '.interface-requests'
                        / (content_hash({'operation_id': 'r7-3-op-caseb'}) + '.json'))
        row_cb = next(r for r in self.natives[PROGRAM].rows if r['id'] == rev2_cb['native_id'])
        with self.assertRaisesRegex(ValueError, 'operator or PM party|same-party|cannot accept'):
            self._run_interface_apply(OPERATOR, {
                'schema_version': 1, 'operation': 'accept', 'operation_id': 'r7-3-op-caseb',
                'key': rev2_cb['key'], 'revision': 2, 'record_sha256': rev2_cb['sha256'],
                'acceptance_state': 'accepted', 'acceptance': acceptance(),
            }, reason='promoted Case B accept')
        self.assertFalse(rcpt_cb_path.exists())
        self.assertFalse(any(str(c.get('text', '')).startswith('JJBP staging escape-hatch acceptance by ')
                             for c in row_cb.get('comments', [])))

        # (3b) ACTOR tries to accept its OWN bound target p6 -> REFUSED!
        with self.assertRaisesRegex(ValueError, 'own staged|cannot accept'):
            self._run_interface_apply(ACTOR, {
                'schema_version': 1, 'operation': 'accept', 'operation_id': 'r7-3-self-p6',
                'key': key_p6, 'revision': 1, 'record_sha256': p6['sha256'],
                'acceptance_state': 'accepted', 'acceptance': acceptance(),
            })

        # (2) C1: with ACTOR promoted into operators, OPERATOR accepting bound target p6 MUST BE
        # REFUSED with no receipt and no audit note.
        rcpt_p6_path = (self.project_path / '.interface-requests'
                        / (content_hash({'operation_id': 'r7-3-op-p6'}) + '.json'))
        row_p6 = next(r for r in self.natives[PROGRAM].rows if r['id'] == p6['native_id'])
        with self.assertRaisesRegex(ValueError, 'operator or PM party|same-party|cannot accept'):
            self._run_interface_apply(OPERATOR, {
                'schema_version': 1, 'operation': 'accept', 'operation_id': 'r7-3-op-p6',
                'key': key_p6, 'revision': 1, 'record_sha256': p6['sha256'],
                'acceptance_state': 'accepted', 'acceptance': acceptance(),
            }, reason='promoted bound target accept')
        self.assertFalse(rcpt_p6_path.exists())
        self.assertFalse(any(str(c.get('text', '')).startswith('JJBP staging escape-hatch acceptance by ')
                             for c in row_p6.get('comments', [])))

        # r6-3 audit coverage retained on a NON-operator staging author (ACTOR removed from operators):
        # OPERATOR accepting both Case B and bound target p6 writes the full audit everywhere.
        self.config['operators'] = [OPERATOR]
        self.write_config()
        cb_acc = self._run_interface_apply(OPERATOR, {
            'schema_version': 1, 'operation': 'accept', 'operation_id': 'r7-3-op-caseb-nonop',
            'key': rev2_cb['key'], 'revision': 2, 'record_sha256': rev2_cb['sha256'],
            'acceptance_state': 'accepted', 'acceptance': acceptance(),
        }, reason='non-operator Case B accept')
        self.assertEqual(3, cb_acc['revision'])
        audit_cb = cb_acc.get('escape_hatch_audit')
        self.assertIsInstance(audit_cb, dict, 'r6-3 bug: missing escape_hatch_audit on Case B!')
        self.assertEqual(OPERATOR, audit_cb['operator'])
        self.assertEqual([1], audit_cb['bound_revisions'])
        self.assertEqual('non-operator Case B accept', audit_cb['reason'])
        rcpt_cb = json.loads((self.project_path / '.interface-requests'
                              / (content_hash({'operation_id': 'r7-3-op-caseb-nonop'}) + '.json')).read_text(encoding='utf-8'))
        self.assertEqual(audit_cb, rcpt_cb.get('staging_escape_audit'))
        self.assertTrue(any('non-operator Case B accept' in c['text'] and c.get('author') == OPERATOR
                            for c in row_cb.get('comments', [])))

        p6_acc = self._run_interface_apply(OPERATOR, {
            'schema_version': 1, 'operation': 'accept', 'operation_id': 'r7-3-op-p6-nonop',
            'key': key_p6, 'revision': 1, 'record_sha256': p6['sha256'],
            'acceptance_state': 'accepted', 'acceptance': acceptance(),
        }, reason='non-operator bound target accept')
        self.assertEqual(2, p6_acc['revision'])
        audit_p6 = p6_acc.get('escape_hatch_audit')
        self.assertIsInstance(audit_p6, dict, 'r6-3 bug: missing escape_hatch_audit on bound target!')
        self.assertEqual([1], audit_p6['bound_revisions'])
        self.assertTrue(any('non-operator bound target accept' in c['text'] and c.get('author') == OPERATOR
                            for c in row_p6.get('comments', [])))

    def test_r7_4_reconcile_complete_preserves_staging_audit_verified_and_comment_idempotently(self):
        # r6-4 (opusrev SHOULD-2 / P670R6Kill crash point): kill interface-apply right at the
        # 'complete' receipt write (AFTER all native writes), then recover via
        # `admin.py interface-reconcile --disposition complete --issue-id <row>`.
        # Reconcile MUST preserve staging_escape_audit, staging_provenance_verified, and
        # staging_accept_route, AND write the native audit comment idempotently.
        import keyed_records
        from requirements import content_hash

        # Case 1: route ENABLED (verified=True) -> killed at complete receipt write -> reconcile
        # preserves staging_escape_audit + staging_provenance_verified + acceptance + native comment,
        # AND V advances so a later web-only cycle after rollback succeeds!
        key_v = 'iface.r7killv.v1'
        v1 = self.success('propose', self.draft(key=key_v, operation_id='r7-4-v-propose'))
        real_atomic = keyed_records.atomic

        def kill_on_complete_receipt(path, data, *args, **kwargs):
            if isinstance(data, dict) and data.get('status') == 'complete' and data.get('operation') == 'accept':
                raise RuntimeError('simulated P670R6Kill at complete receipt write')
            return real_atomic(path, data, *args, **kwargs)

        with patch.object(keyed_records, 'atomic', side_effect=kill_on_complete_receipt):
            with self.assertRaisesRegex(RuntimeError, 'P670R6Kill'):
                self._run_interface_apply(OPERATOR, {
                    'schema_version': 1, 'operation': 'accept', 'operation_id': 'r7-4-v-accept',
                    'key': key_v, 'revision': 1, 'record_sha256': v1['sha256'],
                    'acceptance_state': 'accepted', 'acceptance': acceptance(),
                }, reason='verified hatch kill drill')

        rec = self._run_interface_reconcile(
            OPERATOR, 'r7-4-v-accept', disposition='complete', issue_id=v1['native_id'],
            reason='complete after P670R6Kill',
        )
        self.assertEqual('complete', rec['status'])
        rcpt_path = (self.project_path / '.interface-requests'
                     / (content_hash({'operation_id': 'r7-4-v-accept'}) + '.json'))
        rcpt = json.loads(rcpt_path.read_text(encoding='utf-8'))
        self.assertTrue(rcpt.get('staging_provenance_verified'),
                        f'r6-4 bug: reconcile dropped staging_provenance_verified: {rcpt}')
        self.assertEqual('operator', rcpt.get('staging_accept_route'))
        self.assertIsInstance(rcpt.get('staging_escape_audit'), dict,
                              f'r6-4 bug: reconcile dropped staging_escape_audit: {rcpt}')
        self.assertEqual('verified hatch kill drill', rcpt['staging_escape_audit']['reason'])

        row_v = next(r for r in self.natives[PROGRAM].rows if r['id'] == v1['native_id'])
        audit_comments = [c['text'] for c in row_v.get('comments', []) if 'verified hatch kill drill' in c['text']]
        self.assertEqual(1, len(audit_comments), f'r6-4 bug: expected 1 native audit comment, got {audit_comments}')

        # Idempotent second reconcile MUST NOT duplicate the native audit comment!
        rec2 = self._run_interface_reconcile(
            OPERATOR, 'r7-4-v-accept', disposition='complete', issue_id=v1['native_id'],
            reason='complete after P670R6Kill',
        )
        self.assertTrue(rec2.get('already'))
        audit_comments_after = [c['text'] for c in row_v.get('comments', []) if 'verified hatch kill drill' in c['text']]
        self.assertEqual(1, len(audit_comments_after), 'r6-4 bug: repeat reconcile duplicated native audit comment!')

        # Because V=2 was preserved through reconcile, rollback + later web-only cycle succeeds!
        del self.config[CONFIG]
        self.write_config()
        v2_view = self.success('get', key_v, route='web')['record']
        v3 = self.success(
            'revise',
            self.draft(key=key_v, operation_id='r7-4-v-web3', revision=3, expected_sha256=v2_view['sha256'],
                       compatibility={'rule': 'additive-within-major', 'change': 'additive'},
                       meaning='Post-reconcile web cycle'),
            route='web',
        )
        v4 = self.success('accept', self.accept_body(v3, key=key_v, operation_id='r7-4-v-web4'), route='web')
        self.assertEqual(4, v4['revision'])

        # Case 2: rollback state (verified=False) -> killed at complete -> reconcile keeps audit &
        # native comment, does NOT set staging_provenance_verified, and later web cycle stays refused!
        self.config[CONFIG] = {'enabled': True, 'wrapper': str(self.wrapper), 'program': PROGRAM,
                               'principal': PRINCIPAL, 'coordinator': ACTOR, 'proof_secret': 'a' * 64}
        self.write_config()
        key_u = 'iface.r7killu.v1'
        u1 = self.success('propose', self.draft(key=key_u, operation_id='r7-4-u-propose'))
        del self.config[CONFIG]
        self.write_config()
        with patch.object(keyed_records, 'atomic', side_effect=kill_on_complete_receipt):
            with self.assertRaisesRegex(RuntimeError, 'P670R6Kill'):
                self._run_interface_apply(OPERATOR, {
                    'schema_version': 1, 'operation': 'accept', 'operation_id': 'r7-4-u-accept',
                    'key': key_u, 'revision': 1, 'record_sha256': u1['sha256'],
                    'acceptance_state': 'accepted', 'acceptance': acceptance(),
                }, reason='unverified rollback kill drill')
        self._run_interface_reconcile(
            OPERATOR, 'r7-4-u-accept', disposition='complete', issue_id=u1['native_id'],
            reason='complete rollback after crash',
        )
        rcpt_u = json.loads((self.project_path / '.interface-requests'
                             / (content_hash({'operation_id': 'r7-4-u-accept'}) + '.json')).read_text(encoding='utf-8'))
        self.assertNotIn('staging_provenance_verified', rcpt_u)
        self.assertEqual('unverified rollback kill drill', rcpt_u['staging_escape_audit']['reason'])
        row_u = next(r for r in self.natives[PROGRAM].rows if r['id'] == u1['native_id'])
        self.assertEqual(1, sum(1 for c in row_u.get('comments', []) if 'unverified rollback kill drill' in c['text']))

    def test_r7_notes_same_principal_reason_unicode_fast_path_and_s5_h1_pins(self):
        # opusrev r6 NOTEs fixed in r7:
        # - NOTE 1: same-principal operator gets verified_staging_provenance=False through hatch (does not advance V)
        # - NOTE 3: --reason refuses U+2028, U+2029, U+0085, and bidi controls
        # - NOTE 4: web_draft_lineage skips .interface-requests scan when no bindings exist in 1..target
        # - NOTE 6 (S5 & H1): non-target binding MAC zeroed refuses web accept (S5); route-enabled
        #   hatch refuses zeroed MAC (H1).
        import jjbp_interface_drafts as drafts

        # NOTE 3: U+2028 / U+2029 / U+0085 / bidi in --reason refused
        rev1 = self.proposed()
        for bad_reason in ('line1\u2028fake audit', 'line1\u2029fake', 'line1\u0085fake', 'ok\u202ebidi'):
            with self.subTest(bad_reason=repr(bad_reason)):
                with self.assertRaisesRegex(ValueError, 'plain text|single-line'):
                    self._run_interface_apply(OPERATOR, {
                        'schema_version': 1, 'operation': 'accept', 'operation_id': 'note3-bad',
                        'key': rev1['key'], 'revision': 1, 'record_sha256': rev1['sha256'],
                        'acceptance_state': 'accepted', 'acceptance': acceptance(),
                    }, reason=bad_reason)

        # NOTE 6 (S5): route enabled, rev 1 MAC zeroed under staged rev 2 -> web accept of rev 2 REFUSED
        key_s5 = 'iface.r7s5.v1'
        s5_1 = self.success('propose', self.draft(key=key_s5, operation_id='s5-propose'))
        s5_2 = self.success('revise', self.draft(
            key=key_s5, operation_id='s5-revise', revision=2, expected_sha256=s5_1['sha256'],
            compatibility={'rule': 'additive-within-major', 'change': 'initial'},
            meaning='Staged rev 2 for S5 pin',
        ))
        b1_path = self.project_path / drafts.JOURNAL / drafts._file_name(PROGRAM, s5_1['native_id'], 1)
        b1_doc = json.loads(b1_path.read_text(encoding='utf-8'))
        b1_doc['mac'] = '0' * 64
        b1_path.write_text(json.dumps(b1_doc), encoding='utf-8')
        self.refused('accept', self.accept_body(s5_2, key=key_s5, operation_id='s5-web-accept'),
                     route='web', message='provenance')

        # NOTE 6 (H1): route enabled, rev 1 MAC zeroed -> host hatch accept REFUSED
        with self.assertRaisesRegex(ValueError, 'provenance|invalid|no longer coordinates'):
            self._run_interface_apply(OPERATOR, {
                'schema_version': 1, 'operation': 'accept', 'operation_id': 'h1-hatch-accept',
                'key': key_s5, 'revision': 2, 'record_sha256': s5_2['sha256'],
                'acceptance_state': 'accepted', 'acceptance': acceptance(),
            })

        # NOTE 1 (superseded by PM decision kittrial-5bb.693 / r8-q1-party-self-accept):
        # a same-principal operator bound to PRINCIPAL MUST be refused (not merely unverified).
        key_n1 = 'iface.r7note1.v1'
        n1_1 = self.success('propose', self.draft(key=key_n1, operation_id='n1-propose'))
        reg_path = self.project_path / '.sessions.json'
        reg = json.loads(reg_path.read_text(encoding='utf-8'))
        reg['owners'][OPERATOR] = PRINCIPAL
        reg_path.write_text(json.dumps(reg), encoding='utf-8')
        try:
            with self.assertRaisesRegex(ValueError, 'own staged|same-party|cannot accept'):
                self._run_interface_apply(OPERATOR, {
                    'schema_version': 1, 'operation': 'accept', 'operation_id': 'n1-same-party-accept',
                    'key': key_n1, 'revision': 1, 'record_sha256': n1_1['sha256'],
                    'acceptance_state': 'accepted', 'acceptance': acceptance(),
                })
        finally:
            del reg['owners'][OPERATOR]
            reg_path.write_text(json.dumps(reg), encoding='utf-8')

        # NOTE 4: never-staged web lineage skips _last_verified_staging_acceptance (zero journal reads)
        del self.config[CONFIG]
        self.write_config()
        key_n4 = 'iface.r7note4.v1'
        n4_1 = self.success('propose', self.draft(key=key_n4, operation_id='n4-propose'), route='web')
        with patch.object(drafts, '_last_verified_staging_acceptance',
                          side_effect=AssertionError('NOTE 4: journal scanned for never-staged lineage!')):
            n4_2 = self.success('accept', self.accept_body(n4_1, key=key_n4, operation_id='n4-accept'), route='web')
        self.assertEqual(2, n4_2['revision'])

    def test_r8_pending_acceptance_and_reconcile_metadata_are_spec_scoped(self):
        """ci-cause-and-fix (r8): pending receipt `acceptance` binding and `reconcile()` staging
        metadata carry-over MUST be opt-in spec hooks kept inside interface_records.KIND.spec,
        never injected unconditionally into non-interface specs (e.g. requirements/references)."""
        import capability_records
        import interface_records
        import keyed_records
        import reference_records
        import requirement_governance as req_governance
        import requirement_http as req_http
        import requirement_records
        from requirements import content_hash
        from test_requirement_owner_records import ACCOUNT, OwnerNative

        # (1) Real requirement owner acceptance succeeds (no premature pending `acceptance` conflict)
        with self.subTest(case='requirement-owner-accept-no-pending-acceptance-conflict'):
            with tempfile.TemporaryDirectory() as td:
                req_path = Path(td) / 'reqproj'
                req_path.mkdir()
                req_governance.initialize(req_path, 'reqproj', ACCOUNT, 'provision-reqproj')
                ctx = req_http.OwnerContext('reqproj', ACCOUNT, req_governance.current(req_path, 'reqproj'))
                native = OwnerNative()
                created = req_http.apply(
                    req_path, ctx, 'create',
                    {'kind': 'requirement', 'parent': 'job-1',
                     'title': 'R8 requirement acceptance regression check',
                     'description': 'Must accept cleanly without pending acceptance conflict'},
                    'r8-req-create', native,
                )
                accepted = req_http.apply(
                    req_path, ctx, 'accept',
                    {'expected_revision': created['revision'], 'expected_sha256': created['sha256']},
                    'r8-req-accept', native, created['id'],
                )
                self.assertEqual(accepted['acceptance_state'], 'accepted')
                self.assertEqual(accepted['id'], created['id'])

        # (2) Spec hook defaults: non-interface specs opt out; interface_records opts in
        with self.subTest(case='spec-hook-defaults'):
            for label, spec in (
                ('requirement_records', requirement_records.SPEC),
                ('reference_records', reference_records.KIND.spec),
                ('capability_records', capability_records.KIND.spec),
            ):
                self.assertFalse(getattr(spec, 'pending_acceptance', False),
                                 f'{label} must default pending_acceptance=False')
                self.assertEqual({}, getattr(spec, 'reconcile_metadata', lambda prior: {})({
                    'staging_provenance_verified': True,
                    'staging_accept_route': 'operator',
                    'staging_escape_audit': {'reason': 'x'},
                }), f'{label} must not carry interface staging keys')
            self.assertTrue(getattr(interface_records.KIND.spec, 'pending_acceptance', False),
                            'interface_records.KIND.spec must opt in to pending_acceptance=True')

        # (3) Non-interface pending receipt does not contain `acceptance` on uncertain write
        with self.subTest(case='non-interface-pending-receipt-omits-acceptance'):
            ref_native = self.natives[PROGRAM]
            ref_native.actor = OPERATOR
            op_ref = 'r8-ref-pending-no-acceptance'

            def failing_ref_run(argv):
                if argv[:2] == ['comments', 'add'] and any('acceptance' in str(a) for a in argv):
                    raise ValueError('simulated evidence write crash')
                return ref_native(argv)

            with self.assertRaises(ValueError):
                reference_records.apply_native(
                    {'schema_version': 1, 'operation': 'draft', 'operation_id': op_ref,
                     'key': 'r8.ref.no-pending-acceptance', 'title': 'R8 ref check',
                     'statement': 'Pending receipt must stay acceptance-free for references.',
                     'authority': {'type': 'decision', 'id': 'decision-42'}, 'owner': 'person:example',
                     'review_by': payload()['review_by'], 'tags': [], 'decisions': [],
                     'acceptance_state': 'accepted', 'acceptance': acceptance()},
                    OPERATOR, failing_ref_run, self.project_path, operator=True, operators=[OPERATOR],
                )
            ref_pending = json.loads((self.project_path / reference_records.KIND.journal
                                      / (content_hash({'operation_id': op_ref}) + '.json')).read_text(encoding='utf-8'))
            self.assertEqual('pending', ref_pending['status'])
            self.assertNotIn('acceptance', ref_pending,
                             'non-interface pending receipt must not include acceptance')

        # (4) Non-interface reconcile() MUST NOT carry interface-only staging_* keys
        with self.subTest(case='non-interface-reconcile-omits-staging-keys'):
            ref_journal = self.project_path / reference_records.KIND.journal
            ref_journal.mkdir(parents=True, exist_ok=True)
            op_id = 'r8-non-iface-reconcile'
            rcpt_path = keyed_records.receipt_path(ref_journal, content_hash({'operation_id': op_id}),
                                                   reference_records.KIND.noun)
            rcpt_path.write_text(json.dumps({
                'sha256': 'a' * 64, 'status': 'pending', 'actor': OPERATOR, 'id': 'ref-1',
                'operation': 'accept', 'revision': 2,
                'staging_provenance_verified': True,
                'staging_accept_route': 'operator',
                'staging_escape_audit': {'reason': 'must not leak into non-interface spec'},
            }), encoding='utf-8')
            fake_row = {
                'id': 'ref-1', 'title': 'Reference: ref.one', 'status': 'closed',
                'labels': ['reference', 'reference:accepted', 'request:' + content_hash({'operation_id': op_id})],
                'comments': [],
            }
            fake_spec = copy.copy(reference_records.KIND.spec)
            fake_spec.read_rows = lambda run, payload=None: [fake_row]
            keyed_records.reconcile(
                self.project_path, op_id, OPERATOR, 'verify spec-scoped reconcile metadata',
                'complete', lambda argv: '[]', fake_spec, issue_id='ref-1',
            )
            reconciled_ref = json.loads(rcpt_path.read_text(encoding='utf-8'))
            for leaked in ('staging_provenance_verified', 'staging_accept_route', 'staging_escape_audit'):
                self.assertNotIn(leaked, reconciled_ref,
                                 f'shared keyed_records.reconcile leaked {leaked!r} into non-interface spec!')

    def test_r9_q1_party_self_accept_refused_in_all_states_and_unreadable_registry(self):
        """r8-q1-party-self-accept (PM decision kittrial-5bb.693): an operator registered to the
        staging coordinator's own party (principal) MUST be refused in EVERY setting state
        (bound/enabled AND rollback/absent) with no receipt, no audit, and no effect; an
        unreadable .sessions.json fails closed; an independent operator is still accepted."""
        import interface_records
        from requirements import content_hash

        helper = 'jjbp-helper'
        indep = 'ops-indep'
        self.config['operators'] = [OPERATOR, helper, indep]
        self.write_config()
        reg_path = self.project_path / '.sessions.json'
        base_reg = json.loads(reg_path.read_text(encoding='utf-8'))
        base_reg['owners'][helper] = PRINCIPAL
        base_reg['owners'][indep] = 'person:independent-ops'
        reg_path.write_text(json.dumps(base_reg), encoding='utf-8')

        def receipt_for(op_id):
            return self.project_path / '.interface-requests' / (content_hash({'operation_id': op_id}) + '.json')

        def audit_comments_for(row_id):
            row = next(r for r in self.natives[PROGRAM].rows if r['id'] == row_id)
            return [c for c in row.get('comments', [])
                    if isinstance(c, dict) and str(c.get('text', '')).startswith('JJBP staging escape-hatch acceptance by ')]

        def revisions_for(row_id):
            row = next(r for r in self.natives[PROGRAM].rows if r['id'] == row_id)
            live = interface_records.KIND.live_row(row, self.config['operators'])[0]
            return interface_records.KIND.existing_revisions(live)

        # (1) Bound / route enabled state: jjbp-helper refused (both when ACTOR is in owners
        #     and when only jjbp-helper -> data['principal'] is in owners); indep still accepted.
        with self.subTest(case='bound-enabled'):
            k_bound = 'iface.r9q1bound.v1'
            d_bound = self.success('propose', self.draft(key=k_bound, operation_id='r9-q1-bound-propose'))
            with self.assertRaisesRegex(ValueError, 'own staged|same-party|cannot accept'):
                self._run_interface_apply(helper, {
                    'schema_version': 1, 'operation': 'accept', 'operation_id': 'r9-q1-helper-bound',
                    'key': k_bound, 'revision': 1, 'record_sha256': d_bound['sha256'],
                    'acceptance_state': 'accepted', 'acceptance': acceptance(),
                })
            self.assertFalse(receipt_for('r9-q1-helper-bound').exists())
            self.assertEqual([], audit_comments_for(d_bound['native_id']))
            self.assertEqual([1], sorted(revisions_for(d_bound['native_id'])))

            # Even if ACTOR is removed from .sessions.json, ownership.get(helper) == data['principal'] still refuses.
            trimmed = json.loads(reg_path.read_text(encoding='utf-8'))
            del trimmed['owners'][ACTOR]
            reg_path.write_text(json.dumps(trimmed), encoding='utf-8')
            try:
                with self.assertRaisesRegex(ValueError, 'own staged|same-party|cannot accept'):
                    self._run_interface_apply(helper, {
                        'schema_version': 1, 'operation': 'accept', 'operation_id': 'r9-q1-helper-principal-only',
                        'key': k_bound, 'revision': 1, 'record_sha256': d_bound['sha256'],
                        'acceptance_state': 'accepted', 'acceptance': acceptance(),
                    })
                self.assertFalse(receipt_for('r9-q1-helper-principal-only').exists())
                self.assertEqual([], audit_comments_for(d_bound['native_id']))
                self.assertEqual([1], sorted(revisions_for(d_bound['native_id'])))
            finally:
                reg_path.write_text(json.dumps(base_reg), encoding='utf-8')

            # Independent operator still accepted with verified_staging_provenance=True
            # (with helper off operators so ACTOR's principal is not an operator under C1).
            self.config['operators'] = [OPERATOR, indep]
            self.write_config()
            try:
                acc_indep = self._run_interface_apply(indep, {
                    'schema_version': 1, 'operation': 'accept', 'operation_id': 'r9-q1-indep-bound',
                    'key': k_bound, 'revision': 1, 'record_sha256': d_bound['sha256'],
                    'acceptance_state': 'accepted', 'acceptance': acceptance(),
                })
                self.assertEqual(2, acc_indep['revision'])
                self.assertTrue(acc_indep['escape_hatch_audit']['verified_staging_provenance'])
            finally:
                self.config['operators'] = [OPERATOR, helper, indep]
                self.write_config()

        # (2) Rollback / route absent state: jjbp-helper STILL refused with no audit and no effect;
        #     independent operator still accepted.
        with self.subTest(case='rollback-absent'):
            k_roll = 'iface.r9q1roll.v1'
            d_roll = self.success('propose', self.draft(key=k_roll, operation_id='r9-q1-roll-propose'))
            saved_cfg = dict(self.config[CONFIG])
            del self.config[CONFIG]
            self.write_config()
            try:
                with self.assertRaisesRegex(ValueError, 'own staged|same-party|cannot accept'):
                    self._run_interface_apply(helper, {
                        'schema_version': 1, 'operation': 'accept', 'operation_id': 'r9-q1-helper-roll',
                        'key': k_roll, 'revision': 1, 'record_sha256': d_roll['sha256'],
                        'acceptance_state': 'accepted', 'acceptance': acceptance(),
                    })
                self.assertFalse(receipt_for('r9-q1-helper-roll').exists())
                self.assertEqual([], audit_comments_for(d_roll['native_id']))
                self.assertEqual([1], sorted(revisions_for(d_roll['native_id'])))

                self.config['operators'] = [OPERATOR, indep]
                self.write_config()
                acc_roll = self._run_interface_apply(indep, {
                    'schema_version': 1, 'operation': 'accept', 'operation_id': 'r9-q1-indep-roll',
                    'key': k_roll, 'revision': 1, 'record_sha256': d_roll['sha256'],
                    'acceptance_state': 'accepted', 'acceptance': acceptance(),
                })
                self.assertEqual(2, acc_roll['revision'])
                self.assertFalse(acc_roll['escape_hatch_audit']['verified_staging_provenance'])
            finally:
                self.config['operators'] = [OPERATOR, helper, indep]
                self.config[CONFIG] = saved_cfg
                self.write_config()

        # (3) Unreadable .sessions.json fails closed in BOTH bound/enabled and rollback/absent states.
        with self.subTest(case='unreadable-registry-fails-closed'):
            k_reg = 'iface.r9q1reg.v1'
            d_reg = self.success('propose', self.draft(key=k_reg, operation_id='r9-q1-reg-propose'))
            saved_cfg = dict(self.config[CONFIG])
            reg_path.write_text('{corrupt session registry', encoding='utf-8')
            try:
                for label, remove_cfg in (('enabled', False), ('absent', True)):
                    if remove_cfg:
                        self.config.pop(CONFIG, None)
                    else:
                        self.config[CONFIG] = dict(saved_cfg)
                    self.write_config()
                    op = f'r9-q1-unreadable-{label}'
                    with self.assertRaisesRegex(ValueError, 'registry|unreadable|refus'):
                        self._run_interface_apply(OPERATOR, {
                            'schema_version': 1, 'operation': 'accept', 'operation_id': op,
                            'key': k_reg, 'revision': 1, 'record_sha256': d_reg['sha256'],
                            'acceptance_state': 'accepted', 'acceptance': acceptance(),
                        })
                    self.assertFalse(receipt_for(op).exists())
                    self.assertEqual([], audit_comments_for(d_reg['native_id']))
                    self.assertEqual([1], sorted(revisions_for(d_reg['native_id'])))
            finally:
                self.config[CONFIG] = saved_cfg
                self.write_config()
                reg_path.write_text(json.dumps(base_reg), encoding='utf-8')

            # Once registry is readable again, independent operator succeeds (helper off operators per C1).
            self.config['operators'] = [OPERATOR, indep]
            self.write_config()
            ok = self._run_interface_apply(OPERATOR, {
                'schema_version': 1, 'operation': 'accept', 'operation_id': 'r9-q1-reg-recovered',
                'key': k_reg, 'revision': 1, 'record_sha256': d_reg['sha256'],
                'acceptance_state': 'accepted', 'acceptance': acceptance(),
            })
            self.assertEqual(2, ok['revision'])

    def test_r9_s1_audit_comment_author_check_and_reserved_prefix(self):
        """r8-s1-audit-comment-author: planting the predicted audit note as a non-operator MUST
        NOT suppress the operator's own audit comment on accept OR on reconcile; raw comments add
        with the audit prefix is also refused by reserved_comments."""
        import keyed_records
        import reserved_comments

        default_reason = 'operator escape-hatch acceptance of bound JJBP staging draft'

        def predicted(op_actor, row_id, key):
            return ('JJBP staging escape-hatch acceptance by %s: revision 2 (target %s %s rev 1, bound 1): %s'
                    % (op_actor, row_id, key, default_reason))

        # (1) Optional hardening: prefix is reserved so raw endpoint comments add refuses it.
        with self.subTest(case='reserved-prefix-refuses-raw-plant'):
            sample = predicted(OPERATOR, 'ref-99', 'iface.r9s1raw.v1')
            self.assertIsNotNone(reserved_comments.reserved_match(sample))
            with self.assertRaisesRegex(ValueError, 'Refusing raw'):
                reserved_comments.check_comment_body(sample, 'positional')
            raw_req = {'project': PROGRAM, 'actor': ACTOR, 'action': 'bd',
                       'args': ['comments', 'add', 'ref-99', sample, '--json']}
            with self.assertRaisesRegex(ValueError, 'Refusing raw'):
                self.endpoint.execute(self.root, raw_req,
                                      key_projects=frozenset({PROGRAM, AREA}), key_principal=PRINCIPAL)

        # (2) Plant predicted note directly in native storage as non-operator (staging coordinator),
        #     then accept via interface-apply with default reason -> OPERATOR-authored comment written.
        with self.subTest(case='plant-before-accept'):
            k_acc = 'iface.r9s1acc.v1'
            d_acc = self.success('propose', self.draft(key=k_acc, operation_id='r9-s1-acc-propose'))
            saved_cfg = dict(self.config[CONFIG])
            del self.config[CONFIG]
            self.write_config()
            try:
                note = predicted(OPERATOR, d_acc['native_id'], k_acc)
                self.natives[PROGRAM].add_comment(d_acc['native_id'], note, ACTOR)
                acc_body = {
                    'schema_version': 1, 'operation': 'accept', 'operation_id': 'r9-s1-acc',
                    'key': k_acc, 'revision': 1, 'record_sha256': d_acc['sha256'],
                    'acceptance_state': 'accepted', 'acceptance': acceptance(),
                }
                res = self._run_interface_apply(OPERATOR, acc_body)
                self.assertEqual(2, res['revision'])
                row = next(r for r in self.natives[PROGRAM].rows if r['id'] == d_acc['native_id'])
                op_notes = [c for c in row.get('comments', [])
                            if c.get('text') == note and c.get('author') == OPERATOR]
                self.assertEqual(1, len(op_notes),
                                 f'r8-s1 bug: non-operator plant suppressed operator audit comment on accept: {row.get("comments")}')
                # Idempotent retry does not duplicate the operator-authored comment.
                self._run_interface_apply(OPERATOR, acc_body)
                op_notes_after = [c for c in row.get('comments', [])
                                  if c.get('text') == note and c.get('author') == OPERATOR]
                self.assertEqual(1, len(op_notes_after))
            finally:
                self.config[CONFIG] = saved_cfg
                self.write_config()

        # (3) Plant predicted note as non-operator before a killed accept, then reconcile ->
        #     operator-authored comment MUST be written (both same operator and second operator).
        with self.subTest(case='plant-before-reconcile'):
            second_op = 'ops-second'
            self.config['operators'] = [OPERATOR, second_op]
            self.write_config()
            k_rec = 'iface.r9s1rec.v1'
            d_rec = self.success('propose', self.draft(key=k_rec, operation_id='r9-s1-rec-propose'))
            saved_cfg = dict(self.config[CONFIG])
            del self.config[CONFIG]
            self.write_config()
            real_atomic = keyed_records.atomic

            def kill_complete(path, data, *args, **kwargs):
                if isinstance(data, dict) and data.get('status') == 'complete' and data.get('operation') == 'accept':
                    raise RuntimeError('simulated kill before complete receipt')
                return real_atomic(path, data, *args, **kwargs)

            try:
                note = predicted(OPERATOR, d_rec['native_id'], k_rec)
                self.natives[PROGRAM].add_comment(d_rec['native_id'], note, 'pp-worker')
                with patch.object(keyed_records, 'atomic', side_effect=kill_complete):
                    with self.assertRaisesRegex(RuntimeError, 'simulated kill'):
                        self._run_interface_apply(OPERATOR, {
                            'schema_version': 1, 'operation': 'accept', 'operation_id': 'r9-s1-rec',
                            'key': k_rec, 'revision': 1, 'record_sha256': d_rec['sha256'],
                            'acceptance_state': 'accepted', 'acceptance': acceptance(),
                        })
                rec = self._run_interface_reconcile(
                    second_op, 'r9-s1-rec', disposition='complete', issue_id=d_rec['native_id'],
                    reason='reconcile after plant',
                )
                self.assertEqual('complete', rec['status'])
                row = next(r for r in self.natives[PROGRAM].rows if r['id'] == d_rec['native_id'])
                op_notes = [c for c in row.get('comments', [])
                            if c.get('text') == note and c.get('author') in (OPERATOR, second_op)]
                self.assertEqual(1, len(op_notes),
                                 f'r8-s1 bug: non-operator plant suppressed operator audit comment on reconcile: {row.get("comments")}')
                self.assertEqual(second_op, op_notes[0]['author'])
                # Repeat reconcile by the reconciling operator is idempotent (no duplicate).
                rec2 = self._run_interface_reconcile(
                    second_op, 'r9-s1-rec', disposition='complete', issue_id=d_rec['native_id'],
                    reason='reconcile after plant',
                )
                self.assertTrue(rec2.get('already'))
                op_notes_after = [c for c in row.get('comments', [])
                                  if c.get('text') == note and c.get('author') in (OPERATOR, second_op)]
                self.assertEqual(1, len(op_notes_after))
            finally:
                self.config[CONFIG] = saved_cfg
                self.config['operators'] = [OPERATOR]
                self.write_config()

    def test_r9_n1_reconcile_refuses_unlanded_accept_at_both_kill_points(self):
        """r8-n1-reconcile-unlanded: after a kill right after pending receipt (point 1) or right
        after acceptance evidence (point 2), before revision 2 lands, reconcile --disposition complete
        MUST NOT write an audit note for an unlanded revision and MUST refuse completion; re-running
        the original interface-apply request lands revision 2 and writes the audit note."""
        import admin
        import contextlib
        import interface_records
        import keyed_records
        from requirements import content_hash

        audit_prefix = 'JJBP staging escape-hatch acceptance by '

        for kill_point in ('pending-receipt', 'acceptance-evidence'):
            with self.subTest(kill_point=kill_point):
                key = f'iface.r9n1{kill_point[:4]}.v1'
                op_id = f'r9-n1-{kill_point}'
                draft = self.success('propose', self.draft(key=key, operation_id=op_id + '-propose'))
                accept_body = {
                    'schema_version': 1, 'operation': 'accept', 'operation_id': op_id,
                    'key': key, 'revision': 1, 'record_sha256': draft['sha256'],
                    'acceptance_state': 'accepted', 'acceptance': acceptance(),
                }
                payload_file = self.root / f'apply-{op_id}.json'
                payload_file.write_text(json.dumps(accept_body), encoding='utf-8')
                real_atomic = keyed_records.atomic

                def atomic_hook(path, data, *args, **kwargs):
                    res = real_atomic(path, data, *args, **kwargs)
                    if kill_point == 'pending-receipt' and isinstance(data, dict) and data.get('status') == 'pending':
                        raise RuntimeError('kill after pending receipt')
                    return res

                def bd_hook(root, project, args):
                    native = self.natives[project]
                    if args[:1] == ['--actor']:
                        native.actor, args = args[1], args[2:]
                    res = native(args)
                    if (kill_point == 'acceptance-evidence' and args[:2] == ['comments', 'add']
                            and len(args) > 3 and 'Kind: interface-acceptance-v1' in args[3]):
                        raise RuntimeError('kill after acceptance evidence')
                    return res

                argv = ['admin.py', '--root', str(self.root), 'interface-apply', PROGRAM,
                        '--actor', OPERATOR, '--file', str(payload_file), '--reason', f'n1 {kill_point}']
                with patch.object(sys, 'argv', argv), \
                     patch.object(admin, 'run_bd', side_effect=bd_hook), \
                     patch.object(keyed_records, 'atomic', side_effect=atomic_hook), \
                     contextlib.redirect_stdout(io.StringIO()):
                    with self.assertRaisesRegex(RuntimeError, 'kill after'):
                        admin.main()

                # Revision 2 has not landed yet.
                row = next(r for r in self.natives[PROGRAM].rows if r['id'] == draft['native_id'])
                live = interface_records.KIND.live_row(row, self.config['operators'])[0]
                self.assertEqual([1], sorted(interface_records.KIND.existing_revisions(live)))

                # Reconcile --disposition complete MUST refuse and MUST write NO audit note!
                with self.assertRaisesRegex(ValueError, 'not landed|has not landed|Cannot complete'):
                    self._run_interface_reconcile(
                        OPERATOR, op_id, disposition='complete', issue_id=draft['native_id'],
                        reason='attempt premature complete',
                    )
                audit_notes = [c for c in row.get('comments', [])
                               if isinstance(c, dict) and str(c.get('text', '')).startswith(audit_prefix)]
                self.assertEqual([], audit_notes,
                                 f'r8-n1 bug: audit note written for unlanded revision at {kill_point}: {audit_notes}')
                rcpt = json.loads((self.project_path / '.interface-requests'
                                   / (content_hash({'operation_id': op_id}) + '.json')).read_text(encoding='utf-8'))
                self.assertEqual('pending', rcpt['status'])

                # Re-running the same interface-apply request lands revision 2 and writes 1 audit note.
                finished = self._run_interface_apply(OPERATOR, accept_body, reason=f'n1 {kill_point}')
                self.assertEqual(2, finished['revision'])
                audit_after = [c for c in row.get('comments', [])
                               if isinstance(c, dict) and str(c.get('text', '')).startswith(audit_prefix)
                               and c.get('author') == OPERATOR]
                self.assertEqual(1, len(audit_after))

    def test_r9_n2_reconcile_ensures_audit_comment_after_complete_receipt_kill(self):
        """r8-n2-reconcile-after-complete: after a kill between writing the 'complete' receipt and
        writing the native audit comment, interface-reconcile --disposition complete MUST ensure
        the author-checked audit comment idempotently (even if a non-operator planted the note)."""
        import interface_records
        from requirements import content_hash

        audit_prefix = 'JJBP staging escape-hatch acceptance by '

        for state_name in ('enabled', 'absent'):
            with self.subTest(state=state_name):
                key = f'iface.r9n2{state_name[:3]}.v1'
                op_id = f'r9-n2-{state_name}'
                draft = self.success('propose', self.draft(key=key, operation_id=op_id + '-propose'))
                saved_cfg = dict(self.config[CONFIG])
                if state_name == 'absent':
                    del self.config[CONFIG]
                    self.write_config()
                try:
                    # Plant the default note as a non-operator so we also verify S1 author-check here.
                    default_reason = 'operator escape-hatch acceptance of bound JJBP staging draft'
                    planted = ('%s%s: revision 2 (target %s %s rev 1, bound 1): %s'
                               % (audit_prefix, OPERATOR, draft['native_id'], key, default_reason))
                    self.natives[PROGRAM].add_comment(draft['native_id'], planted, 'pp-worker')

                    # Kill right AFTER the complete receipt is written (at _ensure_escape_hatch_audit_comment).
                    with patch.object(interface_records, '_ensure_escape_hatch_audit_comment',
                                      side_effect=RuntimeError('kill between complete receipt and audit comment')):
                        with self.assertRaisesRegex(RuntimeError, 'kill between complete receipt'):
                            self._run_interface_apply(OPERATOR, {
                                'schema_version': 1, 'operation': 'accept', 'operation_id': op_id,
                                'key': key, 'revision': 1, 'record_sha256': draft['sha256'],
                                'acceptance_state': 'accepted', 'acceptance': acceptance(),
                            })

                    rcpt_path = (self.project_path / '.interface-requests'
                                 / (content_hash({'operation_id': op_id}) + '.json'))
                    rcpt = json.loads(rcpt_path.read_text(encoding='utf-8'))
                    self.assertEqual('complete', rcpt['status'])
                    self.assertIsInstance(rcpt.get('staging_escape_audit'), dict)
                    row = next(r for r in self.natives[PROGRAM].rows if r['id'] == draft['native_id'])
                    self.assertEqual(0, sum(1 for c in row.get('comments', [])
                                            if c.get('text') == planted and c.get('author') == OPERATOR))

                    # Wrong --issue-id or non-complete disposition is still refused.
                    with self.assertRaises(ValueError):
                        self._run_interface_reconcile(
                            OPERATOR, op_id, disposition='complete', issue_id='wrong-id',
                            reason='wrong issue id',
                        )
                    with self.assertRaises(ValueError):
                        self._run_interface_reconcile(
                            OPERATOR, op_id, disposition='released', reason='cannot release complete',
                        )

                    # Reconcile --disposition complete ensures the operator-authored audit comment!
                    rec = self._run_interface_reconcile(
                        OPERATOR, op_id, disposition='complete', issue_id=draft['native_id'],
                        reason='finish missing audit comment after complete receipt',
                    )
                    self.assertEqual('complete', rec['status'])
                    self.assertTrue(rec['reconciled'])
                    self.assertIsInstance(rec.get('escape_hatch_audit'), dict)
                    op_notes = [c for c in row.get('comments', [])
                                if c.get('text') == planted and c.get('author') == OPERATOR]
                    self.assertEqual(1, len(op_notes))

                    # Repeat reconcile is idempotent: no duplicate comment.
                    rec2 = self._run_interface_reconcile(
                        OPERATOR, op_id, disposition='complete', issue_id=draft['native_id'],
                        reason='finish missing audit comment after complete receipt',
                    )
                    self.assertEqual('complete', rec2['status'])
                    self.assertTrue(rec2.get('already'))
                    self.assertFalse(rec2.get('reconciled'))
                    op_notes_after = [c for c in row.get('comments', [])
                                      if c.get('text') == planted and c.get('author') == OPERATOR]
                    self.assertEqual(1, len(op_notes_after))
                finally:
                    self.config[CONFIG] = saved_cfg
                    self.write_config()

    def test_r9_n3_verified_operator_receipt_route_check_pinned(self):
        """r8-n3-route-pin: a verified operator receipt whose staging_accept_route is removed or
        set to 'web' MUST leave V == 0 (pinning jjbp_interface_drafts.py:367)."""
        import interface_records
        import jjbp_interface_drafts as drafts
        from requirements import content_hash

        key = 'iface.r9n3route.v1'
        d1 = self.success('propose', self.draft(key=key, operation_id='r9-n3-propose'))
        acc = self._run_interface_apply(OPERATOR, {
            'schema_version': 1, 'operation': 'accept', 'operation_id': 'r9-n3-accept',
            'key': key, 'revision': 1, 'record_sha256': d1['sha256'],
            'acceptance_state': 'accepted', 'acceptance': acceptance(),
        })
        self.assertEqual(2, acc['revision'])

        def current_v():
            row = next(r for r in self.natives[PROGRAM].rows if r['id'] == d1['native_id'])
            live = interface_records.KIND.live_row(row, self.config['operators'])[0]
            revs = interface_records.KIND.existing_revisions(live)
            return drafts._last_verified_staging_acceptance(
                self.project_path, live, revs, self.config['operators'], max(revs) + 1,
            )

        self.assertEqual(2, current_v())
        rcpt_path = (self.project_path / '.interface-requests'
                     / (content_hash({'operation_id': 'r9-n3-accept'}) + '.json'))
        original = json.loads(rcpt_path.read_text(encoding='utf-8'))

        # (1) Route removed -> V MUST be 0
        no_route = dict(original)
        no_route.pop('staging_accept_route', None)
        rcpt_path.write_text(json.dumps(no_route), encoding='utf-8')
        os.chmod(rcpt_path, 0o600)
        self.assertEqual(0, current_v(), 'r8-n3: receipt without staging_accept_route must not advance V')

        # (2) Route set to 'web' -> V MUST be 0
        web_route = dict(original, staging_accept_route='web')
        rcpt_path.write_text(json.dumps(web_route), encoding='utf-8')
        os.chmod(rcpt_path, 0o600)
        self.assertEqual(0, current_v(), 'r8-n3: receipt with staging_accept_route=web must not advance V')

        # Restore 'operator' -> V returns to 2
        rcpt_path.write_text(json.dumps(original), encoding='utf-8')
        os.chmod(rcpt_path, 0o600)
        self.assertEqual(2, current_v())

    def test_r10_q1_missing_registry_refused_in_all_states_and_strict_reader(self):
        """r9-q1-missing-registry: after staging a bound draft, deleting .sessions.json MUST
        cause escape-hatch accept to fail closed in EVERY setting state (bound/enabled AND
        rollback/absent) with no receipt, no audit comment, and no native effect, while
        sessions.owners() remains unchanged ({}) for other callers."""
        import interface_records
        import sessions
        from requirements import content_hash

        helper = 'jjbp-helper'
        self.config['operators'] = [OPERATOR, helper]
        self.write_config()
        reg_path = self.project_path / '.sessions.json'
        base_reg = json.loads(reg_path.read_text(encoding='utf-8'))
        base_reg['owners'][helper] = PRINCIPAL
        reg_path.write_text(json.dumps(base_reg), encoding='utf-8')

        saved_cfg = dict(self.config[CONFIG])

        def receipt_for(op_id):
            return self.project_path / '.interface-requests' / (content_hash({'operation_id': op_id}) + '.json')

        def audit_comments(row_id):
            row = next(r for r in self.natives[PROGRAM].rows if r['id'] == row_id)
            return [c for c in row.get('comments', [])
                    if isinstance(c, dict) and str(c.get('text', '')).startswith('JJBP staging escape-hatch acceptance by ')]

        def revisions(row_id):
            row = next(r for r in self.natives[PROGRAM].rows if r['id'] == row_id)
            live = interface_records.KIND.live_row(row, self.config['operators'])[0]
            return sorted(interface_records.KIND.existing_revisions(live))

        # Stage independent bound drafts while .sessions.json exists and route is enabled.
        cases = []
        for idx, (state_name, remove_cfg) in enumerate((('enabled', False), ('absent', True))):
            for jdx, op_actor in enumerate((OPERATOR, helper)):
                key = f'iface.r10q1m{idx}{jdx}.v1'
                draft = self.success('propose', self.draft(key=key, operation_id=f'r10-q1-prop-{idx}-{jdx}'))
                cases.append((state_name, remove_cfg, op_actor, key, draft))

        reg_path.unlink()
        try:
            # Existing sessions.owners() stays unchanged ({}) for its other callers.
            self.assertEqual({}, sessions.owners(self.project_path))

            for state_name, remove_cfg, op_actor, key, draft in cases:
                if remove_cfg:
                    self.config.pop(CONFIG, None)
                else:
                    self.config[CONFIG] = dict(saved_cfg)
                self.write_config()
                with self.subTest(state=state_name, actor=op_actor):
                    op_id = f'r10-q1-missing-{state_name}-{op_actor}'
                    with self.assertRaisesRegex(ValueError, 'registry|missing|unreadable|refus'):
                        self._run_interface_apply(op_actor, {
                            'schema_version': 1, 'operation': 'accept', 'operation_id': op_id,
                            'key': key, 'revision': 1, 'record_sha256': draft['sha256'],
                            'acceptance_state': 'accepted', 'acceptance': acceptance(),
                        })
                    self.assertFalse(receipt_for(op_id).exists())
                    self.assertEqual([], audit_comments(draft['native_id']))
                    self.assertEqual([1], revisions(draft['native_id']))
        finally:
            self.config[CONFIG] = saved_cfg
            self.write_config()
            reg_path.write_text(json.dumps(base_reg), encoding='utf-8')

        # Once .sessions.json is restored, same-party helper is still refused while OPERATOR succeeds
        # (with helper off operators so ACTOR's principal is not an operator under C1).
        _, _, _, restored_key, restored_draft = cases[0]
        with self.assertRaisesRegex(ValueError, 'own staged|same-party|cannot accept'):
            self._run_interface_apply(helper, {
                'schema_version': 1, 'operation': 'accept', 'operation_id': 'r10-q1-restored-helper',
                'key': restored_key, 'revision': 1, 'record_sha256': restored_draft['sha256'],
                'acceptance_state': 'accepted', 'acceptance': acceptance(),
            })
        self.config['operators'] = [OPERATOR]
        self.write_config()
        accepted = self._run_interface_apply(OPERATOR, {
            'schema_version': 1, 'operation': 'accept', 'operation_id': 'r10-q1-restored-op',
            'key': restored_key, 'revision': 1, 'record_sha256': restored_draft['sha256'],
            'acceptance_state': 'accepted', 'acceptance': acceptance(),
        })
        self.assertEqual(2, accepted['revision'])

    def test_r10_n1_reconcile_first_receipt_read_error_does_not_complete_unlanded_accept(self):
        """r9-n1-receipt-read-error: injecting a failure on the first receipt read only MUST NOT
        allow interface-reconcile --disposition complete to complete an unlanded escape-hatch
        accept or write an audit note for an unlanded revision."""
        import interface_records
        import keyed_records
        import regular_file
        from requirements import content_hash

        audit_prefix = 'JJBP staging escape-hatch acceptance by '

        for tag, fault_layer in (('host', 'read_host_json'), ('text', 'read_regular_text')):
            with self.subTest(fault_layer=fault_layer):
                key = f'iface.r10n1{tag}.v1'
                op_id = f'r10-n1-{fault_layer}'
                draft = self.success('propose', self.draft(key=key, operation_id=op_id + '-propose'))
                accept_body = {
                    'schema_version': 1, 'operation': 'accept', 'operation_id': op_id,
                    'key': key, 'revision': 1, 'record_sha256': draft['sha256'],
                    'acceptance_state': 'accepted', 'acceptance': acceptance(),
                }
                real_atomic = keyed_records.atomic

                def interrupt_pending(path, data, *args, **kwargs):
                    res = real_atomic(path, data, *args, **kwargs)
                    if path.parent.name == '.interface-requests' and isinstance(data, dict) and data.get('status') == 'pending':
                        raise InterruptedError('stop right after pending receipt')
                    return res

                with patch.object(keyed_records, 'atomic', side_effect=interrupt_pending):
                    with self.assertRaises(InterruptedError):
                        self._run_interface_apply(OPERATOR, accept_body)

                rcpt_path = (self.project_path / '.interface-requests'
                             / (content_hash({'operation_id': op_id}) + '.json'))
                self.assertEqual('pending', json.loads(rcpt_path.read_text(encoding='utf-8'))['status'])

                calls = {'n': 0}
                if fault_layer == 'read_host_json':
                    real_fn = keyed_records.read_host_json

                    def fail_once(path, *args, **kwargs):
                        if Path(path) == rcpt_path:
                            calls['n'] += 1
                            if calls['n'] == 1:
                                raise OSError('transient first receipt read error')
                        return real_fn(path, *args, **kwargs)

                    patcher = patch.object(keyed_records, 'read_host_json', side_effect=fail_once)
                else:
                    real_fn = regular_file.read_regular_text

                    def fail_once(path, *args, **kwargs):
                        if Path(path) == rcpt_path:
                            calls['n'] += 1
                            if calls['n'] == 1:
                                raise OSError('transient first regular_file read error')
                        return real_fn(path, *args, **kwargs)

                    patcher = patch.object(regular_file, 'read_regular_text', side_effect=fail_once)

                with patcher:
                    with self.assertRaises((OSError, ValueError)):
                        self._run_interface_reconcile(
                            OPERATOR, op_id, disposition='complete', issue_id=draft['native_id'],
                            reason='reconcile under first-read fault',
                        )

                self.assertGreaterEqual(calls['n'], 1)
                self.assertEqual('pending', json.loads(rcpt_path.read_text(encoding='utf-8'))['status'])
                row = next(r for r in self.natives[PROGRAM].rows if r['id'] == draft['native_id'])
                live = interface_records.KIND.live_row(row, self.config['operators'])[0]
                self.assertEqual([1], sorted(interface_records.KIND.existing_revisions(live)))
                audits = [c for c in row.get('comments', [])
                          if isinstance(c, dict) and str(c.get('text', '')).startswith(audit_prefix)]
                self.assertEqual([], audits, f'r9-n1 bug: audit note written for unlanded revision: {audits}')

                # Without the fault, unlanded reconcile still refuses, and retrying interface-apply lands rev 2.
                with self.assertRaisesRegex(ValueError, 'not landed|has not landed|Cannot complete'):
                    self._run_interface_reconcile(
                        OPERATOR, op_id, disposition='complete', issue_id=draft['native_id'],
                        reason='reconcile still refuses unlanded',
                    )
                finished = self._run_interface_apply(OPERATOR, accept_body)
                self.assertEqual(2, finished['revision'])
                audits_after = [c for c in row.get('comments', [])
                                if isinstance(c, dict) and str(c.get('text', '')).startswith(audit_prefix)
                                and c.get('author') == OPERATOR]
                self.assertEqual(1, len(audits_after))

    def test_r10_n2_two_reconcilers_repair_complete_receipt_idempotently(self):
        """r9-n2-repair-author: when two different configured reconcilers repair the same
        already-complete receipt missing its audit comment, the first reconciler writes the
        note and persists its repairing actor on the receipt; the second reconciler recognises
        the existing note, reports already=True/reconciled=False, and writes nothing."""
        import interface_records
        import keyed_records
        from requirements import content_hash

        audit_prefix = 'JJBP staging escape-hatch acceptance by '
        first_op = 'operator-first'
        second_op = 'operator-second'
        self.config['operators'] = [OPERATOR, first_op, second_op]
        self.write_config()

        key = 'iface.r10n2repair.v1'
        op_id = 'r10-n2-repair'
        draft = self.success('propose', self.draft(key=key, operation_id=op_id + '-propose'))

        # Plant a forged non-operator comment to verify S1 author-checking still holds.
        default_reason = 'operator escape-hatch acceptance of bound JJBP staging draft'
        expected_note = ('%s%s: revision 2 (target %s %s rev 1, bound 1): %s'
                         % (audit_prefix, OPERATOR, draft['native_id'], key, default_reason))
        self.natives[PROGRAM].add_comment(draft['native_id'], expected_note, 'pp-worker')

        # Kill between writing 'complete' receipt and writing the native audit comment.
        with patch.object(interface_records, '_ensure_escape_hatch_audit_comment',
                          side_effect=RuntimeError('kill before audit comment')):
            with self.assertRaisesRegex(RuntimeError, 'kill before audit comment'):
                self._run_interface_apply(OPERATOR, {
                    'schema_version': 1, 'operation': 'accept', 'operation_id': op_id,
                    'key': key, 'revision': 1, 'record_sha256': draft['sha256'],
                    'acceptance_state': 'accepted', 'acceptance': acceptance(),
                })

        rcpt_path = (self.project_path / '.interface-requests'
                     / (content_hash({'operation_id': op_id}) + '.json'))
        row = next(r for r in self.natives[PROGRAM].rows if r['id'] == draft['native_id'])

        # First reconciler repairs the missing operator-authored audit note.
        r1 = self._run_interface_reconcile(
            first_op, op_id, disposition='complete', issue_id=draft['native_id'],
            reason='first reconciler repair',
        )
        self.assertEqual('complete', r1['status'])
        self.assertTrue(r1['reconciled'])
        self.assertFalse(r1.get('already'))
        op_notes_1 = [c for c in row.get('comments', [])
                      if c.get('text') == expected_note and c.get('author') in (OPERATOR, first_op, second_op)]
        self.assertEqual(1, len(op_notes_1))
        self.assertEqual(first_op, op_notes_1[0]['author'])
        rcpt_after_1 = json.loads(rcpt_path.read_text(encoding='utf-8'))
        keyed_records.validate_receipt(rcpt_after_1)

        # Second reconciler MUST recognise the existing note, report already=True/reconciled=False, and write nothing.
        writes_before = len(self.natives[PROGRAM].writes())
        rcpt_bytes_before = rcpt_path.read_bytes()
        r2 = self._run_interface_reconcile(
            second_op, op_id, disposition='complete', issue_id=draft['native_id'],
            reason='second reconciler check',
        )
        self.assertEqual('complete', r2['status'])
        self.assertTrue(r2.get('already'), f'r9-n2 bug: second reconciler did not report already: {r2}')
        self.assertFalse(r2.get('reconciled'), f'r9-n2 bug: second reconciler reported reconciled=True: {r2}')
        self.assertEqual(writes_before, len(self.natives[PROGRAM].writes()),
                         'r9-n2 bug: second reconciler wrote to native storage!')
        self.assertEqual(rcpt_bytes_before, rcpt_path.read_bytes(),
                         'r9-n2 bug: second reconciler rewrote receipt!')
        op_notes_2 = [c for c in row.get('comments', [])
                      if c.get('text') == expected_note and c.get('author') in (OPERATOR, first_op, second_op)]
        self.assertEqual(1, len(op_notes_2))
        self.assertEqual(first_op, op_notes_2[0]['author'])

        # Original accepting operator also sees already=True and writes nothing.
        r3 = self._run_interface_reconcile(
            OPERATOR, op_id, disposition='complete', issue_id=draft['native_id'],
            reason='original operator check',
        )
        self.assertTrue(r3.get('already'))
        self.assertFalse(r3.get('reconciled'))
        self.assertEqual(writes_before, len(self.natives[PROGRAM].writes()))

        # Wrong --issue-id and non-complete disposition are still refused.
        with self.assertRaises(ValueError):
            self._run_interface_reconcile(
                second_op, op_id, disposition='complete', issue_id='wrong-id',
                reason='wrong id after repair',
            )
        with self.assertRaises(ValueError):
            self._run_interface_reconcile(
                second_op, op_id, disposition='released', reason='cannot release complete',
            )

    def test_r10_compat_ordinary_web_draft_reconcile_matches_r8(self):
        """r9-compat-scope: the landed-revision check is scoped to escape-hatch accepts
        (receipts carrying staging_escape_audit); an ordinary web-proposed draft interrupted
        after its pending accept receipt MUST reconcile --disposition complete as in r8."""
        import keyed_records
        from requirements import content_hash

        saved_cfg = dict(self.config[CONFIG])
        del self.config[CONFIG]
        self.write_config()
        try:
            key = 'iface.r10compat.v1'
            draft = self.success('propose', self.draft(key=key, operation_id='r10-compat-propose'),
                                 route='web')
            op_id = 'r10-compat-ordinary-accept'
            payload = self.accept_body(draft, key=key, operation='accept', operation_id=op_id)
            real_atomic = keyed_records.atomic

            def interrupt_pending(path, data, *args, **kwargs):
                res = real_atomic(path, data, *args, **kwargs)
                if path.parent.name == '.interface-requests' and isinstance(data, dict) and data.get('status') == 'pending':
                    raise InterruptedError('interrupted after pending')
                return res

            with patch.object(keyed_records, 'atomic', side_effect=interrupt_pending):
                with self.assertRaises(InterruptedError):
                    self._run_interface_apply(OPERATOR, payload, state_file=self.state_file)

            rcpt_path = (self.project_path / '.interface-requests'
                         / (content_hash({'operation_id': op_id}) + '.json'))
            pending_rcpt = json.loads(rcpt_path.read_text(encoding='utf-8'))
            self.assertEqual('pending', pending_rcpt['status'])
            self.assertEqual('accept', pending_rcpt['operation'])
            self.assertNotIn('staging_escape_audit', pending_rcpt)

            rec = self._run_interface_reconcile(
                OPERATOR, op_id, disposition='complete', issue_id=draft['native_id'],
                reason='ordinary web draft recovery',
            )
            self.assertEqual('complete', rec['status'])
            self.assertTrue(rec['reconciled'])
            self.assertNotIn('escape_hatch_audit', rec)
            self.assertEqual('complete', json.loads(rcpt_path.read_text(encoding='utf-8'))['status'])
            row = next(r for r in self.natives[PROGRAM].rows if r['id'] == draft['native_id'])
            audits = [c for c in row.get('comments', [])
                      if isinstance(c, dict) and str(c.get('text', '')).startswith('JJBP staging escape-hatch acceptance by ')]
            self.assertEqual([], audits)
        finally:
            self.config[CONFIG] = saved_cfg
            self.write_config()

    def test_r11_m1_recreated_registry_refused_and_web_ssh_pinned(self):
        """r10-m1-recreated-registry (AUTHORITY-670 v2.1 §1): after .sessions.json is deleted,
        one bound-key `session register` recreates a valid registry lacking the bound staging
        author; escape-hatch accept MUST remain refused in every setting state (enabled and
        absent/rollback, including via the coordinator's own key) with no receipt and no note,
        and web accept + SSH admission also stay closed."""
        import uuid
        import interface_records
        import jjbp_interface_drafts as staging
        from requirements import content_hash

        helper = 'jjbp-helper'
        self.config['operators'] = [OPERATOR, helper]
        self.write_config()
        reg_path = self.project_path / '.sessions.json'
        good_reg = json.loads(reg_path.read_text(encoding='utf-8'))
        good_reg['owners'][helper] = PRINCIPAL
        reg_path.write_text(json.dumps(good_reg), encoding='utf-8')
        saved_cfg = dict(self.config[CONFIG])

        def receipt_for(op_id):
            return self.project_path / '.interface-requests' / (content_hash({'operation_id': op_id}) + '.json')

        def audit_comments(row_id):
            row = next(r for r in self.natives[PROGRAM].rows if r['id'] == row_id)
            return [c for c in row.get('comments', [])
                    if isinstance(c, dict) and str(c.get('text', '')).startswith('JJBP staging escape-hatch acceptance by ')]

        def revisions(row_id):
            row = next(r for r in self.natives[PROGRAM].rows if r['id'] == row_id)
            live = interface_records.KIND.live_row(row, self.config['operators'])[0]
            return sorted(interface_records.KIND.existing_revisions(live))

        for tag, state_name, key_principal in (
            ('ra', 'absent', 'person:other-lane'),
            ('re', 'enabled', 'person:other-lane'),
            ('rc', 'absent', PRINCIPAL),
        ):
            with self.subTest(case=tag, state=state_name, principal=key_principal):
                self.config[CONFIG] = dict(saved_cfg)
                self.config['operators'] = [OPERATOR, helper]
                self.write_config()
                reg_path.write_text(json.dumps(good_reg), encoding='utf-8')
                key = f'iface.r11m1{tag}.v1'
                draft = self.success('propose', self.draft(key=key, operation_id=f'r11-m1-{tag}-prop'))
                if state_name == 'absent':
                    del self.config[CONFIG]
                    self.write_config()
                reg_path.unlink()
                try:
                    # 1) Deleted registry refuses helper and closes web + SSH admission.
                    with self.assertRaisesRegex(ValueError, 'registry|missing|unreadable'):
                        self._run_interface_apply(helper, {
                            'schema_version': 1, 'operation': 'accept', 'operation_id': f'r11-m1-{tag}-del',
                            'key': key, 'revision': 1, 'record_sha256': draft['sha256'],
                            'acceptance_state': 'accepted', 'acceptance': acceptance(),
                        })
                    self.assertFalse(receipt_for(f'r11-m1-{tag}-del').exists())
                    self.refused('accept', self.accept_body(draft, key=key, operation_id=f'r11-m1-{tag}-web-del'),
                                 route='web', message='provenance')
                    with patch.object(sys.modules['__main__'], '__file__', str(self.wrapper), create=True):
                        self.assertIsNone(staging.admitted(
                            self.root, self.project_path, self.wrapper, PROGRAM, ACTOR,
                            PRINCIPAL, frozenset({PROGRAM, AREA}),
                        ))

                    # 2) Routine bound-key `session register` recreates a valid registry without ACTOR.
                    reg_req = {'project': PROGRAM, 'actor': 'anything', 'action': 'session',
                               'args': ['register', '--name', f'relaunch-{tag}',
                                        '--request-id', str(uuid.uuid4())]}
                    ans = self.endpoint.execute(self.root, reg_req,
                                                key_projects=frozenset({PROGRAM, AREA}),
                                                key_principal=key_principal)
                    self.assertEqual(0, ans['returncode'], ans)
                    recreated = json.loads(reg_path.read_text(encoding='utf-8'))
                    self.assertNotIn(ACTOR, recreated.get('owners', {}))

                    # 3) Hatch accept MUST remain refused for both helper and OPERATOR (no receipt, no note).
                    for op_actor in (helper, OPERATOR):
                        op_id = f'r11-m1-{tag}-after-{op_actor}'
                        with self.assertRaisesRegex(ValueError, 'no longer records|bound staging author|refusing'):
                            self._run_interface_apply(op_actor, {
                                'schema_version': 1, 'operation': 'accept', 'operation_id': op_id,
                                'key': key, 'revision': 1, 'record_sha256': draft['sha256'],
                                'acceptance_state': 'accepted', 'acceptance': acceptance(),
                            })
                        self.assertFalse(receipt_for(op_id).exists())
                        self.assertEqual([], audit_comments(draft['native_id']))
                        self.assertEqual([1], revisions(draft['native_id']))

                    # 4) §1 pin: web accept and SSH admission also stay closed on the recreated registry.
                    self.refused('accept', self.accept_body(draft, key=key, operation_id=f'r11-m1-{tag}-web-rec'),
                                 route='web', message='provenance')
                    with patch.object(sys.modules['__main__'], '__file__', str(self.wrapper), create=True):
                        self.assertIsNone(staging.admitted(
                            self.root, self.project_path, self.wrapper, PROGRAM, ACTOR,
                            PRINCIPAL, frozenset({PROGRAM, AREA}),
                        ))
                finally:
                    self.config[CONFIG] = dict(saved_cfg)
                    self.config['operators'] = [OPERATOR]
                    self.write_config()
                    reg_path.write_text(json.dumps(good_reg), encoding='utf-8')

    def test_r11_c1_operator_party_author_refused_and_non_operator_accepted(self):
        """r11-c1-operator-party-author (AUTHORITY-670 v2.1 §4 C1 / ANSWERS-670-r11 Q1a, Q1b, Q2):
        - Any bound revision whose staging author is in the operator/PM party (listed operator,
          shared principal with a listed operator, binding principal matching a listed operator, or
          PM standing in the target program when --state is supplied) MUST be refused in EVERY
          setting state with no receipt and no note; malformed inputs fail closed (R5).
        - Without --state, the hatch NEVER loads http-state.json.
        - A bound non-operator, non-PM author IS accepted by an independent operator."""
        import http_authority
        import interface_records
        import jjbp_interface_drafts as staging
        from requirements import content_hash

        helper = 'jjbp-helper'
        reg_path = self.project_path / '.sessions.json'
        base_reg = json.loads(reg_path.read_text(encoding='utf-8'))
        saved_cfg = dict(self.config[CONFIG])

        def receipt_for(op_id):
            return self.project_path / '.interface-requests' / (content_hash({'operation_id': op_id}) + '.json')

        def audit_comments(row_id):
            row = next(r for r in self.natives[PROGRAM].rows if r['id'] == row_id)
            return [c for c in row.get('comments', [])
                    if isinstance(c, dict) and str(c.get('text', '')).startswith('JJBP staging escape-hatch acceptance by ')]

        def revisions(row_id):
            row = next(r for r in self.natives[PROGRAM].rows if r['id'] == row_id)
            live = interface_records.KIND.live_row(row, self.config['operators'])[0]
            return sorted(interface_records.KIND.existing_revisions(live))

        def set_setting(state_name):
            if state_name == 'enabled':
                self.config[CONFIG] = dict(saved_cfg)
            elif state_name == 'absent':
                self.config.pop(CONFIG, None)
            elif state_name == 'disabled':
                self.config[CONFIG] = dict(saved_cfg, enabled=False)
            elif state_name == 'other-program':
                self.config[CONFIG] = dict(saved_cfg, program='north')
            else:
                raise AssertionError(state_name)
            self.write_config()

        # (1) Direct operator listing (ACTOR in operators) -> refused in all 4 setting states.
        dir_drafts = {}
        for idx, st in enumerate(('enabled', 'absent', 'disabled', 'other-program')):
            k = f'iface.r11c1d{idx}.v1'
            dir_drafts[st] = (k, self.success('propose', self.draft(key=k, operation_id=f'r11-c1-dir-{idx}-prop')))
        self.config['operators'] = [OPERATOR, ACTOR]
        self.write_config()
        try:
            for st, (key_dir, d_dir) in dir_drafts.items():
                set_setting(st)
                op_id = f'r11-c1-dir-{st}'
                with self.subTest(case='direct-operator', state=st):
                    with self.assertRaisesRegex(ValueError, 'operator or PM party|same-party'):
                        self._run_interface_apply(OPERATOR, {
                            'schema_version': 1, 'operation': 'accept', 'operation_id': op_id,
                            'key': key_dir, 'revision': 1, 'record_sha256': d_dir['sha256'],
                            'acceptance_state': 'accepted', 'acceptance': acceptance(),
                        })
                    self.assertFalse(receipt_for(op_id).exists())
                    self.assertEqual([], audit_comments(d_dir['native_id']))
                    self.assertEqual([1], revisions(d_dir['native_id']))
        finally:
            self.config['operators'] = [OPERATOR]
            self.config[CONFIG] = dict(saved_cfg)
            self.write_config()

        # (2) Shared principal with a listed operator (jjbp-helper in operators, same PRINCIPAL)
        #     -> independent OPERATOR refused in all 4 setting states.
        shr_drafts = {}
        for idx, st in enumerate(('enabled', 'absent', 'disabled', 'other-program')):
            k = f'iface.r11c1s{idx}.v1'
            shr_drafts[st] = (k, self.success('propose', self.draft(key=k, operation_id=f'r11-c1-shr-{idx}-prop')))
        key_bindp = 'iface.r11c1bp.v1'
        d_bindp = self.success('propose', self.draft(key=key_bindp, operation_id='r11-c1-bp-prop'))
        reg_with_helper = copy.deepcopy(base_reg)
        reg_with_helper['owners'][helper] = PRINCIPAL
        reg_path.write_text(json.dumps(reg_with_helper), encoding='utf-8')
        self.config['operators'] = [OPERATOR, helper]
        self.write_config()
        try:
            for st, (key_shr, d_shr) in shr_drafts.items():
                set_setting(st)
                op_id = f'r11-c1-shr-{st}'
                with self.subTest(case='shared-operator-principal', state=st):
                    with self.assertRaisesRegex(ValueError, 'operator or PM party|same-party'):
                        self._run_interface_apply(OPERATOR, {
                            'schema_version': 1, 'operation': 'accept', 'operation_id': op_id,
                            'key': key_shr, 'revision': 1, 'record_sha256': d_shr['sha256'],
                            'acceptance_state': 'accepted', 'acceptance': acceptance(),
                        })
                    self.assertFalse(receipt_for(op_id).exists())
                    self.assertEqual([], audit_comments(d_shr['native_id']))
                    self.assertEqual([1], revisions(d_shr['native_id']))

            # (2b) Binding principal matches listed operator even if ACTOR was re-adopted elsewhere.
            set_setting('absent')
            moved = copy.deepcopy(reg_with_helper)
            moved['owners'][ACTOR] = 'person:re-adopted-elsewhere'
            reg_path.write_text(json.dumps(moved), encoding='utf-8')
            with self.subTest(case='binding-principal-operator'):
                with self.assertRaisesRegex(ValueError, 'operator or PM party|same-party'):
                    self._run_interface_apply(OPERATOR, {
                        'schema_version': 1, 'operation': 'accept', 'operation_id': 'r11-c1-bindp',
                        'key': key_bindp, 'revision': 1, 'record_sha256': d_bindp['sha256'],
                        'acceptance_state': 'accepted', 'acceptance': acceptance(),
                    })
                self.assertFalse(receipt_for('r11-c1-bindp').exists())
                self.assertEqual([], audit_comments(d_bindp['native_id']))
        finally:
            self.config['operators'] = [OPERATOR]
            self.config[CONFIG] = dict(saved_cfg)
            self.write_config()
            reg_path.write_text(json.dumps(base_reg), encoding='utf-8')

        # (3) Supplied --state shows PM standing in target program (worker credential issued by PM
        #     holding CAP_COORDINATE in PROGRAM) -> refused in both enabled and absent states;
        #     per-target-project [Q4]: PM standing ONLY in AREA (contributor in PROGRAM) is accepted.
        pm_drafts = {}
        for idx, st in enumerate(('enabled', 'absent')):
            k = f'iface.r11c1p{idx}.v1'
            pm_drafts[st] = (k, self.success('propose', self.draft(key=k, operation_id=f'r11-c1-pm-{idx}-prop')))
        key_q4 = 'iface.r11c1q4.v1'
        d_q4 = self.success('propose', self.draft(key=key_q4, operation_id='r11-c1-q4-prop'))
        pm_state = copy.deepcopy(self.state)
        pm_state['credentials']['cred_pm_worker'] = {
            'id': 'cred_pm_worker', 'user_id': PM, 'project_id': PROGRAM, 'actor': ACTOR,
        }
        pm_state_file = self.root / 'pm-state.json'
        pm_state_file.write_text(json.dumps(pm_state), encoding='utf-8')
        try:
            for st, (key_pm, d_pm) in pm_drafts.items():
                set_setting(st)
                op_id = f'r11-c1-pm-{st}'
                with self.subTest(case='pm-standing-via-state', state=st):
                    with self.assertRaisesRegex(ValueError, 'operator or PM party|same-party'):
                        self._run_interface_apply(OPERATOR, {
                            'schema_version': 1, 'operation': 'accept', 'operation_id': op_id,
                            'key': key_pm, 'revision': 1, 'record_sha256': d_pm['sha256'],
                            'acceptance_state': 'accepted', 'acceptance': acceptance(),
                        }, state_file=pm_state_file)
                    self.assertFalse(receipt_for(op_id).exists())
                    self.assertEqual([], audit_comments(d_pm['native_id']))
                    self.assertEqual([1], revisions(d_pm['native_id']))

            # Q4 negative control: issuer is owner in AREA only, contributor in PROGRAM (not superuser) -> accepted.
            set_setting('enabled')
            other_prog_state = copy.deepcopy(pm_state)
            other_prog_state['memberships'][PROGRAM][PM] = 'contributor'
            other_prog_state_file = self.root / 'other-prog-state.json'
            other_prog_state_file.write_text(json.dumps(other_prog_state), encoding='utf-8')
            ok_q4 = self._run_interface_apply(OPERATOR, {
                'schema_version': 1, 'operation': 'accept', 'operation_id': 'r11-c1-q4-ok',
                'key': key_q4, 'revision': 1, 'record_sha256': d_q4['sha256'],
                'acceptance_state': 'accepted', 'acceptance': acceptance(),
            }, state_file=other_prog_state_file)
            self.assertEqual(2, ok_q4['revision'])
        finally:
            self.config[CONFIG] = dict(saved_cfg)
            self.write_config()

        # (4) Q2 R5 fail-closed on malformed supplied authority_state, AND never self-loads http-state.json.
        with self.subTest(case='r5-malformed-supplied-state'):
            key_bad = 'iface.r11c1bad.v1'
            d_bad = self.success('propose', self.draft(key=key_bad, operation_id='r11-c1-bad-prop'))
            row_bad = next(r for r in self.natives[PROGRAM].rows if r['id'] == d_bad['native_id'])
            live_bad = interface_records.KIND.live_row(row_bad, self.config['operators'])[0]
            revs_bad = interface_records.KIND.existing_revisions(live_bad)
            bad_ctx = interface_records.ProgramContext(
                PROGRAM, lambda other: list(self.natives[other].rows),
                operators=self.config['operators'],
                authority_state={'schema_version': 1, 'users': 'not-a-dict'},
                host_operator=OPERATOR,
            )
            with interface_records.context(bad_ctx):
                with self.assertRaisesRegex(ValueError, 'authority state|malformed|refusing'):
                    staging.host_escape_hatch(
                        self.root, self.project_path, self.config['operators'],
                        live_bad, revs_bad, 1, OPERATOR,
                    )
        with self.subTest(case='no-self-load-without-state-flag'):
            key_ns = 'iface.r11c1ns.v1'
            d_ns = self.success('propose', self.draft(key=key_ns, operation_id='r11-c1-ns-prop'))
            # Even if http-state.json on disk contains a PM credential for ACTOR, omitting --state
            # MUST NOT call read_state or self-load http-state.json.
            self.state_file.write_text(json.dumps(pm_state), encoding='utf-8')
            try:
                with patch.object(http_authority, 'read_state',
                                  side_effect=AssertionError('hatch must not self-load http-state.json!')):
                    acc_ns = self._run_interface_apply(OPERATOR, {
                        'schema_version': 1, 'operation': 'accept', 'operation_id': 'r11-c1-ns-ok',
                        'key': key_ns, 'revision': 1, 'record_sha256': d_ns['sha256'],
                        'acceptance_state': 'accepted', 'acceptance': acceptance(),
                    })
                self.assertEqual(2, acc_ns['revision'])
                self.assertTrue(acc_ns['escape_hatch_audit']['verified_staging_provenance'])
            finally:
                self.write_state()

        # (5) Positive direction: bound non-operator, non-PM author accepted in both enabled and absent states.
        for st, expect_verified in (('enabled', True), ('absent', False)):
            with self.subTest(case='non-operator-accepted', state=st):
                set_setting('enabled')
                key_ok = f'iface.r11c1ok{st[:3]}.v1'
                d_ok = self.success('propose', self.draft(key=key_ok, operation_id=f'r11-c1-ok-{st}-prop'))
                set_setting(st)
                acc = self._run_interface_apply(OPERATOR, {
                    'schema_version': 1, 'operation': 'accept', 'operation_id': f'r11-c1-ok-{st}',
                    'key': key_ok, 'revision': 1, 'record_sha256': d_ok['sha256'],
                    'acceptance_state': 'accepted', 'acceptance': acceptance(),
                }, state_file=self.state_file)
                self.assertEqual(2, acc['revision'])
                self.assertEqual(expect_verified, acc['escape_hatch_audit']['verified_staging_provenance'])
                self.assertEqual(1, len(audit_comments(d_ok['native_id'])))
        set_setting('enabled')

    def test_r11_n2a_apply_retry_after_repair_or_reconcile_writes_one_note(self):
        """r10-n2a-apply-retry-duplicate: an exact interface-apply retry after either (1) an
        already-complete repair (staging_audit_repaired_by) or (2) a pending-branch reconcile
        (reconciliation.actor) MUST recognise the recorded author, preserve
        staging_audit_repaired_by on the rewritten receipt, and write ZERO duplicate notes,
        while NEVER widening to 'any configured operator' (R8-S1)."""
        import interface_records
        import keyed_records
        from requirements import content_hash

        audit_prefix = 'JJBP staging escape-hatch acceptance by '
        r1 = 'operator-first'
        r2 = 'operator-second'
        rogue_op = 'rogue-configured-op'
        self.config['operators'] = [OPERATOR, r1, r2, rogue_op]
        self.write_config()
        saved_cfg = dict(self.config[CONFIG])

        def audit_authors(row_id):
            row = next(r for r in self.natives[PROGRAM].rows if r['id'] == row_id)
            return [c.get('author') for c in row.get('comments', [])
                    if isinstance(c, dict) and str(c.get('text', '')).startswith(audit_prefix)]

        # (1) Complete-receipt repair by r1 -> exact retry via admin.py AND in-process apply_host -> 1 note.
        with self.subTest(case='repair-then-exact-retry'):
            key = 'iface.r11n2aa.v1'
            op_id = 'r11-n2a-repair-retry'
            draft = self.success('propose', self.draft(key=key, operation_id=op_id + '-prop'))
            del self.config[CONFIG]
            self.write_config()
            try:
                default_reason = 'operator escape-hatch acceptance of bound JJBP staging draft'
                expected_note = ('%s%s: revision 2 (target %s %s rev 1, bound 1): %s'
                                 % (audit_prefix, OPERATOR, draft['native_id'], key, default_reason))
                # Pre-existing non-operator forged note (R8-S1 check).
                self.natives[PROGRAM].add_comment(draft['native_id'], expected_note, 'pp-worker')
                accept_body = {
                    'schema_version': 1, 'operation': 'accept', 'operation_id': op_id,
                    'key': key, 'revision': 1, 'record_sha256': draft['sha256'],
                    'acceptance_state': 'accepted', 'acceptance': acceptance(),
                }
                with patch.object(interface_records, '_ensure_escape_hatch_audit_comment',
                                  side_effect=RuntimeError('kill after complete receipt')):
                    with self.assertRaisesRegex(RuntimeError, 'kill after complete receipt'):
                        self._run_interface_apply(OPERATOR, accept_body)

                rep = self._run_interface_reconcile(
                    r1, op_id, disposition='complete', issue_id=draft['native_id'], reason='r1 repairs',
                )
                self.assertTrue(rep['reconciled'])
                self.assertEqual(['pp-worker', r1], audit_authors(draft['native_id']))
                rcpt_path = (self.project_path / '.interface-requests'
                             / (content_hash({'operation_id': op_id}) + '.json'))
                self.assertEqual(r1, json.loads(rcpt_path.read_text(encoding='utf-8')).get('staging_audit_repaired_by'))

                # Exact retry over admin.py CLI -> MUST NOT add OPERATOR's note and MUST keep repaired_by!
                retry1 = self._run_interface_apply(OPERATOR, accept_body)
                self.assertEqual(2, retry1['revision'])
                self.assertEqual(['pp-worker', r1], audit_authors(draft['native_id']))
                rcpt_after_retry = json.loads(rcpt_path.read_text(encoding='utf-8'))
                self.assertEqual(r1, rcpt_after_retry.get('staging_audit_repaired_by'))
                keyed_records.validate_receipt(rcpt_after_retry)

                # In-process apply_host retry -> STILL 1 operator note and repaired_by intact!
                from jjbp_interface_drafts import host_escape_hatch
                def read_proj(other):
                    return list(self.natives[other].rows) if other in self.natives else None
                def run_inproc(argv):
                    native = self.natives[PROGRAM]
                    native.actor = OPERATOR
                    return native(argv)
                ctx = interface_records.ProgramContext(
                    PROGRAM, read_proj, operators=self.config['operators'],
                    authority_state={}, host_operator=OPERATOR,
                )
                ctx.host_escape_hatch = lambda row, revs, trev, hop: host_escape_hatch(
                    self.root, self.project_path, ctx.operators, row, revs, trev, hop,
                )
                ctx.prepare(accept_body)
                with interface_records.context(ctx):
                    inproc = interface_records.apply_host(
                        dict(accept_body), OPERATOR, run_inproc, self.project_path,
                        operators=self.config['operators'],
                    )
                self.assertEqual(2, inproc['revision'])
                self.assertEqual(['pp-worker', r1], audit_authors(draft['native_id']))
                self.assertEqual(r1, json.loads(rcpt_path.read_text(encoding='utf-8')).get('staging_audit_repaired_by'))

                # Second reconciler after retries -> already=True, zero notes added.
                rec2 = self._run_interface_reconcile(
                    r2, op_id, disposition='complete', issue_id=draft['native_id'], reason='r2 check',
                )
                self.assertTrue(rec2.get('already'))
                self.assertEqual(['pp-worker', r1], audit_authors(draft['native_id']))
            finally:
                self.config[CONFIG] = dict(saved_cfg)
                self.write_config()

        # (2) Pending-branch reconcile by r1 (reconciliation.actor) -> exact retry #1 + #2 + r2 -> 1 note.
        with self.subTest(case='pending-reconcile-then-exact-retries'):
            key = 'iface.r11n2ab.v1'
            op_id = 'r11-n2a-pending-retry'
            draft = self.success('propose', self.draft(key=key, operation_id=op_id + '-prop'))
            del self.config[CONFIG]
            self.write_config()
            real_atomic = keyed_records.atomic

            def kill_before_complete(path, data, *args, **kwargs):
                if isinstance(data, dict) and data.get('status') == 'complete' and data.get('operation') == 'accept':
                    raise RuntimeError('kill before complete receipt')
                return real_atomic(path, data, *args, **kwargs)

            try:
                accept_body = {
                    'schema_version': 1, 'operation': 'accept', 'operation_id': op_id,
                    'key': key, 'revision': 1, 'record_sha256': draft['sha256'],
                    'acceptance_state': 'accepted', 'acceptance': acceptance(),
                }
                with patch.object(keyed_records, 'atomic', side_effect=kill_before_complete):
                    with self.assertRaisesRegex(RuntimeError, 'kill before complete receipt'):
                        self._run_interface_apply(OPERATOR, accept_body)

                rep = self._run_interface_reconcile(
                    r1, op_id, disposition='complete', issue_id=draft['native_id'], reason='r1 completes pending',
                )
                self.assertTrue(rep['reconciled'])
                self.assertEqual([r1], audit_authors(draft['native_id']))

                # Exact retry #1 -> must recognise reconciliation.actor=r1 and persist staging_audit_repaired_by=r1.
                self._run_interface_apply(OPERATOR, accept_body)
                self.assertEqual([r1], audit_authors(draft['native_id']))
                rcpt_path = (self.project_path / '.interface-requests'
                             / (content_hash({'operation_id': op_id}) + '.json'))
                self.assertEqual(r1, json.loads(rcpt_path.read_text(encoding='utf-8')).get('staging_audit_repaired_by'))

                # Exact retry #2 and r2 reconcile -> STILL only [r1].
                self._run_interface_apply(OPERATOR, accept_body)
                rec2 = self._run_interface_reconcile(
                    r2, op_id, disposition='complete', issue_id=draft['native_id'], reason='r2 check',
                )
                self.assertTrue(rec2.get('already'))
                self.assertEqual([r1], audit_authors(draft['native_id']))
            finally:
                self.config[CONFIG] = dict(saved_cfg)
                self.write_config()

        # (3) R8-S1 guard: an unrecorded configured operator planting the note MUST NOT suppress OPERATOR's note.
        with self.subTest(case='unrecorded-configured-operator-not-counted'):
            key = 'iface.r11n2as1.v1'
            op_id = 'r11-n2a-s1-guard'
            draft = self.success('propose', self.draft(key=key, operation_id=op_id + '-prop'))
            del self.config[CONFIG]
            self.write_config()
            try:
                default_reason = 'operator escape-hatch acceptance of bound JJBP staging draft'
                predicted = ('%s%s: revision 2 (target %s %s rev 1, bound 1): %s'
                             % (audit_prefix, OPERATOR, draft['native_id'], key, default_reason))
                self.natives[PROGRAM].add_comment(draft['native_id'], predicted, rogue_op)
                self._run_interface_apply(OPERATOR, {
                    'schema_version': 1, 'operation': 'accept', 'operation_id': op_id,
                    'key': key, 'revision': 1, 'record_sha256': draft['sha256'],
                    'acceptance_state': 'accepted', 'acceptance': acceptance(),
                })
                self.assertEqual([rogue_op, OPERATOR], audit_authors(draft['native_id']))
            finally:
                self.config[CONFIG] = dict(saved_cfg)
                self.write_config()

    def test_r11_n2b_interrupted_repair_and_reconcile_kill_write_one_note(self):
        """r10-n2b-interrupted-repair (MUST + SHOULD, ANSWERS-670-r11 Q3 Option A):
        - MUST: repair records staging_audit_repaired_by on the receipt BEFORE appending the note.
          If killed right after write #1 (receipt written, no note), a second reconciler R2 updates
          staging_audit_repaired_by to R2 first and appends the single note under R2; if killed
          after write #2 (both receipt and note written), R2 reports already=True with 0 writes.
        - SHOULD (opusrev R10-N2(b)): a pending-branch reconcile killed right after core's
          'complete' write (before the note) can be finished by any configured reconciler (R2 via
          interface-reconcile or record-reconcile, or R1 with a new reason), producing exactly 1 note."""
        import admin
        import contextlib
        import coordination
        import interface_records
        import keyed_records
        from requirements import content_hash

        audit_prefix = 'JJBP staging escape-hatch acceptance by '
        r1 = 'operator-first'
        r2 = 'operator-second'
        self.config['operators'] = [OPERATOR, r1, r2]
        self.write_config()
        saved_cfg = dict(self.config[CONFIG])

        def audit_authors(row_id):
            row = next(r for r in self.natives[PROGRAM].rows if r['id'] == row_id)
            return [c.get('author') for c in row.get('comments', [])
                    if isinstance(c, dict) and str(c.get('text', '')).startswith(audit_prefix)]

        def run_reconcile_killed(actor, op_id, issue_id, kill_after, write_log,
                                 reason='reconcile kill drill', command='interface-reconcile'):
            count = [0]
            real_kr = keyed_records.atomic
            real_co = coordination.atomic

            def tick(label):
                count[0] += 1
                write_log.append(label)
                if kill_after is not None and count[0] == kill_after:
                    raise InterruptedError(f'killed after write {count[0]} ({label})')

            def kr_atomic(path, data, *args, **kwargs):
                res = real_kr(path, data, *args, **kwargs)
                tick('receipt-kr:' + str(data.get('status') if isinstance(data, dict) else '?'))
                return res

            def co_atomic(path, data, *args, **kwargs):
                res = real_co(path, data, *args, **kwargs)
                if Path(path).parent.name == '.interface-requests':
                    tick('receipt-co:repaired_by=' + str(data.get('staging_audit_repaired_by')))
                return res

            def bd_hook(root, project, args):
                native = self.natives[project]
                if args[:1] == ['--actor']:
                    native.actor, args = args[1], args[2:]
                res = native(args)
                if args[:2] == ['comments', 'add']:
                    tick('native:comment')
                return res

            argv = ['admin.py', '--root', str(self.root), command, PROGRAM,
                    '--operation-id', op_id, '--actor', actor,
                    '--disposition', 'complete', '--issue-id', issue_id, '--reason', reason]
            if command == 'record-reconcile':
                argv.extend(['--kind', 'interface'])
            out = io.StringIO()
            with patch.object(sys, 'argv', argv), \
                 patch.object(admin, 'run_bd', side_effect=bd_hook), \
                 patch.object(keyed_records, 'atomic', side_effect=kr_atomic), \
                 patch.object(coordination, 'atomic', side_effect=co_atomic), \
                 contextlib.redirect_stdout(out):
                admin.main()
            return json.loads(out.getvalue())

        # (1) MUST: kill R1 right after write #1 (must be receipt write BEFORE note!), then R2 finishes (Option A).
        with self.subTest(case='must-kill-after-receipt-before-note'):
            key = 'iface.r11n2b1.v1'
            op_id = 'r11-n2b-kill1'
            draft = self.success('propose', self.draft(key=key, operation_id=op_id + '-prop'))
            del self.config[CONFIG]
            self.write_config()
            try:
                accept_body = {
                    'schema_version': 1, 'operation': 'accept', 'operation_id': op_id,
                    'key': key, 'revision': 1, 'record_sha256': draft['sha256'],
                    'acceptance_state': 'accepted', 'acceptance': acceptance(),
                }
                with patch.object(interface_records, '_ensure_escape_hatch_audit_comment',
                                  side_effect=RuntimeError('kill after complete receipt')):
                    with self.assertRaisesRegex(RuntimeError, 'kill after complete receipt'):
                        self._run_interface_apply(OPERATOR, accept_body)

                log_r1 = []
                with self.assertRaises(InterruptedError):
                    run_reconcile_killed(r1, op_id, draft['native_id'], kill_after=1, write_log=log_r1)
                self.assertEqual([f'receipt-co:repaired_by={r1}'], log_r1,
                                 f'R10-N2b: repair author must be recorded on receipt BEFORE appending note; got {log_r1}')
                rcpt_path = (self.project_path / '.interface-requests'
                             / (content_hash({'operation_id': op_id}) + '.json'))
                self.assertEqual(r1, json.loads(rcpt_path.read_text(encoding='utf-8')).get('staging_audit_repaired_by'))
                self.assertEqual([], audit_authors(draft['native_id']))

                # R2 runs under Q3 Option A: records R2 first, then appends single note under R2.
                log_r2 = []
                res_r2 = run_reconcile_killed(r2, op_id, draft['native_id'], kill_after=None, write_log=log_r2)
                self.assertTrue(res_r2['reconciled'])
                self.assertEqual([f'receipt-co:repaired_by={r2}', 'native:comment'], log_r2)
                self.assertEqual([r2], audit_authors(draft['native_id']))
                self.assertEqual(r2, json.loads(rcpt_path.read_text(encoding='utf-8')).get('staging_audit_repaired_by'))

                # Subsequent recoveries by R1, R2, and original OPERATOR write zero additional notes.
                again_r1 = self._run_interface_reconcile(
                    r1, op_id, disposition='complete', issue_id=draft['native_id'], reason='r1 after r2',
                )
                self.assertTrue(again_r1.get('already'))
                self._run_interface_apply(OPERATOR, accept_body)
                self.assertEqual([r2], audit_authors(draft['native_id']))
            finally:
                self.config[CONFIG] = dict(saved_cfg)
                self.write_config()

        # (2) MUST: kill R1 right after write #2 (after both receipt AND note landed), then R2 sees already=True.
        with self.subTest(case='must-kill-after-note'):
            key = 'iface.r11n2b2.v1'
            op_id = 'r11-n2b-kill2'
            draft = self.success('propose', self.draft(key=key, operation_id=op_id + '-prop'))
            del self.config[CONFIG]
            self.write_config()
            try:
                accept_body = {
                    'schema_version': 1, 'operation': 'accept', 'operation_id': op_id,
                    'key': key, 'revision': 1, 'record_sha256': draft['sha256'],
                    'acceptance_state': 'accepted', 'acceptance': acceptance(),
                }
                with patch.object(interface_records, '_ensure_escape_hatch_audit_comment',
                                  side_effect=RuntimeError('kill after complete receipt')):
                    with self.assertRaisesRegex(RuntimeError, 'kill after complete receipt'):
                        self._run_interface_apply(OPERATOR, accept_body)

                log_r1 = []
                with self.assertRaises(InterruptedError):
                    run_reconcile_killed(r1, op_id, draft['native_id'], kill_after=2, write_log=log_r1)
                self.assertEqual([f'receipt-co:repaired_by={r1}', 'native:comment'], log_r1)
                self.assertEqual([r1], audit_authors(draft['native_id']))

                writes_before = len(self.natives[PROGRAM].writes())
                res_r2 = self._run_interface_reconcile(
                    r2, op_id, disposition='complete', issue_id=draft['native_id'], reason='r2 after r1 note',
                )
                self.assertTrue(res_r2.get('already'))
                self.assertFalse(res_r2.get('reconciled'))
                self.assertEqual(writes_before, len(self.natives[PROGRAM].writes()))
                self.assertEqual([r1], audit_authors(draft['native_id']))
            finally:
                self.config[CONFIG] = dict(saved_cfg)
                self.write_config()

        # (3) SHOULD (opusrev R10-N2(b)): pending-branch reconcile killed right after core's 'complete'
        #     write, before note -> R2 (interface-reconcile & record-reconcile) and R1 (new reason)
        #     each finish the note with exactly 1 note and receipt naming the note's author.
        real_atomic = keyed_records.atomic
        for tag, rec_actor, rec_reason, cmd in (
            ('r2', r2, 'other operator finishes', 'interface-reconcile'),
            ('r2rec', r2, 'record-reconcile finishes', 'record-reconcile'),
            ('r1new', r1, 'different reason finishes', 'interface-reconcile'),
        ):
            with self.subTest(case='should-kill-after-core-complete', recovery=tag):
                key = f'iface.r11n2bs{tag}.v1'
                op_id = f'r11-n2b-should-{tag}'
                draft = self.success('propose', self.draft(key=key, operation_id=op_id + '-prop'))
                del self.config[CONFIG]
                self.write_config()
                try:
                    def kill_before_complete(path, data, *args, **kwargs):
                        if isinstance(data, dict) and data.get('status') == 'complete' and data.get('operation') == 'accept':
                            raise RuntimeError('kill before complete receipt')
                        return real_atomic(path, data, *args, **kwargs)

                    accept_body = {
                        'schema_version': 1, 'operation': 'accept', 'operation_id': op_id,
                        'key': key, 'revision': 1, 'record_sha256': draft['sha256'],
                        'acceptance_state': 'accepted', 'acceptance': acceptance(),
                    }
                    with patch.object(keyed_records, 'atomic', side_effect=kill_before_complete):
                        with self.assertRaisesRegex(RuntimeError, 'kill before complete receipt'):
                            self._run_interface_apply(OPERATOR, accept_body)

                    # Kill R1 right after core.reconcile writes status='complete', before the audit note.
                    inner_log = []
                    with self.assertRaises(InterruptedError):
                        run_reconcile_killed(r1, op_id, draft['native_id'], kill_after=1, write_log=inner_log,
                                             reason='first try')
                    self.assertEqual(['receipt-kr:complete'], inner_log)
                    self.assertEqual([], audit_authors(draft['native_id']))

                    # Recovery by rec_actor finishes the note under rec_actor and persists repaired_by=rec_actor.
                    fin_log = []
                    fin = run_reconcile_killed(rec_actor, op_id, draft['native_id'], kill_after=None,
                                               write_log=fin_log, reason=rec_reason, command=cmd)
                    self.assertEqual('complete', fin['status'])
                    self.assertTrue(fin['reconciled'])
                    self.assertEqual([f'receipt-co:repaired_by={rec_actor}', 'native:comment'], fin_log)
                    self.assertEqual([rec_actor], audit_authors(draft['native_id']))
                    rcpt_path = (self.project_path / '.interface-requests'
                                 / (content_hash({'operation_id': op_id}) + '.json'))
                    self.assertEqual(rec_actor, json.loads(rcpt_path.read_text(encoding='utf-8')).get('staging_audit_repaired_by'))

                    # Repeat reconcile by another operator and exact retry by OPERATOR add zero notes.
                    other = r1 if rec_actor == r2 else r2
                    check = self._run_interface_reconcile(
                        other, op_id, disposition='complete', issue_id=draft['native_id'], reason='post check',
                    )
                    self.assertTrue(check.get('already'))
                    self._run_interface_apply(OPERATOR, accept_body)
                    self.assertEqual([rec_actor], audit_authors(draft['native_id']))
                finally:
                    self.config[CONFIG] = dict(saved_cfg)
                    self.write_config()

    def test_r11_n4_kills_q1b_schema_validation_and_n2b_same_reconciler_rerun(self):
        """r10-n4-surviving-mutants: builder pins that kill both r10 survivors from
        opusrev's mutants670r10.py:
        - Q1b (strict reader without validate()): a schema_version=2 registry MUST be refused in
          all 4 setting states (enabled, absent, disabled, other-program) with no receipt and no note.
        - N2b (same-reconciler rerun clause dropped): when R1's note already landed without
          staging_audit_repaired_by on the receipt (legacy/interrupted state), re-running R1 MUST
          persist staging_audit_repaired_by=R1 without adding a second note, so a subsequent R2
          reports already=True and writes nothing."""
        import interface_records
        import sessions
        from requirements import content_hash

        audit_prefix = 'JJBP staging escape-hatch acceptance by '
        r1 = 'operator-first'
        r2 = 'operator-second'
        self.config['operators'] = [OPERATOR, r1, r2]
        self.write_config()
        reg_path = self.project_path / '.sessions.json'
        good_reg = json.loads(reg_path.read_text(encoding='utf-8'))
        saved_cfg = dict(self.config[CONFIG])

        def receipt_for(op_id):
            return self.project_path / '.interface-requests' / (content_hash({'operation_id': op_id}) + '.json')

        def audit_authors(row_id):
            row = next(r for r in self.natives[PROGRAM].rows if r['id'] == row_id)
            return [c.get('author') for c in row.get('comments', [])
                    if isinstance(c, dict) and str(c.get('text', '')).startswith(audit_prefix)]

        # (1) Q1b: schema_version=2 registry refused by read_existing_registry AND hatch in all 4 states.
        key_q1b = 'iface.r11n4q1b.v1'
        d_q1b = self.success('propose', self.draft(key=key_q1b, operation_id='r11-n4-q1b-prop'))
        reg_path.write_text(json.dumps(dict(good_reg, schema_version=2)), encoding='utf-8')
        try:
            with self.assertRaisesRegex(ValueError, 'Invalid session registry'):
                sessions.read_existing_registry(self.project_path)
            for st in ('enabled', 'absent', 'disabled', 'other-program'):
                if st == 'enabled':
                    self.config[CONFIG] = dict(saved_cfg)
                elif st == 'absent':
                    self.config.pop(CONFIG, None)
                elif st == 'disabled':
                    self.config[CONFIG] = dict(saved_cfg, enabled=False)
                else:
                    self.config[CONFIG] = dict(saved_cfg, program='north')
                self.write_config()
                op_id = f'r11-n4-q1b-{st}'
                with self.subTest(case='q1b-schema-v2', state=st):
                    with self.assertRaisesRegex(ValueError, 'registry|missing|unreadable|refus'):
                        self._run_interface_apply(OPERATOR, {
                            'schema_version': 1, 'operation': 'accept', 'operation_id': op_id,
                            'key': key_q1b, 'revision': 1, 'record_sha256': d_q1b['sha256'],
                            'acceptance_state': 'accepted', 'acceptance': acceptance(),
                        })
                    self.assertFalse(receipt_for(op_id).exists())
                    self.assertEqual([], audit_authors(d_q1b['native_id']))
        finally:
            self.config[CONFIG] = dict(saved_cfg)
            self.write_config()
            reg_path.write_text(json.dumps(good_reg), encoding='utf-8')

        # (1b) Pin strict reader directly on absent & unreadable .sessions.json (kills Q1a/Q1d/absent-empty/fallback
        #      mutants even with r10-m1's defense-in-depth `rev_author not in ownership` check present).
        key_q1s = 'iface.r11n4q1s.v1'
        d_q1s = self.success('propose', self.draft(key=key_q1s, operation_id='r11-n4-q1s-prop'))
        try:
            reg_path.unlink()
            with self.assertRaisesRegex(ValueError, 'missing'):
                sessions.read_existing_registry(self.project_path)
            for st in ('enabled', 'absent'):
                if st == 'enabled':
                    self.config[CONFIG] = dict(saved_cfg)
                else:
                    self.config.pop(CONFIG, None)
                self.write_config()
                with self.subTest(case='q1-strict-absent-message', state=st):
                    with self.assertRaisesRegex(ValueError, 'missing or unreadable'):
                        self._run_interface_apply(OPERATOR, {
                            'schema_version': 1, 'operation': 'accept', 'operation_id': f'r11-n4-q1a-{st}',
                            'key': key_q1s, 'revision': 1, 'record_sha256': d_q1s['sha256'],
                            'acceptance_state': 'accepted', 'acceptance': acceptance(),
                        })
            reg_path.write_text('{corrupt', encoding='utf-8')
            self.config[CONFIG] = dict(saved_cfg)
            self.write_config()
            with self.subTest(case='q1-strict-unreadable-message'):
                with self.assertRaisesRegex(ValueError, 'missing or unreadable'):
                    self._run_interface_apply(OPERATOR, {
                        'schema_version': 1, 'operation': 'accept', 'operation_id': 'r11-n4-q1u',
                        'key': key_q1s, 'revision': 1, 'record_sha256': d_q1s['sha256'],
                        'acceptance_state': 'accepted', 'acceptance': acceptance(),
                    })
        finally:
            self.config[CONFIG] = dict(saved_cfg)
            self.write_config()
            reg_path.write_text(json.dumps(good_reg), encoding='utf-8')

        # (2) N2b: R1's note already present on row without staging_audit_repaired_by on receipt ->
        #     R1 re-run persists staging_audit_repaired_by=R1 without duplicating note -> R2 sees already=True.
        with self.subTest(case='n2b-same-reconciler-rerun'):
            key_n2b = 'iface.r11n4n2b.v1'
            op_id = 'r11-n4-n2b'
            draft = self.success('propose', self.draft(key=key_n2b, operation_id=op_id + '-prop'))
            del self.config[CONFIG]
            self.write_config()
            try:
                accept_body = {
                    'schema_version': 1, 'operation': 'accept', 'operation_id': op_id,
                    'key': key_n2b, 'revision': 1, 'record_sha256': draft['sha256'],
                    'acceptance_state': 'accepted', 'acceptance': acceptance(),
                }
                with patch.object(interface_records, '_ensure_escape_hatch_audit_comment',
                                  side_effect=RuntimeError('kill after complete receipt')):
                    with self.assertRaisesRegex(RuntimeError, 'kill after complete receipt'):
                        self._run_interface_apply(OPERATOR, accept_body)

                # Simulate legacy interrupted repair where R1's note landed without persisting repaired_by.
                default_reason = 'operator escape-hatch acceptance of bound JJBP staging draft'
                note = ('%s%s: revision 2 (target %s %s rev 1, bound 1): %s'
                        % (audit_prefix, OPERATOR, draft['native_id'], key_n2b, default_reason))
                self.natives[PROGRAM].add_comment(draft['native_id'], note, r1)
                rcpt_path = receipt_for(op_id)
                self.assertNotIn('staging_audit_repaired_by', json.loads(rcpt_path.read_text(encoding='utf-8')))

                # Re-running R1 persists staging_audit_repaired_by=R1 with zero duplicate notes.
                r1_rerun = self._run_interface_reconcile(
                    r1, op_id, disposition='complete', issue_id=draft['native_id'], reason='r1 rerun',
                )
                self.assertTrue(r1_rerun.get('already'))
                self.assertEqual([r1], audit_authors(draft['native_id']))
                self.assertEqual(r1, json.loads(rcpt_path.read_text(encoding='utf-8')).get('staging_audit_repaired_by'))

                # Subsequent R2 MUST recognise R1 via persisted repaired_by and report already=True.
                r2_res = self._run_interface_reconcile(
                    r2, op_id, disposition='complete', issue_id=draft['native_id'], reason='r2 check',
                )
                self.assertTrue(r2_res.get('already'))
                self.assertFalse(r2_res.get('reconciled'))
                self.assertEqual([r1], audit_authors(draft['native_id']))
            finally:
                self.config[CONFIG] = dict(saved_cfg)
                self.write_config()

    def test_r12_m1_area_registry_operator_refused_and_strict_read(self):
        """r11-m1-area-registry (decision .693 / C1 / FIX-X1 narrow):
        - A session of the coordinator's principal registered in the area project (jjbp) and
          listed as an operator MUST be refused when accepting the coordinator's staged draft,
          and every other listed operator MUST also be refused (both enabled and absent states,
          with no receipt, no note, and no native write).
        - Absent jjbp/.sessions.json is treated as no registrations (positive accept succeeds).
        - Unreadable/malformed/symlinked jjbp/.sessions.json refuses with DraftRefusal (R5)."""
        import uuid
        import interface_records
        from requirements import content_hash

        area_reg = self.root / 'projects' / AREA / '.sessions.json'
        base_area_reg = area_reg.read_text(encoding='utf-8')
        saved_cfg = dict(self.config[CONFIG])

        def receipt_for(op_id):
            return self.project_path / '.interface-requests' / (content_hash({'operation_id': op_id}) + '.json')

        def audit_comments(row_id):
            row = next(r for r in self.natives[PROGRAM].rows if r['id'] == row_id)
            return [c for c in row.get('comments', [])
                    if isinstance(c, dict) and str(c.get('text', '')).startswith('JJBP staging escape-hatch acceptance by ')]

        def revisions(row_id):
            row = next(r for r in self.natives[PROGRAM].rows if r['id'] == row_id)
            live = interface_records.KIND.live_row(row, self.config['operators'])[0]
            return sorted(interface_records.KIND.existing_revisions(live))

        try:
            # (1) P11Area pin: session registered in AREA to PRINCIPAL, listed as operator -> both refused.
            for idx, st in enumerate(('enabled', 'absent')):
                self.config['operators'] = [OPERATOR]
                self.config[CONFIG] = dict(saved_cfg)
                self.write_config()
                k_ses = f'iface.r12m1s{idx}.v1'
                k_ops = f'iface.r12m1o{idx}.v1'
                d_ses = self.success('propose', self.draft(key=k_ses, operation_id=f'r12-m1-s{idx}-prop'))
                d_ops = self.success('propose', self.draft(key=k_ops, operation_id=f'r12-m1-o{idx}-prop'))
                reg_req = {'project': AREA, 'actor': 'anything', 'action': 'session',
                           'args': ['register', '--name', f'area-session-{idx}',
                                    '--request-id', str(uuid.uuid4())]}
                ans = self.endpoint.execute(self.root, reg_req,
                                            key_projects=frozenset({PROGRAM, AREA}),
                                            key_principal=PRINCIPAL)
                self.assertEqual(0, ans['returncode'], ans)
                session_actor = json.loads(ans['stdout'])['session']['actor']
                self.config['operators'] = [OPERATOR, session_actor]
                if st == 'absent':
                    self.config.pop(CONFIG, None)
                self.write_config()

                for label, actor, key, draft, pattern in (
                    ('area-session', session_actor, k_ses, d_ses, 'same-party|own staged|cannot accept'),
                    ('other-operator', OPERATOR, k_ops, d_ops, 'operator or PM party|cannot be accepted'),
                ):
                    op_id = f'r12-m1-{st}-{label}'
                    with self.subTest(case=label, state=st):
                        with self.assertRaisesRegex(ValueError, pattern):
                            self._run_interface_apply(actor, {
                                'schema_version': 1, 'operation': 'accept', 'operation_id': op_id,
                                'key': key, 'revision': 1, 'record_sha256': draft['sha256'],
                                'acceptance_state': 'accepted', 'acceptance': acceptance(),
                            })
                        self.assertFalse(receipt_for(op_id).exists())
                        self.assertEqual([], audit_comments(draft['native_id']))
                        self.assertEqual([1], revisions(draft['native_id']))

            # (2) Absent jjbp/.sessions.json -> treated as no registrations (positive accept succeeds).
            self.config['operators'] = [OPERATOR]
            self.config[CONFIG] = dict(saved_cfg)
            self.write_config()
            area_reg.write_text(base_area_reg, encoding='utf-8')
            k_abs = 'iface.r12m1abs.v1'
            d_abs = self.success('propose', self.draft(key=k_abs, operation_id='r12-m1-abs-prop'))
            area_reg.unlink()
            with self.subTest(case='area-registry-absent-accepted'):
                res = self._run_interface_apply(OPERATOR, {
                    'schema_version': 1, 'operation': 'accept', 'operation_id': 'r12-m1-abs-acc',
                    'key': k_abs, 'revision': 1, 'record_sha256': d_abs['sha256'],
                    'acceptance_state': 'accepted', 'acceptance': acceptance(),
                })
                self.assertEqual(2, res['revision'])
                self.assertEqual(1, len(audit_comments(d_abs['native_id'])))

            # (3) Unreadable/malformed/symlinked jjbp/.sessions.json -> refused (R5, no write).
            copy_file = self.root / 'area-reg-copy.json'
            copy_file.write_text(base_area_reg, encoding='utf-8')
            for fidx, fault in enumerate(('corrupt-json', 'schema-v2', 'symlink')):
                if area_reg.is_symlink() or area_reg.exists():
                    area_reg.unlink()
                area_reg.write_text(base_area_reg, encoding='utf-8')
                k_bad = f'iface.r12m1b{fidx}.v1'
                d_bad = self.success('propose', self.draft(key=k_bad, operation_id=f'r12-m1-bad-{fidx}-prop'))
                with self.subTest(case='area-registry-fault', fault=fault):
                    area_reg.unlink()
                    if fault == 'corrupt-json':
                        area_reg.write_text('{corrupt', encoding='utf-8')
                    elif fault == 'schema-v2':
                        bad = json.loads(base_area_reg)
                        bad['schema_version'] = 2
                        area_reg.write_text(json.dumps(bad), encoding='utf-8')
                    elif fault == 'symlink':
                        area_reg.symlink_to(copy_file)
                    op_id = f'r12-m1-fault-{fault}'
                    with self.assertRaisesRegex(ValueError, 'Session registry|missing or unreadable'):
                        self._run_interface_apply(OPERATOR, {
                            'schema_version': 1, 'operation': 'accept', 'operation_id': op_id,
                            'key': k_bad, 'revision': 1, 'record_sha256': d_bad['sha256'],
                            'acceptance_state': 'accepted', 'acceptance': acceptance(),
                        })
                    self.assertFalse(receipt_for(op_id).exists())
                    self.assertEqual([], audit_comments(d_bad['native_id']))
                    self.assertEqual([1], revisions(d_bad['native_id']))
        finally:
            if area_reg.is_symlink() or area_reg.exists():
                area_reg.unlink()
            area_reg.write_text(base_area_reg, encoding='utf-8')
            self.config['operators'] = [OPERATOR]
            self.config[CONFIG] = dict(saved_cfg)
            self.write_config()

    def test_r12_c1a_malformed_nested_state_refused_and_no_pm_accepted(self):
        """r11-c1a-nested-state (codexrev R11-C1a / opusrev R11-N1 / R5):
        - Malformed nested entries in a supplied --state document (each of opusrev's five
          previously-accepted shapes plus non-string role, non-bool superuser, mismatched user id)
          MUST refuse with DraftRefusal and zero writes.
        - A genuine well-formed no-PM state MUST still be accepted."""
        import interface_records
        from requirements import content_hash

        def receipt_for(op_id):
            return self.project_path / '.interface-requests' / (content_hash({'operation_id': op_id}) + '.json')

        def audit_comments(row_id):
            row = next(r for r in self.natives[PROGRAM].rows if r['id'] == row_id)
            return [c for c in row.get('comments', [])
                    if isinstance(c, dict) and str(c.get('text', '')).startswith('JJBP staging escape-hatch acceptance by ')]

        def revisions(row_id):
            row = next(r for r in self.natives[PROGRAM].rows if r['id'] == row_id)
            live = interface_records.KIND.live_row(row, self.config['operators'])[0]
            return sorted(interface_records.KIND.existing_revisions(live))

        pm_cred = {'id': 'cred_pm_worker', 'user_id': PM, 'project_id': PROGRAM, 'actor': ACTOR}
        malformed_shapes = {
            'memberships-program-list': lambda d: d['memberships'].update({PROGRAM: [PM]}),
            'users-pm-string': lambda d: d['users'].update({PM: 'garbage'}),
            'users-pm-disabled-str': lambda d: d['users'][PM].update(disabled='no'),
            'cred-project-id-list': lambda d: d['credentials']['cred_pm_worker'].update(project_id=[PROGRAM]),
            'cred-entry-string': lambda d: d['credentials'].update(cred_pm_worker='garbage'),
            'membership-role-list': lambda d: d['memberships'][PROGRAM].update({PM: ['owner']}),
            'users-pm-superuser-str': lambda d: d['users'][PM].update(superuser='yes'),
            'users-pm-id-mismatch': lambda d: d['users'][PM].update(id='usr_wrong'),
        }

        for idx, (name, mutate) in enumerate(malformed_shapes.items()):
            key_bad = f'iface.r12c1ab{idx}.v1'
            d_bad = self.success('propose', self.draft(key=key_bad, operation_id=f'r12-c1a-bad-{idx}-prop'))
            doc = copy.deepcopy(self.state)
            doc['credentials']['cred_pm_worker'] = dict(pm_cred)
            mutate(doc)
            sf = self.root / f'state-r12c1a-{name}.json'
            sf.write_text(json.dumps(doc), encoding='utf-8')
            op_id = f'r12-c1a-{name}'
            with self.subTest(shape=name):
                with self.assertRaisesRegex(ValueError, 'authority state|malformed|refusing'):
                    self._run_interface_apply(OPERATOR, {
                        'schema_version': 1, 'operation': 'accept', 'operation_id': op_id,
                        'key': key_bad, 'revision': 1, 'record_sha256': d_bad['sha256'],
                        'acceptance_state': 'accepted', 'acceptance': acceptance(),
                    }, state_file=sf)
                self.assertFalse(receipt_for(op_id).exists())
                self.assertEqual([], audit_comments(d_bad['native_id']))
                self.assertEqual([1], revisions(d_bad['native_id']))

        # Well-formed no-PM states MUST remain accepted.
        for tag, make_doc in (
            ('no-creds', lambda d: d),
            ('contributor-only', lambda d: (
                d['credentials'].update(cred_pm_worker=dict(pm_cred)),
                d['memberships'][PROGRAM].update({PM: 'contributor'}),
                d['users'][PM].update(disabled=False, superuser=False),
            ) and d),
        ):
            with self.subTest(case='valid-no-pm', variant=tag):
                key_ok = f'iface.r12c1a{tag[:4]}.v1'
                d_ok = self.success('propose', self.draft(key=key_ok, operation_id=f'r12-c1a-{tag}-prop'))
                doc = make_doc(copy.deepcopy(self.state))
                sf = self.root / f'state-r12c1a-ok-{tag}.json'
                sf.write_text(json.dumps(doc), encoding='utf-8')
                res = self._run_interface_apply(OPERATOR, {
                    'schema_version': 1, 'operation': 'accept', 'operation_id': f'r12-c1a-ok-{tag}',
                    'key': key_ok, 'revision': 1, 'record_sha256': d_ok['sha256'],
                    'acceptance_state': 'accepted', 'acceptance': acceptance(),
                }, state_file=sf)
                self.assertEqual(2, res['revision'])
                self.assertTrue(res['escape_hatch_audit']['verified_staging_provenance'])
                self.assertEqual(1, len(audit_comments(d_ok['native_id'])))

    def test_r12_c1b_raw_malformed_operators_refused(self):
        """r11-c1b-raw-operators (codexrev R11-C1b / R5):
        - A mixed raw `operators` configuration in deployment.private.json (valid accepting
          operator plus an invalid entry that recovery.configured_operators would silently drop)
          MUST be refused on the hatch path with DraftRefusal and zero writes."""
        import interface_records
        from requirements import content_hash

        def receipt_for(op_id):
            return self.project_path / '.interface-requests' / (content_hash({'operation_id': op_id}) + '.json')

        def audit_comments(row_id):
            row = next(r for r in self.natives[PROGRAM].rows if r['id'] == row_id)
            return [c for c in row.get('comments', [])
                    if isinstance(c, dict) and str(c.get('text', '')).startswith('JJBP staging escape-hatch acceptance by ')]

        def revisions(row_id):
            row = next(r for r in self.natives[PROGRAM].rows if r['id'] == row_id)
            live = interface_records.KIND.live_row(row, [OPERATOR])[0]
            return sorted(interface_records.KIND.existing_revisions(live))

        mixed_cases = (
            ('non-string-int', [OPERATOR, 123]),
            ('empty-string', [OPERATOR, '']),
            ('whitespace-only', [OPERATOR, '   ']),
            ('none-entry', [OPERATOR, None]),
            ('invalid-syntax', [OPERATOR, 'bad!entry']),
            ('comma-in-entry', [OPERATOR, 'ops-other, bad']),
        )
        try:
            for idx, (tag, raw_ops) in enumerate(mixed_cases):
                self.config['operators'] = [OPERATOR]
                self.write_config()
                key = f'iface.r12c1b{idx}.v1'
                draft = self.success('propose', self.draft(key=key, operation_id=f'r12-c1b-{idx}-prop'))
                self.config['operators'] = raw_ops
                self.write_config()
                op_id = f'r12-c1b-{tag}'
                with self.subTest(case=tag):
                    with self.assertRaisesRegex(ValueError, 'Operator allowlist|malformed|refusing'):
                        self._run_interface_apply(OPERATOR, {
                            'schema_version': 1, 'operation': 'accept', 'operation_id': op_id,
                            'key': key, 'revision': 1, 'record_sha256': draft['sha256'],
                            'acceptance_state': 'accepted', 'acceptance': acceptance(),
                        })
                    self.assertFalse(receipt_for(op_id).exists())
                    self.assertEqual([], audit_comments(draft['native_id']))
                    self.assertEqual([1], revisions(draft['native_id']))

            # Valid list with whitespace-padded valid operator still works.
            self.config['operators'] = [OPERATOR]
            self.write_config()
            key_ok = 'iface.r12c1bok.v1'
            draft_ok = self.success('propose', self.draft(key=key_ok, operation_id='r12-c1b-ok-prop'))
            self.config['operators'] = [OPERATOR, ' ' + OPERATOR + '\t']
            self.write_config()
            ok = self._run_interface_apply(OPERATOR, {
                'schema_version': 1, 'operation': 'accept', 'operation_id': 'r12-c1b-valid',
                'key': key_ok, 'revision': 1, 'record_sha256': draft_ok['sha256'],
                'acceptance_state': 'accepted', 'acceptance': acceptance(),
            })
            self.assertEqual(2, ok['revision'])
        finally:
            self.config['operators'] = [OPERATOR]
            self.write_config()

    def test_r12_n1_legacy_repair_requires_no_recorded_repairer(self):
        """r11-n1-legacy-repair (codexrev R11-N1 High):
        - The legacy repair branch applies ONLY when no repairer is recorded on the receipt.
        - Given a receipt naming R1 (in staging_audit_repaired_by OR reconciliation.actor) and a
          pre-existing comment by R2, when R2 reconciles: Option A applies — R2 first re-records
          staging_audit_repaired_by=R2, then writes its own note (never certifying the pre-existing
          comment as its own and never returning already=True)."""
        import coordination
        import interface_records
        import keyed_records
        from requirements import content_hash

        r1, r2, r3 = 'operator-first', 'operator-second', 'operator-third'
        self.config['operators'] = [OPERATOR, r1, r2, r3]
        self.write_config()
        saved_cfg = dict(self.config[CONFIG])
        audit_prefix = 'JJBP staging escape-hatch acceptance by '

        def receipt_for(op_id):
            return self.project_path / '.interface-requests' / (content_hash({'operation_id': op_id}) + '.json')

        def audit_comments(row_id):
            row = next(r for r in self.natives[PROGRAM].rows if r['id'] == row_id)
            return [c for c in row.get('comments', [])
                    if isinstance(c, dict) and str(c.get('text', '')).startswith(audit_prefix)]

        try:
            # (a) Receipt records staging_audit_repaired_by=R1 + pre-existing comment by R2.
            with self.subTest(case='recorded-repaired-by-R1-preexisting-R2-comment'):
                key = 'iface.r12n1a.v1'
                op_id = 'r12-n1-a'
                draft = self.success('propose', self.draft(key=key, operation_id=op_id + '-prop'))
                self.config.pop(CONFIG, None)
                self.write_config()
                accept_body = {
                    'schema_version': 1, 'operation': 'accept', 'operation_id': op_id,
                    'key': key, 'revision': 1, 'record_sha256': draft['sha256'],
                    'acceptance_state': 'accepted', 'acceptance': acceptance(),
                }
                with patch.object(interface_records, '_ensure_escape_hatch_audit_comment',
                                  side_effect=RuntimeError('kill after complete receipt')):
                    with self.assertRaisesRegex(RuntimeError, 'kill after complete receipt'):
                        self._run_interface_apply(OPERATOR, accept_body)
                # R1 records staging_audit_repaired_by=R1 and dies before writing its note.
                with patch.object(interface_records, '_ensure_escape_hatch_audit_comment',
                                  side_effect=RuntimeError('kill after R1 record')):
                    with self.assertRaisesRegex(RuntimeError, 'kill after R1 record'):
                        self._run_interface_reconcile(
                            r1, op_id, disposition='complete', issue_id=draft['native_id'], reason='r1 start',
                        )
                rcpt_path = receipt_for(op_id)
                self.assertEqual(r1, json.loads(rcpt_path.read_text(encoding='utf-8')).get('staging_audit_repaired_by'))
                self.assertEqual([], audit_comments(draft['native_id']))

                # Plant a pre-existing comment by R2 with the exact audit text.
                rcpt = json.loads(rcpt_path.read_text(encoding='utf-8'))
                note = interface_records._escape_hatch_audit_note(rcpt['staging_escape_audit'])
                self.natives[PROGRAM].add_comment(draft['native_id'], note, r2)
                self.assertEqual(1, len(audit_comments(draft['native_id'])))

                # R2 reconciles: MUST NOT adopt the pre-existing comment or return already=True;
                # MUST follow Option A (re-record repaired_by=R2 first, then write its own note).
                order = []
                real_atomic = coordination.atomic
                real_native = self.natives[PROGRAM]

                def tracked_atomic(path, data, *a, **kw):
                    res = real_atomic(path, data, *a, **kw)
                    if Path(path) == rcpt_path:
                        order.append(('receipt', data.get('staging_audit_repaired_by')))
                    return res

                class _TrackedNative:
                    def __getattr__(self, name):
                        return getattr(real_native, name)
                    def __setattr__(self, name, value):
                        setattr(real_native, name, value)
                    def __call__(self, args):
                        res = real_native(args)
                        if args[:2] == ['comments', 'add'] and len(args) > 3 and args[3].startswith(audit_prefix):
                            order.append(('note', real_native.actor))
                        return res

                self.natives[PROGRAM] = _TrackedNative()
                try:
                    with patch.object(coordination, 'atomic', side_effect=tracked_atomic):
                        r2_res = self._run_interface_reconcile(
                            r2, op_id, disposition='complete', issue_id=draft['native_id'], reason='r2 takeover',
                        )
                finally:
                    self.natives[PROGRAM] = real_native
                self.assertTrue(r2_res.get('reconciled'))
                self.assertFalse(r2_res.get('already'))
                self.assertEqual([('receipt', r2), ('note', r2)], order)
                self.assertEqual(r2, json.loads(rcpt_path.read_text(encoding='utf-8')).get('staging_audit_repaired_by'))
                self.assertEqual(2, len(audit_comments(draft['native_id'])))

                # Follow-up by R3 sees R2's recorded note -> already=True, no extra note.
                r3_res = self._run_interface_reconcile(
                    r3, op_id, disposition='complete', issue_id=draft['native_id'], reason='r3 check',
                )
                self.assertTrue(r3_res.get('already'))
                self.assertFalse(r3_res.get('reconciled'))
                self.assertEqual(2, len(audit_comments(draft['native_id'])))

            # (b) Receipt records reconciliation.actor=R1 (no repaired_by yet) + pre-existing comment by R2.
            with self.subTest(case='recorded-reconciliation-actor-R1-preexisting-R2-comment'):
                self.config[CONFIG] = dict(saved_cfg)
                self.write_config()
                key = 'iface.r12n1b.v1'
                op_id = 'r12-n1-b'
                draft = self.success('propose', self.draft(key=key, operation_id=op_id + '-prop'))
                self.config.pop(CONFIG, None)
                self.write_config()
                accept_body = {
                    'schema_version': 1, 'operation': 'accept', 'operation_id': op_id,
                    'key': key, 'revision': 1, 'record_sha256': draft['sha256'],
                    'acceptance_state': 'accepted', 'acceptance': acceptance(),
                }
                # Kill apply right after accepted revision lands (before complete receipt).
                real_kr_atomic = keyed_records.atomic
                def kill_on_complete(path, data, *a, **kw):
                    if isinstance(data, dict) and data.get('status') == 'complete':
                        raise RuntimeError('kill before complete receipt')
                    return real_kr_atomic(path, data, *a, **kw)
                with patch.object(keyed_records, 'atomic', side_effect=kill_on_complete):
                    with self.assertRaisesRegex(RuntimeError, 'kill before complete receipt'):
                        self._run_interface_apply(OPERATOR, accept_body)
                # R1 runs reconcile and dies right after core.reconcile writes complete (reconciliation.actor=R1).
                with patch.object(interface_records, '_ensure_escape_hatch_audit_comment',
                                  side_effect=RuntimeError('kill after core reconcile')):
                    with self.assertRaisesRegex(RuntimeError, 'kill after core reconcile'):
                        self._run_interface_reconcile(
                            r1, op_id, disposition='complete', issue_id=draft['native_id'], reason='r1 complete',
                        )
                rcpt_path = receipt_for(op_id)
                rcpt = json.loads(rcpt_path.read_text(encoding='utf-8'))
                self.assertEqual(r1, (rcpt.get('reconciliation') or {}).get('actor'))
                self.assertNotIn('staging_audit_repaired_by', rcpt)

                # Plant pre-existing comment by R2.
                note = interface_records._escape_hatch_audit_note(rcpt['staging_escape_audit'])
                self.natives[PROGRAM].add_comment(draft['native_id'], note, r2)

                # R2 reconciles -> Option A applies: records repaired_by=R2 first, then writes its own note.
                r2_res = self._run_interface_reconcile(
                    r2, op_id, disposition='complete', issue_id=draft['native_id'], reason='r2 takeover',
                )
                self.assertTrue(r2_res.get('reconciled'))
                self.assertFalse(r2_res.get('already'))
                self.assertEqual(r2, json.loads(rcpt_path.read_text(encoding='utf-8')).get('staging_audit_repaired_by'))
                self.assertEqual(2, len(audit_comments(draft['native_id'])))
        finally:
            self.config['operators'] = [OPERATOR]
            self.config[CONFIG] = dict(saved_cfg)
            self.write_config()

    def test_r12_n3_retry_with_other_or_omitted_reason_writes_one_note(self):
        """r11-n3-reason-retry (codexrev R11-N3 / opusrev R11-N2):
        - On a retry whose receipt already carries staging_escape_audit, apply_native uses the
          stored audit so retrying with a different or omitted --reason writes at most ONE audit
          note total and answers consistently with the receipt (matching P11Rec)."""
        import interface_records
        from requirements import content_hash

        r1 = 'operator-first'
        self.config['operators'] = [OPERATOR, r1]
        self.write_config()
        saved_cfg = dict(self.config[CONFIG])
        audit_prefix = 'JJBP staging escape-hatch acceptance by '

        def receipt_for(op_id):
            return self.project_path / '.interface-requests' / (content_hash({'operation_id': op_id}) + '.json')

        def audit_comments(row_id):
            row = next(r for r in self.natives[PROGRAM].rows if r['id'] == row_id)
            return [c for c in row.get('comments', [])
                    if isinstance(c, dict) and str(c.get('text', '')).startswith(audit_prefix)]

        try:
            # (a) Complete accept with reason A, then retry with reason B, then retry with no reason -> 1 note.
            with self.subTest(case='complete-then-other-and-omitted-reason'):
                key_a = 'iface.r12n3a.v1'
                op_a = 'r12-n3-a'
                d_a = self.success('propose', self.draft(key=key_a, operation_id=op_a + '-prop'))
                body_a = {
                    'schema_version': 1, 'operation': 'accept', 'operation_id': op_a,
                    'key': key_a, 'revision': 1, 'record_sha256': d_a['sha256'],
                    'acceptance_state': 'accepted', 'acceptance': acceptance(),
                }
                res_a = self._run_interface_apply(OPERATOR, body_a, reason='reason A')
                res_b = self._run_interface_apply(OPERATOR, body_a, reason='reason B')
                res_none = self._run_interface_apply(OPERATOR, body_a)
                notes_a = audit_comments(d_a['native_id'])
                self.assertEqual(1, len(notes_a), notes_a)
                self.assertEqual(OPERATOR, notes_a[0]['author'])
                self.assertIn('reason A', notes_a[0]['text'])
                self.assertEqual('reason A', res_a['escape_hatch_audit']['reason'])
                self.assertEqual('reason A', res_b['escape_hatch_audit']['reason'])
                self.assertEqual('reason A', res_none['escape_hatch_audit']['reason'])
                self.assertEqual('reason A',
                                 json.loads(receipt_for(op_a).read_text(encoding='utf-8'))['staging_escape_audit']['reason'])

            # (b) Accept with reason A killed after complete receipt, retry with reason B, then R1, then retry A -> 1 note.
            with self.subTest(case='killed-after-complete-then-other-reason-then-reconcile'):
                key_b = 'iface.r12n3b.v1'
                op_b = 'r12-n3-b'
                d_b = self.success('propose', self.draft(key=key_b, operation_id=op_b + '-prop'))
                self.config.pop(CONFIG, None)
                self.write_config()
                body_b = {
                    'schema_version': 1, 'operation': 'accept', 'operation_id': op_b,
                    'key': key_b, 'revision': 1, 'record_sha256': d_b['sha256'],
                    'acceptance_state': 'accepted', 'acceptance': acceptance(),
                }
                with patch.object(interface_records, '_ensure_escape_hatch_audit_comment',
                                  side_effect=RuntimeError('kill after complete receipt')):
                    with self.assertRaisesRegex(RuntimeError, 'kill after complete receipt'):
                        self._run_interface_apply(OPERATOR, body_b, reason='reason A')
                self.assertEqual([], audit_comments(d_b['native_id']))

                retry_b = self._run_interface_apply(OPERATOR, body_b, reason='reason B')
                self.assertEqual('reason A', retry_b['escape_hatch_audit']['reason'])
                r1_res = self._run_interface_reconcile(
                    r1, op_b, disposition='complete', issue_id=d_b['native_id'], reason='reconcile check',
                )
                self.assertTrue(r1_res.get('already'))
                retry_a = self._run_interface_apply(OPERATOR, body_b, reason='reason A')
                self.assertEqual('reason A', retry_a['escape_hatch_audit']['reason'])
                notes_b = audit_comments(d_b['native_id'])
                self.assertEqual(1, len(notes_b), notes_b)
                self.assertEqual(OPERATOR, notes_b[0]['author'])
                self.assertIn('reason A', notes_b[0]['text'])
        finally:
            self.config['operators'] = [OPERATOR]
            self.config[CONFIG] = dict(saved_cfg)
            self.write_config()

    def test_r12_c1l_readopted_shared_kills_listed_operator_clause(self):
        """r11-c1l-pin (opusrev R11-N3):
        - Coordinator is re-adopted to a new principal held by a listed operator (R1), while no
          listed operator holds the binding's original PRINCIPAL. Only the listed_operator_actor
          clause of C1 refuses OPERATOR, killing the C1L-drop-listed-operator-actor mutant.
        - Also pins the R11-O2 exact docstring sentence on host_escape_hatch."""
        import interface_records
        import jjbp_interface_drafts as staging
        from requirements import content_hash

        r1 = 'operator-first'
        reg_path = self.project_path / '.sessions.json'
        base_reg = json.loads(reg_path.read_text(encoding='utf-8'))
        saved_cfg = dict(self.config[CONFIG])

        def receipt_for(op_id):
            return self.project_path / '.interface-requests' / (content_hash({'operation_id': op_id}) + '.json')

        def audit_comments(row_id):
            row = next(r for r in self.natives[PROGRAM].rows if r['id'] == row_id)
            return [c for c in row.get('comments', [])
                    if isinstance(c, dict) and str(c.get('text', '')).startswith('JJBP staging escape-hatch acceptance by ')]

        def revisions(row_id):
            row = next(r for r in self.natives[PROGRAM].rows if r['id'] == row_id)
            live = interface_records.KIND.live_row(row, self.config['operators'])[0]
            return sorted(interface_records.KIND.existing_revisions(live))

        try:
            for idx, st in enumerate(('enabled', 'absent')):
                self.config['operators'] = [OPERATOR]
                self.config[CONFIG] = dict(saved_cfg)
                self.write_config()
                reg_path.write_text(json.dumps(base_reg), encoding='utf-8')
                key = f'iface.r12c1l{idx}.v1'
                draft = self.success('propose', self.draft(key=key, operation_id=f'r12-c1l-{idx}-prop'))

                # Re-adopt ACTOR to person:q-other and bind R1 to person:q-other (neither holds PRINCIPAL).
                readopted = copy.deepcopy(base_reg)
                readopted['owners'][ACTOR] = 'person:q-other'
                readopted['owners'][r1] = 'person:q-other'
                reg_path.write_text(json.dumps(readopted), encoding='utf-8')
                self.config['operators'] = [OPERATOR, r1]
                if st == 'absent':
                    self.config.pop(CONFIG, None)
                self.write_config()

                for actor, pattern in (
                    (OPERATOR, 'operator or PM party|cannot be accepted'),
                    (r1, 'same-party|own staged|cannot accept'),
                ):
                    op_id = f'r12-c1l-{st}-{actor}'
                    with self.subTest(state=st, actor=actor):
                        with self.assertRaisesRegex(ValueError, pattern):
                            self._run_interface_apply(actor, {
                                'schema_version': 1, 'operation': 'accept', 'operation_id': op_id,
                                'key': key, 'revision': 1, 'record_sha256': draft['sha256'],
                                'acceptance_state': 'accepted', 'acceptance': acceptance(),
                            })
                        self.assertFalse(receipt_for(op_id).exists())
                        self.assertEqual([], audit_comments(draft['native_id']))
                        self.assertEqual([1], revisions(draft['native_id']))
        finally:
            self.config['operators'] = [OPERATOR]
            self.config[CONFIG] = dict(saved_cfg)
            self.write_config()
            reg_path.write_text(json.dumps(base_reg), encoding='utf-8')

        # R11-O2 exact wording pin on host_escape_hatch docstring.
        expected_o2 = (
            'the party derivation opens neither file; the pre-existing staging-provenance check '
            'reads deployment.private.json via current_setting, unchanged'
        )
        self.assertIn(expected_o2, staging.host_escape_hatch.__doc__ or '')

    def test_r13_cbb_c1a_membership_role_vocabulary(self):
        """r12-cbb-c1a-role-vocabulary (codexbb R12-C1A):
        - _valid_authority_state MUST validate target-program membership roles against the
          service's ROLES vocabulary (http_authority.ROLES) and refuse unrecognized roles
          with DraftRefusal and zero writes."""
        import http_authority
        import interface_records
        import jjbp_interface_drafts as staging
        from requirements import content_hash

        def receipt_for(op_id):
            return self.project_path / '.interface-requests' / (content_hash({'operation_id': op_id}) + '.json')

        def audit_comments(row_id):
            row = next(r for r in self.natives[PROGRAM].rows if r['id'] == row_id)
            return [c for c in row.get('comments', [])
                    if isinstance(c, dict) and str(c.get('text', '')).startswith('JJBP staging escape-hatch acceptance by ')]

        def revisions(row_id):
            row = next(r for r in self.natives[PROGRAM].rows if r['id'] == row_id)
            live = interface_records.KIND.live_row(row, self.config['operators'])[0]
            return sorted(interface_records.KIND.existing_revisions(live))

        pm_cred = {'id': 'cred_pm_worker', 'user_id': PM, 'project_id': PROGRAM, 'actor': ACTOR}
        for idx, bad_role in enumerate(('maintainer', 'Owner', 'admin', 'pm', '')):
            with self.subTest(bad_role=bad_role):
                doc = copy.deepcopy(self.state)
                doc['credentials']['cred_pm_worker'] = dict(pm_cred)
                doc['memberships'][PROGRAM][PM] = bad_role
                self.assertFalse(staging._valid_authority_state(doc, PROGRAM))

                key = f'iface.r13c1a{idx}.v1'
                op_id = f'r13-c1a-role-{idx}'
                draft = self.success('propose', self.draft(key=key, operation_id=op_id + '-prop'))
                sf = self.root / f'state-r13c1a-{idx}.json'
                sf.write_text(json.dumps(doc), encoding='utf-8')
                with self.assertRaisesRegex(ValueError, 'authority state|malformed|refusing'):
                    self._run_interface_apply(OPERATOR, {
                        'schema_version': 1, 'operation': 'accept', 'operation_id': op_id,
                        'key': key, 'revision': 1, 'record_sha256': draft['sha256'],
                        'acceptance_state': 'accepted', 'acceptance': acceptance(),
                    }, state_file=sf)
                self.assertFalse(receipt_for(op_id).exists())
                self.assertEqual([], audit_comments(draft['native_id']))
                self.assertEqual([1], revisions(draft['native_id']))

        # Positive control: every role in http_authority.ROLES is accepted by _valid_authority_state,
        # and a recognized non-PM role ('viewer') still accepts through the hatch.
        for role in http_authority.ROLES:
            with self.subTest(valid_role=role):
                doc = copy.deepcopy(self.state)
                doc['memberships'][PROGRAM][PM] = role
                self.assertTrue(staging._valid_authority_state(doc, PROGRAM))

        key_ok = 'iface.r13c1aok.v1'
        draft_ok = self.success('propose', self.draft(key=key_ok, operation_id='r13-c1a-ok-prop'))
        doc_ok = copy.deepcopy(self.state)
        doc_ok['credentials']['cred_pm_worker'] = dict(pm_cred)
        doc_ok['memberships'][PROGRAM][PM] = 'viewer'
        doc_ok['users'][PM].update(disabled=False, superuser=False)
        sf_ok = self.root / 'state-r13c1a-ok.json'
        sf_ok.write_text(json.dumps(doc_ok), encoding='utf-8')
        res_ok = self._run_interface_apply(OPERATOR, {
            'schema_version': 1, 'operation': 'accept', 'operation_id': 'r13-c1a-ok-acc',
            'key': key_ok, 'revision': 1, 'record_sha256': draft_ok['sha256'],
            'acceptance_state': 'accepted', 'acceptance': acceptance(),
        }, state_file=sf_ok)
        self.assertEqual(2, res_ok['revision'])
        self.assertEqual(1, len(audit_comments(draft_ok['native_id'])))

    def test_r13_cbb_n1_takeover_cut_old_shape_and_uninterrupted_bytes(self):
        """r12-cbb-n1-takeover-cut (codexbb R12-N1 / PM decision-670-r12-n1):
        - Pin (i): R12-N1 cut after takeover records R2 (before R2's dispatch) with a pre-existing
          comment by R2: next run (R3, R2 retry, or OPERATOR apply retry) MUST NOT certify the
          pre-existing comment and MUST dispatch a new note.
        - Pin (ii): Old-shape receipt with staging_audit_repaired_by but WITHOUT the excluded-ids
          field MUST fail closed (certify nothing predating the receipt, dispatch a new note).
        - Pin (iii): Uninterrupted takeover writes the single excluded-ids field in the SAME write
          that records R2; receipt bytes are unchanged apart from the new field."""
        import coordination
        import interface_records
        from requirements import content_hash

        r1, r2, r3 = 'operator-first', 'operator-second', 'operator-third'
        self.config['operators'] = [OPERATOR, r1, r2, r3]
        self.write_config()
        saved_cfg = dict(self.config[CONFIG])
        audit_prefix = 'JJBP staging escape-hatch acceptance by '

        def receipt_for(op_id):
            return self.project_path / '.interface-requests' / (content_hash({'operation_id': op_id}) + '.json')

        def audit_comments(row_id):
            row = next(r for r in self.natives[PROGRAM].rows if r['id'] == row_id)
            return [c for c in row.get('comments', [])
                    if isinstance(c, dict) and str(c.get('text', '')).startswith(audit_prefix)]

        def setup_r1_cut_with_preexisting_r2(key, op_id):
            self.config[CONFIG] = dict(saved_cfg)
            self.write_config()
            draft = self.success('propose', self.draft(key=key, operation_id=op_id + '-prop'))
            self.config.pop(CONFIG, None)
            self.write_config()
            accept_body = {
                'schema_version': 1, 'operation': 'accept', 'operation_id': op_id,
                'key': key, 'revision': 1, 'record_sha256': draft['sha256'],
                'acceptance_state': 'accepted', 'acceptance': acceptance(),
            }
            with patch.object(interface_records, '_ensure_escape_hatch_audit_comment',
                              side_effect=RuntimeError('kill after complete receipt')):
                with self.assertRaisesRegex(RuntimeError, 'kill after complete receipt'):
                    self._run_interface_apply(OPERATOR, accept_body)
            with patch.object(interface_records, '_ensure_escape_hatch_audit_comment',
                              side_effect=RuntimeError('kill after R1 record')):
                with self.assertRaisesRegex(RuntimeError, 'kill after R1 record'):
                    self._run_interface_reconcile(
                        r1, op_id, disposition='complete', issue_id=draft['native_id'], reason='r1 start',
                    )
            rcpt_path = receipt_for(op_id)
            rcpt = json.loads(rcpt_path.read_text(encoding='utf-8'))
            note = interface_records._escape_hatch_audit_note(rcpt['staging_escape_audit'])
            pre = self.natives[PROGRAM].add_comment(draft['native_id'], note, r2)
            return draft, accept_body, rcpt_path, pre

        try:
            # Pin (i): R12-N1 cut — R2 writes takeover receipt, killed immediately BEFORE dispatch.
            for sub, follower in (('r3-reconcile', r3), ('r2-self-retry', r2), ('operator-apply-retry', OPERATOR)):
                with self.subTest(pin='i-takeover-cut', follower=sub):
                    key = f'iface.r13n1i{sub[:2]}.v1'
                    op_id = f'r13-n1-i-{sub}'
                    draft, accept_body, rcpt_path, pre = setup_r1_cut_with_preexisting_r2(key, op_id)

                    with patch.object(interface_records, '_ensure_escape_hatch_audit_comment',
                                      side_effect=RuntimeError('cut after R2 takeover record')):
                        with self.assertRaisesRegex(RuntimeError, 'cut after R2 takeover record'):
                            self._run_interface_reconcile(
                                r2, op_id, disposition='complete', issue_id=draft['native_id'], reason='r2 cut',
                            )
                    cut_rcpt = json.loads(rcpt_path.read_text(encoding='utf-8'))
                    self.assertEqual(r2, cut_rcpt.get('staging_audit_repaired_by'))
                    self.assertEqual(1, len(audit_comments(draft['native_id'])))

                    if follower == OPERATOR:
                        self._run_interface_apply(OPERATOR, accept_body)
                        notes = audit_comments(draft['native_id'])
                        self.assertEqual([r2, OPERATOR], [c['author'] for c in notes])
                    else:
                        res = self._run_interface_reconcile(
                            follower, op_id, disposition='complete', issue_id=draft['native_id'],
                            reason=f'{sub} finishes',
                        )
                        self.assertTrue(res.get('reconciled'), res)
                        self.assertFalse(res.get('already'), res)
                        notes = audit_comments(draft['native_id'])
                        self.assertEqual([r2, follower], [c['author'] for c in notes])
                        after_rcpt = json.loads(rcpt_path.read_text(encoding='utf-8'))
                        self.assertEqual(follower, after_rcpt.get('staging_audit_repaired_by'))
                        self.assertIn(pre['id'], after_rcpt.get('staging_audit_excluded_comment_ids', []))
                        # Subsequent reconcile certifies the newly dispatched note with zero new writes.
                        checker = r1 if follower != r1 else r3
                        chk = self._run_interface_reconcile(
                            checker, op_id, disposition='complete', issue_id=draft['native_id'], reason='post check',
                        )
                        self.assertTrue(chk.get('already'))
                        self.assertFalse(chk.get('reconciled'))
                        self.assertEqual(2, len(audit_comments(draft['native_id'])))
                    self.assertIn(pre['id'], cut_rcpt.get('staging_audit_excluded_comment_ids', []))

            # Pin (ii): Old-shape receipt (has staging_audit_repaired_by=R2, NO excluded-ids field) fails closed.
            for sub, follower in (('r3-reconcile', r3), ('r2-self-retry', r2), ('operator-apply-retry', OPERATOR)):
                with self.subTest(pin='ii-old-shape-receipt', follower=sub):
                    key = f'iface.r13n1o{sub[:2]}.v1'
                    op_id = f'r13-n1-ii-{sub}'
                    draft, accept_body, rcpt_path, pre = setup_r1_cut_with_preexisting_r2(key, op_id)
                    old_rcpt = json.loads(rcpt_path.read_text(encoding='utf-8'))
                    old_rcpt['staging_audit_repaired_by'] = r2
                    old_rcpt.pop('staging_audit_excluded_comment_ids', None)
                    rcpt_path.write_text(json.dumps(old_rcpt, ensure_ascii=False, sort_keys=True), encoding='utf-8')
                    self.assertEqual(1, len(audit_comments(draft['native_id'])))

                    if follower == OPERATOR:
                        self._run_interface_apply(OPERATOR, accept_body)
                        notes = audit_comments(draft['native_id'])
                        self.assertEqual([r2, OPERATOR], [c['author'] for c in notes])
                    else:
                        res = self._run_interface_reconcile(
                            follower, op_id, disposition='complete', issue_id=draft['native_id'],
                            reason=f'old-shape {sub}',
                        )
                        self.assertTrue(res.get('reconciled'), res)
                        self.assertFalse(res.get('already'), res)
                        notes = audit_comments(draft['native_id'])
                        self.assertEqual([r2, follower], [c['author'] for c in notes])
                        upgraded = json.loads(rcpt_path.read_text(encoding='utf-8'))
                        self.assertEqual(follower, upgraded.get('staging_audit_repaired_by'))
                        self.assertEqual([pre['id']], upgraded.get('staging_audit_excluded_comment_ids'))
                        # Follow-up sees the newly dispatched note (not excluded) -> already=True.
                        checker = r1 if follower != r1 else r3
                        chk = self._run_interface_reconcile(
                            checker, op_id, disposition='complete', issue_id=draft['native_id'], reason='post check',
                        )
                        self.assertTrue(chk.get('already'))
                        self.assertFalse(chk.get('reconciled'))
                        self.assertEqual(2, len(audit_comments(draft['native_id'])))

            # Pin (iii): Uninterrupted takeover — same single write, bytes unchanged apart from the new field.
            # (r13-opus-n2-test-facts: construct the exact r12 takeover receipt schema explicitly rather
            # than copying unknown fields from r13's prior receipt.)
            with self.subTest(pin='iii-uninterrupted-takeover-bytes'):
                key = 'iface.r13n1iii.v1'
                op_id = 'r13-n1-iii'
                draft, _accept_body, rcpt_path, pre = setup_r1_cut_with_preexisting_r2(key, op_id)
                prior_doc = json.loads(rcpt_path.read_text(encoding='utf-8'))
                row = next(r for r in self.natives[PROGRAM].rows if r['id'] == draft['native_id'])
                live = interface_records.KIND.live_row(row, self.config['operators'])[0]
                rev2 = interface_records.KIND.existing_revisions(live)[2]
                expected_r12_doc = {
                    'acceptance': dict(acceptance(), record_sha256=rev2['sha256']),
                    'acceptance_record': True,
                    'actor': OPERATOR,
                    'id': draft['native_id'],
                    'operation': 'accept',
                    'revision': 2,
                    'sha256': prior_doc['sha256'],
                    'staging_accept_route': 'operator',
                    'staging_audit_repaired_by': r2,
                    'staging_escape_audit': {
                        'at': prior_doc['staging_escape_audit']['at'],
                        'bound_revisions': [1],
                        'key': key,
                        'operator': OPERATOR,
                        'program': PROGRAM,
                        'reason': 'operator escape-hatch acceptance of bound JJBP staging draft',
                        'revision': 2,
                        'target': draft['native_id'],
                        'target_revision': 1,
                        'verified_staging_provenance': False,
                    },
                    'status': 'complete',
                }
                expected_r12_bytes = json.dumps(expected_r12_doc, ensure_ascii=False, sort_keys=True).encode('utf-8')
                expected_r13_bytes = json.dumps(
                    dict(expected_r12_doc, staging_audit_excluded_comment_ids=[pre['id']]),
                    ensure_ascii=False, sort_keys=True,
                ).encode('utf-8')

                order = []
                real_atomic = coordination.atomic
                real_native = self.natives[PROGRAM]

                def tracked_atomic(path, data, *a, **kw):
                    res = real_atomic(path, data, *a, **kw)
                    if Path(path) == rcpt_path:
                        order.append(('receipt', data.get('staging_audit_repaired_by')))
                    return res

                class _TrackedNative:
                    def __getattr__(self, name):
                        return getattr(real_native, name)
                    def __setattr__(self, name, value):
                        setattr(real_native, name, value)
                    def __call__(self, args):
                        res = real_native(args)
                        if args[:2] == ['comments', 'add'] and len(args) > 3 and args[3].startswith(audit_prefix):
                            order.append(('note', real_native.actor))
                        return res

                self.natives[PROGRAM] = _TrackedNative()
                try:
                    with patch.object(coordination, 'atomic', side_effect=tracked_atomic):
                        res = self._run_interface_reconcile(
                            r2, op_id, disposition='complete', issue_id=draft['native_id'], reason='r2 clean',
                        )
                finally:
                    self.natives[PROGRAM] = real_native

                self.assertTrue(res.get('reconciled'))
                self.assertFalse(res.get('already'))
                self.assertEqual([('receipt', r2), ('note', r2)], order)
                actual_bytes = rcpt_path.read_bytes()
                actual_doc = json.loads(actual_bytes.decode('utf-8'))
                self.assertEqual([pre['id']], actual_doc.get('staging_audit_excluded_comment_ids'))
                self.assertEqual(expected_r13_bytes, actual_bytes)
                stripped = {k: v for k, v in actual_doc.items() if k != 'staging_audit_excluded_comment_ids'}
                self.assertEqual(expected_r12_bytes,
                                 json.dumps(stripped, ensure_ascii=False, sort_keys=True).encode('utf-8'))
                self.assertEqual(2, len(audit_comments(draft['native_id'])))

                # Follow-up by R3 sees R2's newly dispatched note -> already=True, zero writes.
                chk = self._run_interface_reconcile(
                    r3, op_id, disposition='complete', issue_id=draft['native_id'], reason='r3 check',
                )
                self.assertTrue(chk.get('already'))
                self.assertFalse(chk.get('reconciled'))
                self.assertEqual(2, len(audit_comments(draft['native_id'])))
        finally:
            self.config['operators'] = [OPERATOR]
            self.config[CONFIG] = dict(saved_cfg)
            self.write_config()

    def test_r13_cbb_n3_o1_transient_journal_error_raises_before_write(self):
        """r12-cbb-n3-o1-absent-vs-error (codexbb R12-N3-O1):
        - A transient EIO at the journal (or receipt) lookup in apply_native MUST propagate
          before any write rather than being treated as absent and bypassing stored-audit reuse.
        - After the fault clears, retrying with a different reason leaves ONE note and the
          original receipt bytes intact."""
        import errno
        from requirements import content_hash

        audit_prefix = 'JJBP staging escape-hatch acceptance by '
        journal_dir = self.project_path / '.interface-requests'

        def receipt_for(op_id):
            return journal_dir / (content_hash({'operation_id': op_id}) + '.json')

        def audit_comments(row_id):
            row = next(r for r in self.natives[PROGRAM].rows if r['id'] == row_id)
            return [c for c in row.get('comments', [])
                    if isinstance(c, dict) and str(c.get('text', '')).startswith(audit_prefix)]

        real_lstat = Path.lstat
        real_stat = Path.stat
        for idx, target_kind in enumerate(('journal', 'receipt')):
            with self.subTest(fault_target=target_kind):
                key = f'iface.r13n3{idx}.v1'
                op_id = f'r13-n3-o1-{target_kind}'
                draft = self.success('propose', self.draft(key=key, operation_id=op_id + '-prop'))
                body = {
                    'schema_version': 1, 'operation': 'accept', 'operation_id': op_id,
                    'key': key, 'revision': 1, 'record_sha256': draft['sha256'],
                    'acceptance_state': 'accepted', 'acceptance': acceptance(),
                }
                first = self._run_interface_apply(OPERATOR, body, reason='reason A')
                self.assertEqual('reason A', first['escape_hatch_audit']['reason'])
                rcpt_path = receipt_for(op_id)
                original_bytes = rcpt_path.read_bytes()
                self.assertEqual(1, len(audit_comments(draft['native_id'])))

                fault_path = journal_dir if target_kind == 'journal' else rcpt_path
                fired = {'count': 0}

                def eio_lstat(path_obj):
                    if path_obj == fault_path and fired['count'] == 0:
                        fired['count'] += 1
                        raise OSError(errno.EIO, 'Input/output error', str(path_obj))
                    return real_lstat(path_obj)

                def eio_stat(path_obj, *a, **kw):
                    if path_obj == fault_path and fired['count'] == 0:
                        fired['count'] += 1
                        raise OSError(errno.EIO, 'Input/output error', str(path_obj))
                    return real_stat(path_obj, *a, **kw)

                writes_before = len(self.natives[PROGRAM].writes())
                with patch.object(Path, 'lstat', eio_lstat), patch.object(Path, 'stat', eio_stat):
                    with self.assertRaises(OSError) as ctx:
                        self._run_interface_apply(OPERATOR, body, reason='reason B')
                self.assertEqual(errno.EIO, ctx.exception.errno)
                self.assertEqual(1, fired['count'])
                self.assertEqual(writes_before, len(self.natives[PROGRAM].writes()))
                self.assertEqual(original_bytes, rcpt_path.read_bytes())
                self.assertEqual(1, len(audit_comments(draft['native_id'])))

                # Follow-up retry after transient fault clears reports initial audit with 1 note.
                retry = self._run_interface_apply(OPERATOR, body, reason='reason B')
                self.assertEqual('reason A', retry['escape_hatch_audit']['reason'])
                self.assertEqual(original_bytes, rcpt_path.read_bytes())
                notes = audit_comments(draft['native_id'])
                self.assertEqual(1, len(notes), notes)
                self.assertIn('reason A', notes[0]['text'])

    def test_r13_opus_m1_area_registry_current_principal_after_readopt(self):
        """r12-opus-m1-current-principal (opusrev R12-M1 / PM decision-670-r12-m1 / FIX-X2):
        - After re-adopting the coordinator to a new principal Q, a session registered in
          projects/jjbp/.sessions.json to Q and listed as an operator MUST be refused with the
          same-party message, and any other listed operator MUST be refused with the C1 message,
          in BOTH route states (enabled and absent) with zero writes."""
        import uuid
        import interface_records
        from requirements import content_hash

        q_principal = 'person:q-other'
        prog_reg = self.project_path / '.sessions.json'
        area_reg = self.root / 'projects' / AREA / '.sessions.json'
        base_prog_reg = prog_reg.read_text(encoding='utf-8')
        base_area_reg = area_reg.read_text(encoding='utf-8')
        saved_cfg = dict(self.config[CONFIG])

        def receipt_for(op_id):
            return self.project_path / '.interface-requests' / (content_hash({'operation_id': op_id}) + '.json')

        def audit_comments(row_id):
            row = next(r for r in self.natives[PROGRAM].rows if r['id'] == row_id)
            return [c for c in row.get('comments', [])
                    if isinstance(c, dict) and str(c.get('text', '')).startswith('JJBP staging escape-hatch acceptance by ')]

        def revisions(row_id):
            row = next(r for r in self.natives[PROGRAM].rows if r['id'] == row_id)
            live = interface_records.KIND.live_row(row, self.config['operators'])[0]
            return sorted(interface_records.KIND.existing_revisions(live))

        try:
            for idx, st in enumerate(('enabled', 'absent')):
                prog_reg.write_text(base_prog_reg, encoding='utf-8')
                area_reg.write_text(base_area_reg, encoding='utf-8')
                self.config['operators'] = [OPERATOR]
                self.config[CONFIG] = dict(saved_cfg)
                self.write_config()

                k_ses = f'iface.r13m1s{idx}.v1'
                k_ops = f'iface.r13m1o{idx}.v1'
                d_ses = self.success('propose', self.draft(key=k_ses, operation_id=f'r13-m1-s{idx}-prop'))
                d_ops = self.success('propose', self.draft(key=k_ops, operation_id=f'r13-m1-o{idx}-prop'))

                # Re-adopt ACTOR in program/.sessions.json to Q (binding still carries PRINCIPAL).
                readopted = json.loads(base_prog_reg)
                readopted['owners'][ACTOR] = q_principal
                prog_reg.write_text(json.dumps(readopted), encoding='utf-8')

                # Register a session of Q in projects/jjbp/.sessions.json only, and list it as an operator.
                reg_req = {'project': AREA, 'actor': 'anything', 'action': 'session',
                           'args': ['register', '--name', f'area-q-session-{idx}',
                                    '--request-id', str(uuid.uuid4())]}
                ans = self.endpoint.execute(self.root, reg_req,
                                            key_projects=frozenset({PROGRAM, AREA}),
                                            key_principal=q_principal)
                self.assertEqual(0, ans['returncode'], ans)
                session_q = json.loads(ans['stdout'])['session']['actor']
                self.assertNotIn(session_q, json.loads(prog_reg.read_text(encoding='utf-8'))['owners'])
                self.assertEqual(q_principal, json.loads(area_reg.read_text(encoding='utf-8'))['owners'].get(session_q))

                self.config['operators'] = [OPERATOR, session_q]
                if st == 'absent':
                    self.config.pop(CONFIG, None)
                self.write_config()

                # One killing check per new FIX-X2 comparison:
                # (1) :756 same-party check on host_operator (session_q)
                # (2) :770 C1 check across all listed operators (OPERATOR while session_q is listed)
                for label, actor, key, draft, pattern in (
                    ('jjbp-q-session-self', session_q, k_ses, d_ses, 'same-party|own staged|cannot accept'),
                    ('jjbp-q-listed-other-op', OPERATOR, k_ops, d_ops, 'operator or PM party|cannot be accepted'),
                ):
                    op_id = f'r13-m1-{st}-{label}'
                    with self.subTest(case=label, state=st):
                        with self.assertRaisesRegex(ValueError, pattern):
                            self._run_interface_apply(actor, {
                                'schema_version': 1, 'operation': 'accept', 'operation_id': op_id,
                                'key': key, 'revision': 1, 'record_sha256': draft['sha256'],
                                'acceptance_state': 'accepted', 'acceptance': acceptance(),
                            })
                        self.assertFalse(receipt_for(op_id).exists())
                        self.assertEqual([], audit_comments(draft['native_id']))
                        self.assertEqual([1], revisions(draft['native_id']))
        finally:
            prog_reg.write_text(base_prog_reg, encoding='utf-8')
            area_reg.write_text(base_area_reg, encoding='utf-8')
            self.config['operators'] = [OPERATOR]
            self.config[CONFIG] = dict(saved_cfg)
            self.write_config()

    def test_r13_opus_s1_killing_pins_for_c1a_and_c1b(self):
        """r12-opus-s1-killing-pins (opusrev R12-S1, tests only):
        - Kills X3f (c1b validated only while route enabled): malformed raw operators refused with route absent/disabled.
        - Kills X3b (c1b validating only the last entry): malformed entry first or middle refused in both states.
        - Kills X2b (c1a without credential actor type check): list/int/empty credential actor refused.
        - Kills X2c (c1a with user id optional): user entry missing 'id' refused."""
        import interface_records
        from requirements import content_hash

        saved_cfg = dict(self.config[CONFIG])

        def receipt_for(op_id):
            return self.project_path / '.interface-requests' / (content_hash({'operation_id': op_id}) + '.json')

        def audit_comments(row_id):
            row = next(r for r in self.natives[PROGRAM].rows if r['id'] == row_id)
            return [c for c in row.get('comments', [])
                    if isinstance(c, dict) and str(c.get('text', '')).startswith('JJBP staging escape-hatch acceptance by ')]

        def revisions(row_id):
            row = next(r for r in self.natives[PROGRAM].rows if r['id'] == row_id)
            live = interface_records.KIND.live_row(row, [OPERATOR])[0]
            return sorted(interface_records.KIND.existing_revisions(live))

        try:
            # Kills X3f (route absent/disabled) AND X3b (bad entry first or middle).
            c1b_cases = (
                ('absent', 'bad-last', [OPERATOR, 'bad!entry']),
                ('disabled', 'bad-last', [OPERATOR, 123]),
                ('enabled', 'bad-first-syntax', ['bad!entry', OPERATOR]),
                ('absent', 'bad-first-syntax', ['bad!entry', OPERATOR]),
                ('enabled', 'bad-first-int', [123, OPERATOR]),
                ('absent', 'bad-first-none', [None, OPERATOR]),
                ('enabled', 'bad-middle', ['operator-first', 'bad!entry', OPERATOR]),
                ('absent', 'bad-middle', ['operator-first', '', OPERATOR]),
            )
            for idx, (st, pos, raw_ops) in enumerate(c1b_cases):
                self.config['operators'] = [OPERATOR]
                self.config[CONFIG] = dict(saved_cfg)
                self.write_config()
                key = f'iface.r13s1b{idx}.v1'
                op_id = f'r13-s1-c1b-{idx}'
                draft = self.success('propose', self.draft(key=key, operation_id=op_id + '-prop'))
                self.config['operators'] = raw_ops
                if st == 'absent':
                    self.config.pop(CONFIG, None)
                elif st == 'disabled':
                    self.config[CONFIG] = dict(saved_cfg, enabled=False)
                self.write_config()
                with self.subTest(mutant='c1b', state=st, position=pos):
                    with self.assertRaisesRegex(ValueError, 'Operator allowlist|malformed|refusing'):
                        self._run_interface_apply(OPERATOR, {
                            'schema_version': 1, 'operation': 'accept', 'operation_id': op_id,
                            'key': key, 'revision': 1, 'record_sha256': draft['sha256'],
                            'acceptance_state': 'accepted', 'acceptance': acceptance(),
                        })
                    self.assertFalse(receipt_for(op_id).exists())
                    self.assertEqual([], audit_comments(draft['native_id']))
                    self.assertEqual([1], revisions(draft['native_id']))

            # Kills X2b (credential actor type check) and X2c (user id optional).
            self.config['operators'] = [OPERATOR]
            self.config[CONFIG] = dict(saved_cfg)
            self.write_config()
            pm_cred = {'id': 'cred_pm_worker', 'user_id': PM, 'project_id': PROGRAM, 'actor': ACTOR}
            c1a_cases = (
                ('cred-actor-list', lambda d: d['credentials']['cred_pm_worker'].update(actor=[ACTOR])),
                ('cred-actor-int', lambda d: d['credentials']['cred_pm_worker'].update(actor=123)),
                ('cred-actor-empty', lambda d: d['credentials']['cred_pm_worker'].update(actor='')),
                ('user-id-missing', lambda d: d['users'][PM].pop('id', None)),
            )
            for idx, (tag, mutate) in enumerate(c1a_cases):
                key = f'iface.r13s1a{idx}.v1'
                op_id = f'r13-s1-c1a-{tag}'
                draft = self.success('propose', self.draft(key=key, operation_id=op_id + '-prop'))
                doc = copy.deepcopy(self.state)
                doc['credentials']['cred_pm_worker'] = dict(pm_cred)
                mutate(doc)
                sf = self.root / f'state-r13s1-{tag}.json'
                sf.write_text(json.dumps(doc), encoding='utf-8')
                with self.subTest(mutant='c1a', shape=tag):
                    with self.assertRaisesRegex(ValueError, 'authority state|malformed|refusing'):
                        self._run_interface_apply(OPERATOR, {
                            'schema_version': 1, 'operation': 'accept', 'operation_id': op_id,
                            'key': key, 'revision': 1, 'record_sha256': draft['sha256'],
                            'acceptance_state': 'accepted', 'acceptance': acceptance(),
                        }, state_file=sf)
                    self.assertFalse(receipt_for(op_id).exists())
                    self.assertEqual([], audit_comments(draft['native_id']))
                    self.assertEqual([1], revisions(draft['native_id']))
        finally:
            self.config['operators'] = [OPERATOR]
            self.config[CONFIG] = dict(saved_cfg)
            self.write_config()

    def test_r13_opus_n1_damaged_stored_audit_refused_before_write(self):
        """r12-opus-n1-damaged-stored-audit (opusrev R12-N1):
        - If a pending receipt carries a damaged staging_escape_audit (missing reason, missing
          bound_revisions, or malformed field types), retrying interface-apply MUST refuse with
          Refusal BEFORE _core_apply lands the accept (revision stays [1], receipt stays pending,
          zero audit notes, no raw KeyError/TypeError)."""
        import interface_records
        import keyed_records
        from requirements import content_hash

        audit_prefix = 'JJBP staging escape-hatch acceptance by '

        def receipt_for(op_id):
            return self.project_path / '.interface-requests' / (content_hash({'operation_id': op_id}) + '.json')

        def audit_comments(row_id):
            row = next(r for r in self.natives[PROGRAM].rows if r['id'] == row_id)
            return [c for c in row.get('comments', [])
                    if isinstance(c, dict) and str(c.get('text', '')).startswith(audit_prefix)]

        def revisions(row_id):
            row = next(r for r in self.natives[PROGRAM].rows if r['id'] == row_id)
            live = interface_records.KIND.live_row(row, self.config['operators'])[0]
            return sorted(interface_records.KIND.existing_revisions(live))

        damage_cases = (
            ('missing-reason', lambda a: a.pop('reason', None)),
            ('missing-bound-revisions', lambda a: a.pop('bound_revisions', None)),
            ('bad-bound-revisions-type', lambda a: a.update(bound_revisions=1)),
            ('bad-reason-type', lambda a: a.update(reason=None)),
        )
        real_atomic = keyed_records.atomic
        for idx, (tag, damage) in enumerate(damage_cases):
            with self.subTest(damage=tag):
                key = f'iface.r13on1{idx}.v1'
                op_id = f'r13-opus-n1-{tag}'
                draft = self.success('propose', self.draft(key=key, operation_id=op_id + '-prop'))
                body = {
                    'schema_version': 1, 'operation': 'accept', 'operation_id': op_id,
                    'key': key, 'revision': 1, 'record_sha256': draft['sha256'],
                    'acceptance_state': 'accepted', 'acceptance': acceptance(),
                }

                # Kill right after the pending receipt write, before revision 2 lands.
                def kill_after_pending(path, data, *a, **kw):
                    res = real_atomic(path, data, *a, **kw)
                    if isinstance(data, dict) and data.get('status') == 'pending' and data.get('operation') == 'accept':
                        raise RuntimeError('kill after pending receipt')
                    return res

                with patch.object(keyed_records, 'atomic', side_effect=kill_after_pending):
                    with self.assertRaisesRegex(RuntimeError, 'kill after pending receipt'):
                        self._run_interface_apply(OPERATOR, body, reason='reason A')

                rcpt_path = receipt_for(op_id)
                rcpt = json.loads(rcpt_path.read_text(encoding='utf-8'))
                self.assertEqual('pending', rcpt['status'])
                self.assertEqual([1], revisions(draft['native_id']))

                damage(rcpt['staging_escape_audit'])
                damaged_bytes = json.dumps(rcpt, ensure_ascii=False, sort_keys=True).encode('utf-8')
                rcpt_path.write_bytes(damaged_bytes)

                writes_before = len(self.natives[PROGRAM].writes())
                with self.assertRaisesRegex(ValueError, 'staging audit|malformed|repair'):
                    self._run_interface_apply(OPERATOR, body, reason='reason A')
                self.assertEqual(writes_before, len(self.natives[PROGRAM].writes()))
                self.assertEqual([1], revisions(draft['native_id']))
                self.assertEqual(damaged_bytes, rcpt_path.read_bytes())
                self.assertEqual([], audit_comments(draft['native_id']))

    def test_r14_opus_m1_core_reconcile_handoff_excludes_preexisting_comments(self):
        """r13-opus-m1-core-handoff-ids (opusrev R13-M1 / PM ruling 2026-12-11 09:04Z / FIX-Y):
        - Core reconcile's existing 'complete' write records staging_audit_excluded_comment_ids from
          the row confirm(row) already receives, so any matching comment by the reconciler R1 that
          predates R1's reconcile is NEVER certified (cases Z1-Z5), with or without cuts.
        - _receipt_metadata drops the synthesized [] for an inferred repairer, keeping the copied
          field (or leaving an old-shape core-reconcile receipt without the field so it fails closed).
        - Old-shape rule checks staging_audit_repaired_by OR reconciliation.actor with no field."""
        import interface_records
        import keyed_records
        from requirements import content_hash

        r1, r2, r3 = 'operator-first', 'operator-second', 'operator-third'
        self.config['operators'] = [OPERATOR, r1, r2, r3]
        self.write_config()
        saved_cfg = dict(self.config[CONFIG])
        audit_prefix = 'JJBP staging escape-hatch acceptance by '

        def receipt_for(op_id):
            return self.project_path / '.interface-requests' / (content_hash({'operation_id': op_id}) + '.json')

        def audit_comments(row_id):
            row = next(r for r in self.natives[PROGRAM].rows if r['id'] == row_id)
            return [c for c in row.get('comments', [])
                    if isinstance(c, dict) and str(c.get('text', '')).startswith(audit_prefix)]

        real_atomic = keyed_records.atomic

        def setup_pending_landed(key, op_id, plant_r1=True):
            self.config[CONFIG] = dict(saved_cfg)
            self.write_config()
            draft = self.success('propose', self.draft(key=key, operation_id=op_id + '-prop'))
            self.config.pop(CONFIG, None)
            self.write_config()
            accept_body = {
                'schema_version': 1, 'operation': 'accept', 'operation_id': op_id,
                'key': key, 'revision': 1, 'record_sha256': draft['sha256'],
                'acceptance_state': 'accepted', 'acceptance': acceptance(),
            }

            def kill_before_complete(path, data, *a, **kw):
                if isinstance(data, dict) and data.get('status') == 'complete' and data.get('operation') == 'accept':
                    raise RuntimeError('kill before complete receipt')
                return real_atomic(path, data, *a, **kw)

            with patch.object(keyed_records, 'atomic', side_effect=kill_before_complete):
                with self.assertRaisesRegex(RuntimeError, 'kill before complete receipt'):
                    self._run_interface_apply(OPERATOR, accept_body)

            rcpt_path = receipt_for(op_id)
            rcpt = json.loads(rcpt_path.read_text(encoding='utf-8'))
            self.assertEqual('pending', rcpt['status'])
            pre = None
            if plant_r1:
                note = interface_records._escape_hatch_audit_note(rcpt['staging_escape_audit'])
                pre = self.natives[PROGRAM].add_comment(draft['native_id'], note, r1)
            return draft, accept_body, rcpt_path, pre

        try:
            # Z0 control: no pre-existing comment -> core reconcile writes excluded=[] and 1 note;
            # operator exact retry keeps excluded=[] and writes 0 duplicate notes.
            with self.subTest(case='Z0-control'):
                draft, accept_body, rcpt_path, _ = setup_pending_landed('iface.r14z0.v1', 'r14-m1-z0', plant_r1=False)
                rep = self._run_interface_reconcile(
                    r1, 'r14-m1-z0', disposition='complete', issue_id=draft['native_id'], reason='z0 r1',
                )
                self.assertTrue(rep.get('reconciled'))
                rcpt = json.loads(rcpt_path.read_text(encoding='utf-8'))
                self.assertEqual([], rcpt.get('staging_audit_excluded_comment_ids'))
                self.assertEqual([r1], [c['author'] for c in audit_comments(draft['native_id'])])
                self._run_interface_apply(OPERATOR, accept_body)
                rcpt_retry = json.loads(rcpt_path.read_text(encoding='utf-8'))
                self.assertEqual(r1, rcpt_retry.get('staging_audit_repaired_by'))
                self.assertEqual([], rcpt_retry.get('staging_audit_excluded_comment_ids'))
                self.assertEqual([r1], [c['author'] for c in audit_comments(draft['native_id'])])

            # Z1: R1's matching comment planted while pending; R1 reconciles (no cut) -> fresh note.
            with self.subTest(case='Z1-no-cut'):
                draft, _accept_body, rcpt_path, pre = setup_pending_landed('iface.r14z1.v1', 'r14-m1-z1')
                rep = self._run_interface_reconcile(
                    r1, 'r14-m1-z1', disposition='complete', issue_id=draft['native_id'], reason='z1 r1',
                )
                self.assertTrue(rep.get('reconciled'))
                rcpt = json.loads(rcpt_path.read_text(encoding='utf-8'))
                self.assertEqual([pre['id']], rcpt.get('staging_audit_excluded_comment_ids'))
                notes = audit_comments(draft['native_id'])
                self.assertEqual([r1, r1], [c['author'] for c in notes])
                self.assertNotEqual(pre['id'], notes[1]['id'])

            # Z2: R1 cut after core 'complete'; operator retries -> fresh note; then R3 -> already.
            with self.subTest(case='Z2-r1-cut-operator-retry'):
                draft, accept_body, rcpt_path, pre = setup_pending_landed('iface.r14z2.v1', 'r14-m1-z2')
                with patch.object(interface_records, '_ensure_escape_hatch_audit_comment',
                                  side_effect=RuntimeError('cut after core complete')):
                    with self.assertRaisesRegex(RuntimeError, 'cut after core complete'):
                        self._run_interface_reconcile(
                            r1, 'r14-m1-z2', disposition='complete', issue_id=draft['native_id'], reason='z2 r1 cut',
                        )
                cut_rcpt = json.loads(rcpt_path.read_text(encoding='utf-8'))
                self.assertEqual('complete', cut_rcpt['status'])
                self.assertEqual([pre['id']], cut_rcpt.get('staging_audit_excluded_comment_ids'))
                self.assertEqual(1, len(audit_comments(draft['native_id'])))

                self._run_interface_apply(OPERATOR, accept_body)
                after_retry = json.loads(rcpt_path.read_text(encoding='utf-8'))
                self.assertEqual(r1, after_retry.get('staging_audit_repaired_by'))
                self.assertEqual([pre['id']], after_retry.get('staging_audit_excluded_comment_ids'))
                self.assertEqual([r1, OPERATOR], [c['author'] for c in audit_comments(draft['native_id'])])

                chk = self._run_interface_reconcile(
                    r3, 'r14-m1-z2', disposition='complete', issue_id=draft['native_id'], reason='z2 r3 check',
                )
                self.assertTrue(chk.get('already'))
                self.assertFalse(chk.get('reconciled'))
                self.assertEqual(2, len(audit_comments(draft['native_id'])))

            # Z3 (coordinator's shape): R1 cut after core 'complete'; operator retry cut after its
            # 'complete' rewrite before its note; then R3 takes over and dispatches its own note.
            with self.subTest(case='Z3-r1-cut-retry-cut-r3'):
                draft, accept_body, rcpt_path, pre = setup_pending_landed('iface.r14z3.v1', 'r14-m1-z3')
                with patch.object(interface_records, '_ensure_escape_hatch_audit_comment',
                                  side_effect=RuntimeError('cut after core complete')):
                    with self.assertRaisesRegex(RuntimeError, 'cut after core complete'):
                        self._run_interface_reconcile(
                            r1, 'r14-m1-z3', disposition='complete', issue_id=draft['native_id'], reason='z3 r1 cut',
                        )
                with patch.object(interface_records, '_ensure_escape_hatch_audit_comment',
                                  side_effect=RuntimeError('cut after retry rewrite')):
                    with self.assertRaisesRegex(RuntimeError, 'cut after retry rewrite'):
                        self._run_interface_apply(OPERATOR, accept_body)
                retry_cut = json.loads(rcpt_path.read_text(encoding='utf-8'))
                self.assertEqual(r1, retry_cut.get('staging_audit_repaired_by'))
                self.assertEqual([pre['id']], retry_cut.get('staging_audit_excluded_comment_ids'))
                self.assertEqual(1, len(audit_comments(draft['native_id'])))

                res = self._run_interface_reconcile(
                    r3, 'r14-m1-z3', disposition='complete', issue_id=draft['native_id'], reason='z3 r3 finishes',
                )
                self.assertTrue(res.get('reconciled'), res)
                self.assertFalse(res.get('already'), res)
                self.assertEqual([r1, r3], [c['author'] for c in audit_comments(draft['native_id'])])
                after_r3 = json.loads(rcpt_path.read_text(encoding='utf-8'))
                self.assertEqual(r3, after_r3.get('staging_audit_repaired_by'))
                self.assertIn(pre['id'], after_r3.get('staging_audit_excluded_comment_ids', []))

                chk = self._run_interface_reconcile(
                    r2, 'r14-m1-z3', disposition='complete', issue_id=draft['native_id'], reason='z3 r2 check',
                )
                self.assertTrue(chk.get('already'))
                self.assertFalse(chk.get('reconciled'))
                self.assertEqual(2, len(audit_comments(draft['native_id'])))

            # Z4: R1 cut after core 'complete'; R1 runs again -> dispatches its own fresh note.
            with self.subTest(case='Z4-r1-cut-r1-rerun'):
                draft, _accept_body, rcpt_path, pre = setup_pending_landed('iface.r14z4.v1', 'r14-m1-z4')
                with patch.object(interface_records, '_ensure_escape_hatch_audit_comment',
                                  side_effect=RuntimeError('cut after core complete')):
                    with self.assertRaisesRegex(RuntimeError, 'cut after core complete'):
                        self._run_interface_reconcile(
                            r1, 'r14-m1-z4', disposition='complete', issue_id=draft['native_id'], reason='z4 r1 cut',
                        )
                res = self._run_interface_reconcile(
                    r1, 'r14-m1-z4', disposition='complete', issue_id=draft['native_id'], reason='z4 r1 cut',
                )
                self.assertTrue(res.get('reconciled'), res)
                self.assertFalse(res.get('already'), res)
                notes = audit_comments(draft['native_id'])
                self.assertEqual([r1, r1], [c['author'] for c in notes])
                self.assertNotEqual(pre['id'], notes[1]['id'])

            # Z5: R1 cut after core 'complete'; R2 runs -> takes over instead of conflict.
            with self.subTest(case='Z5-r1-cut-r2-takeover'):
                draft, _accept_body, rcpt_path, pre = setup_pending_landed('iface.r14z5.v1', 'r14-m1-z5')
                with patch.object(interface_records, '_ensure_escape_hatch_audit_comment',
                                  side_effect=RuntimeError('cut after core complete')):
                    with self.assertRaisesRegex(RuntimeError, 'cut after core complete'):
                        self._run_interface_reconcile(
                            r1, 'r14-m1-z5', disposition='complete', issue_id=draft['native_id'], reason='z5 r1 cut',
                        )
                res = self._run_interface_reconcile(
                    r2, 'r14-m1-z5', disposition='complete', issue_id=draft['native_id'], reason='z5 r2 takeover',
                )
                self.assertTrue(res.get('reconciled'), res)
                self.assertFalse(res.get('already'), res)
                self.assertEqual([r1, r2], [c['author'] for c in audit_comments(draft['native_id'])])

            # Old-shape core-reconcile receipt (reconciliation.actor=R1, NO staging_audit_repaired_by,
            # NO staging_audit_excluded_comment_ids) MUST fail closed on reconcile, apply retry,
            # and apply-retry-cut-then-reconcile (never synthesizing []).
            for sub in ('reconcile-r3', 'apply-retry', 'apply-retry-cut-then-r3'):
                with self.subTest(case='old-shape-core-reconcile', follower=sub):
                    key = f'iface.r14os{sub[:2]}{sub[-2:]}.v1'
                    op_id = f'r14-m1-old-core-{sub}'
                    draft, accept_body, rcpt_path, pre = setup_pending_landed(key, op_id)
                    with patch.object(interface_records, '_ensure_escape_hatch_audit_comment',
                                      side_effect=RuntimeError('cut after core complete')):
                        with self.assertRaisesRegex(RuntimeError, 'cut after core complete'):
                            self._run_interface_reconcile(
                                r1, op_id, disposition='complete', issue_id=draft['native_id'], reason='old core',
                            )
                    old_rcpt = json.loads(rcpt_path.read_text(encoding='utf-8'))
                    old_rcpt.pop('staging_audit_repaired_by', None)
                    old_rcpt.pop('staging_audit_excluded_comment_ids', None)
                    self.assertEqual(r1, (old_rcpt.get('reconciliation') or {}).get('actor'))
                    rcpt_path.write_text(json.dumps(old_rcpt, ensure_ascii=False, sort_keys=True), encoding='utf-8')

                    if sub == 'reconcile-r3':
                        res = self._run_interface_reconcile(
                            r3, op_id, disposition='complete', issue_id=draft['native_id'], reason='r3 old core',
                        )
                        self.assertTrue(res.get('reconciled'), res)
                        self.assertFalse(res.get('already'), res)
                        self.assertEqual([r1, r3], [c['author'] for c in audit_comments(draft['native_id'])])
                        upgraded = json.loads(rcpt_path.read_text(encoding='utf-8'))
                        self.assertEqual(r3, upgraded.get('staging_audit_repaired_by'))
                        self.assertEqual([pre['id']], upgraded.get('staging_audit_excluded_comment_ids'))
                    elif sub == 'apply-retry':
                        self._run_interface_apply(OPERATOR, accept_body)
                        self.assertEqual([r1, OPERATOR], [c['author'] for c in audit_comments(draft['native_id'])])
                        rewritten = json.loads(rcpt_path.read_text(encoding='utf-8'))
                        self.assertEqual(r1, rewritten.get('staging_audit_repaired_by'))
                        self.assertNotIn('staging_audit_excluded_comment_ids', rewritten)
                    else:
                        with patch.object(interface_records, '_ensure_escape_hatch_audit_comment',
                                          side_effect=RuntimeError('cut after old-core retry')):
                            with self.assertRaisesRegex(RuntimeError, 'cut after old-core retry'):
                                self._run_interface_apply(OPERATOR, accept_body)
                        rewritten = json.loads(rcpt_path.read_text(encoding='utf-8'))
                        self.assertEqual(r1, rewritten.get('staging_audit_repaired_by'))
                        self.assertNotIn('staging_audit_excluded_comment_ids', rewritten)
                        res = self._run_interface_reconcile(
                            r3, op_id, disposition='complete', issue_id=draft['native_id'], reason='r3 after cut',
                        )
                        self.assertTrue(res.get('reconciled'), res)
                        self.assertFalse(res.get('already'), res)
                        self.assertEqual([r1, r3], [c['author'] for c in audit_comments(draft['native_id'])])
        finally:
            self.config['operators'] = [OPERATOR]
            self.config[CONFIG] = dict(saved_cfg)
            self.write_config()

    def test_r14_opus_s1_reconcile_damaged_audit_and_receipt_lstat_eio(self):
        """r13-opus-s1-killing-pins (opusrev R13-S1, tests only):
        - Kills N6a (interface_records.py:1352-1357 dropped): R1 reconciling a PENDING landed
          receipt (disposition='complete') with a damaged staging_escape_audit across all 10 damage
          shapes MUST refuse before any write with receipt bytes unchanged and zero audit notes.
        - Kills N3a (interface_records.py:1200-1205 treating any OSError as absent): one-shot EIO on
          apply_native's own receipt_file.lstat() (AFTER core.receipt_path completes) MUST raise
          OSError(EIO) before any write, leaving receipt bytes unchanged and one note."""
        import errno
        import interface_records
        import keyed_records
        from requirements import content_hash

        r1 = 'operator-first'
        self.config['operators'] = [OPERATOR, r1]
        self.write_config()
        saved_cfg = dict(self.config[CONFIG])
        audit_prefix = 'JJBP staging escape-hatch acceptance by '
        journal_dir = self.project_path / '.interface-requests'

        def receipt_for(op_id):
            return journal_dir / (content_hash({'operation_id': op_id}) + '.json')

        def audit_comments(row_id):
            row = next(r for r in self.natives[PROGRAM].rows if r['id'] == row_id)
            return [c for c in row.get('comments', [])
                    if isinstance(c, dict) and str(c.get('text', '')).startswith(audit_prefix)]

        damage_shapes = (
            ('no-reason', lambda d: d['staging_escape_audit'].pop('reason', None)),
            ('no-bound', lambda d: d['staging_escape_audit'].pop('bound_revisions', None)),
            ('bound-int', lambda d: d['staging_escape_audit'].update(bound_revisions=1)),
            ('reason-none', lambda d: d['staging_escape_audit'].update(reason=None)),
            ('no-operator', lambda d: d['staging_escape_audit'].pop('operator', None)),
            ('revision-str', lambda d: d['staging_escape_audit'].update(revision='2')),
            ('no-target-revision', lambda d: d['staging_escape_audit'].pop('target_revision', None)),
            ('audit-null', lambda d: d.update(staging_escape_audit=None)),
            ('audit-list', lambda d: d.update(staging_escape_audit=[])),
            ('audit-str', lambda d: d.update(staging_escape_audit='bad')),
        )
        real_atomic = keyed_records.atomic
        try:
            # Pin 1 (kills N6a): R1 reconciles a PENDING landed receipt with each of the 10 damage shapes.
            for idx, (tag, damage) in enumerate(damage_shapes):
                with self.subTest(pin='N6a-pending-reconcile', damage=tag):
                    self.config[CONFIG] = dict(saved_cfg)
                    self.write_config()
                    key = f'iface.r14n6a{idx}.v1'
                    op_id = f'r14-s1-n6a-{idx}'
                    draft = self.success('propose', self.draft(key=key, operation_id=op_id + '-prop'))
                    self.config.pop(CONFIG, None)
                    self.write_config()
                    accept_body = {
                        'schema_version': 1, 'operation': 'accept', 'operation_id': op_id,
                        'key': key, 'revision': 1, 'record_sha256': draft['sha256'],
                        'acceptance_state': 'accepted', 'acceptance': acceptance(),
                    }

                    def kill_before_complete(path, data, *a, **kw):
                        if isinstance(data, dict) and data.get('status') == 'complete' and data.get('operation') == 'accept':
                            raise RuntimeError('kill before complete receipt')
                        return real_atomic(path, data, *a, **kw)

                    with patch.object(keyed_records, 'atomic', side_effect=kill_before_complete):
                        with self.assertRaisesRegex(RuntimeError, 'kill before complete receipt'):
                            self._run_interface_apply(OPERATOR, accept_body, reason='reason A')

                    rcpt_path = receipt_for(op_id)
                    rcpt = json.loads(rcpt_path.read_text(encoding='utf-8'))
                    self.assertEqual('pending', rcpt['status'])
                    damage(rcpt)
                    damaged_bytes = json.dumps(rcpt, ensure_ascii=False, sort_keys=True).encode('utf-8')
                    rcpt_path.write_bytes(damaged_bytes)

                    writes_before = len(self.natives[PROGRAM].writes())
                    with self.assertRaisesRegex(ValueError, 'malformed; repair it before reconciling'):
                        self._run_interface_reconcile(
                            r1, op_id, disposition='complete', issue_id=draft['native_id'], reason='r1 damaged',
                        )
                    self.assertEqual(writes_before, len(self.natives[PROGRAM].writes()))
                    self.assertEqual(damaged_bytes, rcpt_path.read_bytes())
                    self.assertEqual([], audit_comments(draft['native_id']))

            # Pin 2 (kills N3a): one-shot EIO on apply_native's OWN receipt_file.lstat() (armed
            # only AFTER core.receipt_path returns, so keyed_records.py:372 is_symlink() succeeds).
            with self.subTest(pin='N3a-apply-native-receipt-lstat-eio'):
                self.config[CONFIG] = dict(saved_cfg)
                self.write_config()
                key = 'iface.r14n3a.v1'
                op_id = 'r14-s1-n3a'
                draft = self.success('propose', self.draft(key=key, operation_id=op_id + '-prop'))
                body = {
                    'schema_version': 1, 'operation': 'accept', 'operation_id': op_id,
                    'key': key, 'revision': 1, 'record_sha256': draft['sha256'],
                    'acceptance_state': 'accepted', 'acceptance': acceptance(),
                }
                first = self._run_interface_apply(OPERATOR, body, reason='reason A')
                self.assertEqual('reason A', first['escape_hatch_audit']['reason'])
                rcpt_path = receipt_for(op_id)
                original_bytes = rcpt_path.read_bytes()
                self.assertEqual(1, len(audit_comments(draft['native_id'])))

                real_receipt_path = keyed_records.receipt_path
                real_lstat = Path.lstat
                armed = {'ready': False, 'fired': 0}

                def arming_receipt_path(journal, identity, noun):
                    p = real_receipt_path(journal, identity, noun)
                    if p == rcpt_path and armed['fired'] == 0:
                        armed['ready'] = True
                    return p

                def eio_lstat(path_obj):
                    if path_obj == rcpt_path and armed['ready'] and armed['fired'] == 0:
                        armed['ready'] = False
                        armed['fired'] += 1
                        raise OSError(errno.EIO, 'Input/output error', str(path_obj))
                    return real_lstat(path_obj)

                writes_before = len(self.natives[PROGRAM].writes())
                with patch.object(keyed_records, 'receipt_path', side_effect=arming_receipt_path), \
                     patch.object(Path, 'lstat', eio_lstat):
                    with self.assertRaises(OSError) as ctx:
                        self._run_interface_apply(OPERATOR, body, reason='reason B')
                self.assertEqual(errno.EIO, ctx.exception.errno)
                self.assertEqual(1, armed['fired'])
                self.assertEqual(writes_before, len(self.natives[PROGRAM].writes()))
                self.assertEqual(original_bytes, rcpt_path.read_bytes())
                self.assertEqual(1, len(audit_comments(draft['native_id'])))

                retry = self._run_interface_apply(OPERATOR, body, reason='reason B')
                self.assertEqual('reason A', retry['escape_hatch_audit']['reason'])
                self.assertEqual(original_bytes, rcpt_path.read_bytes())
                notes = audit_comments(draft['native_id'])
                self.assertEqual(1, len(notes), notes)
                self.assertIn('reason A', notes[0]['text'])
        finally:
            self.config['operators'] = [OPERATOR]
            self.config[CONFIG] = dict(saved_cfg)
            self.write_config()

    def test_r15_opus_s1_zm6a_old_shape_apply_retry_excludes_pre_receipt_operator_comment(self):
        """r14-opus-s1-zm6a-pin (opusrev R14 finding 1 / H4-apply & H5-apply, tests only):
        - Kills Z-M6a (interface_records.py:1233 apply_excluded=None): on an old-shape receipt
          (reconciliation.actor or staging_audit_repaired_by recorded, with
          staging_audit_excluded_comment_ids absent or malformed), an operator's apply retry MUST
          NOT certify a matching OPERATOR comment that predates the receipt (decision-670-r12-n1
          Bound 3). With [OPERATOR(pre), R1(pre)] planted while pending, apply retry MUST dispatch
          a fresh OPERATOR note, yielding [OPERATOR(pre), R1(pre), OPERATOR(fresh)]."""
        import interface_records
        import keyed_records
        from requirements import content_hash

        r1 = 'operator-first'
        self.config['operators'] = [OPERATOR, r1]
        self.write_config()
        saved_cfg = dict(self.config[CONFIG])
        audit_prefix = 'JJBP staging escape-hatch acceptance by '
        journal_dir = self.project_path / '.interface-requests'

        def receipt_for(op_id):
            return journal_dir / (content_hash({'operation_id': op_id}) + '.json')

        def audit_comments(row_id):
            row = next(r for r in self.natives[PROGRAM].rows if r['id'] == row_id)
            return [c for c in row.get('comments', [])
                    if isinstance(c, dict) and str(c.get('text', '')).startswith(audit_prefix)]

        real_atomic = keyed_records.atomic

        def setup_pending_with_pre_op_and_r1(key, op_id):
            self.config[CONFIG] = dict(saved_cfg)
            self.write_config()
            draft = self.success('propose', self.draft(key=key, operation_id=op_id + '-prop'))
            self.config.pop(CONFIG, None)
            self.write_config()
            accept_body = {
                'schema_version': 1, 'operation': 'accept', 'operation_id': op_id,
                'key': key, 'revision': 1, 'record_sha256': draft['sha256'],
                'acceptance_state': 'accepted', 'acceptance': acceptance(),
            }

            def kill_before_complete(path, data, *a, **kw):
                if isinstance(data, dict) and data.get('status') == 'complete' and data.get('operation') == 'accept':
                    raise RuntimeError('kill before complete receipt')
                return real_atomic(path, data, *a, **kw)

            with patch.object(keyed_records, 'atomic', side_effect=kill_before_complete):
                with self.assertRaisesRegex(RuntimeError, 'kill before complete receipt'):
                    self._run_interface_apply(OPERATOR, accept_body)

            rcpt_path = receipt_for(op_id)
            rcpt = json.loads(rcpt_path.read_text(encoding='utf-8'))
            self.assertEqual('pending', rcpt['status'])
            note = interface_records._escape_hatch_audit_note(rcpt['staging_escape_audit'])
            pre_op = self.natives[PROGRAM].add_comment(draft['native_id'], note, OPERATOR)
            pre_r1 = self.natives[PROGRAM].add_comment(draft['native_id'], note, r1)
            return draft, accept_body, rcpt_path, pre_op, pre_r1

        def assert_fresh_operator_note(row_id, pre_op, pre_r1):
            notes = audit_comments(row_id)
            self.assertEqual([OPERATOR, r1, OPERATOR], [c['author'] for c in notes], notes)
            self.assertEqual(pre_op['id'], notes[0]['id'])
            self.assertEqual(pre_r1['id'], notes[1]['id'])
            self.assertNotIn(notes[2]['id'], {pre_op['id'], pre_r1['id']})

        try:
            # H4-apply: old-shape core-reconcile receipt (reconciliation.actor=r1,
            # no staging_audit_repaired_by, no staging_audit_excluded_comment_ids).
            with self.subTest(shape='old-shape-core-reconcile'):
                key, op_id = 'iface.r15zm6a.v1', 'r15-s1-zm6a-core'
                draft, accept_body, rcpt_path, pre_op, pre_r1 = setup_pending_with_pre_op_and_r1(key, op_id)
                with patch.object(interface_records, '_ensure_escape_hatch_audit_comment',
                                  side_effect=RuntimeError('cut after core complete')):
                    with self.assertRaisesRegex(RuntimeError, 'cut after core complete'):
                        self._run_interface_reconcile(
                            r1, op_id, disposition='complete', issue_id=draft['native_id'], reason='zm6a core',
                        )
                old_rcpt = json.loads(rcpt_path.read_text(encoding='utf-8'))
                old_rcpt.pop('staging_audit_repaired_by', None)
                old_rcpt.pop('staging_audit_excluded_comment_ids', None)
                self.assertEqual(r1, (old_rcpt.get('reconciliation') or {}).get('actor'))
                rcpt_path.write_text(json.dumps(old_rcpt, ensure_ascii=False, sort_keys=True), encoding='utf-8')

                self._run_interface_apply(OPERATOR, accept_body)
                assert_fresh_operator_note(draft['native_id'], pre_op, pre_r1)
                rewritten = json.loads(rcpt_path.read_text(encoding='utf-8'))
                self.assertEqual(r1, rewritten.get('staging_audit_repaired_by'))
                self.assertNotIn('staging_audit_excluded_comment_ids', rewritten)

            # Old-shape takeover receipt (staging_audit_repaired_by=r1, no excluded field).
            with self.subTest(shape='old-shape-takeover'):
                key, op_id = 'iface.r15zm6b.v1', 'r15-s1-zm6a-takeover'
                draft, accept_body, rcpt_path, pre_op, pre_r1 = setup_pending_with_pre_op_and_r1(key, op_id)
                with patch.object(interface_records, '_ensure_escape_hatch_audit_comment',
                                  side_effect=RuntimeError('cut after core complete')):
                    with self.assertRaisesRegex(RuntimeError, 'cut after core complete'):
                        self._run_interface_reconcile(
                            r1, op_id, disposition='complete', issue_id=draft['native_id'], reason='zm6a takeover',
                        )
                old_rcpt = json.loads(rcpt_path.read_text(encoding='utf-8'))
                old_rcpt.pop('reconciliation', None)
                old_rcpt['staging_audit_repaired_by'] = r1
                old_rcpt.pop('staging_audit_excluded_comment_ids', None)
                rcpt_path.write_text(json.dumps(old_rcpt, ensure_ascii=False, sort_keys=True), encoding='utf-8')

                self._run_interface_apply(OPERATOR, accept_body)
                assert_fresh_operator_note(draft['native_id'], pre_op, pre_r1)
                rewritten = json.loads(rcpt_path.read_text(encoding='utf-8'))
                self.assertEqual(r1, rewritten.get('staging_audit_repaired_by'))
                self.assertNotIn('staging_audit_excluded_comment_ids', rewritten)

            # H5-apply: malformed staging_audit_excluded_comment_ids shapes treated as old-shape.
            malformed_shapes = (
                ('empty-str', ['']),
                ('int-item', [5]),
                ('bare-str', 'c-1'),
                ('null', None),
                ('dict', {}),
                ('nested-list', [['c-1']]),
                ('bool-item', [True]),
            )
            for idx, (tag, bad_val) in enumerate(malformed_shapes):
                with self.subTest(shape=f'malformed-{tag}'):
                    key, op_id = f'iface.r15zm6m{idx}.v1', f'r15-s1-zm6a-malformed-{idx}'
                    draft, accept_body, rcpt_path, pre_op, pre_r1 = setup_pending_with_pre_op_and_r1(key, op_id)
                    with patch.object(interface_records, '_ensure_escape_hatch_audit_comment',
                                      side_effect=RuntimeError('cut after core complete')):
                        with self.assertRaisesRegex(RuntimeError, 'cut after core complete'):
                            self._run_interface_reconcile(
                                r1, op_id, disposition='complete', issue_id=draft['native_id'], reason=f'zm6a {tag}',
                            )
                    bad_rcpt = json.loads(rcpt_path.read_text(encoding='utf-8'))
                    bad_rcpt.pop('staging_audit_repaired_by', None)
                    bad_rcpt['staging_audit_excluded_comment_ids'] = bad_val
                    rcpt_path.write_text(json.dumps(bad_rcpt, ensure_ascii=False, sort_keys=True), encoding='utf-8')

                    self._run_interface_apply(OPERATOR, accept_body)
                    assert_fresh_operator_note(draft['native_id'], pre_op, pre_r1)
        finally:
            self.config['operators'] = [OPERATOR]
            self.config[CONFIG] = dict(saved_cfg)
            self.write_config()

    def test_r15_zm1_reconcile_excluded_ids_contextvar_reset(self):
        """ci-r15-green optional hygiene pin (kills Z-M1: dropping reset(token) at
        interface_records.py:1443): _RECONCILE_EXCLUDED_IDS MUST be None after reconcile
        returns normally AND after core.reconcile raises following confirm()."""
        import interface_records
        import keyed_records
        from requirements import content_hash

        r1 = 'operator-first'
        self.config['operators'] = [OPERATOR, r1]
        self.write_config()
        saved_cfg = dict(self.config[CONFIG])
        journal_dir = self.project_path / '.interface-requests'

        def receipt_for(op_id):
            return journal_dir / (content_hash({'operation_id': op_id}) + '.json')

        real_atomic = keyed_records.atomic

        def setup_pending_with_r1(key, op_id):
            self.config[CONFIG] = dict(saved_cfg)
            self.write_config()
            draft = self.success('propose', self.draft(key=key, operation_id=op_id + '-prop'))
            self.config.pop(CONFIG, None)
            self.write_config()
            accept_body = {
                'schema_version': 1, 'operation': 'accept', 'operation_id': op_id,
                'key': key, 'revision': 1, 'record_sha256': draft['sha256'],
                'acceptance_state': 'accepted', 'acceptance': acceptance(),
            }

            def kill_before_complete(path, data, *a, **kw):
                if isinstance(data, dict) and data.get('status') == 'complete' and data.get('operation') == 'accept':
                    raise RuntimeError('kill before complete receipt')
                return real_atomic(path, data, *a, **kw)

            with patch.object(keyed_records, 'atomic', side_effect=kill_before_complete):
                with self.assertRaisesRegex(RuntimeError, 'kill before complete receipt'):
                    self._run_interface_apply(OPERATOR, accept_body)

            rcpt_path = receipt_for(op_id)
            rcpt = json.loads(rcpt_path.read_text(encoding='utf-8'))
            self.assertEqual('pending', rcpt['status'])
            note = interface_records._escape_hatch_audit_note(rcpt['staging_escape_audit'])
            pre = self.natives[PROGRAM].add_comment(draft['native_id'], note, r1)
            return draft, pre

        try:
            with self.subTest(outcome='return'):
                tok = interface_records._RECONCILE_EXCLUDED_IDS.set(None)
                try:
                    draft, pre = setup_pending_with_r1('iface.r15zm1a.v1', 'r15-zm1-return')
                    self.assertIsNone(interface_records._RECONCILE_EXCLUDED_IDS.get())
                    rep = self._run_interface_reconcile(
                        r1, 'r15-zm1-return', disposition='complete', issue_id=draft['native_id'], reason='zm1 return',
                    )
                    self.assertTrue(rep.get('reconciled'))
                    self.assertIsNone(interface_records._RECONCILE_EXCLUDED_IDS.get())
                finally:
                    interface_records._RECONCILE_EXCLUDED_IDS.reset(tok)

            with self.subTest(outcome='raise'):
                tok = interface_records._RECONCILE_EXCLUDED_IDS.set(None)
                try:
                    draft, pre = setup_pending_with_r1('iface.r15zm1b.v1', 'r15-zm1-raise')
                    self.assertIsNone(interface_records._RECONCILE_EXCLUDED_IDS.get())
                    seen_in_write = []

                    def fail_core_complete_write(path, data, *a, **kw):
                        if isinstance(data, dict) and data.get('status') == 'complete' and data.get('operation') == 'accept':
                            seen_in_write.append(interface_records._RECONCILE_EXCLUDED_IDS.get())
                            raise RuntimeError('core complete write failed')
                        return real_atomic(path, data, *a, **kw)

                    with patch.object(keyed_records, 'atomic', side_effect=fail_core_complete_write):
                        with self.assertRaisesRegex(RuntimeError, 'core complete write failed'):
                            self._run_interface_reconcile(
                                r1, 'r15-zm1-raise', disposition='complete', issue_id=draft['native_id'], reason='zm1 raise',
                            )
                    self.assertEqual([[pre['id']]], seen_in_write)
                    self.assertIsNone(interface_records._RECONCILE_EXCLUDED_IDS.get())
                finally:
                    interface_records._RECONCILE_EXCLUDED_IDS.reset(tok)
        finally:
            self.config['operators'] = [OPERATOR]
            self.config[CONFIG] = dict(saved_cfg)
            self.write_config()
