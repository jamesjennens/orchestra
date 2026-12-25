"""kittrial-5bb.650.5 (PLAN-6505 sections 4.1 and 9.2): the glance view of the program read, over HTTP.

GET /v1/projects/{program}/program?view=glance keeps the program read's one route, its one gate and its per-area
checks. This module holds the argument rules (slice S0) and the authorization tests A1-A11 (slice S1 on).
"""
import json
import sys
import unittest
from pathlib import Path

KIT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(KIT))
sys.path.insert(0, str(KIT / 'tests'))
import program_view
import test_bd_label_aliases as fixture
import trace_read
from test_program_links import LinkCase


def needed(name):
    """A program_view function this slice adds: a missing one is a failure, not an error."""
    found = getattr(program_view, name, None)
    if found is None:
        raise AssertionError('program_view.%s is not there' % name)
    return found


class ViewArgumentTests(unittest.TestCase):
    """S0: --view is taken once, as full or glance, and the full view's own arguments are unchanged."""

    def test_the_view_argument_is_full_or_glance_once(self):
        needed('split_view')
        self.assertEqual((['--limit', '5'], 'full'), program_view.split_view(['--limit', '5']))
        self.assertEqual((['--limit', '5'], 'glance'), program_view.split_view(['--view', 'glance', '--limit', '5']))
        self.assertEqual(([], 'full'), program_view.split_view(['--view', 'full']))
        for bad in (['--view', 'x'], ['--view'], ['--view', 'glance', '--view', 'full'], ['--view', 'GLANCE']):
            with self.assertRaises(ValueError, msg=bad):
                program_view.split_view(bad)

    def test_the_glance_view_refuses_a_page_of_a_section_it_does_not_read(self):
        needed('check_view')
        for name in ('--requirements-offset', '--decisions-offset', '--suggestions-offset', '--interfaces-offset'):
            options = program_view.parse_args([name, '50'])
            with self.assertRaises(ValueError, msg=name):
                program_view.check_view('glance', options)
            program_view.check_view('full', options)
        program_view.check_view('glance', program_view.parse_args(['--offset', '50', '--limit', '10']))

    @unittest.skipIf(fixture.endpoint is None, 'endpoint imports fcntl (POSIX-only)')
    def test_the_endpoint_refuses_a_bad_view_before_anything_is_read(self):
        for args in (['--view', 'x'], ['--view', 'glance', '--decisions-offset', '1']):
            with self.assertRaises(ValueError, msg=args):
                fixture.endpoint.program_answer(Path('/nonexistent-root'), Path('/nonexistent-root/projects/pp'),
                                                'pp', args, 'op', key_projects=frozenset({'pp'}), by_service=False)
        # the readable-set refusal still comes first, with --view too (A9's rule)
        with self.assertRaises(ValueError) as refused:
            fixture.endpoint.program_answer(Path('/nonexistent-root'), Path('/nonexistent-root/projects/pp'), 'pp',
                                            ['--view', 'glance', '--readable', 'qq'], 'op',
                                            key_projects=frozenset({'pp'}), by_service=False)
        self.assertEqual(trace_read.READABLE_REFUSED, str(refused.exception))


class ViewRouteTests(LinkCase):
    """S0 over HTTP: the route takes view=full|glance and refuses anything else; view=full is today's answer."""

    def setUp(self):
        super().setUp()
        for area in ('north', 'south'):
            self.admit(area)
            self.join(area)

    def get(self, query, who='vera'):
        return self.request('GET', '/v1/projects/prog/program' + query, token=self.tokens[who])

    def test_a_view_other_than_full_or_glance_is_refused(self):
        # A blank value is no value: the query parser drops it, as for every other argument of the route.
        for query in ('?view=x', '?view=GLANCE', '?view=glance&decisions_offset=1',
                      '?view=glance&interfaces_offset=2'):
            answer = self.get(query)
            self.assertIn(answer.status, (400, 422), (query, answer.data))
        self.assertEqual(200, self.get('?view=glance&decisions_offset=0').status)

    def test_view_full_is_the_answer_without_a_view(self):
        def stable(data):
            data = json.loads(json.dumps(data))
            data.pop('generated_at', None)
            return data
        self.assertEqual(stable(self.get('').data), stable(self.get('?view=full').data))

    def test_a_non_reader_gets_the_same_404_with_a_view(self):
        missing = self.request('GET', '/v1/projects/nosuch/program?view=glance', token=self.tokens['otto'])
        for query in ('?view=glance', '?view=x', ''):
            answer = self.get(query, who='otto')
            self.assertEqual((404, missing.data['error']), (answer.status, answer.data['error']), query)


if __name__ == '__main__':
    unittest.main()


# -- the glance view on both backends (slice S1: A1-A9, A11, Q13, "Not linked:") ---------------------------------
import copy  # noqa: E402
from unittest.mock import patch  # noqa: E402

import http_service  # noqa: E402
import program_links as pl  # noqa: E402
from program_glance_rows import Rows, expected_entry_rows  # noqa: E402
from test_program_links import item, statement  # noqa: E402

OPERATOR = 'ops-james'
CANARIES = ('South canary title', 'south-canary-holder')


class GlanceCase(LinkCase):
    """prog lists north, south (both linked) and ghost (no project). On top of LinkCase's people: nora, sam and ivy
    view prog; ivy and jo contribute to north and cleo (prog's coordinator) views it. In north ivy's lane is silent
    and jo's wait on the coordinator is past due; in south a canary lane nobody outside south may see is silent.

    ``mode`` picks the backend: the in-process one over the rows below, or the EndpointBackend driving the real
    endpoint's program read over the same rows (the export read and the link reads injected, nothing else)."""

    mode = 'in-process'

    def setUp(self):
        super().setUp()
        for area in ('north', 'south'):
            self.admit(area)
            self.join(area)
        self.admit('ghost')
        for name, places in {'ivy': {'prog': 'viewer', 'north': 'contributor'},
                             'jo': {'north': 'contributor'}}.items():
            self.ids[name] = self.create_account(self.admin, name, name + '-password-1')
            for pid, role in places.items():
                self.member(pid, name, role)
            self.tokens[name] = self.login(name, name + '-password-1')[0]
        for name in ('nora', 'sam'):
            self.member('prog', name, 'viewer')
        self.member('north', 'cleo', 'viewer')
        self.area_rows = {project: Rows(project) for project in ('prog', 'north', 'south')}
        north, south = self.area_rows['north'], self.area_rows['south']
        north.silent(self.ids['ivy'], 'Ivy quiet task', hours=6)
        north.wait(self.ids['jo'], 'Jo overdue wait', 'coordinator', 3, expect_by=north.ago(1))
        south.silent('south-canary-holder', 'South canary title', hours=7)
        self.inproc = self.backend
        self.inproc.native_rows = {name: rows.rows for name, rows in self.area_rows.items()}
        self.inproc.operators = [OPERATOR]
        if self.mode == 'endpoint':
            self.use_endpoint()

    def member(self, pid, name, role):
        done = self.request('PUT', '/v1/projects/%s/members/%s' % (pid, self.ids[name]), {'role': role},
                            token=self.admin)
        self.assertEqual(200, done.status, done.data)

    def unmember(self, pid, name):
        done = self.request('DELETE', '/v1/projects/%s/members/%s' % (pid, self.ids[name]), token=self.admin)
        self.assertIn(done.status, (200, 204), done.data)

    def use_endpoint(self):
        endpoint = fixture.endpoint
        if endpoint is None:
            self.skipTest('endpoint imports fcntl (POSIX-only)')
        root = self.tmp_path / 'endpoint-root'
        for project in ('prog', 'north', 'south'):
            (root / 'projects' / project / '.beads').mkdir(parents=True)
            (root / 'projects' / project / '.beads' / 'metadata.json').write_text('{}', encoding='utf-8')
        config = endpoint.AuthorityConfig(str(self.store.path))

        def runner(action, project, actor, args, attachments, operation_id, authority):
            return endpoint.execute(root, {'action': action, 'project': project, 'actor': actor, 'args': list(args)},
                                    authority_config=config)

        def export_rows(root_, path, run, name=None):
            return self.inproc.native_rows[name or Path(path).name]

        def links(rows, operators):
            for project, held in self.inproc.native_rows.items():
                if rows is held:
                    return {'items': list(self.links.get(project, []))}
            return {'items': []}
        backend = http_service.EndpointBackend(sys.executable, str(KIT / 'endpoint.py'), str(root),
                                               service=self.service, runner=runner)
        backend.reference_links = self.fake_links
        self.backend = backend
        self.httpd.RequestHandlerClass.backend = backend
        targets = [patch('read_cache.cached_export_rows', export_rows), patch('reference_records.links', links),
                   patch.object(endpoint, 'configured_operators', lambda root_: [OPERATOR]),
                   patch.object(http_service, 'project_unusable', lambda service, project: None)]
        self.real_member_item = getattr(endpoint, '_area_member_item', None)
        if self.real_member_item is not None:
            # r4 (r4-01): an area the caller may not read gives only its link fact, read from its program.member-of
            # key alone; here that key's item comes from the same injected link reads.
            targets.append(patch.object(endpoint, '_area_member_item', self.member_item))
        for target in targets:
            target.start()
            self.addCleanup(target.stop)

    def member_item(self, root, area_path, area, actor, operators):
        return next((item for item in self.links.get(area) or []
                     if isinstance(item, dict) and item.get('key') == pl.MEMBER_OF), None)

    def glance(self, who, query=''):
        answer = self.request('GET', '/v1/projects/prog/program?view=glance' + query, token=self.tokens[who])
        self.assertEqual(200, answer.status, answer.data)
        self.assertEqual('glance', answer.data.get('view'), 'not the glance view')
        return answer.data

    def rows(self, who, query=''):
        return {row['area']: row for row in self.glance(who, query)['areas']['items']}

    @staticmethod
    def titles(row, section):
        return sorted(item['title'] for item in row['glance'][section]['items'])


class GlanceAuthorizationTests:
    """A1-A9 and A11 of PLAN-6505 section 9.2, Q13 and the "Not linked:" line; each runs on both backends."""

    def test_a1_a_non_reader_of_the_program_gets_the_one_404(self):
        missing = self.request('GET', '/v1/projects/nosuch/program?view=glance', token=self.tokens['otto'])
        self.assertEqual(404, missing.status)
        quill = self.request('POST', '/v1/agents', {'name': 'Quill', 'working_directory': '/home/x/quill',
                                                    'projects': ['north']}, token=self.tokens['vera'])
        self.assertEqual(201, quill.status, quill.data)
        for token in (self.tokens['otto'], quill.data['credential']['secret']):
            answer = self.request('GET', '/v1/projects/prog/program?view=glance', token=token)
            self.assertEqual((404, missing.data['error']), (answer.status, answer.data.get('error')))

    def test_a2_an_unreadable_area_is_the_hidden_row_and_nothing_else(self):
        rows = self.rows('vera')
        self.assertTrue(rows['north']['visible'])
        self.assertIn('glance', rows['north'])
        self.assertEqual(program_view.area_row('south', 'linked'), rows['south'])
        self.assertEqual(program_view.area_row('ghost', 'one-sided'), rows['ghost'])
        self.assertEqual(set(rows['ghost']), set(rows['south']))
        self.assertNotIn('glance', rows['south'])

    def test_a2_the_backend_itself_builds_no_block_outside_the_readable_set(self):
        # The route's recheck would hide such a row anyway; this pins the backend's own gate (G1, G15).
        try:
            answer = self.backend.program('prog', 0, 50, 15, 0, readable=['north'], view='glance')
        except TypeError as error:          # r2 (agy F4): a backend with no view is a failure, not an error
            raise AssertionError('the backend takes no view: %s' % error) from None
        rows = {row['area']: row for row in answer['areas']['items']}
        self.assertIn('glance', rows['north'])
        self.assertEqual(program_view.area_row('south', 'linked'), rows['south'])
        for canary in CANARIES:
            self.assertNotIn(canary, json.dumps(answer))

    def test_a3_no_text_of_an_unreadable_area_is_anywhere_in_the_answer(self):
        for who in ('vera', 'carl', 'cleo', 'ivy'):
            text = json.dumps(self.glance(who))
            for canary in CANARIES:
                self.assertNotIn(canary, text, who)
        text = json.dumps(self.glance('carl'))
        for title in ('Ivy quiet task', 'Jo overdue wait'):
            self.assertNotIn(title, text)

    def test_a4_counts_and_coverage_cover_readable_areas_only(self):
        answer = self.glance('vera')
        coverage = answer['coverage']
        self.assertEqual((2, 1, 1, 3), (coverage['linked'], coverage['linked_readable'], coverage['areas_readable'],
                                        coverage['areas_on_page']))
        visible = [row for row in answer['areas']['items'] if row.get('visible')]
        self.assertEqual(['north'], [row['area'] for row in visible])
        self.assertEqual(sum(row.get('rows_read') or 0 for row in visible), coverage['rows_read'])

    def test_a5_a_contributor_sees_only_their_own_lanes_waits_and_stalls(self):
        north = self.rows('ivy')['north']['glance']
        self.assertEqual(('own', 'own'), (north['waits']['scope'], north['stalls']['scope']))
        self.assertEqual((0, []), (north['waits']['total'], north['waits']['items']))
        self.assertEqual((1, 0, 1), (north['stalls']['silent_lanes'], north['stalls']['overdue_waits'],
                                     north['stalls']['total']))
        self.assertEqual(['Ivy quiet task'], [item['title'] for item in north['stalls']['items']])
        self.assertNotIn('Jo overdue wait', json.dumps(self.glance('ivy')))
        whole = self.rows('nora')['north']['glance']
        self.assertEqual((1, 1, 2), (whole['stalls']['silent_lanes'], whole['stalls']['overdue_waits'],
                                     whole['stalls']['total']))
        self.assertEqual(['Jo overdue wait'], self.titles({'glance': whole}, 'waits'))

    def test_a6_a_program_coordinator_reads_a_linked_areas_waits_and_stalls_whole_and_no_other(self):
        north = self.rows('cleo')['north']['glance']           # Q13: the one widening covers waits and stalls
        self.assertEqual(('all', 2), (north['stalls']['scope'], north['stalls']['total']))
        self.assertEqual(['Jo overdue wait'], self.titles({'glance': north}, 'waits'))
        vera = self.rows('vera')['north']['glance']           # a viewer who does not coordinate prog
        self.assertEqual(('own', 0, 0), (vera['stalls']['scope'], vera['stalls']['total'], vera['waits']['total']))
        # the area's own side withdrawn: one-sided, and the widening ends
        self.links['north'] = []
        row = self.rows('cleo')['north']
        self.assertEqual(('one-sided', 'own', 0), (row['state'], row['glance']['stalls']['scope'],
                                                   row['glance']['stalls']['total']))
        self.assertNotIn('Jo overdue wait', json.dumps(self.glance('cleo')))
        # the program's side left, or only proposed: nothing of north is read
        for extra in ({'state': 'left'}, {'proposed': True}):
            self.links['north'] = [item(pl.MEMBER_OF, statement('Program', 'prog'), self.ids['nora'])]
            self.links['prog'] = [entry for entry in self.links['prog'] if entry['key'] != 'program.area.north']
            if 'state' in extra:
                self.admit('north', text=statement('Area', 'north', state='left'))
                hidden = 'left'
            else:
                self.admit('north', state='draft-only')
                hidden = 'proposed'
            row = self.rows('cleo')['north']
            self.assertEqual(program_view.area_row('north', hidden), row)
            self.assertNotIn('Jo overdue wait', json.dumps(self.glance('cleo')))

    def test_a7_a_right_lost_during_the_read_hides_the_row_and_its_block(self):
        inner = self.backend.program

        def program(*args, **kw):
            answer = inner(*args, **kw)
            if not getattr(self, 'removed', False):
                self.removed = True
                self.unmember('north', 'vera')
            return answer
        self.backend.program = program
        answer = self.glance('vera')
        rows = {row['area']: row for row in answer['areas']['items']}
        self.assertEqual(program_view.area_row('north', 'linked'), rows['north'])
        self.assertNotIn('Ivy quiet task', json.dumps(answer))

    def test_a7_on_the_last_read_allowed_the_hidden_row_has_no_block(self):
        # With more reads allowed the page is read again without the area, which hides it too; with one, the
        # row the recheck hid is what is answered, so this pins the hide step itself (G3).
        inner = self.backend.program

        def program(*args, **kw):
            answer = inner(*args, **kw)
            self.unmember('north', 'vera')
            return answer
        self.backend.program = program
        with patch.object(http_service.ApiHandler, 'PROGRAM_READS_MAX', 1):
            answer = self.glance('vera')
        rows = {row['area']: row for row in answer['areas']['items']}
        self.assertEqual(program_view.area_row('north', 'linked'), rows['north'])
        self.assertNotIn('Ivy quiet task', json.dumps(answer))

    def test_a8_an_agent_credential_reads_only_its_grant_list(self):
        answer = self.request('GET', '/v1/projects/prog/program?view=glance', token=self.tokens['wren'])
        self.assertEqual(200, answer.status, answer.data)
        rows = {row['area']: row for row in answer.data['areas']['items']}
        self.assertEqual(program_view.area_row('north', 'linked'), rows['north'])
        self.assertTrue(self.rows('vera')['north']['visible'])          # its owner reads north

    def test_a11_a_cursor_of_one_view_is_refused_for_the_other(self):
        first = self.glance('nora', '&limit=1')
        cursor = first['areas']['next_cursor']
        self.assertIsNotNone(cursor)
        same = self.request('GET', '/v1/projects/prog/program?view=glance&limit=1&cursor=' + cursor,
                            token=self.tokens['nora'])
        self.assertEqual(200, same.status, same.data)
        for query in ('?limit=1&cursor=', '?view=full&limit=1&cursor='):
            other = self.request('GET', '/v1/projects/prog/program' + query + cursor, token=self.tokens['nora'])
            self.assertEqual(409, other.status, (query, other.data))
            self.assertEqual((409, 'conflict'), (other.status, other.data['error']['code']), (query, other.data))

    def read_with(self, who, view, during):
        """One program read by ``who`` in ``view``; ``during()`` runs once, after the backend's first read."""
        inner, ran = self.backend.program, []

        def program(*args, **kw):
            answer = inner(*args, **kw)
            if not ran:
                ran.append(1)
                during()
            return answer
        self.backend.program = program
        try:
            query = '?view=glance' if view == 'glance' else ''
            return self.request('GET', '/v1/projects/prog/program' + query, token=self.tokens[who])
        finally:
            self.backend.program = inner

    def test_a12_a_coordinator_demoted_during_the_read_keeps_no_area_wide_row(self):
        # r2, A-02: sam coordinates north, so north is read at "all" by sam's own role (no program widening). sam is
        # demoted to viewer between the read and the recheck: still a reader, but the area-wide rows were read with
        # a scope sam no longer has. The area is lost: hidden and read again without it.
        self.member('north', 'sam', 'coordinator')
        self.assertIn('Jo overdue wait', json.dumps(self.glance('sam')))           # the fixture: sam reads it whole
        for view in ('glance', 'full'):
            self.member('north', 'sam', 'coordinator')
            answer = self.read_with('sam', view, lambda: self.member('north', 'sam', 'viewer'))
            self.assertEqual(200, answer.status, (view, answer.data))
            rows = {row['area']: row for row in answer.data['areas']['items']}
            self.assertEqual(program_view.area_row('north', 'linked'), rows['north'], view)
            for title in ('Jo overdue wait', 'Ivy quiet task'):
                self.assertNotIn(title, json.dumps(answer.data), view)

    def test_a13_program_membership_lost_after_the_read_is_the_one_404(self):
        # r2, A-03: nora reads prog (viewer) and owns north. Losing prog after the read, with north kept, answers
        # the program gate's own 404, with nothing of the program.
        missing = self.request('GET', '/v1/projects/nosuch/program?view=glance', token=self.tokens['nora'])
        self.assertEqual(404, missing.status)
        for view in ('glance', 'full'):
            self.member('prog', 'nora', 'viewer')
            answer = self.read_with('nora', view, lambda: self.unmember('prog', 'nora'))
            error = answer.data.get('error') or {}
            self.assertEqual((404, missing.data['error']['code'], missing.data['error']['message']),
                             (answer.status, error.get('code'), error.get('message')), view)
            for name in ('areas', 'program', 'expected', 'requirements', 'coverage'):
                self.assertNotIn(name, answer.data, view)

    def test_a13_a_401_from_an_area_recheck_is_the_pages_401(self):
        # r2, A-03: a 401 met while rechecking an area is the page's 401, never a lost area (with a re-read
        # that then answers 200).
        real = self.service.coordinators_of
        failed = []

        def coordinators_of(principal, project_id):
            if project_id == 'north' and not failed:
                failed.append(project_id)
                raise http_service.HttpError(401, 'unauthenticated', 'Session expired')
            return real(principal, project_id)
        with patch.object(self.service, 'coordinators_of', coordinators_of):
            answer = self.request('GET', '/v1/projects/prog/program?view=glance', token=self.tokens['nora'])
        self.assertEqual(['north'], failed)
        self.assertEqual(401, answer.status, answer.data)
        self.assertNotIn('areas', answer.data)

    def test_a13_a_session_ended_during_the_read_is_the_pages_401(self):
        # r2, A-03: the caller's session ends between the read and the rechecks (logged out elsewhere).
        token = self.login('nora', 'nora-password-1')[0]
        self.tokens['nora-2'] = token
        answer = self.read_with('nora-2', 'glance', lambda: self.request('DELETE', '/v1/sessions/current',
                                                                         token=token))
        self.assertEqual(401, answer.status, answer.data)
        self.assertNotIn('areas', answer.data)

    # -- r3 (rc-6505A-r2): the recheck asks the host again, and a 401 anywhere in it is the page's 401 ------------

    def plant_host(self, operators):
        """A host-coordination read that keeps its answer, as the endpoint backend does for HOST_NAMES_SECONDS,
        unless asked ``fresh``. ``operators`` is a list the test changes; the kept answer does not change with it."""
        kept = {}

        def host_coordination(project_id, fresh=False, timeout=None):
            if fresh or project_id not in kept:
                kept[project_id] = {'schema_version': 1, 'operators': list(operators), 'sessions': [],
                                    'sessions_note': None}
            return dict(kept[project_id])
        self.backend.host_coordination = host_coordination
        return kept

    def assert_hidden_north(self, answer, case):
        self.assertEqual(200, answer.status, (case, answer.data))
        rows = {row['area']: row for row in answer.data['areas']['items']}
        self.assertEqual(program_view.area_row('north', 'linked'), rows['north'], case)
        for title in ('Jo overdue wait', 'Ivy quiet task'):
            self.assertNotIn(title, json.dumps(answer.data), case)

    def test_r3_02_a_host_operator_withdrawn_during_the_read_keeps_no_area_wide_row(self):
        # r3-02. First the agent-grant case agy asked for (R2), which r2 already narrows: nora's agent Nix holds a
        # coordinator grant in north, so north is read at "all"; the grant is revoked between the read and the
        # recheck, the agent still reads north, and the area is lost.
        made = self.request('POST', '/v1/agents', {'name': 'Nix', 'working_directory': '/home/x/nix',
                                                   'projects': ['prog', 'north']}, token=self.tokens['nora'])
        self.assertEqual(201, made.status, made.data)
        self.tokens['nix'], nix = made.data['credential']['secret'], made.data['agent']['id']
        grant = '/v1/projects/north/agents/%s/coordinator' % nix
        for view in ('glance', 'full'):
            self.assertEqual(200, self.request('PUT', grant, {}, token=self.tokens['nora']).status, view)
            self.assertIn('Jo overdue wait', json.dumps(self.read_with('nix', view, lambda: None).data), view)
            answer = self.read_with('nix', view, lambda: self.assertEqual(
                200, self.request('DELETE', grant, None, token=self.tokens['nora']).status))
            self.assert_hidden_north(answer, ('agent grant revoked', view))
        # Then the host operator (Codex R2-02): sam views north and is on the host's operator list, so north is read
        # at "all" on the operator basis. The host withdraws sam between the read and the recheck; sam still reads
        # north. The backend's kept host answer still lists sam: only a fresh host read sees the withdrawal.
        self.member('north', 'sam', 'viewer')
        operators = [self.ids['sam']]
        for view in ('glance', 'full'):
            operators[:] = [self.ids['sam']]
            self.plant_host(operators)
            self.assertIn('Jo overdue wait', json.dumps(self.read_with('sam', view, lambda: None).data), view)
            answer = self.read_with('sam', view, lambda: operators.clear())
            self.assert_hidden_north(answer, ('host operator withdrawn', view))

    def armed_check(self, fail):
        """Patch ``check_authority`` so that ``fail(project_id, capability)`` decides, once the backend's first read
        is done (``arm``), whether that check answers 401. Returns (arm, met)."""
        real, state, met = self.service.check_authority, {'armed': False}, []

        def check_authority(principal, project_id, capability, **kw):
            if state['armed'] and not met and fail(project_id, capability):
                met.append((project_id, capability))
                raise http_service.HttpError(401, 'unauthenticated', 'Session expired')
            return real(principal, project_id, capability, **kw)
        target = patch.object(self.service, 'check_authority', check_authority)
        target.start()
        self.addCleanup(target.stop)
        return (lambda: state.update(armed=True)), met

    def test_r3_03_a_401_from_the_area_scope_check_is_the_pages_401(self):
        # r3-03. First a pin (agy R3): a 401 met in the SECOND recheck loop, for a readable area that is not on this
        # page (sam owns south; one area a page), is the page's 401.
        self.member('north', 'sam', 'coordinator')
        real, met = self.service.coordinators_of, []

        def coordinators_of(principal, project_id):
            if project_id == 'south' and armed and not met:
                met.append(project_id)
                raise http_service.HttpError(401, 'unauthenticated', 'Session expired')
            return real(principal, project_id)
        armed = []
        with patch.object(self.service, 'coordinators_of', coordinators_of):
            inner = self.backend.program

            def program(*args, **kw):
                answer = inner(*args, **kw)
                armed.append(1)
                return answer
            with patch.object(self.backend, 'program', program):
                answer = self.request('GET', '/v1/projects/prog/program?view=glance&limit=1', token=self.tokens['sam'])
        self.assertEqual(['south'], met, 'the fixture: south is rechecked in the second loop')
        self.assertEqual(401, answer.status, ('second loop', answer.data))
        # Then the inner point (Codex R2-03): sam coordinates north, so north was read at "all"; the area-scope
        # recheck's live CAP_COORDINATE check answers 401. It is the page's 401, not "own" and a lost area.
        arm, met = self.armed_check(lambda project, capability: project == 'north'
                                    and capability == http_service.CAP_COORDINATE)
        answer = self.read_with('sam', 'glance', arm)
        self.assertEqual([('north', http_service.CAP_COORDINATE)], met)
        self.assertEqual(401, answer.status, ('area scope check', answer.data))
        self.assertNotIn('areas', answer.data)

    def test_r3_03_a_401_from_the_host_operator_read_is_the_pages_401(self):
        # r3-03: the host-coordination read inside the area-scope recheck answers 401 (sam coordinates north, so
        # north was read at "all"). It is the page's 401, not an empty operator list.
        self.member('north', 'sam', 'coordinator')
        armed, met = [], []

        def host_coordination(project_id, fresh=False, timeout=None):
            if armed and not met:
                met.append(project_id)
                raise http_service.HttpError(401, 'unauthenticated', 'Session expired')
            return {'schema_version': 1, 'operators': [], 'sessions': [], 'sessions_note': None}
        self.backend.host_coordination = host_coordination
        answer = self.read_with('sam', 'glance', lambda: armed.append(1))
        self.assertEqual(['north'], met)
        self.assertEqual(401, answer.status, ('host read', answer.data))
        self.assertNotIn('areas', answer.data)

    def test_r3_03_a_401_from_the_admin_probe_is_the_pages_401(self):
        # r3-03. First a pin (agy R3): a 401 from the FINAL program gate (prog's CAP_READ, after the rechecks) is the
        # page's 401, never the 404 that gate gives any other refusal.
        arm, met = self.armed_check(lambda project, capability: project == 'prog'
                                    and capability == http_service.CAP_READ)
        answer = self.read_with('nora', 'glance', arm)
        self.assertEqual([('prog', http_service.CAP_READ)], met)
        self.assertEqual(401, answer.status, ('final gate', answer.data))
        # Then the inner point (Codex R2-03): coordinators_of's optional admin probe (CAP_PROJECT_ADMIN in north)
        # answers 401 for nora, north's owner. It is the page's 401, not "no admin detail".
        arm, met = self.armed_check(lambda project, capability: project == 'north'
                                    and capability == http_service.CAP_PROJECT_ADMIN)
        answer = self.read_with('nora', 'glance', arm)
        self.assertEqual([('north', http_service.CAP_PROJECT_ADMIN)], met)
        self.assertEqual(401, answer.status, ('admin probe', answer.data))
        self.assertNotIn('areas', answer.data)

    def test_r4_06_a_401_from_the_first_scope_read_is_the_pages_401(self):
        # r4-06 (agy R3-N2): the 401 is armed BEFORE the backend's read. The first scope question for north (the host
        # read inside _program_lanes_as, which decides the scope the backend reads with) meets it. It is the page's
        # 401: the backend is never asked, and no area is shown.
        self.member('north', 'sam', 'coordinator')
        met, reached = [], []

        def host_coordination(project_id, fresh=False, timeout=None):
            if not met:
                met.append(project_id)
                raise http_service.HttpError(401, 'unauthenticated', 'Session expired')
            return {'schema_version': 1, 'operators': [], 'sessions': [], 'sessions_note': None}
        inner = self.backend.program

        def program(*args, **kw):
            reached.append(1)
            return inner(*args, **kw)
        self.backend.host_coordination = host_coordination
        self.backend.program = program
        try:
            answer = self.request('GET', '/v1/projects/prog/program?view=glance', token=self.tokens['sam'])
        finally:
            self.backend.program = inner
        self.assertEqual(['north'], met, 'the fixture: the first scope read asks the host for north')
        self.assertEqual(401, answer.status, ('first scope read', answer.data))
        self.assertEqual([], reached, 'the backend read after a 401')
        self.assertNotIn('areas', answer.data)

    def test_rows_name_their_lanes_and_never_show_an_actor_id(self):
        north = self.rows('nora')['north']['glance']
        items = [item for section in ('waits', 'stalls', 'signals') for item in north[section]['items']]
        self.assertTrue(items)
        for item in items:
            self.assertNotIn('actor', item)
        text = json.dumps(north)
        for name in ('ivy', 'jo'):
            self.assertNotIn(self.ids[name], text)
        self.assertEqual({'ivy', 'jo'}, {item['lane'] for item in north['stalls']['items']})

    def test_not_linked_names_an_expected_area_with_no_accepted_link(self):
        self.inproc.native_rows['prog'] = self.inproc.native_rows['prog'] + expected_entry_rows(
            'Expected areas: south, north, west', operator=OPERATOR)
        answer = self.glance('vera')
        self.assertEqual({'state': 'ok', 'areas': ['south', 'north', 'west'], 'label': 'Not linked:',
                          'not_linked': ['west']}, answer['expected'])
        self.assertEqual(['south', 'north', 'ghost'], [row['area'] for row in answer['areas']['items']])
        self.links['south'] = []                               # south's own side withdrawn: one-sided
        self.assertEqual(['south', 'west'], self.glance('vera')['expected']['not_linked'])

    def test_no_expected_entry_gives_no_not_linked_line(self):
        self.assertEqual({'state': 'none', 'areas': [], 'label': 'Not linked:', 'not_linked': []},
                         self.glance('vera')['expected'])

    def test_the_full_view_is_unchanged_beside_the_glance_view(self):
        full = self.request('GET', '/v1/projects/prog/program', token=self.tokens['nora']).data
        self.assertNotIn('view', full)
        self.assertNotIn('expected', full)
        for row in full['areas']['items']:
            self.assertNotIn('glance', row)
        self.assertTrue(any(row.get('lanes_rows') for row in full['areas']['items'] if row.get('visible')))
        glance = self.glance('nora')
        self.assertEqual([], [row['lanes_rows'] for row in glance['areas']['items'] if row.get('visible')][0])


class InProcessGlanceTests(GlanceAuthorizationTests, GlanceCase):
    mode = 'in-process'


@unittest.skipIf(fixture.endpoint is None, 'endpoint imports fcntl (POSIX-only)')
class EndpointGlanceTests(GlanceAuthorizationTests, GlanceCase):
    mode = 'endpoint'

    def test_both_backends_give_the_same_glance_block(self):
        def blocks(who):
            found = {}
            for row in self.glance(who)['areas']['items']:
                if row.get('glance'):
                    block = copy.deepcopy(row['glance'])
                    for section in ('waits', 'stalls', 'signals'):
                        for entry in block[section]['items']:
                            entry.pop('age_seconds', None)
                    found[row['area']] = block
            return found
        for who in ('nora', 'cleo', 'ivy', 'vera'):
            through_endpoint = blocks(who)
            self.httpd.RequestHandlerClass.backend = self.inproc
            in_process = blocks(who)
            self.httpd.RequestHandlerClass.backend = self.backend
            self.assertEqual(through_endpoint, in_process, who)


class EndpointRefusalTests(unittest.TestCase):

    @unittest.skipIf(fixture.endpoint is None, 'endpoint imports fcntl (POSIX-only)')
    def test_a9_only_the_service_may_name_a_readable_set_or_a_scope_with_the_glance_view(self):
        for args in (['--view', 'glance', '--readable', 'qq'], ['--view', 'glance', '--lanes-as', 'qq|all|0|x']):
            try:
                fixture.endpoint.program_answer(Path('/nonexistent-root'), Path('/nonexistent-root/projects/pp'),
                                                'pp', args, 'op', key_projects=frozenset({'pp'}), by_service=False)
                refused = None
            except Exception as error:          # anything else than the refusal is a failure, not an error
                refused = error
            self.assertIsInstance(refused, ValueError, args)
            self.assertEqual(trace_read.READABLE_REFUSED, str(refused))


# -- slice S2 over HTTP: recent releases (ruling B4, Q10) and decisions not adopted, on both backends ---------------
from test_lifecycle_liveness_model import Scenario  # noqa: E402
from test_lifecycle_release import ACTOR as RELEASE_ISSUER  # noqa: E402


class GlanceReleaseTests:
    """north also holds two releases to production, written by the kit's release code on 2026-10-01 (so outside
    the default window of 14 days and inside a window of 365)."""

    def setUp(self):
        super().setUp()
        released = Scenario()
        released.run('R1')
        released.run('R2')
        self.area_rows['north'].rows.extend(copy.deepcopy(released.store.rows))

    def get(self, query, who='vera'):
        return self.request('GET', '/v1/projects/prog/program' + query, token=self.tokens[who])

    def block(self, who, area='north', query=''):
        row = self.rows(who, query)[area]
        self.assertIn('glance', row, (who, area))
        for key in ('releases', 'decisions'):
            self.assertIn(key, row['glance'], (who, area))
        return row['glance']

    def test_releases_days_is_an_argument_of_the_glance_view_from_1_to_365(self):
        self.assertEqual(200, self.get('?view=glance&releases_days=30').status)
        self.assertEqual(200, self.get('?view=glance&releases_days=365').status)
        for query in ('?releases_days=30', '?view=full&releases_days=30', '?view=glance&releases_days=0',
                      '?view=glance&releases_days=366', '?view=glance&releases_days=x',
                      '?view=glance&releases_days=-1', '?view=glance&releases_days=1000'):
            answer = self.get(query)
            self.assertIn(answer.status, (400, 422), (query, answer.data))

    def test_the_window_is_14_days_unless_releases_days_says_otherwise(self):
        default = self.block('vera')['releases']
        self.assertEqual((14, 0, 2, [], 'ok'), (default['window_days'], default['total'], default['older'],
                                                default['items'], default['state']))
        wide = self.block('vera', query='&releases_days=365')['releases']
        self.assertEqual((365, 2, 0), (wide['window_days'], wide['total'], wide['older']))
        self.assertEqual([('R2', 'production'), ('R1', 'production')],
                         [(r['release_id'], r['environment']) for r in wide['items']])

    def test_q10_every_reader_of_the_area_reads_its_release_rows_without_evidence_or_issuer(self):
        seen = {}
        for who in ('vera', 'nora', 'cleo', 'ivy'):          # ivy contributes to north: scope own, releases whole
            releases = self.block(who, query='&releases_days=365')['releases']
            seen[who] = releases
            for row in releases['items']:
                self.assertEqual({'release_id', 'environment', 'recorded_at', 'tasks', 'live_tasks', 'liveness'},
                                 set(row))
            self.assertNotIn(RELEASE_ISSUER, json.dumps(releases))
        self.assertEqual(1, len({json.dumps(found, sort_keys=True) for found in seen.values()}))

    def test_an_area_with_no_release_reads_no_releases_recorded(self):
        self.area_rows['north'].rows[:] = [row for row in self.area_rows['north'].rows
                                           if not any(label.startswith('deployed:') for label in row.get('labels') or [])]
        releases = self.block('vera')['releases']
        self.assertEqual(('none', 'no releases recorded', 0, []),
                         (releases['state'], releases['note'], releases['total'], releases['items']))

    def test_decisions_not_adopted_is_a_count_and_zero_with_no_decision(self):
        self.assertEqual({'not_adopted': 0}, self.block('vera')['decisions'])

    def test_a_hidden_area_shows_no_releases(self):
        released = Scenario()
        released.run('R1')
        self.area_rows['south'].rows.extend(released.store.rows)
        rows = self.rows('vera', '&releases_days=365')
        self.assertNotIn('glance', rows['south'])
        self.assertEqual(1, json.dumps(self.glance('vera', '&releases_days=365')).count('"R1"'))


class InProcessGlanceReleaseTests(GlanceReleaseTests, GlanceCase):
    mode = 'in-process'


@unittest.skipIf(fixture.endpoint is None, 'endpoint imports fcntl (POSIX-only)')
class EndpointGlanceReleaseTests(GlanceReleaseTests, GlanceCase):
    mode = 'endpoint'


class EndpointReleaseArgumentTests(unittest.TestCase):

    @unittest.skipIf(fixture.endpoint is None, 'endpoint imports fcntl (POSIX-only)')
    def test_the_endpoint_takes_releases_days_only_with_the_glance_view(self):
        for args in (['--releases-days', '30'], ['--view', 'full', '--releases-days', '30'],
                     ['--view', 'glance', '--releases-days', '0'], ['--view', 'glance', '--releases-days', '366']):
            with self.assertRaises(ValueError, msg=args):
                fixture.endpoint.program_answer(Path('/nonexistent-root'), Path('/nonexistent-root/projects/pp'),
                                                'pp', args, 'op', key_projects=frozenset({'pp'}), by_service=False)


# -- slice S3 over HTTP: milestones (ruling B2, option A), on both backends -----------------------------------------
class GlanceMilestoneTests:
    """north has a milestone epic with two children; south (which nobody here may read) has a canary milestone."""

    def setUp(self):
        super().setUp()
        north, south = self.area_rows['north'], self.area_rows['south']
        epic = north.task(None, 'North launch milestone', status='open')
        north.rows[-1].update(issue_type='epic', description='The launch.\nTarget: %s' % north.ahead(24 * 9)[:10])
        for status in ('open', 'closed'):
            north.task(None, 'North launch step', status=status)
            north.rows[-1]['dependencies'] = [{'issue_id': north.rows[-1]['id'], 'depends_on_id': epic,
                                               'type': 'parent-child'}]
        south.task(None, 'South milestone canary', status='open')
        south.rows[-1].update(issue_type='epic', description='Target: %s' % south.ahead(24)[:10])
        self.epic = epic

    def milestones(self, who):
        row = self.rows(who)['north']
        self.assertIn('glance', row, who)
        self.assertIn('milestones', row['glance'], who)
        return row['glance']['milestones']

    def test_every_reader_of_the_area_reads_its_milestones(self):
        for who in ('vera', 'nora', 'cleo', 'ivy'):           # ivy contributes: milestones are task rows (CAP_READ)
            found = self.milestones(who)
            self.assertEqual(('ok', 1), (found['state'], found['total']), who)
            item = found['items'][0]
            self.assertEqual((self.epic, 'North launch milestone', 'ok', 1, 2, False),
                             (item['id'], item['title'], item['target_state'], item['children_open'],
                              item['children_total'], item['overdue']), who)

    def test_no_milestone_of_an_unreadable_area_is_anywhere_in_the_answer(self):
        for who in ('vera', 'nora', 'cleo', 'ivy', 'carl'):
            self.assertNotIn('South milestone canary', json.dumps(self.glance(who)), who)


class InProcessGlanceMilestoneTests(GlanceMilestoneTests, GlanceCase):
    mode = 'in-process'


@unittest.skipIf(fixture.endpoint is None, 'endpoint imports fcntl (POSIX-only)')
class EndpointGlanceMilestoneTests(GlanceMilestoneTests, GlanceCase):
    mode = 'endpoint'

    def test_both_backends_give_the_same_milestones(self):
        through_endpoint = self.milestones('nora')
        self.httpd.RequestHandlerClass.backend = self.inproc
        in_process = self.milestones('nora')
        self.httpd.RequestHandlerClass.backend = self.backend
        self.assertEqual(through_endpoint, in_process)


# -- slice S4: owner to-dos per area, in the service (T1-T6, A10, C4; ruling Q5: the to-do's own audience) ----------
import sqlite3  # noqa: E402
from contextlib import closing  # noqa: E402

import owner_ledger  # noqa: E402
import owner_todos  # noqa: E402

EMPTY_TODOS = {'state': 'ok', 'open': 0, 'open_more': False, 'overdue': 0, 'items': []}
TODO_FIELDS = {'id', 'title', 'horizon', 'due_at', 'overdue', 'raised_by'}


class GlanceTodoTests:
    """ivy contributes to north and south and is the subject of three to-dos raised by rae: "North todo for Ivy",
    "South todo for Ivy" and, for sam (south's owner), "South todo for Sam". stu is ivy's steward in north only and
    rae in south only; both coordinate north and south and read prog, as sam does. Ivy's agent Nix is granted prog
    and north. A subject who does not coordinate (ivy) and a steward grant in one area only (stu) are what make the
    audience mutants G16 and G10 visible."""

    def setUp(self):
        super().setUp()
        for name, places in {'stu': {'prog': 'viewer', 'north': 'coordinator', 'south': 'coordinator'},
                             'rae': {'prog': 'viewer', 'north': 'coordinator', 'south': 'coordinator'}}.items():
            self.ids[name] = self.create_account(self.admin, name, name + '-password-1')
            for pid, role in places.items():
                self.member(pid, name, role)
            self.tokens[name] = self.login(name, name + '-password-1')[0]
        self.member('prog', 'sam', 'viewer')
        self.member('south', 'ivy', 'contributor')
        self.area_rows['south'].busy(self.ids['sam'], 'South busy task')
        for area, steward in (('north', 'stu'), ('south', 'rae')):
            done = self.request('PUT', '/v1/admin/owner-stewards',
                                {'project_id': area, 'subject_id': self.ids['ivy'], 'steward_id': self.ids[steward],
                                 'enabled': True}, token=self.admin)
            self.assertEqual(200, done.status, done.data)
        for area, subject, title in (('north', 'ivy', 'North todo for Ivy'), ('south', 'ivy', 'South todo for Ivy'),
                                     ('south', 'sam', 'South todo for Sam')):
            made = self.request('POST', '/v1/projects/%s/owner-todos' % area,
                                {'subject_id': self.ids[subject], 'horizon': 'now', 'title': title,
                                 'reason': 'The fixture needs an answer.', 'default_text': 'Keep it as it is.'},
                                token=self.tokens['rae'], key='glance-todo-%s-%s' % (area, subject))
            self.assertEqual(201, made.status, made.data)
        nix = self.request('POST', '/v1/agents', {'name': 'Nix', 'working_directory': '/home/x/nix',
                                                  'projects': ['prog', 'north']}, token=self.tokens['ivy'])
        self.assertEqual(201, nix.status, nix.data)
        self.tokens['nix'] = nix.data['credential']['secret']

    def todos(self, who, area='north', token=None):
        answer = self.request('GET', '/v1/projects/prog/program?view=glance', token=token or self.tokens[who])
        self.assertEqual(200, answer.status, answer.data)
        rows = {row['area']: row for row in answer.data['areas']['items']}
        self.assertIn('glance', rows[area], (who, area))
        self.assertIn('owner_todos', rows[area]['glance'], (who, area))
        return rows[area]['glance']['owner_todos']

    def listed(self, who, area):
        answer = self.request('GET', '/v1/projects/%s/owner-todos?status=open&limit=50' % area,
                              token=self.tokens[who])
        return answer.data['items'] if answer.status == 200 else []

    def titles(self, block):
        return sorted(item['title'] for item in block['items'])

    def test_todo_rows_are_list_todos_rows(self):
        for who in ('ivy', 'stu', 'rae'):
            for area in ('north', 'south'):
                block = self.todos(who, area)
                expected = self.listed(who, area)
                self.assertEqual([(t['id'], t['title'], t['horizon'], t['due_at'], t['overdue'], t['raiser']['name'])
                                  for t in expected],
                                 [(t['id'], t['title'], t['horizon'], t['due_at'], t['overdue'], t['raised_by'])
                                  for t in block['items']], (who, area))
                self.assertEqual((len(expected), sum(1 for t in expected if t['overdue'])),
                                 (block['open'], block['overdue']), (who, area))
                for item in block['items']:
                    self.assertEqual(TODO_FIELDS, set(item))

    def test_t1_the_person_a_todo_is_for_sees_it_under_its_area(self):
        # ivy is only a contributor in both areas: being the subject is enough (G16).
        self.assertEqual(['North todo for Ivy'], self.titles(self.todos('ivy')))
        self.assertEqual(['South todo for Ivy'], self.titles(self.todos('ivy', 'south')))

    def test_t2_a_steward_session_sees_the_subjects_todos_only_where_granted(self):
        self.assertEqual(['North todo for Ivy'], self.titles(self.todos('stu')))
        self.assertEqual(EMPTY_TODOS, self.todos('stu', 'south'))      # coordinates south, no grant there (G10)

    def test_t3_a_raiser_sees_what_it_raised_while_it_coordinates_and_not_after(self):
        self.assertEqual(['North todo for Ivy'], self.titles(self.todos('rae')))
        self.assertEqual(['South todo for Ivy', 'South todo for Sam'], self.titles(self.todos('rae', 'south')))
        self.member('north', 'rae', 'viewer')
        self.assertEqual(EMPTY_TODOS, self.todos('rae'))
        self.assertEqual(['South todo for Ivy', 'South todo for Sam'], self.titles(self.todos('rae', 'south')))

    def test_t3_the_raiser_alone_sees_a_todo_it_is_no_steward_of(self):
        self.assertIn('South todo for Sam', self.titles(self.todos('rae', 'south')))     # G17
        self.assertNotIn('South todo for Sam', json.dumps(self.glance('stu')))

    def test_t4_a_program_coordinator_who_is_no_party_sees_no_todo_and_no_count(self):
        self.assertEqual(EMPTY_TODOS, self.todos('cleo'))              # Q13 widens lanes, never to-dos (G8)
        self.assertNotIn('North todo for Ivy', json.dumps(self.glance('cleo')))

    def test_t5_the_subjects_own_agent_sees_none(self):
        self.assertEqual(EMPTY_TODOS, self.todos('nix', token=self.tokens['nix']))     # G9

    def test_t6_a_refused_or_failed_todo_read_leaves_the_block_empty_and_the_page_whole(self):
        before = self.rows('ivy')
        # The harness's admin made the projects, so it is a member of each; as a superuser who is NOT a member of
        # north it still reads north, and list_todos refuses it there (owner_facts.member) (G19).
        admin_id = self.admin_user['id'] if isinstance(self.admin_user, dict) else self.admin_user
        left = self.request('DELETE', '/v1/projects/north/members/%s' % admin_id, token=self.admin)
        self.assertIn(left.status, (200, 204), left.data)
        admin = self.request('GET', '/v1/projects/prog/program?view=glance', token=self.admin)
        self.assertEqual(200, admin.status, admin.data)
        rows = {row['area']: row for row in admin.data['areas']['items']}
        self.assertIn('glance', rows['north'])
        self.assertEqual(EMPTY_TODOS, rows['north']['glance'].get('owner_todos'))
        self.assertIn('waits', rows['north']['glance'])
        with closing(sqlite3.connect(self.store.records.path)) as db, db:
            db.execute('DROP TABLE owner_todos')
        damaged = self.rows('ivy')
        block = damaged['north']['glance']
        self.assertIn('owner_todos', block)
        self.assertEqual({'state': 'unavailable', 'open': 0, 'open_more': False, 'overdue': 0, 'items': []},
                         block['owner_todos'])
        kept = copy.deepcopy(before['north']['glance'])
        kept.pop('owner_todos', None)
        block.pop('owner_todos')
        for section in ('waits', 'stalls', 'signals'):
            for entry in kept[section]['items'] + block[section]['items']:
                entry.pop('age_seconds', None)
        self.assertEqual(kept, block)

    def test_a10_owner_todos_are_attached_only_after_the_last_check(self):
        inner = self.backend.program
        events = []                     # r2 (agy F2): every backend read and every to-do read, in order

        def program(*args, **kw):
            answer = inner(*args, **kw)
            events.append(('read', None))
            if not getattr(self, 'removed', False):
                self.removed = True
                self.unmember('north', 'stu')
            return answer
        self.backend.program = program
        real_list = owner_todos.OwnerTodos.list_todos

        def list_todos(todos, principal, project_id, query):
            events.append(('todos', project_id))
            return real_list(todos, principal, project_id, query)
        with patch.object(owner_todos.OwnerTodos, 'list_todos', list_todos):
            answer = self.request('GET', '/v1/projects/prog/program?view=glance', token=self.tokens['stu'])
        self.assertEqual(200, answer.status, answer.data)
        rows = {row['area']: row for row in answer.data['areas']['items']}
        self.assertEqual(program_view.area_row('north', 'linked'), rows['north'])      # G11
        self.assertNotIn('North todo for Ivy', json.dumps(answer.data))
        # The lost area's ledger is never read, and every to-do read comes after the last backend read (AM5).
        self.assertNotIn(('todos', 'north'), events, events)
        reads = [index for index, (kind, _) in enumerate(events) if kind == 'read']
        todos = [index for index, (kind, _) in enumerate(events) if kind == 'todos']
        self.assertEqual(2, len(reads), events)
        self.assertTrue(todos and min(todos) > max(reads), events)
        self.assertEqual([('todos', 'south')], [events[index] for index in todos], events)

    def test_c4_one_ledger_read_per_readable_area_and_none_without_a_ledger(self):
        opened = []
        inner = owner_ledger.transaction

        def counted(*args, **kw):
            opened.append(1)
            return inner(*args, **kw)
        with patch.object(owner_ledger, 'transaction', counted):
            rows = self.rows('rae')
            visible = [row['area'] for row in rows.values() if row.get('glance')]
            for area in visible:
                self.assertIn('owner_todos', rows[area]['glance'], area)
            self.assertEqual(['North todo for Ivy', 'South todo for Ivy', 'South todo for Sam'],
                             sorted(t for area in visible for t in self.titles(rows[area]['glance']['owner_todos'])))
            self.assertEqual(len(visible), len(opened), visible)                       # K5
            del opened[:]
            with self.store.lock:
                self.store.state.pop(owner_todos.EXPECTED, None)       # an installation with no to-do ledger
            rows = self.rows('rae')
            self.assertEqual(0, len(opened))
            for row in rows.values():
                if row.get('glance'):
                    self.assertEqual(EMPTY_TODOS, row['glance'].get('owner_todos'))

    def test_t7_a_todo_row_that_does_not_decode_gives_the_unavailable_block_and_the_page_whole(self):
        # r2, A-05: a stored horizon out of range (the schema allows any integer) made list_todos raise IndexError
        # and the page answer 500. It is that area's block marked unavailable; the other area is untouched.
        with closing(sqlite3.connect(self.store.records.path)) as db, db:
            db.execute("UPDATE owner_todos SET horizon=7 WHERE title='North todo for Ivy'")
        answer = self.request('GET', '/v1/projects/prog/program?view=glance', token=self.tokens['ivy'])
        self.assertEqual(200, answer.status, answer.data)
        rows = {row['area']: row for row in answer.data['areas']['items']}
        self.assertEqual({'state': 'unavailable', 'open': 0, 'open_more': False, 'overdue': 0, 'items': []},
                         rows['north']['glance']['owner_todos'])
        self.assertEqual(['South todo for Ivy'], self.titles(rows['south']['glance']['owner_todos']))
        self.assertIn('waits', rows['north']['glance'])

    def test_t8_a_401_from_the_todo_read_is_the_pages_401(self):
        # r2 (agy F1): a lost session met by the to-do read is the page's own 401, never an empty block (AM10).
        def list_todos(todos, principal, project_id, query):
            raise http_service.HttpError(401, 'unauthenticated', 'Session expired')
        with patch.object(owner_todos.OwnerTodos, 'list_todos', list_todos):
            answer = self.request('GET', '/v1/projects/prog/program?view=glance', token=self.tokens['ivy'])
        self.assertEqual(401, answer.status, answer.data)
        self.assertNotIn('areas', answer.data)

    def test_no_todo_of_an_unreadable_area_is_anywhere_in_the_answer(self):
        for who in ('vera', 'cleo', 'nora'):
            text = json.dumps(self.glance(who))
            for title in ('South todo for Sam', 'South todo for Ivy'):
                self.assertNotIn(title, text, who)


class InProcessGlanceTodoTests(GlanceTodoTests, GlanceCase):
    mode = 'in-process'


@unittest.skipIf(fixture.endpoint is None, 'endpoint imports fcntl (POSIX-only)')
class EndpointGlanceTodoTests(GlanceTodoTests, GlanceCase):
    mode = 'endpoint'


# -- r2 (unit A review rc-6505A, item A-01): the host path's own scope for a bound or project-only key -------------
import inspect  # noqa: E402
import shutil  # noqa: E402
import subprocess  # noqa: E402

#: r4: a project's session registry that cannot be read (damaged, unreadable or not JSON), as sessions raises it.
UNREADABLE = 'unreadable'


class CountedOwners(dict):
    """An owner map (actor -> principal) that records every key looked up in it (r6-02)."""

    def __init__(self, *args):
        super().__init__(*args)
        self.lookups = []

    def get(self, key, default=None):
        self.lookups.append(key)
        return super().get(key, default)

    def __getitem__(self, key):
        self.lookups.append(key)
        return super().__getitem__(key)

    def __contains__(self, key):
        self.lookups.append(key)
        return super().__contains__(key)


class RegistrySource:
    """Each project's session registry as the endpoint reads it (``sessions.read_registry``, under every owner map),
    with the reads counted per project. ``registries``: {project: owner map} for a registry that holds still, a LIST of
    owner maps read in turn (the last one stays) for one that changes during the request, or UNREADABLE."""

    def __init__(self, registries, default=None):
        self.registries, self.default, self.reads = registries, default, {}

    def __call__(self, path):
        name = Path(path).name
        count = self.reads[name] = self.reads.get(name, 0) + 1
        found = self.registries.get(name, self.default) or {}
        if isinstance(found, list):
            found = found[min(count, len(found)) - 1]
        if found == UNREADABLE:
            raise ValueError('The session registry cannot be read: it is damaged, unreadable or not JSON; '
                             'nothing was changed')
        return {'schema_version': 1, 'records': {}, 'owners': dict(found)}


@unittest.skipIf(fixture.endpoint is None, 'endpoint imports fcntl (POSIX-only)')
class HostScopeTests(GlanceCase):
    """A-01: the endpoint's program read on the HOST path (no web service), in both views. A project-only key and a
    key bound to a non-operator principal read each area's lanes, waits and stalls at ``own``, the scope the
    ordinary Lanes and Waiting reads give them (``endpoint.lanes_scope_for``); the host route with no key, and a key
    bound to an operator, read ``all``. Driven through ``endpoint.execute``, the host's own entry, with the
    authority state at the host's path and the registry giving the actor to the key's principal."""

    mode = 'endpoint'
    ACTOR = 'kim-host'

    def setUp(self):
        super().setUp()
        self.root = self.tmp_path / 'endpoint-root'
        shutil.copyfile(str(self.store.path), str(self.root / 'http-state.json'))

    def host(self, view, key_projects=None, key_principal=None, owner=None):
        owners = {self.ACTOR: owner or key_principal, OPERATOR: 'p-ops'}
        return self.host_read(view, key_principal, RegistrySource({}, default=owners), key_projects)[0]

    def host_read(self, view, key_principal, source, key_projects=None):
        """``(answer, done)`` of the host's program read, every registry read answered by ``source`` (r4: at
        ``sessions.read_registry``, which every owner map is read through)."""
        endpoint = fixture.endpoint
        request = {'action': 'program', 'project': 'prog', 'actor': self.ACTOR,
                   'args': ['--view', view] if view == 'glance' else []}
        with patch('sessions.read_registry', source):
            try:
                done = endpoint.execute(self.root, request, key_projects=key_projects, key_principal=key_principal)
            except Exception as error:      # an endpoint that cannot answer this read fails the test, never errors
                import traceback
                raise AssertionError('the host read was refused: %r\n%s' % (error, traceback.format_exc()[-1500:])) from None
        self.assertEqual(0, done.get('returncode'), done)
        return json.loads(done['stdout']), done

    @staticmethod
    def north(answer):
        return next(row for row in answer['areas']['items'] if row['area'] == 'north')

    def assert_own(self, answer, view, who):
        north = self.north(answer)
        self.assertTrue(north.get('visible'), (who, view))
        text = json.dumps(answer)
        for title in ('Jo overdue wait', 'Ivy quiet task'):
            self.assertNotIn(title, text, (who, view))
        if view == 'glance':
            self.assertEqual(('own', 'own', 0, 0),
                             (north['glance']['waits']['scope'], north['glance']['stalls']['scope'],
                              north['glance']['waits']['total'], north['glance']['stalls']['total']), (who, view))
        else:
            self.assertEqual([], north.get('lanes_rows'), (who, view))

    def assert_all(self, answer, view, who):
        north = self.north(answer)
        self.assertTrue(north.get('visible'), (who, view))
        if view == 'glance':
            self.assertEqual(('all', 2), (north['glance']['stalls']['scope'], north['glance']['stalls']['total']),
                             (who, view))
            self.assertIn('Jo overdue wait', json.dumps(answer), (who, view))
        else:
            self.assertEqual(2, len(north.get('lanes_rows') or []), (who, view))

    def test_a01_a_project_only_key_reads_its_own_lane_in_both_views(self):
        for view in ('glance', 'full'):
            self.assert_own(self.host(view, key_projects=['prog', 'north', 'south']), view, 'project-only key')

    def test_a01_a_key_bound_to_a_non_operator_reads_its_own_lane_in_both_views(self):
        if 'key_principal' not in inspect.signature(fixture.endpoint.program_answer).parameters:
            raise AssertionError('program_answer is not given the key principal: a bound key reads at "all"')
        for view in ('glance', 'full'):
            self.assert_own(self.host(view, key_projects=['prog', 'north', 'south'], key_principal='p-kim'), view,
                            'bound key')
            # A key bound to a principal with no project list: only the principal makes it "own" (A01b).
            self.assert_own(self.host(view, key_principal='p-kim'), view, 'bound key, no project list')

    def test_a01_the_host_route_and_an_operator_key_still_read_every_lane(self):
        for view in ('glance', 'full'):
            self.assert_all(self.host(view), view, 'host route')
            self.assert_all(self.host(view, key_principal='p-ops'), view, 'operator key')

    # -- r3-01 (rc-6505A-r2, Codex R2-01 = agy R1): the area's OWN registry decides ------------------------------

    def host_registries(self, view, key_principal, registries, key_projects=None):
        """``host`` with one registry per project (``registries``: {project: {actor: principal}}), as on a real host:
        each project's ``.sessions.json`` is its own."""
        return self.host_read(view, key_principal, RegistrySource(registries), key_projects)[0]

    def assert_nothing_of_north(self, answer, view, who):
        self.assertEqual(program_view.area_row('north', 'linked'), self.north(answer), (who, view))
        text = json.dumps(answer)
        for title in ('Jo overdue wait', 'Ivy quiet task'):
            self.assertNotIn(title, text, (who, view))

    def test_r3_01_an_actor_another_principal_owns_in_the_area_reads_nothing_of_it(self):
        ops = {OPERATOR: 'p-ops'}
        for view in ('glance', 'full'):
            # Same owner in both registries: the ordinary rule, "own" for a non-operator.
            same = {'prog': {self.ACTOR: 'p-kim', **ops}, 'north': {self.ACTOR: 'p-kim', **ops}}
            self.assert_own(self.host_registries(view, 'p-kim', same), view, 'same owner')
            # agy R1 exploit 1: in north the same actor name belongs to the OPERATOR's principal. kim's key must not
            # read north at all, let alone at "all".
            for other in ('p-ops', 'p-ivy'):
                registries = {'prog': {self.ACTOR: 'p-kim', **ops}, 'north': {self.ACTOR: other, **ops}}
                self.assert_nothing_of_north(self.host_registries(view, 'p-kim', registries), view,
                                             'north actor owned by ' + other)
                self.assert_nothing_of_north(
                    self.host_registries(view, 'p-kim', registries, key_projects=['prog', 'north', 'south']), view,
                    'north actor owned by %s, with a project list' % other)

    def test_r3_01_an_actor_with_no_binding_in_the_area_reads_nothing_of_it(self):
        ops = {OPERATOR: 'p-ops'}
        for view in ('glance', 'full'):
            # Same owner, an operator's key: the ordinary rule, "all".
            same = {'prog': {self.ACTOR: 'p-ops', **ops}, 'north': {self.ACTOR: 'p-ops', **ops}}
            self.assert_all(self.host_registries(view, 'p-ops', same), view, 'same owner, operator key')
            # No binding of the actor in north: the ordinary read of north refuses this key, so the program shows
            # nothing of north (never a fall-back to "own" under an identity north does not give the key).
            for key in ('p-kim', 'p-ops'):
                registries = {'prog': {self.ACTOR: key, **ops}, 'north': dict(ops)}
                self.assert_nothing_of_north(self.host_registries(view, key, registries), view, 'no binding, ' + key)
            # Operator standing is the AREA's too (agy AM-A01): north gives the actor to p-ops but does not bind the
            # listed operator name to p-ops, so the ordinary read of north is "own"; prog's registry, which does, is
            # not north's.
            registries = {'prog': {self.ACTOR: 'p-ops', **ops}, 'north': {self.ACTOR: 'p-ops'}}
            self.assert_own(self.host_registries(view, 'p-ops', registries), view, 'operator standing in prog only')

    # -- r4-01 (rc-6505A-r3, Codex R3-C01): the area's identity is gated before anything of the area is read ---------

    def test_r4_01_a_refused_area_is_not_read_before_its_gate(self):
        # north gives the actor to another principal. Nothing of north is read for this key: no export (cached or
        # fresh), no requirements governance, no reference catalog over its rows, and no native call beyond the one
        # read of its program.member-of key that the link fact needs; no native diagnostic of north reaches stderr.
        # The uncached ``interface_rows`` path reads north as None, with no read either. south, which the key may
        # read, is the control: it is exported, and its diagnostic reaches stderr.
        endpoint = fixture.endpoint
        import native
        import read_cache
        import reference_records
        ops = {OPERATOR: 'p-ops'}
        registries = {'prog': {self.ACTOR: 'p-kim', **ops}, 'north': {self.ACTOR: 'p-ivy', **ops},
                      'south': {self.ACTOR: 'p-kim', **ops}}
        held = {id(rows): name for name, rows in self.inproc.native_rows.items()}
        export_rows, links_of, governance_of = (read_cache.cached_export_rows, reference_records.links,
                                                trace_read.read_governance)
        interface_section = endpoint.interface_section
        real_member_item = self.real_member_item
        for view in ('glance', 'full'):
            exported, governed, catalogued, commands, asked = [], [], [], [], []

            def export(root_, path, run, name=None):
                exported.append(name or Path(path).name)
                run(['export', '--all'])            # as a fresh export: its native diagnostics are the read's warnings
                return export_rows(root_, path, run, name)

            def governance(rows, journal, project):
                governed.append(project)
                return governance_of(rows, journal, project)

            def links(rows, operators):
                catalogued.append(held.get(id(rows), 'other rows'))
                return links_of(rows, operators)

            def run(command, env, timeout=None):
                where = Path(command[command.index('--directory') + 1]).name
                rest = list(command[command.index('--directory') + 2:])
                while rest[:1] == ['--sandbox'] or rest[:1] == ['--actor']:     # native.argv's fixed prefix
                    rest = rest[2:] if rest[0] == '--actor' else rest[1:]
                commands.append((where, rest))
                return subprocess.CompletedProcess(command, 0, stdout='[]',
                                                   stderr='native-diagnostic-of-%s\n' % where)

            def interfaces(*args):
                asked.append(args[4]('north'))      # the uncached path, for an area no row of the page read
                return interface_section(*args)
            targets = [patch('read_cache.cached_export_rows', export), patch('trace_read.read_governance', governance),
                       patch('reference_records.links', links), patch.object(native, 'run', run),
                       patch.object(endpoint, 'interface_section', interfaces),
                       patch.object(endpoint, 'environment', lambda root_: {})]
            if real_member_item is not None:
                # The real link-fact read, over the native double: one key read, its diagnostics dropped.
                targets.append(patch.object(endpoint, '_area_member_item', real_member_item))
            for target in targets:
                target.start()
            try:
                answer, done = self.host_read(view, 'p-kim', RegistrySource(registries))
            finally:
                for target in reversed(targets):
                    target.stop()
            self.assertIn('south', exported, (view, 'control: south is read'))
            self.assertIn('native-diagnostic-of-south', done['stderr'], (view, 'control: the spy reaches stderr'))
            self.assertNotIn('north', exported, (view, 'north exported before its gate'))
            self.assertNotIn('north', governed, (view, 'north governance read before its gate'))
            self.assertNotIn('north', catalogued, (view, 'north catalogued before its gate'))
            self.assertNotIn('native-diagnostic-of-north', done['stderr'], (view, 'a refused area reached stderr'))
            north_commands = [args for where, args in commands if where == 'north']
            self.assertTrue(all('export' not in args and args[:1] in (['list'], ['show']) for args in north_commands),
                            (view, north_commands))
            if real_member_item is not None:
                self.assertTrue(north_commands, (view, 'the link fact is read from north\'s member-of key'))
                self.assertTrue(all('reference-key:program-member-of' in args for args in north_commands
                                    if args[:1] == ['list']),
                                (view, north_commands))
            # The row: north's name and its link fact only (the double's key read finds no member-of row here).
            row = self.north(answer)
            self.assertEqual(program_view.area_row('north', row['state']), row, view)
            self.assertNotIn('Jo overdue wait', json.dumps(answer), view)
            self.assertEqual([None] if view == 'full' else [], asked, (view, 'interface_rows of a refused area'))
        self.assertIsNotNone(real_member_item, 'no separate read of a refused area\'s link fact')

    def test_r4_01_a_refused_area_keeps_its_link_fact(self):
        ops = {OPERATOR: 'p-ops'}
        for view in ('glance', 'full'):
            registries = {'prog': {self.ACTOR: 'p-kim', **ops}, 'north': {self.ACTOR: 'p-ivy', **ops}}
            self.assert_nothing_of_north(self.host_registries(view, 'p-kim', registries), view, 'link fact kept')

    # -- r4-02 (Codex R3-C02): ONE read of the area's registry for its identity and its scope ----------------------

    def test_r4_02_a_registry_changed_after_the_identity_read_gives_no_area_wide_row(self):
        ops = {OPERATOR: 'p-ops'}
        for view in ('glance', 'full'):
            # north binds the listed operator name to kim's principal from its second read on ("operator added"):
            # kim would be an operator by principal. Identity and scope come from the first read: "own".
            source = RegistrySource({'prog': {self.ACTOR: 'p-kim', **ops},
                                     'north': [{self.ACTOR: 'p-kim', **ops}, {self.ACTOR: 'p-kim', OPERATOR: 'p-kim'}],
                                     'south': {self.ACTOR: 'p-kim', **ops}})
            self.assert_own(self.host_read(view, 'p-kim', source)[0], view, 'operator added after the first read')
            self.assertEqual(1, source.reads.get('north'), (view, 'north\'s registry is read once'))

    def test_r4_02_a_registry_unreadable_after_its_one_read_never_falls_back(self):
        ops = {OPERATOR: 'p-ops'}
        for view in ('glance', 'full'):
            # north gives kim to p-ops, an operator's principal: "all" from that read. Every later read of north's
            # registry fails. r3 read it again for the scope and fell back to the listed name ("own"), then failed
            # the page; one read gives the scope of the read the identity was checked on, and the page whole.
            source = RegistrySource({'prog': {self.ACTOR: 'p-ops', **ops},
                                     'north': [{self.ACTOR: 'p-ops', **ops}, UNREADABLE],
                                     'south': {self.ACTOR: 'p-ops', **ops}})
            self.assert_all(self.host_read(view, 'p-ops', source)[0], view, 'unreadable after the one read')
            self.assertEqual(1, source.reads.get('north'), (view, 'north\'s registry is read once'))

    # -- r4-04 (Codex R3-C03): a damaged area registry hides that area; the page stays -----------------------------

    def test_r4_04_a_damaged_area_registry_hides_that_area_and_not_the_page(self):
        ops = {OPERATOR: 'p-ops'}
        for view in ('glance', 'full'):
            for key in ('p-kim', 'p-ops', None):
                who = 'key %s' % key if key else 'host route'
                source = RegistrySource({'prog': {self.ACTOR: key or 'p-kim', **ops}, 'north': UNREADABLE,
                                         'south': {self.ACTOR: key or 'p-kim', **ops}})
                answer = self.host_read(view, key, source)[0]
                self.assert_nothing_of_north(answer, view, 'damaged registry, ' + who)
                south = next(row for row in answer['areas']['items'] if row['area'] == 'south')
                self.assertTrue(south.get('visible'), (view, who, 'the rest of the page'))

    # -- r5 (rc-6505A-r4) --------------------------------------------------------------------------------------------

    def service_read(self, view, key_principal, source, readable=('prog', 'south'), extra=()):
        """``(answer, done)`` of the web service's program read (``by_service``: the launch with an authority
        store), its readable set ``readable``; every registry read answered by ``source``."""
        endpoint = fixture.endpoint
        args = (['--view', view] if view == 'glance' else []) + list(extra)
        for project in readable:
            args += ['--readable', project]
        request = {'action': 'program', 'project': 'prog', 'actor': self.ACTOR, 'args': args}
        config = endpoint.AuthorityConfig(str(self.root / 'http-state.json'))
        with patch('sessions.read_registry', source):
            try:
                done = endpoint.execute(self.root, request, authority_config=config, key_principal=key_principal)
            except Exception as error:
                import traceback
                raise AssertionError('the service read was refused: %r\n%s' % (error, traceback.format_exc()[-1500:])) from None
        self.assertEqual(0, done.get('returncode'), done)
        return json.loads(done['stdout']), done

    def spied(self, read, member_item=True):
        """``(answer, done, spy)``: ``read()`` with every export, governance, catalog and native call recorded. Each
        native call answers ``[]`` with a diagnostic naming its project; ``member_item``: the real link-fact read
        (``_area_member_item``) over that double, else the GlanceCase one over the injected link records."""
        endpoint = fixture.endpoint
        import native
        import read_cache
        import reference_records
        held = {id(rows): name for name, rows in self.inproc.native_rows.items()}
        export_rows, links_of, governance_of = (read_cache.cached_export_rows, reference_records.links,
                                                trace_read.read_governance)
        spy = {'exported': [], 'governed': [], 'catalogued': [], 'commands': []}

        def export(root_, path, run, name=None):
            spy['exported'].append(name or Path(path).name)
            run(['export', '--all'])            # as a fresh export: its native diagnostics are the read's warnings
            return export_rows(root_, path, run, name)

        def governance(rows, journal, project):
            spy['governed'].append(project)
            return governance_of(rows, journal, project)

        def links(rows, operators):
            spy['catalogued'].append(held.get(id(rows), 'other rows'))
            return links_of(rows, operators)

        def run(command, env, timeout=None):
            where = Path(command[command.index('--directory') + 1]).name
            rest = list(command[command.index('--directory') + 2:])
            while rest[:1] == ['--sandbox'] or rest[:1] == ['--actor']:
                rest = rest[2:] if rest[0] == '--actor' else rest[1:]
            spy['commands'].append((where, rest))
            return subprocess.CompletedProcess(command, 0, stdout='[]', stderr='native-diagnostic-of-%s\n' % where)
        targets = [patch('read_cache.cached_export_rows', export), patch('trace_read.read_governance', governance),
                   patch('reference_records.links', links), patch.object(native, 'run', run),
                   patch.object(endpoint, 'environment', lambda root_: {})]
        if member_item and self.real_member_item is not None:
            targets.append(patch.object(endpoint, '_area_member_item', self.real_member_item))
        for target in targets:
            target.start()
        try:
            answer, done = read()
        finally:
            for target in reversed(targets):
                target.stop()
        return answer, done, spy

    def test_r5_01_an_area_outside_the_readable_set_is_not_read(self):
        # The web service's readable set is prog and south; north is outside it. Nothing of north is read: no export
        # (cached or fresh), no governance, no reference catalog over its rows, no native call but the reads of its
        # program.member-of key, and no native diagnostic of north on stderr; with no key principal and with one
        # bound. The member-of read finds nothing here (the double answers []): the ordinary one-sided hidden row.
        ops = {OPERATOR: 'p-ops'}
        for view in ('glance', 'full'):
            for key in (None, 'p-kim'):
                who = (view, 'key %s' % key)
                source = RegistrySource({}, default={self.ACTOR: 'p-kim', **ops})
                answer, done, spy = self.spied(lambda: self.service_read(view, key, source))
                self.assertIn('south', spy['exported'], (who, 'control: south is read'))
                self.assertIn('native-diagnostic-of-south', done['stderr'], (who, 'control: the spy reaches stderr'))
                self.assertNotIn('north', spy['exported'], (who, 'north exported outside the readable set'))
                self.assertNotIn('north', spy['governed'], (who, 'north governance read outside the readable set'))
                self.assertNotIn('north', spy['catalogued'], (who, 'north catalogued outside the readable set'))
                self.assertNotIn('native-diagnostic-of-north', done['stderr'], (who, 'north reached stderr'))
                north_commands = [args for where, args in spy['commands'] if where == 'north']
                self.assertTrue(north_commands, (who, 'the link fact is read from north\'s member-of key'))
                self.assertTrue(all(args[:1] in (['list'], ['show']) and 'export' not in args
                                    for args in north_commands), (who, north_commands))
                self.assertTrue(all('reference-key:program-member-of' in args for args in north_commands
                                    if args[:1] == ['list']), (who, north_commands))
                row = self.north(answer)
                self.assertEqual(program_view.area_row('north', row['state']), row, who)
                self.assertNotEqual('linked', row['state'], (who, 'no member-of item: one-sided'))
                self.assertNotIn('Jo overdue wait', json.dumps(answer), who)
                self.assertEqual(0, source.reads.get('north', 0), (who, 'north\'s registry read outside the set'))

    def test_r5_01_an_area_outside_the_readable_set_keeps_its_link_fact(self):
        # The same read with north's member-of item found: its row is the name and "linked", nothing else.
        ops = {OPERATOR: 'p-ops'}
        for view in ('glance', 'full'):
            for key in (None, 'p-kim'):
                source = RegistrySource({}, default={self.ACTOR: 'p-kim', **ops})
                answer = self.service_read(view, key, source)[0]
                self.assert_nothing_of_north(answer, view, 'outside the readable set, key %s' % key)
                south = next(row for row in answer['areas']['items'] if row['area'] == 'south')
                self.assertTrue(south.get('visible'), (view, key, 'control: south'))

    def test_r5_03_the_comment_authority_reuses_the_areas_one_registry_read(self):
        # north's held task has a comment from an actor that is not a plain listed operator name, so the comment
        # authority asks the area's owner map. It is the snapshot the identity was checked on: north's registry is
        # read once, in both views (a second read would be the comment authority's own).
        north = self.area_rows['north']
        task = next(row for row in north.rows if row.get('title') == 'Ivy quiet task')
        task['comments'] = list(task.get('comments') or []) + [
            {'id': 'c-r5-03', 'issue_id': task['id'], 'author': 'cleo-agent', 'text': 'a word from another party',
             'created_at': north.ago(0.5)}]
        ops = {OPERATOR: 'p-ops'}
        for view in ('glance', 'full'):
            for key, who in (('p-ops', 'operator key'), ('p-kim', 'bound key'), (None, 'host route')):
                source = RegistrySource({}, default={self.ACTOR: key or 'p-kim', 'cleo-agent': 'p-cleo', **ops})
                self.host_read(view, key, source)
                self.assertEqual(1, source.reads.get('north'), (view, who, 'north\'s registry is read once'))

    def test_r5_05_an_empty_key_principal_is_refused_in_the_area(self):
        # A key bound to the empty principal, over registries that give the actor to the empty owner: never "own"
        # under that empty name; north shows nothing, and the page stays.
        ops = {OPERATOR: 'p-ops'}
        # The area gate itself refuses it (the scope rule behind it refuses it too, so the page alone would not
        # show a gate that admits it).
        for principal in ('', 0):
            source = RegistrySource({}, default={self.ACTOR: principal, **ops})
            with patch('sessions.read_registry', source):
                self.assertIsNone(fixture.endpoint._area_registry(self.root / 'projects' / 'north', self.ACTOR,
                                                                  principal), repr(principal))
        for view in ('glance', 'full'):
            registries = {'prog': {self.ACTOR: 'p-kim', **ops}, 'north': {self.ACTOR: '', **ops},
                          'south': {self.ACTOR: 'p-kim', **ops}}
            answer = self.host_registries(view, 'p-kim', registries)
            self.assert_nothing_of_north(answer, view, 'control: the owner differs')
            source = RegistrySource({'prog': {self.ACTOR: '', **ops}, 'north': {self.ACTOR: '', **ops},
                                     'south': {self.ACTOR: '', **ops}})
            endpoint = fixture.endpoint
            request = {'action': 'program', 'project': 'prog', 'actor': self.ACTOR,
                       'args': ['--view', view] if view == 'glance' else []}
            with patch('sessions.read_registry', source):
                try:
                    done = endpoint.execute(self.root, request, key_principal='')
                except ValueError:
                    continue                    # refused at the program's own gate: nothing of any area is read
            self.assertEqual(0, done.get('returncode'), done)
            answer = json.loads(done['stdout'])
            self.assert_nothing_of_north(answer, view, 'empty principal')
            self.assertNotIn('South canary title', json.dumps(answer), (view, 'empty principal reads south'))

    def test_r6_02_a_malformed_principal_reads_no_registry_and_no_owner_in_the_area_gate(self):
        # r6-02 (rc-6505A-r5, Codex C-R5-02; ANSWER-k6505Ar6-1): the area gate refuses a bound key principal that is
        # not a non-empty string BEFORE anything of the area is read: zero registry reads, no owner map built and no
        # owner looked up in it, so a guard moved below read_registry fails here. None is the UNBOUND key (r5-05;
        # the host route, r4-04): exactly ONE registry read, the snapshot, never a second, and no owner looked up in
        # the owner map (the map is built once from that read: the lanes' and comment authority's snapshot, r4-02).
        import sessions

        class CountedActor(str):
            """The actor: every lookup of it in a map hashes it, which is recorded."""
            lookups = []

            def __hash__(self):
                CountedActor.lookups.append(str(self))
                return str.__hash__(self)
        area_path = self.root / 'projects' / 'north'
        for principal in ('', 0, False, [], {}, None):
            source = RegistrySource({}, default={self.ACTOR: principal or '', OPERATOR: 'p-ops'})
            maps, CountedActor.lookups = [], []

            def owner_map(registry, real=sessions.owner_map):
                maps.append(registry)
                return real(registry)
            with patch('sessions.read_registry', source), patch('sessions.owner_map', owner_map):
                held = fixture.endpoint._area_registry(area_path, CountedActor(self.ACTOR), principal)
            lookups = list(CountedActor.lookups)
            if principal is None:
                self.assertIsNotNone(held, 'the unbound key is admitted')
                self.assertEqual(({'north': 1}, 1, []), (source.reads, len(maps), lookups),
                                 'None: one registry read, one owner map, no owner looked up')
            else:
                self.assertIsNone(held, repr(principal))
                self.assertEqual(({}, 0, []), (source.reads, len(maps), lookups),
                                 (repr(principal), 'read before the gate refused'))

    def test_r5_05_a_scope_the_rule_refuses_after_the_gate_hides_the_area(self):
        # Pin of the program read's own handling: if the area gate ever admits a snapshot the scope rule refuses
        # (here the gate is replaced by one that admits any readable registry), the area is hidden and the page stays.
        endpoint = fixture.endpoint
        ops = {OPERATOR: 'p-ops'}

        def admits(area_path, actor, key_principal):
            import sessions
            registry = sessions.read_registry(area_path)
            return registry, dict(sessions.owner_map(registry))
        for view in ('glance', 'full'):
            registries = {'prog': {self.ACTOR: 'p-kim', **ops}, 'north': {self.ACTOR: 'p-ivy', **ops},
                          'south': {self.ACTOR: 'p-kim', **ops}}
            with patch.object(endpoint, '_area_registry', admits):
                answer = self.host_registries(view, 'p-kim', registries)
            row = self.north(answer)
            self.assertEqual(program_view.area_row('north', row['state']), row, view)
            self.assertNotIn('Jo overdue wait', json.dumps(answer), view)
            south = next(item for item in answer['areas']['items'] if item['area'] == 'south')
            self.assertTrue(south.get('visible'), (view, 'the rest of the page'))

@unittest.skipIf(fixture.endpoint is None, 'endpoint imports fcntl (POSIX-only)')
class InterfaceGuardTests(unittest.TestCase):
    """r4-05 (rc-6505A-r3 addendum 1, agy R3-N1): the interfaces section of the full view reads an area through
    ``interface_rows``, which is not the page's area loop. prog defines iface.quotes.v1 and links ``area``, whose
    accepted capability consumes it (test_interfaces' own fixture, real records). A bound key whose principal does not
    hold the actor in ``area`` (another owner, no binding, a registry that cannot be read) gets nothing of ``area``:
    no read of it, no consumer row, an incomplete section. The same key with the actor bound in ``area`` is the
    control."""

    ACTOR = 'kim-host'

    def setUp(self):
        import capability_records
        import test_interfaces
        from test_capability_records import entry as capability_entry
        from test_reference_records import acceptance
        case = test_interfaces.InterfaceCase('test_shared_anchor_draft_accept_exact_replay_and_reserved_visibility')
        case.setUp()                        # the fixture alone, composed: none of its own tests runs here
        self.addCleanup(case.doCleanups)
        self.operator = test_interfaces.OPERATOR
        case.apply(test_interfaces.payload())
        case.accept()
        case.area.actor = self.operator
        consumer = capability_entry(operation='draft', operation_id='view-consumer',
                                    interfaces=[{'iface': 'iface:prog/iface.quotes.v1@2', 'role': 'consumes'}],
                                    acceptance_state='accepted', acceptance=acceptance())
        capability_records.apply_native(consumer, self.operator, case.area, case.path.parent / 'area', operator=True,
                                        operators=[self.operator])
        self.case, self.root = case, case.path.parent
        for project in ('prog', 'area'):
            (self.root / project / '.beads').mkdir(parents=True, exist_ok=True)
            (self.root / project / '.beads' / 'metadata.json').write_text('{}', encoding='utf-8')

    def full(self, area_registry, args=()):
        endpoint = fixture.endpoint
        import copy
        exported = []

        def export(root_, path, run, name=None):
            exported.append(name or Path(path).name)
            return copy.deepcopy(self.case.projects[name or Path(path).name])

        def run(command, env, timeout=None):
            # The native reads go to the fixture's own record double (``bd list`` and ``bd show`` over real records):
            # the refused area's link fact comes from its program.member-of key alone.
            where = Path(command[command.index('--directory') + 1]).name
            rest = list(command[command.index('--directory') + 2:])
            while rest[:1] in (['--sandbox'], ['--actor']):
                rest = rest[2:] if rest[0] == '--actor' else rest[1:]
            self.natives.append((where, rest[:1]))
            double = self.case.native if where == 'prog' else self.case.area
            return subprocess.CompletedProcess(command, 0, stdout=double(rest), stderr='')
        self.natives = []
        source = self.source = RegistrySource({'prog': {self.ACTOR: 'p-kim'}, 'area': area_registry})
        with patch('read_cache.cached_export_rows', export), patch('sessions.read_registry', source), \
                patch.object(endpoint, 'configured_operators', lambda root_: [self.operator]), \
                patch.object(endpoint, 'environment', lambda root_: {}), patch.object(endpoint.native, 'run', run):
            answer, _warnings = endpoint.program_answer(self.root, self.case.path, 'prog', list(args), self.ACTOR,
                                                        key_principal='p-kim', project_path=lambda other: self.root / other)
        return answer, exported

    def test_r4_05_an_interface_naming_a_refused_area_shows_nothing_of_it(self):
        import program_isolation
        ops = {self.operator: 'p-ops'}
        answer, exported = self.full({self.ACTOR: 'p-kim', **ops})
        row = answer['interfaces']['items'][0]
        self.assertEqual(('iface.quotes.v1', [{'area': 'area', 'minimum': 2}]), (row['key'], row['consumers']),
                         'control: the area the key may read is a consumer')
        self.assertIn('area', exported)
        control = next(item for item in answer['areas']['items'] if item['area'] == 'area')
        self.assertEqual(('linked', True), (control['state'], control['visible']), 'control: the area row')
        for registry, who in (({self.ACTOR: 'p-ivy', **ops}, 'another owner'), (dict(ops), 'no binding'),
                              (UNREADABLE, 'registry unreadable')):
            answer, exported = self.full(registry)
            self.assertNotIn('area', exported, (who, 'area read'))
            section = answer['interfaces']
            self.assertEqual([], section['items'][0]['consumers'], who)
            self.assertFalse(section['complete'], who)
            program_isolation.assert_interfaces_section_hidden(self, section, {'area'}, 'unreadable')
            self.assertNotIn('"area": "area"', json.dumps(section), who)
            # The row: the area's name and the same link fact the program-links read gives every reader ("linked"),
            # read from its member-of key alone (r4-01: never its export).
            row = next(item for item in answer['areas']['items'] if item['area'] == 'area')
            self.assertEqual(program_view.area_row('area', 'linked'), row, who)
            self.assertTrue(all(verb in (['list'], ['show']) for where, verb in self.natives if where == 'area'),
                            (who, self.natives))


    def assert_nothing_of_area(self, answer, who):
        import program_isolation
        section = answer['interfaces']
        self.assertEqual([], section['items'][0]['consumers'], who)
        self.assertEqual([], section['items'][0].get('providers') or [], who)
        self.assertFalse(section['complete'], who)
        program_isolation.assert_interfaces_section_hidden(self, section, {'area'}, 'unreadable')
        self.assertNotIn('"area": "area"', json.dumps(section), who)

    def test_r5_02_one_decision_per_area_the_interfaces_never_decide_again(self):
        # r5-02 (Codex R4-C02): area's registry refuses the key at its first read and admits it from the second on.
        # The page loop's refusal holds for the whole request: the interface inventory does not read area's registry
        # again, so area stays hidden, the section incomplete, and area is neither a provider nor a consumer.
        ops = {self.operator: 'p-ops'}
        for registry, who in (([{self.ACTOR: 'p-ivy', **ops}, {self.ACTOR: 'p-kim', **ops}], 'another owner first'),
                              ([dict(ops), {self.ACTOR: 'p-kim', **ops}], 'no binding first'),
                              ([UNREADABLE, {self.ACTOR: 'p-kim', **ops}], 'unreadable first')):
            answer, exported = self.full(registry)
            self.assertEqual(1, self.source.reads.get('area'), (who, 'area\'s registry is read once'))
            self.assertNotIn('area', exported, (who, 'area read'))
            self.assert_nothing_of_area(answer, who)
            row = next(item for item in answer['areas']['items'] if item['area'] == 'area')
            self.assertEqual(program_view.area_row('area', 'linked'), row, who)

    def test_r5_04b_a_refused_area_off_the_page_runs_no_native_command_for_the_interfaces(self):
        # r5-04 (b) (agy R4-03, MM3): the page is past area's row (--offset 1), so only the interface inventory asks
        # for area. A refused area is None there with no native command at all: its link fact is not the
        # inventory's to read. The control: the same page with area readable reads area once, for the inventory.
        ops = {self.operator: 'p-ops'}
        answer, exported = self.full({self.ACTOR: 'p-kim', **ops}, args=['--offset', '1'])
        self.assertEqual([], answer['areas']['items'], 'control: the page is past area')
        self.assertEqual(['area'], [name for name in exported if name == 'area'], 'control: the inventory reads area')
        for registry, who in (({self.ACTOR: 'p-ivy', **ops}, 'another owner'), (dict(ops), 'no binding'),
                              (UNREADABLE, 'registry unreadable')):
            answer, exported = self.full(registry, args=['--offset', '1'])
            self.assertEqual([], [verb for where, verb in self.natives if where == 'area'], (who, self.natives))
            self.assertNotIn('area', exported, (who, 'area read'))
            self.assertEqual(1, self.source.reads.get('area'), (who, 'area\'s registry is read once'))
            self.assert_nothing_of_area(answer, who)

    def test_r5_04a_a_later_draft_of_the_member_of_key_keeps_the_accepted_link(self):
        # r5-04 (a) (Codex R4-C03): area's program.member-of has its accepted revision 1 and, above it, a later
        # draft-only revision 2 nobody accepted. The accepted link keeps counting: refused (its link fact read from
        # the key alone) and readable, the row is "linked", as the program-links read answers.
        import datetime
        import reference_records as rr
        key = pl.MEMBER_OF
        native, path = self.case.area, self.root / 'area'
        row, _ = rr.anchor_for(rr.read_key_rows(native, key), key)
        digest = rr.existing_revisions(row)[1]['sha256']
        native.actor = 'alice'                  # a contributor's later draft (the contributor route revises)
        rr.apply_native({'schema_version': 1, 'operation': 'revise', 'operation_id': 'member-of-draft-2', 'key': key,
                         'revision': 2, 'expected_sha256': digest, 'title': 'Link',
                         'statement': 'Program: prog\nState: left', 'authority': {'type': 'decision', 'id': 'decision-42'},
                         'owner': 'person:example',
                         'review_by': (datetime.date.today() + datetime.timedelta(days=90)).isoformat(),
                         'tags': [], 'decisions': []},
                        'alice', native, path, operators=[self.operator])
        native.actor = self.operator
        row, _ = rr.anchor_for(rr.read_key_rows(native, key), key)
        self.assertEqual([1, 2], sorted(rr.existing_revisions(row)), 'the fixture: a revision 2 above the accepted 1')
        ops = {self.operator: 'p-ops'}
        for registry, who in (({self.ACTOR: 'p-kim', **ops}, 'readable'), ({self.ACTOR: 'p-ivy', **ops}, 'refused')):
            answer, _exported = self.full(registry)
            row = next(entry for entry in answer['areas']['items'] if entry['area'] == 'area')
            self.assertEqual('linked', row['state'], (who, row))

    def test_r6_03_an_area_the_scope_rule_refuses_stays_refused_for_the_interfaces(self):
        # r6-03 (rc-6505A-r5, agy A-R5-01): the forced-inconsistent owner map of the r5-05 pin. The area gate is
        # replaced by one that admits any readable registry, area's registry gives the actor to p-ivy while the key is
        # bound to p-kim, so the scope rule refuses area after the gate admitted it. The page hides area, and that
        # refusal holds for the rest of the request: the interface inventory gets nothing of area either (no consumer,
        # no provider, an incomplete section), and area's registry is not read again.
        endpoint = fixture.endpoint
        ops = {self.operator: 'p-ops'}

        def admits(area_path, actor, key_principal):
            import sessions
            registry = sessions.read_registry(area_path)
            return registry, dict(sessions.owner_map(registry))
        answer, exported = self.full({self.ACTOR: 'p-kim', **ops})
        self.assertEqual([{'area': 'area', 'minimum': 2}], answer['interfaces']['items'][0]['consumers'],
                         'control: the area the key may read is a consumer')
        with patch.object(endpoint, '_area_registry', admits):
            answer, exported = self.full({self.ACTOR: 'p-ivy', **ops})
        row = next(item for item in answer['areas']['items'] if item['area'] == 'area')
        self.assertEqual(program_view.area_row('area', row['state']), row, 'the page hides area')
        self.assert_nothing_of_area(answer, 'scope refused after the gate')
        self.assertEqual(1, self.source.reads.get('area'), 'area\'s registry is read once')

class PortableScopeTests(unittest.TestCase):
    """r3-04 (rc-6505A-r2): the in-process path never imports ``endpoint`` (which imports fcntl, POSIX-only). In a
    subprocess with ``endpoint`` and ``fcntl`` blocked, as on Windows, the scope rule still answers for a host
    caller, as the portable in-process backend asks it when ``lanes_as`` is omitted."""

    CASE = '''
import json, sys
sys.modules['endpoint'] = None
sys.modules['fcntl'] = None
import program_view
f = program_view.lanes_scope_for_area
print(json.dumps([f(None, 'north', 'linked', 'program', False),
                  f(None, 'north', 'linked', 'program', False, key_projects=['north']),
                  f(None, 'north', 'linked', 'kim', False, key_principal='p-kim', operators=['ops'],
                    owners={'kim': 'p-kim'}),
                  f(None, 'north', 'linked', 'kim', False, key_principal='p-ops', operators=['ops'],
                    owners={'kim': 'p-ops', 'ops': 'p-ops'})]))
'''

    def test_r3_04_the_scope_rule_answers_with_endpoint_and_fcntl_unavailable(self):
        import subprocess
        done = subprocess.run([sys.executable, '-X', 'utf8', '-c', self.CASE], cwd=str(KIT), capture_output=True,
                              text=True, timeout=60, env=dict(__import__('os').environ, PYTHONPATH=str(KIT)))
        self.assertEqual(0, done.returncode, done.stderr[-2000:])
        self.assertEqual([['all', 'program'], ['own', 'program'], ['own', 'kim'], ['all', 'kim']],
                         json.loads(done.stdout))

    @unittest.skipIf(fixture.endpoint is None, 'endpoint imports fcntl (POSIX-only)')
    def test_r3_04_the_endpoint_and_the_portable_rule_are_one_function(self):
        # endpoint.lanes_scope_for keeps its name (callers, the work.lanes-board capability record) and answers by
        # the ONE rule in review_workflow: replace that rule, and the endpoint's answer follows it.
        import review_workflow
        self.assertIsNotNone(getattr(review_workflow, 'lanes_scope_for', None), 'no portable rule in review_workflow')
        asked = []

        def rule(*args, **kw):
            asked.append((args, kw))
            return 'sentinel'
        with patch.object(review_workflow, 'lanes_scope_for', rule):
            self.assertEqual('sentinel', fixture.endpoint.lanes_scope_for('kim', ['ops'], 'p-kim', {'kim': 'p-kim'},
                                                                           key_projects=['north']))
        self.assertEqual([(('kim', ['ops'], 'p-kim', {'kim': 'p-kim'}), {'key_projects': ['north']})], asked)

    def test_r4_02_the_scope_rule_compares_the_snapshot_owner_with_the_key_principal(self):
        # The program read asks the one rule over the area's registry SNAPSHOT (a map, never a loader), and the rule
        # itself checks that the snapshot gives the actor to the key's principal: no scope at all otherwise.
        import review_workflow
        rule = review_workflow.lanes_scope_for
        if 'bound_owner' not in inspect.signature(rule).parameters:
            raise AssertionError('the scope rule has no bound-owner check')
        self.assertEqual('all', rule('kim', ['ops'], 'p-ops', {'kim': 'p-ops', 'ops': 'p-ops'}, bound_owner=True))
        self.assertEqual('own', rule('kim', ['ops'], 'p-kim', {'kim': 'p-kim', 'ops': 'p-ops'}, bound_owner=True))
        for owners in ({'kim': 'p-ops', 'ops': 'p-ops'}, {'ops': 'p-kim'}, None,
                       lambda: {'kim': 'p-kim', 'ops': 'p-kim'}):
            with self.assertRaises(ValueError, msg=repr(owners)):
                rule('kim', ['ops'], 'p-kim', owners, bound_owner=True)
        # r5-05 (agy R4-04): a bound key principal that is not a non-empty string is refused, even against a snapshot
        # that gives the actor that same empty (or non-string) owner.
        for principal in ('', 0, ['p-kim']):
            with self.assertRaises(ValueError, msg=repr(principal)):
                rule('kim', ['ops'], principal, {'kim': principal, 'ops': 'p-ops'}, bound_owner=True)
        # The area's scope is asked that way.
        with self.assertRaises(ValueError):
            program_view.lanes_scope_for_area(None, 'north', 'linked', 'kim', False, key_principal='p-kim',
                                              operators=['ops'], owners={'kim': 'p-ops', 'ops': 'p-ops'})

    def test_r6_02_a_malformed_principal_looks_up_no_owner_in_the_bound_owner_rule(self):
        # r6-02 (rc-6505A-r5, Codex C-R5-02; ANSWER-k6505Ar6-1): the portable bound-owner rule refuses a bound key
        # principal that is not a non-empty string before it looks anything up in the snapshot: zero owner-map
        # lookups, so a guard moved below the lookup fails here, even against a snapshot that gives the actor that
        # same value. None is the unbound key: its route's scope, and no owner looked up either.
        import review_workflow
        for principal in ('', 0, False, [], {}):
            owners = CountedOwners({'kim': principal, 'ops': 'p-ops'})
            with self.assertRaises(ValueError, msg=repr(principal)):
                review_workflow.lanes_scope_for('kim', ['ops'], principal, owners, bound_owner=True)
            self.assertEqual([], owners.lookups, (repr(principal), 'looked up before the rule refused'))
        for key_projects, scope in ((None, 'all'), (['north'], 'own')):
            owners = CountedOwners({'kim': 'p-kim', 'ops': 'p-ops'})
            self.assertEqual(scope, review_workflow.lanes_scope_for('kim', ['ops'], None, owners, key_projects,
                                                                    bound_owner=True), ('None', key_projects))
            self.assertEqual([], owners.lookups, ('None', key_projects, 'an owner looked up for the unbound key'))

@unittest.skipIf(fixture.endpoint is None, 'endpoint imports fcntl (POSIX-only)')
class GlanceWorkingSetTests(unittest.TestCase):
    """r6-01 (rc-6505A-r5, Codex C-R5-01; PLAN-6505 sections 4.2 and 7.3): the glance view keeps no area's rows once
    that area's block is built. The endpoint's program read runs over six readable, linked areas on the host route,
    with each area's export a weak-referenceable list; just before each fresh area export, the earlier areas' lists
    still alive are counted. The loop releases each area's export as soon as its block is built (r7-01), so
    none is alive at the next export: [0, 0, 0, 0, 0, 0]; a cache that keeps every admitted area's export gives
    [0, 1, 2, 3, 4, 5]. Everything of each area but its export is the endpoint's own (the gate, the lanes, waits,
    releases, decisions and milestones folds), over an empty area."""

    ACTOR = 'kim-host'
    AREAS = ('a1', 'a2', 'a3', 'a4', 'a5', 'a6')

    def setUp(self):
        import tempfile
        temp = tempfile.TemporaryDirectory(prefix='glance-working-set-')
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        for project in ('prog',) + self.AREAS:
            (self.root / project / '.beads').mkdir(parents=True)
            (self.root / project / '.beads' / 'metadata.json').write_text('{}', encoding='utf-8')

    def read(self, view):
        """(alive, answer): the count of earlier areas' export lists alive at each area's export, and the answer."""
        import gc
        import weakref
        endpoint = fixture.endpoint

        class AreaRows(list):
            pass
        refs, alive = {}, []

        def export(root_, path, run, name=None):
            name = name or Path(path).name
            if name != 'prog':
                gc.collect()
                alive.append(sum(1 for ref in refs.values() if ref() is not None))
            rows = AreaRows()
            if name != 'prog':
                refs[name] = weakref.ref(rows)
            return rows

        def links(rows, operators):
            return {'items': [{'key': pl.MEMBER_OF}] if isinstance(rows, AreaRows) else []}
        member = {'key': pl.MEMBER_OF}
        source = RegistrySource({}, default={self.ACTOR: 'p-kim', OPERATOR: 'p-ops'})
        with patch('read_cache.cached_export_rows', export), patch('reference_records.links', links), \
                patch('sessions.read_registry', source), \
                patch.object(program_view, 'area_keys', lambda items: [(area, member) for area in self.AREAS]), \
                patch.object(program_view, 'program_side', lambda *args: 'in'), \
                patch.object(program_view, 'link_state', lambda *args: 'linked'), \
                patch.object(endpoint, 'configured_operators', lambda root_: [OPERATOR]), \
                patch.object(endpoint, 'environment', lambda root_: {}):
            answer, _warnings = endpoint.program_answer(self.root, self.root / 'prog', 'prog',
                                                        ['--view', view] if view == 'glance' else [], self.ACTOR,
                                                        project_path=lambda other: self.root / other)
        return alive, answer

    def test_r6_01_the_glance_view_keeps_no_earlier_areas_rows(self):
        alive, answer = self.read('glance')
        rows = answer['areas']['items']
        self.assertEqual(list(self.AREAS), [row['area'] for row in rows], 'control: six areas on the page')
        self.assertTrue(all(row.get('visible') for row in rows), ('control: every area is read', rows))
        self.assertEqual([0, 0, 0, 0, 0, 0], alive, 'earlier areas\' exports alive at each area\'s export')


@unittest.skipIf(fixture.endpoint is None, 'endpoint imports fcntl (POSIX-only)')
class GlanceReleaseTests(unittest.TestCase):
    """r7-01 (rc-6505A-r6, Codex C-R6-01; PLAN-6505 sections 4.2 and 7.3): the glance view releases each area's
    export as soon as that area's block is built, and on every other way it leaves an area, so no two areas' exports
    are ever alive at once and none is alive while the answer is built. The web service's program read in glance,
    over a page of seven linked areas, read in this order (the glance page is in name order when the program has no
    expected-areas entry): a1, b-refused (the gate refuses: its registry gives the actor to another principal), c2,
    d-outside (outside the readable set), e-scope (the gate admits it, the scope rule then refuses it), f3 and g4 (the
    last, admitted). Each area's export is a weak-referenceable list. (a) At each area export after the first,
    after ``gc.collect()``, no earlier area's export is alive. (b) Inside ``glance_answer``, after ``gc.collect()``, no
    area's export is alive. The r6 count (GlanceWorkingSetTests) is [0, 0, 0, 0, 0, 0] since
    a78f48c6 (ANSWER-k6505Ar7-1)."""

    ACTOR = 'kim-host'
    AREAS = ('a1', 'b-refused', 'c2', 'd-outside', 'e-scope', 'f3', 'g4')

    def setUp(self):
        import tempfile
        temp = tempfile.TemporaryDirectory(prefix='glance-release-')
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        for project in ('prog',) + self.AREAS:
            (self.root / project / '.beads').mkdir(parents=True)
            (self.root / project / '.beads' / 'metadata.json').write_text('{}', encoding='utf-8')

    def read(self):
        """``(exported, alive, at_answer, answer)``: the areas exported in turn, the count of earlier areas' exports
        alive at each area export, the count alive inside each ``glance_answer`` call, and the answer."""
        import gc
        import weakref
        endpoint = fixture.endpoint

        class AreaRows(list):
            pass
        refs, exported, alive, at_answer = [], [], [], []

        def live():
            gc.collect()
            return sum(1 for ref in refs if ref() is not None)

        def export(root_, path, run, name=None):
            name = name or Path(path).name
            if name == 'prog':
                return []
            alive.append(live())
            exported.append(name)
            rows = AreaRows()
            refs.append(weakref.ref(rows))
            return rows

        def links(rows, operators):
            return {'items': [{'key': pl.MEMBER_OF}] if isinstance(rows, AreaRows) else []}
        scope_rule = program_view.lanes_scope_for_area

        def scope_for_area(given, area, *args, **kwargs):
            if area == 'e-scope':
                raise ValueError('r7-01: the scope rule refuses e-scope')
            return scope_rule(given, area, *args, **kwargs)
        build = program_view.glance_answer

        def glance_answer(*args, **kwargs):
            at_answer.append(live())
            return build(*args, **kwargs)
        member = {'key': pl.MEMBER_OF}
        source = RegistrySource({'b-refused': {self.ACTOR: 'p-other', OPERATOR: 'p-ops'}},
                                default={self.ACTOR: 'p-kim', OPERATOR: 'p-ops'})
        args = ['--view', 'glance']
        for project in ('prog',) + tuple(area for area in self.AREAS if area != 'd-outside'):
            args += ['--readable', project]
        with patch('read_cache.cached_export_rows', export), patch('reference_records.links', links), \
                patch('sessions.read_registry', source), \
                patch.object(program_view, 'area_keys', lambda items: [(area, member) for area in self.AREAS]), \
                patch.object(program_view, 'program_side', lambda *args: 'in'), \
                patch.object(program_view, 'link_state', lambda *args: 'linked'), \
                patch.object(program_view, 'lanes_scope_for_area', scope_for_area), \
                patch.object(program_view, 'glance_answer', glance_answer), \
                patch.object(endpoint, '_area_member_item', lambda *args: dict(member)), \
                patch.object(endpoint, 'configured_operators', lambda root_: [OPERATOR]), \
                patch.object(endpoint, 'environment', lambda root_: {}):
            answer, _warnings = endpoint.program_answer(self.root, self.root / 'prog', 'prog', args, self.ACTOR,
                                                        by_service=True, key_principal='p-kim',
                                                        project_path=lambda other: self.root / other)
        return exported, alive, at_answer, answer

    def assert_page(self, exported, answer):
        rows = {row['area']: row for row in answer['areas']['items']}
        self.assertEqual(sorted(self.AREAS), sorted(row['area'] for row in answer['areas']['items']),
                         'control: seven areas on the page (the loop reads them in page order: see exported)')
        self.assertEqual(['a1', 'c2', 'e-scope', 'f3', 'g4'], exported,
                         'control: the gate admits a1, c2, e-scope, f3 and g4, in page order; b-refused and d-outside '
                         'are never exported')
        self.assertEqual({'a1': True, 'b-refused': False, 'c2': True, 'd-outside': False, 'e-scope': False, 'f3': True,
                          'g4': True},
                         {area: bool(row.get('visible')) for area, row in rows.items()},
                         ('control: four admitted areas shown; the refused, outside and scope-refused hidden', rows))

    def test_r7_01_a_no_earlier_areas_export_is_alive_at_the_next_export(self):
        exported, alive, _at_answer, answer = self.read()
        self.assert_page(exported, answer)
        self.assertEqual([0, 0, 0, 0], alive[1:],
                         'earlier areas\' exports alive at each area export after the first (c2, e-scope, f3, g4)')

    def test_r7_01_b_no_areas_export_is_alive_while_the_answer_is_built(self):
        exported, _alive, at_answer, answer = self.read()
        self.assert_page(exported, answer)
        self.assertEqual([0], at_answer, 'areas\' exports alive inside glance_answer')
