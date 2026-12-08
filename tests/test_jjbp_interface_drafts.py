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

    def _run_interface_apply(self, actor, body):
        import admin
        import contextlib

        payload_file = self.root / f'apply-{body["operation_id"]}.json'
        payload_file.write_text(json.dumps(body), encoding='utf-8')
        out = io.StringIO()
        argv = ['admin.py', '--root', str(self.root), 'interface-apply', PROGRAM,
                '--actor', actor, '--file', str(payload_file)]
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

    def _seed_post_rollback_lineage(self):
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

        # Promote the staging coordinator to a configured operator so target-only would admit rev 2.
        self.config['operators'].append(ACTOR)
        self.write_config()
        return rev2

    def test_absent_setting_refuses_web_accept_across_lineage_case_b(self):
        # Case B: rev 1 staged by staging coordinator; setting removed; rev 2 authored through
        # operator route; staging coordinator later promoted; web accept of rev 2 is REFUSED.
        rev2 = self._seed_post_rollback_lineage()
        self.refused('accept', self.accept_body(rev2, operation_id='web-accept-case-b'),
                     route='web', message='provenance')
        read = self.success('get', rev2['key'], route='web')
        self.assertEqual(2, read['proposed']['revision'])
        self.assertEqual(rev2['sha256'], read['proposed']['sha256'])
        self.assertIsNone(read['record'])

    def test_absent_setting_case_c_refuses_web_accept_and_allows_interface_apply_escape_hatch(self):
        # Case C: on the same lineage, web accept is REFUSED, while admin.py interface-apply
        # by a configured operator ACCEPTS (the audited escape hatch).
        rev2 = self._seed_post_rollback_lineage()
        self.refused('accept', self.accept_body(rev2, operation_id='web-accept-case-c'),
                     route='web', message='provenance')
        accepted = self._run_interface_apply(OPERATOR, {
            'schema_version': 1, 'operation': 'accept', 'operation_id': 'host-accept-case-c',
            'key': rev2['key'], 'revision': rev2['revision'], 'record_sha256': rev2['sha256'],
            'acceptance_state': 'accepted', 'acceptance': acceptance(),
        })
        self.assertEqual('accepted', accepted['state'])
        self.assertEqual(3, accepted['revision'])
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
