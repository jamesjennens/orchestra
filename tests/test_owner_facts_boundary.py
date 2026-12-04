"""Additional owner ledger isolation and atomicity through the real HTTP surface."""
import contextlib
import io
import json
import sqlite3
import unittest
from unittest.mock import patch

import test_owner_facts as original


class OwnerFactsBoundaryTests(unittest.TestCase):
    def setUp(self):
        self.fixture = original.OwnerFactsTests(methodName='runTest')
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)

    def test_effective_agent_grant_gates_curated_read_and_never_acts_as_subject(self):
        f = self.fixture
        made = f.expect(201, f.request('POST', '/v1/agents', {
            'name': 'Synthetic reviewer', 'working_directory': '/home/fixture/reviewer',
            'projects': [f.area],
        }, token=f.coordinator))
        agent = made['credential']['secret']
        aid = made['agent']['id']
        f.expect(403, f.request('GET', f.path(f.area), token=agent))
        f.expect(200, f.request('PUT', f'/v1/projects/{f.area}/agents/{aid}/coordinator', {}, token=f.coordinator))
        statement = f.current()
        read = f.expect(200, f.request('GET', f.path(f.area), token=agent))
        self.assertEqual(statement['id'], read['items'][0]['id'])
        f.expect(404, f.request('GET', f.path(), token=agent))
        f.expect(403, f.request('GET', '/v1/me/owner', token=agent))
        f.expect(200, f.request('DELETE', f'/v1/projects/{f.area}/agents/{aid}/coordinator', token=f.coordinator))
        f.expect(403, f.request('GET', f.path(f.area), token=agent))

    def test_n1_superuser_is_not_inferred_as_coordinator_or_steward(self):
        f = self.fixture
        f.expect(200, f.provision())
        draft = f.expect(201, f.draft())
        admin = f.admin_user['id']
        f.member(f.source, admin, 'viewer', f.owner)
        f.expect(403, f.request('GET', f.path(), token=f.admin))
        f.member(f.source, admin, 'coordinator', f.owner)
        f.expect(404, f.action(draft, 'publish', f.admin, safety_confirmed=True))
        f.expect(200, f.action(draft, 'publish', safety_confirmed=True))

    def test_n2_owner_facts_independently_refuses_project_worker_credentials(self):
        from http_auth import CAP_COORDINATE

        f = self.fixture
        f.current()
        issued = f.expect(201, f.request('POST', f'/v1/projects/{f.source}/worker-credentials', {
            'label': 'Fixture worker', 'scopes': ['read'],
        }, token=f.owner))
        token = issued['credential']['secret']
        f.expect(403, f.request('GET', f.path(), token=token))
        check = f.service.check_authority

        def admitted(principal, project, capability, **kwargs):
            # Exercise the owner-specific check even if the general project gate admits the worker.
            if capability == CAP_COORDINATE and principal.via == 'credential':
                return None
            return check(principal, project, capability, **kwargs)

        with patch.object(f.service, 'check_authority', side_effect=admitted):
            f.expect(403, f.request('GET', f.path(), token=token))

    def test_n3_granted_agent_cannot_manage_its_stewards_draft(self):
        f = self.fixture
        f.expect(200, f.provision())
        draft = f.expect(201, f.draft())
        made = f.expect(201, f.request('POST', '/v1/agents', {
            'name': 'Fixture steward agent', 'working_directory': '/home/fixture/steward',
            'projects': [f.source],
        }, token=f.steward))
        agent = made['agent']['id']
        token = made['credential']['secret']
        f.expect(200, f.request('PUT', f'/v1/projects/{f.source}/agents/{agent}/coordinator', {}, token=f.owner))
        f.expect(200, f.request('GET', f.path(), token=token))
        for action in ('safety-review', 'publish'):
            with self.subTest(action=action):
                f.expect(404, f.action(draft, action, token, safety_confirmed=True))
        f.expect(200, f.action(draft, 'publish', safety_confirmed=True))

    def test_n4_curated_project_list_refuses_draft_filter(self):
        f = self.fixture
        draft = f.expect(201, f.draft())
        f.expect(422, f.request('GET', f.path(f.area) + '?status=draft', token=f.coordinator))
        items = f.expect(200, f.request('GET', '/v1/me/owner?status=draft', token=f.owner))['items']
        self.assertEqual([draft['id']], [row['id'] for row in items])

    def test_n5_personal_list_refuses_foreign_subject_filter(self):
        f = self.fixture
        f.expect(201, f.draft(subject_id=f.blair))
        f.expect(404, f.request('GET', '/v1/me/owner?status=draft&subject_id=' + f.blair, token=f.owner))

    def test_owner_writes_reject_duplicate_json_members(self):
        f = self.fixture
        f.expect(200, f.provision())
        draft = f.expect(201, f.draft())
        row = (
            '{"source_row":"fixture-1","type":"fact","stated_on":"2026-12-03",'
            '"status":"current","statement":"First value.","statement":"Second value."}'
        )
        cases = (
            ('PUT', '/v1/admin/owner-stewards', f.admin, 'enabled', False,
             dict(project_id=f.source, subject_id=f.james, steward_id=f.pm, enabled=True)),
            ('POST', f.path(), f.steward, 'statement', 'First value.',
             dict(subject_id=f.james, type='fact', stated_on='2026-12-03', statement='Second value.')),
            ('POST', f.path(suffix=f"/{draft['id']}/publish"), f.steward, 'safety_confirmed', False,
             dict(expected_revision=1, safety_confirmed=True)),
            ('POST', f.path(suffix='/import'), f.steward, None, None,
             '{"dry_run":true,"manifest":' + json.dumps(dict(
                 schema_version=1, source_task=f.source + '-fixture', subject_id=f.james))[:-1]
             + ',"rows":[' + row + ']}}'),
        )
        for index, (method, path, token, field, first, body) in enumerate(cases):
            with self.subTest(path=path):
                raw = json.dumps({field: first})[:-1] + ',' + json.dumps(body)[1:] if field else body
                f.expect(422, f.request(method, path, raw, token=token, key=f'duplicate-fixture-{index}'))

    def test_noncoordinator_cannot_distinguish_published_and_missing_statement_ids(self):
        f = self.fixture
        current = f.current()
        f.member(f.source, f.alex, 'contributor', f.owner)
        made = f.expect(201, f.request('POST', '/v1/agents', {
            'name': 'Fixture reader', 'working_directory': '/home/fixture/reader', 'projects': [f.source],
        }, token=f.owner))
        missing = f.expect(404, f.request('GET', f.path(suffix='/of-' + '0' * 32), token=f.viewer))
        for token in (f.viewer, f.coordinator, made['credential']['secret']):
            found = f.expect(404, f.request('GET', f.path(suffix='/' + current['id']), token=token))
            self.assertEqual(missing['error'], found['error'])
        f.expect(200, f.request('GET', f.path(suffix='/' + current['id']), token=f.steward))

    def test_non_http_uris_and_local_paths_are_rejected_in_drafts_reasons_and_import(self):
        f = self.fixture
        current = f.current()
        sample = ('file:///tmp/fixture', 'ftp://example.invalid/fixture', 'ssh://example.invalid/fixture',
                  'mailto:fixture@example.invalid', 'custom:fixture', '/home/fixture/private',
                  r'C:\Users\Fixture\private', r'\\fixture\private')
        for index, value in enumerate(sample):
            with self.subTest(value=value):
                f.expect(422, f.draft(key=f'uri-{index}', statement='Fixture uses ' + value))
        for value in ('mailto:fixture@example.invalid', '/home/fixture/private'):
            with self.subTest(reason=value):
                f.expect(422, f.action(current, 'withdraw', reason='Fixture uses ' + value))
                payload = dict(dry_run=True, manifest=dict(
                    schema_version=1, source_task=f.source + '-fixture', subject_id=f.james,
                    rows=[dict(source_row='fixture-1', type='fact', stated_on='2026-12-03',
                               status='current', statement='Synthetic fixture.', reason=value)]))
                f.expect(422, f.request('POST', f.path(suffix='/import'), payload, token=f.steward))
        f.expect(201, f.draft(key='normal-prose', statement='Status: Ready at 09:30. Choose A/B.'))

    def test_safety_review_does_not_follow_a_reissued_steward_grant(self):
        f = self.fixture
        f.expect(200, f.provision())
        draft = f.expect(201, f.draft())
        f.expect(200, f.action(draft, 'safety-review', safety_confirmed=True))
        f.expect(200, f.provision(enabled=False))
        f.expect(200, f.provision())
        f.expect(403, f.action(draft, 'publish', f.owner))
        f.expect(200, f.action(draft, 'safety-review', safety_confirmed=True, key='second-safety'))
        f.expect(200, f.action(draft, 'publish', f.owner))

    def test_supersede_rollback_keeps_both_projections_and_allows_exact_retry(self):
        f = self.fixture
        first = f.current()
        second = f.expect(201, f.draft(key='successor', statement='Second synthetic statement.'))
        with contextlib.closing(sqlite3.connect(f.store.records.path)) as db, db:
            db.execute("""CREATE TRIGGER refuse_supersession BEFORE INSERT ON owner_statement_events
                       WHEN NEW.action='supersede' BEGIN SELECT RAISE(ABORT,'fixture interruption'); END""")
        action = dict(successor_id=second['id'], successor_revision=1, reason='Fixture revision.',
                      safety_confirmed=True)
        refused = f.request('POST', f.path(suffix=f"/{first['id']}/supersede"),
                            dict(action, expected_revision=first['revision']), token=f.steward, key='facts-retry')
        f.expect(503, refused)
        self.assertNotIn('fixture interruption', refused.body.decode())
        with contextlib.closing(sqlite3.connect(f.store.records.path)) as db, db:
            self.assertEqual([(first['id'], 'current'), (second['id'], 'draft')],
                             db.execute('SELECT id,status FROM owner_statements ORDER BY status').fetchall())
            db.execute('DROP TRIGGER refuse_supersession')
        finished = f.expect(200, f.action(first, 'supersede', key='retry', **action))
        self.assertEqual('superseded', finished['status'])
        self.assertEqual(finished, f.expect(200, f.action(first, 'supersede', key='retry', **action)))

    def test_another_subjects_draft_cannot_change_personal_cursor(self):
        f = self.fixture
        f.expect(201, f.draft())
        f.expect(201, f.draft(key='second-draft', statement='Second fixture statement.'))
        query = '/v1/me/owner?status=draft&limit=1'
        first = f.expect(200, f.request('GET', query, token=f.owner))
        self.assertTrue(first['next_cursor'])
        f.expect(201, f.draft(key='foreign-draft', subject_id=f.blair, statement="Other person's draft."))
        later = f.expect(200, f.request('GET', query + '&cursor=' + first['next_cursor'], token=f.owner))
        self.assertNotEqual(first['items'][0]['id'], later['items'][0]['id'])

    def _agent(self, person, *, grant=False):
        f = self.fixture
        made = f.expect(201, f.request('POST', '/v1/agents', {
            'name': 'Fixture agent', 'working_directory': '/home/fixture/agent',
            'projects': [f.source],
        }, token=person))
        if grant:
            path = f"/v1/projects/{f.source}/agents/{made['agent']['id']}/coordinator"
            f.expect(200, f.request('PUT', path, {}, token=f.owner))
        return made['credential']['secret']

    def _import_preview(self):
        f = self.fixture
        return dict(dry_run=True, manifest=dict(
            schema_version=1, source_task=f.source + '-fixture-register', subject_id=f.james,
            rows=[dict(source_row='fixture-1', type='fact', stated_on='2026-12-03',
                       status='current', statement='Synthetic import statement.')]))

    def test_m1_subject_agent_cannot_draft_as_the_person(self):
        f = self.fixture
        agent = self._agent(f.owner)
        body = dict(subject_id=f.james, type='fact', stated_on='2026-12-03',
                    statement='Synthetic draft.')
        f.expect(403, f.request('POST', f.path(), body, token=agent, key='agent-draft'))
        f.expect(201, f.request('POST', f.path(), body, token=f.owner, key='person-draft'))

    def test_m2_granted_steward_agent_cannot_import(self):
        f = self.fixture
        f.expect(200, f.provision())
        agent = self._agent(f.steward, grant=True)
        f.expect(200, f.request('GET', f.path(), token=agent))
        path = f.path(suffix='/import')
        preview = self._import_preview()
        f.expect(200, f.request('POST', path, preview, token=f.steward))
        f.expect(403, f.request('POST', path, preview, token=agent))

    def test_m3_demoted_stewards_review_cannot_authorize_publication(self):
        f = self.fixture
        f.expect(200, f.provision())
        draft = f.expect(201, f.draft())
        f.expect(200, f.action(draft, 'safety-review', safety_confirmed=True))
        f.member(f.source, f.pm, 'viewer', f.owner)
        f.expect(403, f.action(draft, 'publish', f.owner))

    def test_m4_curated_cursor_is_bound_to_the_actor(self):
        f = self.fixture
        f.current()
        draft = f.expect(201, f.draft(key='second', statement='Second synthetic fact.'))
        f.expect(200, f.action(draft, 'publish', key='publish-second', safety_confirmed=True))
        agent = self._agent(f.steward, grant=True)
        path = f.path() + '?limit=1'
        f.expect(200, f.request('GET', path, token=agent))
        first = f.expect(200, f.request('GET', path, token=f.steward))
        self.assertTrue(first['next_cursor'])
        continuation = path + '&cursor=' + first['next_cursor']
        f.expect(200, f.request('GET', continuation, token=f.steward))
        f.expect(409, f.request('GET', continuation, token=agent))

    def test_m5_personal_cursor_is_bound_to_current_project_memberships(self):
        f = self.fixture
        f.member(f.area, f.james, 'viewer', f.coordinator)
        f.expect(201, f.draft())
        f.expect(201, f.draft(key='second', statement='Second synthetic draft.'))
        path = '/v1/me/owner?status=draft&limit=1'
        first = f.expect(200, f.request('GET', path, token=f.owner))
        self.assertTrue(first['next_cursor'])
        continuation = path + '&cursor=' + first['next_cursor']
        f.expect(200, f.request('GET', continuation, token=f.owner))
        f.expect(200, f.request('DELETE', f'/v1/projects/{f.area}/members/{f.james}', token=f.coordinator))
        f.expect(409, f.request('GET', continuation, token=f.owner))
        fresh = f.expect(200, f.request('GET', path, token=f.owner))
        self.assertEqual(first['items'], fresh['items'])

    def test_m6_personal_page_omits_drafts_from_former_projects(self):
        f = self.fixture
        f.member(f.area, f.james, 'viewer', f.coordinator)
        draft = f.expect(201, f.request('POST', f.path(f.area), dict(
            subject_id=f.james, type='fact', stated_on='2026-12-03', statement='Synthetic draft.'),
            token=f.coordinator, key='area-draft'))
        path = '/v1/me/owner?status=draft'
        before = f.expect(200, f.request('GET', path, token=f.owner))
        self.assertEqual([draft['id']], [row['id'] for row in before['items']])
        f.expect(200, f.request('DELETE', f'/v1/projects/{f.area}/members/{f.james}', token=f.coordinator))
        after = f.expect(200, f.request('GET', path, token=f.owner))
        self.assertEqual([], after['items'])

    def test_m8_unrelated_coordinators_cannot_open_a_private_draft(self):
        f = self.fixture
        f.expect(200, f.provision())
        draft = f.expect(201, f.draft())
        f.member(f.source, f.alex, 'coordinator', f.owner)
        f.member(f.source, f.admin_user['id'], 'coordinator', f.owner)
        agent = self._agent(f.coordinator, grant=True)
        path = f.path(suffix='/' + draft['id'])
        for bearer in (f.coordinator, agent, f.admin):
            f.expect(200, f.request('GET', f.path(), token=bearer))
            f.expect(404, f.request('GET', path, token=bearer))
        f.expect(200, f.request('GET', path, token=f.steward))
        f.expect(200, f.request('GET', path, token=f.owner))

    def test_m9_admin_cannot_provision_a_viewer_as_steward(self):
        f = self.fixture
        f.expect(422, f.request('PUT', '/v1/admin/owner-stewards', dict(
            project_id=f.source, subject_id=f.james, steward_id=f.blair, enabled=True), token=f.admin))
        f.expect(200, f.provision())

    def test_m13_subject_safety_review_returns_forbidden(self):
        f = self.fixture
        f.expect(200, f.provision())
        draft = f.expect(201, f.draft())
        f.expect(403, f.action(draft, 'safety-review', f.owner, safety_confirmed=True))
        f.expect(200, f.action(draft, 'safety-review', safety_confirmed=True))

    def test_b5b_revoked_steward_cannot_replay_a_confirmed_import(self):
        f = self.fixture
        f.expect(200, f.provision())
        path = f.path(suffix='/import')
        preview = self._import_preview()
        dry = f.expect(200, f.request('POST', path, preview, token=f.steward))
        payload = dict(preview, dry_run=False, safety_confirmed=True, manifest_sha256=dry['manifest_sha256'])

        def confirm():
            return f.request('POST', path, payload, token=f.steward, key='confirmed-import')

        original_result = f.expect(200, confirm())
        self.assertEqual(1, original_result['created'])
        self.assertEqual(original_result, f.expect(200, confirm()))
        f.expect(200, f.provision(enabled=False))
        f.expect(403, confirm())

    def test_http_cli_reads_curated_contract_using_an_area_only_session(self):
        import http_client

        f = self.fixture
        item = f.current()
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            status = http_client.main(['--base-url', f'http://127.0.0.1:{f.port}', '--token=' + f.coordinator,
                                       'owner-facts', 'list', '--project', f.area, '--q', 'venue'])
        self.assertEqual(0, status)
        self.assertEqual([item['id']], [row['id'] for row in json.loads(output.getvalue())['items']])
