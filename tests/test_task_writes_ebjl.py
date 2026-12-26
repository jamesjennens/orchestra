"""The project setting ``task_writes`` (kittrial-ebjl, slice S2): stored, shown, carried, and asked by nothing.

The setting is ``open`` or ``held``. This kit has no guard for ``held``, so it cannot be set, and a file that says
it all the same (or a damaged one) is kept, reads as ``held`` and is shown as not enforced. No write of a task
asks for it. ``HostTodayTests`` records, against a real bd, what a take-over on the host does today.
"""
import ast
import base64
import contextlib
import importlib
import io
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

KIT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(KIT))
sys.path.insert(0, str(KIT / 'tests'))
import admin
import claiming
import http_service
import test_bd_label_aliases as rb
import test_http_service as web
from test_claim_held import without_inherited_tests
from test_http_web import run_node_module

try:
    task_writes = importlib.import_module('task_writes')
except ImportError:
    task_writes = None

FILE = '.task-writes.json'
REFUSAL = 'This kit does not check who writes to a task yet, so the setting cannot be switched to held.'
NOT_ENFORCED = 'not enforced by this kit'
OPERATOR = 'operator-1'


def record(value='held', **extra):
    """A record as a kit with the guard would write it."""
    return dict({'schema_version': 1, 'task_writes': value, 'set_by': 'owner-1', 'set_at': '2026-12-20T10:00:00Z',
                 'set_via': 'web', 'previous': None, 'history': []}, **extra)


def as_bytes(value):
    # Deliberately not the layout this kit writes, so that a rewrite of the file would show.
    return json.dumps(value, indent=1).encode('utf-8') + b'\n'


#: Files that are no valid record. Each must read as held, and come back from a restore as the same bytes.
DAMAGED = {
    'not JSON': b'not json at all',
    'empty': b'',
    'a list': b'[]',
    'no fields': b'{}',
    'unknown value': as_bytes(record('maybe')),
    'value of another type': as_bytes(record(['open'])),
    'nobody set it': as_bytes(record('open', set_by=None)),
    'a newer schema': as_bytes(record('open', schema_version=2)),
    'schema true': as_bytes(record('open', schema_version=True)),
    'damaged history': as_bytes(record('open', history=[{'task_writes': 'maybe'}])),
    'one field twice': as_bytes(record('held'))[:-2] + b',"task_writes":"open"}',
    'nested too deep': b'{"task_writes":' + b'[' * 100000 + b']' * 100000 + b'}',
    'not UTF-8': b'\xff\xfe\x00broken',
    'half a character': b'{"schema_version":1,"task_writes":"open","set_by":"\\ud800","set_at":"x","set_via":"web"}',
}


class SettingCase(unittest.TestCase):
    def setUp(self):
        if type(self) is not AsBeforeTests:
            self.assertIsNotNone(task_writes, 'the module task_writes is missing')
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.project = self.root / 'projects' / 'pp'
        self.project.mkdir(parents=True)
        self.file = self.project / FILE


class RecordTests(SettingCase):
    def test_no_file_reads_as_open(self):
        self.assertEqual({'task_writes': 'open', 'set_by': None, 'set_at': None, 'set_via': None, 'previous': None,
                          'history': [], 'source': 'default'}, task_writes.read(self.project))
        self.assertFalse(self.file.exists())

    def test_this_kit_says_that_it_has_no_guard(self):
        self.assertIs(False, task_writes.HAS_GUARD)

    def test_held_is_refused_and_nothing_is_written(self):
        with self.assertRaises(ValueError) as caught:
            task_writes.write(self.project, 'held', 'owner-1')
        self.assertEqual(REFUSAL, str(caught.exception))
        self.assertFalse(self.file.exists())
        self.file.write_bytes(as_bytes(record()))
        with self.assertRaises(ValueError):
            task_writes.write(self.project, 'held', 'owner-1')
        self.assertEqual(as_bytes(record()), self.file.read_bytes())

    def test_only_the_two_values_and_a_named_actor_are_taken(self):
        for value in ('maybe', '', None, 1, ['open'], 'Open'):
            with self.subTest(value=value), self.assertRaises(ValueError):
                task_writes.write(self.project, value, 'owner-1')
        for actor in (None, '', '  '):
            with self.subTest(actor=actor), self.assertRaises(ValueError):
                task_writes.write(self.project, 'open', actor)
        self.assertFalse(self.file.exists())

    def test_a_write_says_who_when_and_by_which_route(self):
        first = task_writes.write(self.project, 'open', 'owner-1', via='web', at='2026-12-20T10:00:00Z')
        self.assertEqual(('open', 'owner-1', '2026-12-20T10:00:00Z', 'web', None, 'record'),
                         tuple(first[key] for key in ('task_writes', 'set_by', 'set_at', 'set_via', 'previous', 'source')))
        second = task_writes.write(self.project, 'open', 'operator-1')
        self.assertEqual('host', second['set_via'])
        self.assertRegex(second['set_at'], r'\A\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ\Z')
        self.assertEqual('owner-1', second['previous']['set_by'])
        self.assertEqual([second['previous']], second['history'])
        self.assertEqual(second, task_writes.read(self.project))

    def test_the_history_is_bounded(self):
        for number in range(30):
            task_writes.write(self.project, 'open', 'owner-%d' % number)
        history = task_writes.read(self.project)['history']
        self.assertEqual(['owner-%d' % n for n in range(9, 29)], [entry['set_by'] for entry in history])
        self.assertEqual(20, len(json.loads(self.file.read_text(encoding='utf-8'))['history']))

    def test_a_file_that_says_held_is_kept_and_shown_as_not_enforced(self):
        self.file.write_bytes(as_bytes(record()))
        shown = task_writes.read(self.project)
        self.assertEqual(('held', 'owner-1', 'record'), (shown['task_writes'], shown['set_by'], shown['source']))
        self.assertIn(NOT_ENFORCED, shown.get('warning') or '')
        self.assertEqual(as_bytes(record()), self.file.read_bytes())

    def test_a_damaged_file_reads_as_held_and_says_so(self):
        for name, raw in DAMAGED.items():
            with self.subTest(name):
                self.file.write_bytes(raw)
                shown = task_writes.read(self.project)
                self.assertEqual(('held', 'damaged'), (shown['task_writes'], shown['source']))
                self.assertIn(FILE, shown.get('warning') or '')
                self.assertIn(NOT_ENFORCED, shown.get('warning') or '')
                self.assertEqual(raw, self.file.read_bytes())

    def test_what_is_no_regular_file_reads_as_held(self):
        outside = self.root / 'outside.json'
        outside.write_bytes(as_bytes(record('open')))
        makers = [('a folder', self.file.mkdir, self.file.rmdir),
                  ('a link', lambda: self.file.symlink_to(outside), self.file.unlink),
                  ('a link to nothing', lambda: self.file.symlink_to(self.root / 'missing'), self.file.unlink)]
        if hasattr(os, 'mkfifo'):
            makers.append(('a pipe', lambda: os.mkfifo(self.file), self.file.unlink))
        for name, make, remove in makers:
            with self.subTest(name):
                try:
                    make()
                except OSError as error:  # Windows without the right to make a link
                    self.skipTest(str(error))
                shown = task_writes.read(self.project)
                self.assertEqual(('held', 'damaged'), (shown['task_writes'], shown['source']))
                with self.assertRaises(ValueError):
                    task_writes.backup_record(self.project)
                remove()

    def test_open_can_be_set_over_held_and_over_damage(self):
        for raw in (as_bytes(record()), b'not json'):
            with self.subTest(raw=raw[:12]):
                self.file.write_bytes(raw)
                self.assertNotIn('warning', task_writes.write(self.project, 'open', 'owner-2'))
                self.assertEqual(('open', 'owner-2'), tuple(
                    task_writes.read(self.project)[key] for key in ('task_writes', 'set_by')))

    def test_the_words_go_when_the_kit_has_the_guard(self):
        with mock.patch.object(task_writes, 'HAS_GUARD', True):
            self.assertEqual('held', task_writes.write(self.project, 'held', 'owner-1')['task_writes'])
            self.assertNotIn('warning', task_writes.read(self.project))
            self.file.write_bytes(b'not json')
            self.assertNotIn(NOT_ENFORCED, task_writes.read(self.project).get('warning') or '')


class HostCommandCase(SettingCase):
    def setUp(self):
        super().setUp()
        (self.project / '.beads').mkdir()
        (self.project / '.beads' / 'metadata.json').write_text('{}', encoding='utf-8')
        (self.root / 'deployment.private.json').write_text(json.dumps({'operators': [OPERATOR]}), encoding='utf-8')

    def host(self, *args):
        return subprocess.run([sys.executable, str(KIT / 'admin.py'), '--root', str(self.root), 'project-setting', 'pp',
                               *args], capture_output=True, text=True, encoding='utf-8', timeout=120)


@unittest.skipIf(os.name == 'nt', 'the host command takes the project lock with fcntl')
class AsBeforeTests(HostCommandCase):
    """These pass on a kit without the setting too: that is what they are for."""
    #: What `project-setting PROJECT` printed before this setting existed, byte for byte.
    TODAY = ('{\n  "claiming": "open",\n  "history": [],\n  "previous": null,\n  "set_at": null,\n'
             '  "set_by": null,\n  "set_via": null,\n  "source": "default"\n}\n')

    def test_without_the_new_options_the_output_is_what_it_was(self):
        for raw in (None, as_bytes(record('open')), as_bytes(record()), b'not json'):
            with self.subTest(raw=raw and raw[:12]):
                if raw is not None:
                    self.file.write_bytes(raw)
                read = self.host()
                self.assertEqual((0, self.TODAY, ''), (read.returncode, read.stdout, read.stderr))
        done = self.host('--claiming', 'assigned', '--actor', OPERATOR)
        self.assertEqual(0, done.returncode, done.stderr)
        self.assertEqual('Project claiming setting set to assigned; back up the project after changes.\n%s\n'
                         % json.dumps(claiming.read(self.project), sort_keys=True), done.stdout)


@unittest.skipIf(os.name == 'nt', 'the host command takes the project lock with fcntl')
class HostCommandTests(HostCommandCase):
    def test_show_prints_the_new_setting(self):
        shown = self.host('--show', 'task-writes')
        self.assertEqual(0, shown.returncode, shown.stderr)
        self.assertEqual(task_writes.read(self.project), json.loads(shown.stdout))
        for raw in (as_bytes(record()), b'not json'):
            with self.subTest(raw=raw[:12]):
                self.file.write_bytes(raw)
                shown = self.host('--show', 'task-writes')
                self.assertEqual(0, shown.returncode, shown.stderr)
                self.assertEqual('held', json.loads(shown.stdout)['task_writes'])
                self.assertIn(NOT_ENFORCED, shown.stdout)

    def test_only_a_listed_operator_sets_it(self):
        for actor in (('--actor', 'worker-1'), ()):
            with self.subTest(actor=actor):
                refused = self.host('--task-writes', 'open', *actor)
                self.assertNotEqual(0, refused.returncode)
                self.assertIn('not a server-side configured operator', refused.stderr)
                self.assertFalse(self.file.exists())
        done = self.host('--task-writes', 'open', '--actor', OPERATOR)
        self.assertEqual(0, done.returncode, done.stderr)
        self.assertTrue(done.stdout.startswith(
            'Project task-writes setting set to open; back up the project after changes.\n'), done.stdout)
        self.assertEqual((OPERATOR, 'host', 'record'), tuple(
            task_writes.read(self.project)[key] for key in ('set_by', 'set_via', 'source')))
        self.assertFalse((self.project / claiming.FILENAME).exists())

    def test_held_is_refused_for_an_operator_too(self):
        refused = self.host('--task-writes', 'held', '--actor', OPERATOR)
        self.assertEqual((1, '', 'ValueError: %s\n' % REFUSAL), (refused.returncode, refused.stdout, refused.stderr))
        self.assertFalse(self.file.exists())

    def test_one_setting_at_a_time(self):
        for args in (('--task-writes', 'open', '--claiming', 'assigned'), ('--show', 'task-writes', '--claiming', 'open'),
                     ('--show', 'task-writes', '--task-writes', 'open')):
            with self.subTest(args=args):
                refused = self.host(*args, '--actor', OPERATOR)
                self.assertEqual(2, refused.returncode, refused.stderr)
                self.assertIn('not allowed with argument', refused.stderr)
                self.assertFalse(self.file.exists() or (self.project / claiming.FILENAME).exists())


class WebCase(web.ServerHarness):
    """A real server on loopback with one project and its owner, coordinator, contributor and viewer."""

    def setUp(self):
        self.assertIsNotNone(task_writes, 'the module task_writes is missing')
        # What survives a power cut is not judged here, and the many saves of a flushed store take most of the time.
        flush = mock.patch.object(os, 'fsync')
        flush.start()
        self.addCleanup(flush.stop)
        super().setUp()
        admin_token = self.admin_token()
        self.pid = self.create_project(admin_token, 'alpha')
        self.path = '/v1/projects/%s' % self.pid
        self.tokens, self.ids = {}, {}
        for name, role in (('olive', 'owner'), ('cora', 'coordinator'), ('carl', 'contributor'), ('vera', 'viewer'),
                           ('nora', None)):
            self.ids[name] = self.create_account(admin_token, name, 'pass-' + name * 4)
            if role:
                added = self.request('PUT', '%s/members/%s' % (self.path, self.ids[name]), {'role': role},
                                     token=admin_token)
                self.assertIn(added.status, (200, 201), added.data)
            self.tokens[name] = self.login(name, 'pass-' + name * 4)[0]

    def put(self, who, value='open', body=None, key=None):
        return self.request('PUT', self.path + '/task-writes', body or {'task_writes': value}, token=self.tokens[who],
                            key=key)

    def shown(self, who='olive'):
        answer = self.request('GET', self.path, token=self.tokens[who])
        self.assertEqual(200, answer.status, answer.data)
        return answer.data.get('task_writes')

    def plant(self, value):
        """The setting as a newer kit, or a damaged store, would have left it."""
        self.service.state['canonical'].setdefault('task_writes', {})[self.pid] = value


class WebTests(WebCase):
    def test_every_member_reads_it_and_nobody_else(self):
        for who in ('olive', 'cora', 'carl', 'vera'):
            with self.subTest(who):
                self.assertEqual(('open', 'default'), tuple((self.shown(who) or {}).get(key)
                                                            for key in ('task_writes', 'source')))
        self.assertIn(self.request('GET', self.path, token=self.tokens['nora']).status, (403, 404))

    def test_who_may_set_the_claiming_setting_may_set_this_one_and_nobody_else(self):
        for who in ('olive', 'cora', 'carl', 'vera', 'nora'):
            with self.subTest(who):
                before = self.shown()
                other = self.request('PUT', self.path + '/claiming', {'claiming': 'open'}, token=self.tokens[who])
                answer = self.put(who)
                self.assertEqual(other.status, answer.status, answer.data)
                self.assertEqual(who in ('olive', 'cora'), answer.status == 200)
                if answer.status == 200:
                    self.assertEqual(('open', 'web', 'record'), tuple(
                        answer.data[key] for key in ('task_writes', 'set_via', 'source')))
                    self.assertTrue(answer.data['set_by'])
                    self.assertEqual(answer.data['set_by'], self.shown()['set_by'])
                else:
                    self.assertEqual(before, self.shown())

    def test_held_is_refused_with_the_reason(self):
        for who in ('olive', 'cora'):
            with self.subTest(who):
                answer = self.put(who, 'held', key='held-' + who)
                self.assertEqual((409, REFUSAL), (answer.status, (answer.data.get('error') or {}).get('message')))
        self.assertEqual(403, self.put('carl', 'held').status)
        self.assertEqual('default', self.shown()['source'])
        # The refusal kept nothing: the same key carries the next request.
        self.assertEqual(200, self.put('olive', 'open', key='held-olive').status)

    def test_what_is_no_request_for_the_setting_is_refused(self):
        for body in ({'task_writes': 'maybe'}, {'task_writes': None}, {'task_writes': ['open']}, {'claiming': 'open'},
                     {'task_writes': 'open', 'actor': 'x'}):
            with self.subTest(body=body):
                self.assertEqual(422, self.put('olive', body=body).status)
        self.assertEqual('default', self.shown()['source'])

    def test_a_setting_is_in_the_audit(self):
        self.assertEqual(200, self.put('cora').status)
        audit = self.request('GET', self.path + '/audit?limit=100', token=self.tokens['olive'])
        self.assertIn(('projects.task_writes', 'committed'),
                      [(item.get('action'), item.get('outcome')) for item in audit.data['items']])

    def test_a_held_or_damaged_one_is_shown_as_not_enforced(self):
        for value, source in ((record(), 'record'), (record('maybe'), 'damaged'), ('x', 'damaged'), (None, 'damaged')):
            with self.subTest(source=source, value=str(value)[:40]):
                self.plant(value)
                shown = self.shown('vera')
                self.assertEqual(('held', source), (shown['task_writes'], shown['source']))
                self.assertIn(NOT_ENFORCED, shown.get('warning') or '')
        self.assertEqual(200, self.put('olive').status)
        self.assertEqual(('open', None), (self.shown()['task_writes'], self.shown().get('warning')))


class EndpointBackendTests(SettingCase):
    """The backend of an installation: the file in the project's folder, read fresh."""

    def setUp(self):
        super().setUp()
        self.backend = http_service.EndpointBackend(sys.executable, str(KIT / 'endpoint.py'), str(self.root),
                                                    service=mock.Mock())

    def test_it_reads_the_file_every_time(self):
        self.assertEqual('default', self.backend.task_writes_state('pp')['source'])
        self.file.write_bytes(as_bytes(record()))
        self.assertEqual('held', self.backend.task_writes_state('pp')['task_writes'])
        self.assertIn(NOT_ENFORCED, self.backend.task_writes_state('pp').get('warning') or '')
        self.file.unlink()
        self.assertEqual('open', self.backend.task_writes_state('pp')['task_writes'])

    @unittest.skipIf(os.name == 'nt', 'the project lock is taken with fcntl')
    def test_it_writes_the_file_under_the_project_lock(self):
        import fcntl
        with mock.patch.object(fcntl, 'flock', wraps=fcntl.flock) as lock:
            self.backend.set_task_writes('pp', 'open', 'owner-1')
        self.assertEqual([fcntl.LOCK_EX], [call.args[1] for call in lock.call_args_list])
        self.assertEqual(('open', 'owner-1', 'web'), tuple(
            task_writes.read(self.project)[key] for key in ('task_writes', 'set_by', 'set_via')))
        with self.assertRaisesRegex(ValueError, 'does not check who writes'):
            self.backend.set_task_writes('pp', 'held', 'owner-1')


class PageTests(unittest.TestCase):
    """The project's settings show the setting in one line."""

    SCRIPT = '''
await import(process.argv[1]);
const view = await import(process.argv[2]);
const lines = JSON.parse(process.argv[3]).map((block) => {
  const node = view.taskWritesLine ? view.taskWritesLine({ id: 'pp', task_writes: block }) : null;
  return node ? node.textContent : null;
});
const old = view.taskWritesLine ? view.taskWritesLine({ id: 'pp' }) : 'missing';
const project = { id: 'pp', name: 'P', role: 'viewer', usable: true, archived: false, task_writes: JSON.parse(process.argv[3])[2] };
const api = new Proxy({}, { get: (_t, name) => async () => (name === 'project' ? project : { items: [], switches: [], delegations: [] }) });
let page = '';
try {
  page = (await view.settings({ api, href: (x) => '#' + x, query: {}, me: { id: 'u' } }, { pid: 'pp' })).textContent;
} catch (error) { page = 'settings failed: ' + error.stack; }
console.log(JSON.stringify({ lines, old, page }));
'''

    def test_the_line(self):
        node = shutil.which('node')
        if not node:
            self.skipTest('node is not installed')
        blocks = [{'task_writes': 'open', 'source': 'default', 'set_by': None, 'set_at': None, 'set_via': None},
                  {'task_writes': 'open', 'source': 'record', 'set_by': 'owner-1', 'set_at': '2026-12-20T10:00:00Z',
                   'set_via': 'web'},
                  {'task_writes': 'held', 'source': 'record', 'set_by': 'owner-1', 'set_at': '2026-12-20T10:00:00Z',
                   'set_via': 'web', 'warning': 'It is not enforced by this kit.'}]
        done = run_node_module(self, node, self.SCRIPT, (KIT / 'tests' / 'web_dom_shim.mjs').as_uri(),
                               (KIT / 'web' / 'js' / 'views' / 'project.js').as_uri(), json.dumps(blocks))
        self.assertEqual(0, done.returncode, done.stderr[-2000:])
        seen = json.loads(done.stdout.strip().splitlines()[-1])
        self.assertIsNone(seen['old'], 'a server without the setting shows no line')
        default, chosen, held = seen['lines']
        self.assertIn('open', default)
        self.assertIn('the default', default)
        self.assertIn('owner-1', chosen)
        self.assertNotIn(NOT_ENFORCED, default + chosen)
        self.assertIn('held', held)
        self.assertIn(NOT_ENFORCED, held)
        self.assertIn(held, seen['page'])


class BackupTests(SettingCase):
    """The five places of admin.py, each with a check of its own."""

    def setUp(self):
        super().setUp()
        self.copy = self.root / 'projects' / 'copy'
        self.copy.mkdir()
        (self.root / 'backups' / 'pp').mkdir(parents=True)
        self.bundle = self.root / 'backups' / 'pp.coordination.json'
        fake = types.SimpleNamespace(flock=lambda *a, **k: None, LOCK_EX=2, LOCK_NB=4, LOCK_UN=8, LOCK_SH=1)
        for patcher in (mock.patch.dict(sys.modules, {'fcntl': fake}),
                        mock.patch.object(admin, 'backup_lifecycle_void_family', return_value={}),
                        mock.patch.object(admin, 'restore_lifecycle_void_family', return_value=False),
                        mock.patch.object(admin, 'run_bd', return_value='synced')):
            patcher.start()
            self.addCleanup(patcher.stop)

    def round_trip(self):
        """Back up ``pp`` and restore it as ``copy``. Returns what the backup holds for the setting."""
        said = io.StringIO()
        with contextlib.redirect_stdout(said), contextlib.redirect_stderr(said):
            try:
                admin.backup_project(self.root, 'pp')
                held = json.loads(self.bundle.read_text(encoding='utf-8'))['files'].get(FILE)
                admin.restore_coordination(self.root, 'pp', 'copy')
            except ValueError as error:
                self.fail('the backup or the restore refused: %s' % error)
        return held

    def accepts(self, entry):
        try:
            admin.validate_coordination_files({FILE: entry})
        except ValueError as error:
            return str(error)
        return True

    def test_place_1_a_backup_may_hold_the_file(self):
        self.assertIs(True, self.accepts({'text': as_bytes(record()).decode()}))
        self.assertIs(True, self.accepts({'text': 'not json'}))
        self.assertIs(True, self.accepts({'base64': '//4='}))

    BAD = ({'text': 1}, {'text': '\ud800'}, {'base64': '***'}, {'base64': 1}, {'text': 'x', 'base64': 'eA=='}, {},
           {'task_writes': 'open'})

    def test_place_2_a_bad_entry_is_refused(self):
        for entry in self.BAD:
            with self.subTest(entry=entry):
                self.assertIn('task-writes backup', str(self.accepts(entry)))

    def test_place_3_a_backup_takes_the_file_as_it_is(self):
        self.file.write_bytes(as_bytes(record()))
        self.assertEqual({'text': as_bytes(record()).decode()}, self.round_trip())

    def test_place_4_a_restore_judges_the_entry_before_it_writes_anything(self):
        (self.project / 'ONBOARDING.md').write_text('Read this first.\n', encoding='utf-8')
        self.file.write_bytes(as_bytes(record()))
        self.round_trip()
        files = json.loads(self.bundle.read_text(encoding='utf-8'))['files']
        for path in list(self.copy.iterdir()):
            path.unlink()
        for entry in self.BAD:
            with self.subTest(entry=entry):
                # The other file stands first, so a check at the moment of writing would come too late for it.
                bad = {'ONBOARDING.md': files['ONBOARDING.md'], FILE: entry}
                with mock.patch.object(admin, 'coordination_backup', return_value=bad), \
                        contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                    with self.assertRaisesRegex(ValueError, 'task-writes backup'):
                        admin.restore_coordination(self.root, 'pp', 'copy')
                self.assertEqual([], [path.name for path in self.copy.iterdir()])

    def test_place_5_a_restore_brings_back_the_same_bytes(self):
        for name, raw in dict(DAMAGED, held=as_bytes(record()), open=as_bytes(record('open'))).items():
            with self.subTest(name):
                self.file.write_bytes(raw)
                self.round_trip()
                self.assertTrue((self.copy / FILE).is_file())
                self.assertEqual(raw, (self.copy / FILE).read_bytes())
                before, after = task_writes.read(self.project), task_writes.read(self.copy)
                self.assertEqual(before, after)
                self.assertEqual('damaged' if name in DAMAGED else 'record', after['source'])

    def test_a_backup_without_the_file_restores_none(self):
        self.assertIsNone(self.round_trip())
        self.assertFalse(os.path.lexists(self.copy / FILE))
        self.assertEqual(('open', 'default'), tuple(
            task_writes.read(self.copy)[key] for key in ('task_writes', 'source')))

    def test_a_link_in_place_of_the_file_stops_the_backup(self):
        try:
            self.file.symlink_to(self.root / 'elsewhere')
        except OSError as error:
            self.skipTest(str(error))
        with self.assertRaisesRegex(ValueError, 'must not be a symlink'):
            admin.backup_project(self.root, 'pp')


class NoWriteAsksTests(WebCase):
    """Property P7: no write of a task, no claim and no checkpoint asks for the setting."""

    def writes(self, label):
        """What an ordinary contributor may do today with a task that somebody else holds, and with a free one."""
        task = self.create_task(self.tokens['olive'], self.pid, 'held ' + label).data
        free = self.create_task(self.tokens['olive'], self.pid, 'free ' + label).data
        path = '%s/tasks/%s' % (self.path, task['id'])
        carl = self.tokens['carl']
        steps = [self.request('POST', path + '/claim', {}, token=self.tokens['olive']),
                 self.request('POST', '%s/tasks/%s/claim' % (self.path, free['id']), {}, token=carl),
                 self.request('POST', path + '/checkpoints', {'previous': None, 'summary': 'where it stands'}, token=carl)]
        version = self.request('GET', path, token=carl).data
        version = version.get('version') or version['task']['version']
        steps.append(self.request('PATCH', path, {'version': version, 'title': 'another title'}, token=carl))
        steps.append(self.request('PATCH', path, {'version': version + 1, 'status': 'closed'}, token=carl))
        return [step.status for step in steps]

    def test_the_writes_go_on_as_before_and_nothing_reads_the_setting(self):
        today = self.writes('one')
        self.assertTrue(all(status in (200, 201) for status in today), today)
        self.plant(record())
        with mock.patch.object(self.backend, 'task_writes_state', wraps=self.backend.task_writes_state) as state, \
                mock.patch.object(task_writes, 'read', wraps=task_writes.read) as read, \
                mock.patch.object(task_writes, 'shown', wraps=task_writes.shown) as shown:
            self.assertEqual(today, self.writes('two'))
        self.assertEqual((0, 0, 0), (state.call_count, read.call_count, shown.call_count))

    def test_only_the_settings_own_code_names_it(self):
        """The endpoint, the checkpoint and the work reads name the setting nowhere, and the service only in its own places."""
        naming = sorted(path.name for path in KIT.glob('*.py')
                        if any(word in path.read_text(encoding='utf-8') for word in ('task_writes', 'task-writes')))
        self.assertEqual(['admin.py', 'http_service.py', 'task_writes.py'], naming)
        tree = ast.parse((KIT / 'http_service.py').read_text(encoding='utf-8'))
        functions = set()
        for outer in ast.walk(tree):
            if not isinstance(outer, ast.ClassDef):
                continue
            for item in outer.body:
                if isinstance(item, ast.FunctionDef) and 'task_writes' in ast.dump(item):
                    functions.add((outer.name, item.name))
        self.assertEqual({('InProcessBackend', 'task_writes_state'), ('InProcessBackend', 'set_task_writes'),
                          ('EndpointBackend', 'task_writes_state'), ('EndpointBackend', 'set_task_writes'),
                          ('ApiHandler', 'project_get'), ('ApiHandler', 'project_task_writes')}, functions)


@without_inherited_tests
class HostTodayTests(rb.RealBdLabelAliasTests):
    """What the host does today, against a real bd. The first test only records it: slice S3 turns it into a refusal."""

    def host(self, actor, *args):
        answer = rb.endpoint.execute(self.root, {'project': 'pp', 'actor': actor, 'action': 'bd', 'args': list(args)})
        self.assertEqual(0, answer['returncode'], answer.get('stderr'))
        return json.loads(answer['stdout'])

    def row(self, task):
        return next(row for row in self.export_rows() if row['id'] == task)

    def held_task(self):
        task = self.host('worker-a', 'create', 'a task', '--json')['id']
        self.host('worker-a', 'update', task, '--claim', '--json')
        self.assertEqual(('in_progress', 'worker-a'), (self.row(task)['status'], self.row(task)['assignee']))
        return task

    def test_today_anybody_takes_over_a_held_task_with_assignee(self):
        task = self.held_task()
        # A name that never acted in the project is refused, for its spelling and not for the holder's sake.
        with self.assertRaisesRegex(ValueError, 'The assignee cannot be checked'):
            self.host('worker-b', 'update', task, '--assignee', 'worker-b', '--json')
        self.assertEqual('worker-a', self.row(task)['assignee'])
        # worker-b made a task once, so the name is known. It does not hold this one and is no operator, and it
        # takes the task over; nothing tells it that worker-a holds it.
        self.host('worker-b', 'create', 'a task of its own', '--json')
        self.host('worker-b', 'update', task, '--assignee', 'worker-b', '--json')
        self.assertEqual(('in_progress', 'worker-b'), (self.row(task)['status'], self.row(task)['assignee']))

    def test_a_file_that_says_held_changes_no_write(self):
        (self.project / FILE).write_bytes(as_bytes(record()))
        self.addCleanup((self.project / FILE).unlink)
        task = self.held_task()
        self.host('worker-b', 'update', task, '--title', 'another title', '--json')
        self.host('worker-b', 'update', task, '--add-label', 'no-wait', '--json')
        self.host('worker-b', 'close', task, '--json')
        row = self.row(task)
        self.assertEqual(('another title', 'closed', ['no-wait']), (row['title'], row['status'], row['labels']))


if __name__ == '__main__':
    unittest.main()
