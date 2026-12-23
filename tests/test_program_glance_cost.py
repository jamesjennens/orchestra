"""kittrial-5bb.650.5 (PLAN-6505 section 9.3): what one glance page of the program view costs.

GET /v1/projects/{program}/program?view=glance is one more view of the existing program read: the same route, the
same gate, the same per-area checks. These tests pin its cost in reads, never in wall time:

* C1: one `program` endpoint call per attempt, and no `work`, `waiting` or `lanes` call, for 2 areas and for 50;
* C2: on real bd, the export reads are the full view's or fewer: the program, and each area the full view reads for
  its one link fact; a proposed, left or missing area adds none;
* C3: the glance view builds no trace snapshot (the full view builds one per readable area).

C4 (owner to-dos) is slice S4's; C5 and C6 (the budget and the caps) are slice S6's.
"""
import json
import subprocess
import sys
import unittest
from collections import Counter
from pathlib import Path
from unittest.mock import patch

KIT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(KIT))
sys.path.insert(0, str(KIT / 'tests'))
import http_service
import program_links as pl
import program_view
import test_bd_label_aliases as fixture
from test_program_links import LinkCase, item, statement


def _program_reply(args):
    """A canned answer of the endpoint's `program` action: every area the service named readable is a visible row
    with no numbers, every other one the hidden row. Enough for the route to finish its work."""
    readable = [args[i + 1] for i, arg in enumerate(args) if arg == '--readable' and i + 1 < len(args)
                and not args[i + 1].startswith('--')]
    areas = [program_view.area_row(area, 'linked', program_view.area_details([], {}, None)) for area in readable
             if area != 'prog']
    answer = program_view.answer('prog', areas, len(areas), 0, program_view.AREAS_MAX,
                                 program_view.unsettled() | {'state': 'ok'})
    answer['is_program'] = True
    return answer


class EndpointCallCountTests(LinkCase):
    """C1. The route over the EndpointBackend, with a runner that counts every action the service sends."""

    def build(self, areas):
        for area in areas:
            if area not in ('north', 'south'):
                made = self.request('POST', '/v1/projects', {'project_id': area, 'name': area.title()},
                                    token=self.admin)
                self.assertEqual(201, made.status, made.data)
            self.admit(area)
        sent = Counter()

        def runner(action, project, actor, args, attachments, operation_id, authority):
            sent[action] += 1
            if action == 'program':
                payload = _program_reply(list(args))
            elif action == 'host-coordination':
                payload = {'operators': [], 'sessions': [], 'sessions_note': None}
            else:
                return {'returncode': 2, 'stdout': '', 'stderr': 'not served by this test: %s' % action}
            return {'returncode': 0, 'stdout': json.dumps(payload), 'stderr': ''}
        backend = http_service.EndpointBackend(sys.executable, str(KIT / 'endpoint.py'), str(self.tmp_path),
                                               service=self.service, runner=runner)
        backend.reference_links = self.fake_links
        self.httpd.RequestHandlerClass.backend = backend
        return sent

    def count(self, sent, query):
        sent.clear()
        with patch.object(http_service, 'project_unusable', lambda service, project: None):
            answer = self.request('GET', '/v1/projects/prog/program' + query, token=self.admin)
        self.assertEqual(200, answer.status, answer.data)
        return dict(sent), answer.data

    def check(self, areas):
        sent = self.build(areas)
        full, _ = self.count(sent, '')
        self.assertEqual(1, full.get('program'), full)
        glance, data = self.count(sent, '?view=glance')
        self.assertEqual(1, glance.get('program'), glance)
        self.assertEqual(set(), {'work', 'waiting', 'lanes'} & set(glance), glance)
        self.assertEqual(set(), set(glance) - {'program', 'host-coordination'}, glance)
        self.assertEqual(len(areas), sum(1 for row in data['areas']['items'] if row.get('visible')))

    def test_c1_one_program_call_a_page_for_two_areas(self):
        self.check(['north', 'south'])

    def test_c1_one_program_call_a_page_for_fifty_areas(self):
        self.check(['north', 'south'] + ['area%02d' % i for i in range(48)])


@unittest.skipIf(fixture.endpoint is None, 'endpoint imports fcntl (POSIX-only)')
@unittest.skipIf(fixture.BD is None, 'no real bd binary (set ORCHESTRA_BD_BIN or put bd on PATH)')
class _KeyRead(list):
    """The rows one real key read (``reference_records.read_key_rows``) returned, with its key and the projects its
    native commands ran in (kittrial-5bb.650.5 r5, ANSWER-k6505Ar5 Q2)."""

    def __init__(self, rows, key, projects):
        super().__init__(rows)
        self.key = key
        self.projects = frozenset(projects)


class NativeGlanceCostTests(unittest.TestCase):
    """C2 and C3 on the real endpoint and real bd. pp is the program; qq and rr are real areas, both linked; the
    service's readable set holds qq only. zz is entered but has no project; pq is only proposed and lf has left.
    The link records are injected (their reads are .446's); the exports are real."""

    @classmethod
    def setUpClass(cls):
        cls.runtime = type('GlanceCostRuntime', (fixture.RealBdLabelAliasTests,), {})
        cls.runtime.setUpClass()
        r = cls.runtime
        cls.root = r.root
        for name in ('qq', 'rr'):
            path = r.root / 'projects' / name
            path.mkdir(parents=True)
            init = subprocess.run([str(r.bd_path), 'init', '--server', '--external', '--server-host', '127.0.0.1',
                                   '--server-port', str(r.port), '--server-user', 'root', '--prefix', name,
                                   '--database', name, '--skip-agents', '--skip-hooks', '--non-interactive'],
                                  cwd=str(path), env=fixture.admin.environment(r.root), capture_output=True,
                                  text=True, timeout=300)
            if init.returncode:
                cls.runtime.tearDownClass()
                raise unittest.SkipTest('bd init of %s failed: %s' % (name, (init.stderr or init.stdout)[:200]))
        for project, title in (('pp', 'The program itself'), ('qq', 'Build the queue'),
                               ('rr', 'Hidden area canary task')):
            made = subprocess.run([str(r.bd_path), '--directory', str(r.root / 'projects' / project), '--sandbox',
                                   '--actor', 'op', 'create', title, '--json'],
                                  env=fixture.admin.environment(r.root), capture_output=True, text=True, timeout=120)
            if made.returncode:
                cls.runtime.tearDownClass()
                raise unittest.SkipTest('bd create in %s failed: %s' % (project, made.stderr[:200]))

    @classmethod
    def tearDownClass(cls):
        cls.runtime.tearDownClass()

    PP_ITEMS = [item('program.area.qq', statement('Area', 'qq'), 'ops'),
                item('program.area.rr', statement('Area', 'rr'), 'ops'),
                item('program.area.zz', statement('Area', 'zz'), 'ops'),
                item('program.area.pq', statement('Area', 'pq'), 'ops', state='draft-only'),
                item('program.area.lf', statement('Area', 'lf', state='left'), 'ops')]

    def fake_links(self, rows, operators):
        if isinstance(rows, _KeyRead):
            # kittrial-5bb.650.5 r5 (ANSWER-k6505Ar5 Q2): rr, outside the readable set, gives its member-of item
            # through its key's own read (r5-01), read in rr alone; the key read answers for no other key or area.
            if rows.key == pl.MEMBER_OF and rows.projects == frozenset({'rr'}):
                return {'items': [item(pl.MEMBER_OF, statement('Program', 'pp'), 'ops')]}
            return {'items': []}
        ids = {str(row.get('id', '')).split('-', 1)[0] for row in rows if isinstance(row, dict)}
        if 'pp' in ids:
            return {'items': list(self.PP_ITEMS)}
        if 'qq' in ids:
            # qq is readable: its member-of item comes from its export. rr is never exported (r5-01).
            return {'items': [item(pl.MEMBER_OF, statement('Program', 'pp'), 'ops')]}
        return {'items': []}

    def run_view(self, view):
        """One service read of pp's program view: (answer, export reads by project, trace snapshots built)."""
        import read_cache
        import trace_read
        reads, snapshots = [], []
        inner_rows, inner_snapshot = read_cache.cached_export_rows, trace_read.Snapshot

        def counted(root, path, run, name=None):
            reads.append(name)
            return inner_rows(root, path, run, name)

        def snapshot(*args, **kw):
            snapshots.append(args[1] if len(args) > 1 else kw.get('project'))
            return inner_snapshot(*args, **kw)
        import native
        import reference_records
        inner_argv, inner_key_rows = native.argv, reference_records.read_key_rows
        ran_in = []

        def argv(root, path, actor, command, scoped=True):
            ran_in.append(Path(str(path)).name)
            return inner_argv(root, path, actor, command, scoped)

        def key_rows(run, key, operation_id=None):
            start = len(ran_in)
            return _KeyRead(inner_key_rows(run, key, operation_id), key, ran_in[start:])
        args = (['--view', view] if view else []) + ['--readable', 'qq', '--lanes-as', 'qq|all|0|op']
        config = fixture.endpoint.AuthorityConfig(str(self.root / 'unread-authority.json'))
        request = {'action': 'program', 'project': 'pp', 'actor': 'http/read', 'args': args}
        with patch('reference_records.links', self.fake_links), patch('read_cache.cached_export_rows', counted), \
                patch('reference_records.read_key_rows', key_rows), patch('native.argv', argv), \
                patch('trace_read.Snapshot', snapshot):
            try:
                answer = fixture.endpoint.execute(self.root, request, authority_config=config)
            except ValueError as refused:
                self.fail('the program read refused %s: %s' % (args, refused))
        self.assertEqual(0, answer.get('returncode'), answer.get('stderr'))
        return json.loads(answer['stdout']), reads, snapshots

    def test_c2_native_the_glance_view_reads_no_more_exports_than_the_full_view(self):
        _, full_reads, _ = self.run_view(None)
        view, glance_reads, _ = self.run_view('glance')
        # The program, then each readable area whose program side is in and that exists (qq): the proposed, the left
        # and the missing area are never read, in either view. kittrial-5bb.650.5 r5 (rc-6505A-r4, r5-01): rr, outside
        # the readable set, is no longer exported for its link fact (r4 counted ['pp', 'qq', 'rr']); that fact is read
        # from rr's program.member-of key alone (ANSWER-k6505Ar5 Q2: the fixture gives it there).
        self.assertEqual(['pp', 'qq'], full_reads)
        self.assertEqual(Counter(full_reads), Counter(glance_reads))
        rows = {row['area']: row for row in view['areas']['items']}
        self.assertEqual(program_view.area_row('rr', 'linked'), rows['rr'])
        self.assertTrue(rows['qq']['visible'])
        self.assertNotIn('Hidden area canary task', json.dumps(view))

    def test_c3_native_the_glance_view_builds_no_trace_snapshot(self):
        _, _, full = self.run_view(None)
        self.assertEqual(1, len(full), full)          # the full view: one per readable area (qq)
        _, _, glance = self.run_view('glance')
        self.assertEqual([], glance)


if __name__ == '__main__':
    unittest.main()
