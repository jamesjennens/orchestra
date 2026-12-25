"""kittrial-5bb.750 slice 2e: the merge-gate setting's authority, storage and backup (M54, M55, M68).

The record is ``<project>/.merge-gate.json``, written by ``merge_gate.write`` under the
project lock; the host setter is ``admin.py merge-gate`` (a listed operator), the web
setter is ``gate-set`` (a session ``project.admin``). The coordination backup carries it
as a record or as the damaged bytes verbatim, so a damaged setting reads ON after a
restore. The backup tests follow tests/test_claiming.py: ``backup_project`` with the
native sync stubbed, then ``restore_coordination``.

Fail first: ``merge_gate`` is imported under a guard and each setUp asserts it.
"""
import base64
import contextlib
import hashlib
import importlib
import json
import os
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

KIT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(KIT), str(KIT / 'tests')]
import coordination  # noqa: E402

try:
    merge_gate = importlib.import_module('merge_gate')
except ImportError:
    merge_gate = None
MARK = '(kittrial-5bb.750)'
GATE = '.merge-gate.json'
TRIM = ("the previous setting's set_by/set_at was changed to fit the file: cut to 200 characters, "
        'or a lone surrogate replaced with U+FFFD')


def present(test):
    test.assertIsNotNone(merge_gate, 'merge_gate module is missing ' + MARK)


def record(value=False, set_by='ops', set_at='2026-12-23T00:00:00Z', set_via='host', previous=None):
    return {'schema_version': 1, 'premerge_requires_head': value, 'set_by': set_by, 'set_at': set_at,
            'set_via': set_via, 'previous': previous}


def compact_4096():
    """M55's live-valid record: compact separators, off, padded through set_by to exactly 4096 bytes."""
    base = record(False, set_by='')
    text = json.dumps(base, separators=(',', ':'))
    padded = dict(base, set_by='x' * (4096 - len(text.encode('utf-8'))))
    data = json.dumps(padded, separators=(',', ':')).encode('utf-8')
    assert len(data) == 4096
    return data


SURROGATE = json.dumps(record(False, set_by='SURROGATE')).replace('SURROGATE', '\\ud800').encode('ascii')


#: r2 addendum 1 (MUST 14): ``admin.py`` takes only an absolute Linux root path (``admin.root_path``),
#: so the host setter, a POSIX host command, cannot run on Windows.
POSIX_HOST = unittest.skipIf(os.name == 'nt', 'the host setter (admin.py merge-gate) needs an absolute '
                             'Linux root path (admin.root_path): a POSIX host command')


class SettingCase(unittest.TestCase):
    def setUp(self):
        present(self)
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.project = self.root / 'projects' / 'pp'
        (self.project / '.beads').mkdir(parents=True)
        (self.project / '.beads' / 'metadata.json').write_text('{}')
        (self.root / 'deployment.private.json').write_text(json.dumps(
            {'password': 'fixture', 'port': '1', 'unit': 'none', 'operators': ['ops']}))
        self.path = self.project / GATE

    def admin(self, *args, operators=None):
        if operators is not None:
            (self.root / 'deployment.private.json').write_text(json.dumps(
                {'password': 'fixture', 'port': '1', 'unit': 'none', 'operators': operators}))
        env = dict(os.environ, PYTHONPATH=str(KIT))
        return subprocess.run([sys.executable, str(KIT / 'admin.py'), '--root', str(self.root), 'merge-gate',
                               '--project', 'pp'] + list(args), capture_output=True, text=True,
                              encoding='utf-8', errors='replace', timeout=120, env=env)


class RecordTests(SettingCase):
    def test_record_has_exactly_its_keys_and_moves_the_old_value_to_previous(self):
        first = merge_gate.write(self.project, True, 'ops', 'host', at='2026-12-23T01:00:00Z')
        stored = json.loads(self.path.read_text())
        self.assertEqual(set(stored), {'schema_version', 'premerge_requires_head', 'set_by', 'set_at', 'set_via',
                                       'previous'})
        self.assertEqual((first['old_value'], first['old_source']), (False, 'default'))
        merge_gate.write(self.project, False, 'ops2', 'web', at='2026-12-23T02:00:00Z')
        stored = json.loads(self.path.read_text())
        self.assertEqual(stored['previous'], {'premerge_requires_head': True, 'set_by': 'ops',
                                              'set_at': '2026-12-23T01:00:00Z', 'set_via': 'host'})
        self.assertEqual(merge_gate.settings(self.project), {'premerge_requires_head': False, 'source': 'record'})

    def test_surrogate_after_the_200th_character_is_refused_before_any_write(self):
        """M68 (b): the full actor is checked before the cut."""
        before = self.path.exists()
        writes = []
        with patch.object(coordination, 'atomic', side_effect=lambda *a, **kw: writes.append(a)):
            with self.assertRaises(ValueError) as caught:
                merge_gate.write(self.project, True, 'a' * 200 + '\ud800', 'host')
        self.assertEqual(str(caught.exception), 'the actor name cannot be stored as UTF-8',
                         'the actor was cut before its UTF-8 check (M68)')
        self.assertEqual(writes, [])
        self.assertEqual(self.path.exists(), before)

    def test_the_byte_bound_at_the_writer(self):
        """r7 item 4: all 16 combinations fit; 3815 (false/false host/host) and 3814 (the flip) exactly."""
        control = '\u0001' * 200
        sizes = {}
        for new in (False, True):
            for old in (False, True):
                for new_via in ('host', 'web'):
                    for old_via in ('host', 'web'):
                        self.path.write_text(json.dumps(record(old, set_by=control, set_at=control, set_via=old_via)))
                        answer = merge_gate.write(self.project, new, control, new_via, at='2026-12-23T00:00:00Z')
                        data = self.path.read_bytes()
                        self.assertLessEqual(len(data), 4096)
                        self.assertEqual(merge_gate.classify(data)[0], json.loads(data))
                        self.assertFalse(answer['previous_trimmed'])
                        sizes[(new, old, new_via, old_via)] = len(data)
        self.assertEqual(sizes[(False, False, 'host', 'host')], 3815)
        self.assertEqual(sizes[(True, False, 'host', 'host')], 3814)
        self.assertEqual(max(sizes.values()), 3815)


class SetterAfterRestoredRecordTests(SettingCase):
    """M68: every setter change after a restored live-valid record fits, and says it trimmed."""

    def check_trimmed(self, answer, actor):
        stored = json.loads(self.path.read_bytes())
        self.assertLessEqual(len(self.path.read_bytes()), 4096)
        self.assertEqual(merge_gate.settings(self.project)['source'], 'record')
        self.assertEqual(stored['set_by'], actor)
        self.assertIs(answer['previous_trimmed'], True, 'the setter did not say it trimmed (M68)')
        self.assertEqual(answer.get('warning'), TRIM)
        return stored

    def host_set(self, value):
        result = self.admin('--requires-head', value, '--actor', 'ops')
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout.splitlines()[-1]), result

    @POSIX_HOST
    def test_host_setter_after_the_m55_record_and_a_second_change(self):
        self.path.write_bytes(compact_4096())
        self.assertEqual(merge_gate.settings(self.project), {'premerge_requires_head': False, 'source': 'record'})
        answer, result = self.host_set('on')
        stored = self.check_trimmed(answer, 'ops')
        self.assertIn(TRIM, result.stderr)
        self.assertEqual(len(stored['previous']['set_by']), 200, 'the previous set_by was not fitted (M68)')
        self.assertTrue(stored['previous']['set_by'].endswith('…'))
        self.assertEqual(stored['previous']['premerge_requires_head'], False)
        answer, _ = self.host_set('off')
        stored = json.loads(self.path.read_text())
        self.assertIs(answer['previous_trimmed'], False)
        self.assertEqual(stored['previous']['set_by'], 'ops')
        self.assertIs(stored['previous']['premerge_requires_head'], True)

    @POSIX_HOST
    def test_host_setter_after_the_surrogate_record(self):
        self.path.write_bytes(SURROGATE)
        self.assertEqual(merge_gate.settings(self.project)['source'], 'record')
        answer, _ = self.host_set('on')
        stored = self.check_trimmed(answer, 'ops')
        self.assertEqual(stored['previous']['set_by'], '�', 'the surrogate was not replaced (M68)')
        self.path.read_bytes().decode('utf-8')

    @POSIX_HOST
    def test_host_setter_after_a_long_set_at(self):
        self.path.write_text(json.dumps(record(False, set_at='t' * 3000)))
        answer, _ = self.host_set('on')
        stored = self.check_trimmed(answer, 'ops')
        self.assertEqual(len(stored['previous']['set_at']), 200)
        self.assertTrue(stored['previous']['set_at'].endswith('…'))

    def test_web_writer_after_the_restored_records(self):
        """The web gate-set writes the session's user id through the same writer (set_via web)."""
        import web_merge_slot
        for label, data in (('m55', compact_4096()), ('surrogate', SURROGATE),
                            ('set_at', json.dumps(record(False, set_at='t' * 3000)).encode())):
            with self.subTest(record=label):
                self.path.write_bytes(data)
                result = web_merge_slot.apply({'operation': 'gate-set', 'premerge_requires_head': True},
                                              'usr_admin', None, self.project, 'op-%s' % label)
                self.assertIs(result['previous_trimmed'], True, 'the web setter did not say it trimmed (M68)')
                stored = self.check_trimmed(result['setting'], 'usr_admin')
                self.assertEqual(stored['set_via'], 'web')

    def test_host_actor_that_cannot_be_stored(self):
        """M68 (c): the UTF-8 sentence, before the operator list, and the file unchanged."""
        self.path.write_text(json.dumps(record(False)))
        before = self.path.read_bytes()
        result = self.admin('--requires-head', 'on', '--actor', 'ops\udcff')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('the actor name cannot be stored as UTF-8', result.stderr,
                      'the operator list was checked before the actor encoding (M68)')
        self.assertEqual(self.path.read_bytes(), before)
        import admin
        writes = []
        with patch.object(sys, 'argv', ['admin.py', '--root', str(self.root), 'merge-gate', '--project', 'pp',
                                        '--requires-head', 'on', '--actor', 'ops\udcff']), \
                patch.object(coordination, 'atomic', side_effect=lambda *a, **kw: writes.append(a)):
            with self.assertRaises((ValueError, SystemExit)) as caught:
                admin.main()
        self.assertIn('the actor name cannot be stored as UTF-8', str(caught.exception))
        self.assertEqual(writes, [], 'a writer ran for an unstorable actor (M68)')



class ActorCheckOrderTests(SettingCase):
    """ANSWER-k750s2-2: the merge-gate UTF-8 actor check runs before the .454 trust-boundary loop.

    Accepted for merge-gate only, on three conditions, one test each: the same exit status
    as the trust boundary's refusal; nothing read or written before the refusal; and every
    other command keeps base's order.
    """
    BAD = 'ops\udcff'

    def run_admin(self, *args):
        env = dict(os.environ, PYTHONPATH=str(KIT))
        return subprocess.run([sys.executable, str(KIT / 'admin.py'), '--root', str(self.root)] + list(args),
                              capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=120,
                              env=env)

    def test_same_exit_status_as_the_trust_boundary_refusal(self):
        mine = self.admin('--requires-head', 'on', '--actor', self.BAD)
        boundary = self.run_admin('coordinator-rules', 'on', '--rule', 'coordinator_writes', '--actor', self.BAD)
        self.assertIn('the actor name cannot be stored as UTF-8', mine.stderr)
        self.assertIn('Invalid operator identity', boundary.stderr)
        self.assertNotEqual(mine.returncode, 0)
        self.assertEqual(mine.returncode, boundary.returncode,
                         'the merge-gate actor refusal changed the exit status (ANSWER-k750s2-2)')
        self.assertEqual((mine.stderr.startswith('ValueError: '), mine.stdout),
                         (boundary.stderr.startswith('ValueError: '), boundary.stdout))

    def test_nothing_is_read_or_written_before_the_refusal(self):
        import builtins
        import io
        import admin
        self.path.write_text(json.dumps(record(False)))
        before = {str(path): (path.stat().st_mtime_ns, path.read_bytes()) for path in self.root.rglob('*')
                  if path.is_file()}
        touched = []
        real_open, real_os_open = builtins.open, os.open

        def spy_open(file, *args, **kwargs):
            if str(self.root) in str(file):
                touched.append(('open', str(file)))
            return real_open(file, *args, **kwargs)

        def spy_os_open(file, *args, **kwargs):
            if str(self.root) in str(file):
                touched.append(('os.open', str(file)))
            return real_os_open(file, *args, **kwargs)

        def forbidden(name):
            def call(*args, **kwargs):
                touched.append((name, args))
                raise AssertionError('%s ran before the actor refusal' % name)
            return call
        with patch.object(sys, 'argv', ['admin.py', '--root', str(self.root), 'merge-gate', '--project', 'pp',
                                        '--requires-head', 'on', '--actor', self.BAD]), \
                patch.object(builtins, 'open', spy_open), patch.object(io, 'open', spy_open), \
                patch.object(os, 'open', spy_os_open), \
                patch.object(admin, 'root_path', forbidden('root_path')), \
                patch.object(admin, 'project_dir', forbidden('project_dir')), \
                patch.object(admin, 'operators', forbidden('operators')), \
                patch.object(merge_gate, 'settings', forbidden('merge_gate.settings')), \
                patch.object(coordination, 'atomic', forbidden('coordination.atomic')):
            with self.assertRaises(ValueError) as caught:
                admin.main()
        self.assertEqual(str(caught.exception), 'the actor name cannot be stored as UTF-8')
        self.assertEqual(touched, [], 'something was read or written before the refusal (ANSWER-k750s2-2)')
        after = {str(path): (path.stat().st_mtime_ns, path.read_bytes()) for path in self.root.rglob('*')
                 if path.is_file()}
        self.assertEqual(after, before)

    def test_every_other_command_keeps_the_trust_boundary_first(self):
        # Another command with the same unstorable actor: the .454 sentence, never the new one.
        other = self.run_admin('coordinator-rules', 'on', '--rule', 'coordinator_writes', '--actor', self.BAD)
        self.assertIn('Invalid operator identity', other.stderr)
        self.assertNotIn('cannot be stored as UTF-8', other.stderr,
                         'the UTF-8 check moved ahead of the trust boundary for another command (ANSWER-k750s2-2)')
        # merge-gate itself with a storable name the boundary refuses: still the boundary's answer.
        for actor in ('ops\u00e9', 'usr_0123456789abcdef'):
            with self.subTest(actor=actor):
                answer = self.admin('--requires-head', 'on', '--actor', actor)
                self.assertNotEqual(answer.returncode, 0)
                self.assertIn('Invalid operator identity', answer.stderr)
                self.assertNotIn('cannot be stored as UTF-8', answer.stderr)
        # And the code: the new check names merge-gate alone, and sits immediately before the loop.
        source = (KIT / 'admin.py').read_text(encoding='utf-8')
        start = source.index("    if args.command=='merge-gate':\n        # kittrial-5bb.750 (r6 item 8)")
        loop = source.index('    from reserved_comments import refuse_http_actor\n', start)
        block = source[start:loop]
        self.assertEqual(block.count('args.command'), 1)
        self.assertNotIn('root', block.replace('trust boundary', ''))


class HostSetterAuthorityTests(SettingCase):
    @POSIX_HOST
    def test_listed_operator_succeeds_and_others_are_refused(self):
        result = self.admin('--requires-head', 'on', '--actor', 'ops')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(merge_gate.settings(self.project)['premerge_requires_head'], True)
        before = self.path.read_bytes()
        refused = self.admin('--requires-head', 'off', '--actor', 'w1')
        self.assertNotEqual(refused.returncode, 0)
        self.assertEqual(self.path.read_bytes(), before)
        unreadable = self.admin('--requires-head', 'off', '--actor', 'ops', operators=5)
        self.assertNotEqual(unreadable.returncode, 0)
        self.assertEqual(self.path.read_bytes(), before)


@unittest.skipIf(os.name == 'nt', 'the coordination backup takes the project lock with fcntl')
class BackupRestoreTests(unittest.TestCase):
    """M55: the setting survives a backup and restore, damage included, and damage by size alone."""

    def setUp(self):
        present(self)
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.source = self.root / 'projects' / 'source'
        self.destination = self.root / 'projects' / 'destination'
        self.source.mkdir(parents=True)
        self.destination.mkdir()
        (self.root / 'backups' / 'source').mkdir(parents=True)
        self.bundle = self.root / 'backups' / 'source.coordination.json'
        fake = types.SimpleNamespace(flock=lambda *a, **k: None, LOCK_EX=2, LOCK_NB=4, LOCK_UN=8, LOCK_SH=1)
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch.dict(sys.modules, {'fcntl': fake}))
        import admin
        self.admin = admin
        for name, value in (('backup_lifecycle_void_family', {}), ('restore_lifecycle_void_family', False)):
            stack.enter_context(patch.object(admin, name, return_value=value))

    def round_trip(self, data):
        if data is not None:
            (self.source / GATE).write_bytes(data)
        with patch.object(self.admin, 'run_bd', return_value='synced'):
            self.admin.backup_project(self.root, 'source')
        entry = json.loads(self.bundle.read_text(encoding='utf-8'))['files'].get(GATE)
        self.admin.restore_coordination(self.root, 'source', 'destination')
        return entry

    def restored(self):
        return merge_gate.settings(self.destination)

    def test_valid_true_restores_as_a_record(self):
        entry = self.round_trip(json.dumps(record(True)).encode())
        self.assertEqual(entry, record(True), '.merge-gate.json left out of the backup (M55)')
        self.assertEqual(self.restored(), {'premerge_requires_head': True, 'source': 'record'})

    def test_damaged_files_restore_byte_for_byte_and_read_on(self):
        for label, data in (('bad json', b'{not json'), ('not utf-8', b'\xff\xfe{')):
            with self.subTest(case=label):
                (self.destination / GATE).unlink(missing_ok=True)
                entry = self.round_trip(data)
                self.assertIn(set(entry), ({'text'}, {'base64'}))
                self.assertEqual((self.destination / GATE).read_bytes(), data,
                                 'a damaged setting restored as something else (M55)')
                self.assertEqual(self.restored()['source'], 'damaged')
                self.assertIs(self.restored()['premerge_requires_head'], True)

    def test_damaged_by_size_alone(self):
        data = json.dumps(record(False)).encode() + b' ' * (5000 - len(json.dumps(record(False))))
        (self.source / GATE).write_bytes(data)
        self.assertEqual(merge_gate.settings(self.source)['source'], 'damaged')
        entry = self.round_trip(None)
        self.assertEqual(set(entry), {'text'}, 'the collector classified by parsing alone (M55)')
        self.assertEqual(hashlib.sha256((self.destination / GATE).read_bytes()).hexdigest(),
                         hashlib.sha256(data).hexdigest())
        self.assertEqual(self.restored()['source'], 'damaged', 'damage by size restored as valid off (M55)')

    def test_live_valid_record_that_grows_when_reserialized(self):
        data = compact_4096()
        self.assertEqual(merge_gate.classify(data)[0]['premerge_requires_head'], False)
        entry = self.round_trip(data)
        self.assertEqual(entry, {'text': data.decode('utf-8')},
                         'the collector carried a record that would not read back (M55)')
        self.assertEqual((self.destination / GATE).read_bytes(), data)
        self.assertEqual(self.restored(), {'premerge_requires_head': False, 'source': 'record'})

    def test_live_valid_record_that_cannot_be_reencoded(self):
        entry = self.round_trip(SURROGATE)
        self.assertEqual(entry, {'text': SURROGATE.decode('ascii')}, 'the collector let the encoding fail (M55)')
        self.assertEqual((self.destination / GATE).read_bytes(), SURROGATE)
        self.assertEqual(self.restored(), {'premerge_requires_head': False, 'source': 'record'})

    def test_candidate_serialization_seam(self):
        (self.source / GATE).write_text(json.dumps(record(False)))
        with patch.object(merge_gate, '_serialized', side_effect=ValueError('no candidate')):
            entry = merge_gate.backup_record(self.source)
        self.assertEqual(set(entry), {'text'}, 'the collector let a failure to produce bytes escape (M55)')

    def test_hand_built_entries_are_refused_at_validation(self):
        validate = self.admin.validate_coordination_files
        text_entry = json.loads('{"text": "\\ud800"}')
        with self.assertRaises(ValueError) as caught:
            validate({GATE: text_entry})
        self.assertEqual(str(caught.exception), 'the backup text cannot be stored as UTF-8',
                         'restore_record accepted an unencodable text entry (M55)')
        record_entry = json.loads(json.dumps(record(False, set_by='S')).replace('"S"', '"\\ud800"'))
        with self.assertRaises(ValueError) as caught:
            validate({GATE: record_entry})
        self.assertEqual(str(caught.exception), 'the record cannot be stored as UTF-8')
        big = record(False, set_by='x' * 4090)
        with self.assertRaises(ValueError) as caught:
            validate({GATE: big})
        self.assertIn('would not read back as itself', str(caught.exception))
        for bad in ([1], 'x', {'text': 5}, {'base64': '%%%'}, {'text': 'a', 'base64': 'YQ=='}):
            with self.subTest(entry=bad):
                with self.assertRaises(ValueError):
                    validate({GATE: bad})
        validate({GATE: record(True)})
        validate({GATE: {'text': 'x'}})
        validate({GATE: {'base64': base64.b64encode(b'\xff').decode()}})

    def test_absent_stays_absent(self):
        entry = self.round_trip(None)
        self.assertIsNone(entry)
        self.assertFalse((self.destination / GATE).exists())
        self.assertEqual(self.restored(), {'premerge_requires_head': False, 'source': 'default'})


try:
    import k750_support as k
except ImportError:  # pragma: no cover
    k = None


@unittest.skipIf(k is None or k.endpoint is None, 'endpoint imports fcntl (POSIX-only)')
class WebSetterTests(unittest.TestCase):
    """2e web: a session project.admin sets it; other principals and descriptors are refused (M54)."""

    def setUp(self):
        present(self)
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root, self.project = k.make_root(directory.name)
        self.native = k.Native(k.Review().rows)
        self.answers = []
        self.harness, self.owner = k.web_harness(self, self.root, self.native, capture=self.answers)
        self.path = self.project / GATE

    def gate_set(self, token, value=True, key='gs-1'):
        return self.harness.request('POST', '/v1/projects/pp/merge-gate', {'premerge_requires_head': value},
                                    token=token, key=k.idempotency_key(key))

    def events(self):
        return [e for e in self.harness.service.state['audit']
                if e['action'] == 'merge-slot.gate-set' and e['outcome'] == 'committed']

    def test_session_admin_sets_and_the_event_names_old_and_new(self):
        reply = self.gate_set(self.owner)
        self.assertEqual(reply.status, 200, reply.data)
        stored = json.loads(self.path.read_text())
        self.assertIs(stored['premerge_requires_head'], True)
        self.assertEqual(stored['set_via'], 'web')
        self.assertTrue(stored['set_by'])
        events = self.events()
        self.assertEqual(len(events), 1)
        self.assertEqual((events[0]['old_value'], events[0]['new_value'], events[0]['previous_trimmed']),
                         (False, True, False))

    def test_other_principals_are_refused(self):
        harness, owner = self.harness, self.owner
        uid = harness.create_account(owner, 'gate-coordinator', 'gate-password-1')
        self.assertEqual(harness.request('PUT', '/v1/projects/pp/members/' + uid, {'role': 'coordinator'},
                                         token=owner).status, 200)
        coordinator = harness.login('gate-coordinator', 'gate-password-1')[0]
        agent = harness.request('POST', '/v1/agents', {'name': 'Gate agent', 'working_directory': '/tmp/gate-agent',
                                                      'projects': ['pp']}, token=owner)
        self.assertEqual(agent.status, 201, agent.data)
        agent_token = agent.data['credential']['secret']
        for label, token in (('coordinator', coordinator), ('agent', agent_token)):
            with self.subTest(principal=label):
                reply = self.gate_set(token, key='gs-' + label)
                self.assertEqual(reply.status, 403, reply.data)
                self.assertFalse(self.path.exists())
        self.assertEqual(self.events(), [])

    def test_endpoint_refuses_a_verified_non_session_admin_fresh_and_replayed(self):
        """M54: the endpoint's session-only list holds gate-set.

        No credential can hold project.admin today (CREDENTIAL_FORBIDDEN_CAPABILITIES), so the
        descriptor is made VERIFIED by stubbing the endpoint's verification and run_guarded's
        live check (which answers as the owner's own session): the session-only rule must
        still refuse it, fresh and on an exact replay of the same operation id.
        """
        self.assertEqual(self.gate_set(self.owner, value=False, key='gs-seed').status, 200)
        request = next(r for r, _a in reversed(self.answers) if r.get('action') == 'web-merge-slot')
        before = self.path.read_bytes()
        forged = dict(request, args=[json.dumps({'operation': 'gate-set', 'premerge_requires_head': True})],
                      operation_id='non-session-op',
                      authority=dict(request['authority'], via='credential', credential_id='cred_x',
                                     session_hash=None))
        import http_authority
        real_decide = http_authority.decide
        session = dict(request['authority'])

        def live_decide(state, descriptor, **kwargs):
            # run_guarded's live check of the forged descriptor answers as the owner's own
            # session would: only the endpoint's session-only list is left to refuse it.
            if descriptor.get('credential_id') == 'cred_x':
                descriptor = {key: value for key, value in session.items() if key not in ('store', 'lock')}
            return real_decide(state, descriptor, **kwargs)
        with patch.object(k.endpoint, 'verified_web_authority', return_value=True), \
                patch.object(http_authority, 'decide', live_decide):
            for attempt in ('fresh', 'replay'):
                with self.subTest(attempt=attempt):
                    answer = k.replay_direct(self.root, self.native, forged, self.harness)
                    self.assertEqual(answer.get('merge_slot_status'), 403,
                                     'a non-session admin changed the setting (M54) %r' % answer)
                    self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(len(self.events()), 1)

    def test_descriptor_naming_coordinate_is_refused(self):
        self.assertEqual(self.gate_set(self.owner, value=False, key='gs-seed2').status, 200)
        request = next(r for r, _a in reversed(self.answers) if r.get('action') == 'web-merge-slot')
        before = self.path.read_bytes()
        forged = dict(request, args=[json.dumps({'operation': 'gate-set', 'premerge_requires_head': True})],
                      operation_id='coordinate-op',
                      authority=dict(request['authority'], capability='coordinate'))
        answer = k.replay_direct(self.root, self.native, forged, self.harness)
        self.assertNotEqual(answer.get('returncode'), 0, answer)
        self.assertEqual(self.path.read_bytes(), before)


if __name__ == '__main__':
    unittest.main()
