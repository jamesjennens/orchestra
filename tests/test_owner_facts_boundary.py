"""Additional owner ledger isolation and atomicity through the real HTTP surface."""
import contextlib
import io
import json
import sqlite3
import unittest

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
        f.expect(204, f.request('DELETE', f'/v1/projects/{f.area}/agents/{aid}/coordinator', token=f.coordinator))
        f.expect(403, f.request('GET', f.path(f.area), token=agent))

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
